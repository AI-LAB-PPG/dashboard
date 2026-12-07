"""PPG/IMU 개별 위협감지 결과를 최근 45초 누적해 SOS 여부를 판정한다.

- 판정 시점: 새 PPG 또는 IMU 결과가 analysis_result에 저장될 때마다
- 누적 창: (t - 45s, t]. t는 지금까지 저장된 가장 최근 PPG/IMU 결과의 timestamp(= 구간 시작 시각)
- 기록: 워치마다 SOS(apnea.SosIncident)가 떠 있는 동안에는 새로 만들지 않는다.
  종결된 뒤에는 세션과 관계없이 다시 기준을 충족하면 새 SOS를 기록한다.
  이때 종결 이전에 저장된 결과는 근거로 다시 쓰지 않는다.
- 캘리브레이션: 캘리브레이션 중에는 판정하지 않고, 캘리브레이션 중 결과는 근거에서 뺀다.

최종 서버(모니터링 세션당 1회, 플랫폼 전송)와 다르게 동작한다.
"""

import logging
from datetime import timedelta

from django.db.models import Max

from .models import Result

logger = logging.getLogger(__name__)

# SOS 판정에 사용하는 입력 이벤트
SOS_SOURCE_EVENT_TYPES = (Result.EventType.PPG, Result.EventType.IMU)

SOS_WINDOW_SEC = 45

# ① 물리적 이상 + 심리적 이상
PPG_TRUE_MIN_WITH_IMU = 1
IMU_TRUE_CONSECUTIVE_MIN = 2

# ② 정적인 상태 + 지속적인 심리적 이상
PPG_TRUE_MIN_ALONE = 2


def _window_results(device_id, event_type, window_start, t, after=None):
    """(window_start, t] 구간 결과. 캘리브레이션 중 결과와 after(마지막 종결) 이전 저장분은 뺀다."""
    qs = (
        Result.objects
        .filter(
            device_id=device_id,
            event_type=event_type,
            timestamp__gt=window_start,
            timestamp__lte=t,
        )
        .exclude(mode=Result.Mode.CALIBRATION)
    )

    if after is not None:
        qs = qs.filter(created_at__gt=after)

    return qs


def _window_flags(device_id, event_type, window_start, t, after=None):
    """구간 결과의 threat_detected를 시간 순으로."""
    return list(
        _window_results(device_id, event_type, window_start, t, after)
        .order_by("timestamp")
        .values_list("threat_detected", flat=True)
    )


def _max_consecutive_true(flags):
    """analysis_result에 저장된 row 순서 기준 최대 연속 true 길이."""
    best = 0
    run = 0

    for flag in flags:
        if flag:
            run += 1
            best = max(best, run)
        else:
            run = 0

    return best


def evaluate_sos(device_id, t, after=None):
    """최근 45초 누적 결과로 SOS 여부를 판정. (detected, detail) 반환.

    after: 마지막 SOS 종결 시각. 그 이전에 저장된 결과는 근거로 쓰지 않는다.
    """
    window_start = t - timedelta(seconds=SOS_WINDOW_SEC)

    ppg_flags = _window_flags(device_id, Result.EventType.PPG, window_start, t, after)
    imu_flags = _window_flags(device_id, Result.EventType.IMU, window_start, t, after)

    ppg_true = sum(1 for flag in ppg_flags if flag)
    imu_streak = _max_consecutive_true(imu_flags)

    detail = {
        "ppg_true": ppg_true,
        "ppg_count": len(ppg_flags),
        "imu_streak": imu_streak,
        "imu_count": len(imu_flags),
    }

    for event_type, key in ((Result.EventType.IMU, "imu_max_level"),
                            (Result.EventType.PPG, "ppg_max_level")):
        detail[key] = (
            _window_results(device_id, event_type, window_start, t, after)
            .aggregate(m=Max("threat_detected_log"))["m"]
        )

    if ppg_true >= PPG_TRUE_MIN_WITH_IMU and imu_streak >= IMU_TRUE_CONSECUTIVE_MIN:
        detail["rule"] = "physical+psychological"
        return True, detail

    if ppg_true >= PPG_TRUE_MIN_ALONE:
        detail["rule"] = "psychological"
        return True, detail

    detail["rule"] = None
    return False, detail


def handle_sos_evaluation(*, device_id, mode, timestamp):
    """새 PPG/IMU 결과가 커밋된 뒤 호출. SOS가 떠 있지 않을 때만 새로 기록한다."""
    from apnea.models import SosIncident

    if mode == Result.Mode.CALIBRATION:
        return

    if SosIncident.objects.filter(device_id=device_id, closed_at__isnull=True).exists():
        return

    last_closed_at = (
        SosIncident.objects
        .filter(device_id=device_id, closed_at__isnull=False)
        .aggregate(m=Max("closed_at"))["m"]
    )

    # PPG 청크 결과는 구간 시작 시각으로 약 20~25초 늦게 저장된다. 방금 저장된 결과의 시각에서
    # 창을 끊으면 그보다 늦은 시각의 IMU 결과가 빠져 PPG와 IMU가 한 창에 묶이지 않으므로,
    # 지금까지 저장된 가장 최근 결과 시각에서 끝나는 창으로 판정한다.
    latest = (
        Result.objects
        .filter(device_id=device_id, event_type__in=SOS_SOURCE_EVENT_TYPES)
        .exclude(mode=Result.Mode.CALIBRATION)
        .aggregate(m=Max("timestamp"))["m"]
    )
    t = max(timestamp, latest) if latest is not None else timestamp

    try:
        detected, detail = evaluate_sos(device_id, t, after=last_closed_at)
    except Exception as e:
        logger.error(f"[sos] 판정 실패 (device={device_id}): {e}")
        return

    if not detected:
        return

    incident = SosIncident.objects.create(
        device_id=device_id,
        detected_at=t,
        rule=detail["rule"],
        detail=detail,
    )

    sos_result = Result.objects.create(
        device_id=device_id,
        mode=mode,
        event_type=Result.EventType.SOS,
        timestamp=t,
        probability=None,
        threat_detected=True,
        threat_detected_log=None,
    )

    logger.info(
        f"[sos] 기록 (incident_id={incident.id}, result_id={sos_result.id}) "
        f"device={device_id} rule={detail['rule']} "
        f"ppg_true={detail['ppg_true']}/{detail['ppg_count']} "
        f"imu_streak={detail['imu_streak']}/{detail['imu_count']}"
    )

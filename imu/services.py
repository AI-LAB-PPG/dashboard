"""IMU 12초 윈도우 위협 레벨 -> analysis_result 저장 (최종 서버 imu/services.py 대응).

최종 서버는 겹치지 않는 12초 윈도우를 받아 서버에서 직전 뒤 6초 + 현재 앞 6초를 이어 붙여
6초 슬라이딩 결과를 만든다. 이 서버의 워치는 이미 12초 윈도우를 6초 간격으로 보내므로,
받은 윈도우마다 1건씩 저장하면 같은 12초 길이 / 6초 슬라이딩 결과가 된다.
"""

from analysis.models import Result

RISK_DETECTED_MIN_LEVEL = 4


def _resolve_mode(device_id):
    """결과 mode는 같은 워치의 진행 중인 PPG 모니터링 세션을 따른다. 없으면 상시보고."""
    from apnea.models import MonitoringSession

    session = (
        MonitoringSession.objects
        .filter(device_id=device_id, ended_at__isnull=True)
        .order_by("-id")
        .first()
    )
    return session.mode if session is not None else Result.Mode.THREAT


def save_imu_result(imu_data, level):
    device_id = imu_data.protectee.device_id

    return Result.objects.create(
        device_id=device_id,
        mode=_resolve_mode(device_id),
        event_type=Result.EventType.IMU,
        timestamp=imu_data.start_timestamp,
        probability=None,
        threat_detected_log=level,
        threat_detected=level >= RISK_DETECTED_MIN_LEVEL,
    )

"""PPG 최종 위협 결과 계산 (최종 서버 ppg/signals.py의 청크 집계와 동일).

beat별 pred_label을 12초 길이, 6초 슬라이딩 청크로 모아 label=1 비율을 확률로 삼고,
확률 구간으로 1~5 위협 레벨을 정해 analysis_result에 저장한다.
"""

import datetime
import logging

from django.utils.dateparse import parse_datetime

from .models import ApneaChunk

logger = logging.getLogger(__name__)


CHUNK_DURATION_SEC = 12
CHUNK_STEP_SEC = 6

# 유효 beat가 적으면 비율이 극단으로 튄다(2개 중 2개 = 100% -> 레벨5).
# 측정 재개 경계나 신호 불량 구간이 위험으로 오탐되는 것을 막는다.
MIN_CHUNK_BEATS = 8

# 청크 위협 확률 구간 -> (threat_detected_log, threat_detected) 고정 매핑
PPG_PROBABILITY_THRESHOLDS = (
    (0.2, 1, False),
    (0.4, 2, False),
    (0.6, 3, False),
    (0.8, 4, True),
)


def _ppg_probability_to_risk(probability):
    for upper, threat_detected_log, threat_detected in PPG_PROBABILITY_THRESHOLDS:
        if probability < upper:
            return threat_detected_log, threat_detected
    return 5, True


def _save_ppg_analysis_result(device_id, mode, timestamp, probability):
    if probability is None:
        return None

    from analysis.models import Result

    threat_detected_log, threat_detected = _ppg_probability_to_risk(probability)

    return Result.objects.create(
        device_id=device_id,
        mode=mode,
        event_type=Result.EventType.PPG,
        timestamp=timestamp,
        probability=probability,
        threat_detected_log=threat_detected_log,
        threat_detected=threat_detected,
    )


def _collect_chunk_labels(device_id, session_id, start, end):
    """[start, end) 구간에 abs_ts가 속하는 beat들의 pred_label 목록.

    직전 세션이 끝나자마자 새 세션이 시작되면 시간 범위만으로는 이전 세션 beat가
    섞이므로, 같은 모니터링 세션의 패킷만 본다.
    """
    # rolling buffer/safe margin 때문에 beat가 자신보다 늦게 시작한 패킷 row에
    # 기록될 수 있어, 앞뒤로 한 패킷씩 여유를 두고 조회한다.
    margin = datetime.timedelta(seconds=CHUNK_DURATION_SEC)

    rows = (ApneaChunk.objects
            .filter(
                device_id=device_id,
                monitoring_session_id=session_id,
                timestamp__gte=start - margin,
                timestamp__lt=end + margin,
            )
            .values_list('beat_results', flat=True))

    labels = []
    for beats in rows:
        for beat in beats or []:
            label = beat.get('pred_label')
            abs_ts = beat.get('abs_ts')

            if label is None or not abs_ts:
                continue

            ts = parse_datetime(abs_ts)
            if ts is not None and start <= ts < end:
                labels.append(int(label))

    return labels


def _chunk_wear_valid(device_id, session_id, start, end):
    """[start, end)와 겹치는 패킷이 있고, 모두 wear_valid=True인지."""
    window_len = datetime.timedelta(seconds=CHUNK_DURATION_SEC)

    rows = ApneaChunk.objects.filter(
        device_id=device_id,
        monitoring_session_id=session_id,
        timestamp__gt=start - window_len,
        timestamp__lt=end,
    )

    return rows.exists() and not rows.exclude(wear_valid=True).exists()


def save_ppg_chunk_results(device_id, session, window_started_at):
    """구간이 모두 채워진 청크(12초 길이, 6초 슬라이딩)를 계산해 저장.

    이번 패킷의 beat까지 기록된 시점이므로, 이번 패킷 시작 시각보다
    12초/6초 앞선 두 청크가 마감된다. 시간 순서대로 저장한다.
    세션 시작보다 앞서는 청크는 이 세션의 결과가 아니므로 저장하지 않는다.
    """
    saved = []

    for offset_sec in (CHUNK_DURATION_SEC, CHUNK_STEP_SEC):
        start = window_started_at - datetime.timedelta(seconds=offset_sec)
        end = start + datetime.timedelta(seconds=CHUNK_DURATION_SEC)

        if start < session.started_at:
            continue

        if not _chunk_wear_valid(device_id, session.pk, start, end):
            logger.debug(
                f"[ppg-chunk] {device_id} {start.isoformat()} "
                f"skip: wear invalid"
            )
            continue

        labels = _collect_chunk_labels(device_id, session.pk, start, end)
        if len(labels) < MIN_CHUNK_BEATS:
            continue

        probability = sum(labels) / len(labels)

        _save_ppg_analysis_result(
            device_id=device_id,
            mode=session.mode,
            timestamp=start,
            probability=probability,
        )
        saved.append((start, probability, len(labels)))

    return saved

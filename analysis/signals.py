import logging
from django.db import transaction
from .models import Result
from .sos_services import SOS_SOURCE_EVENT_TYPES, handle_sos_evaluation

logger = logging.getLogger(__name__)


def handle_result_created(sender, instance, created, **kwargs):
    """analysis_result에 새 PPG/IMU 결과가 쌓이면 커밋 후 SOS 판정.

    최종 서버는 여기서 위험정보 플랫폼 전송도 하지만, 이 서버는 연동 대상이 없어 생략한다.
    """
    if not created:
        return

    if instance.event_type == Result.EventType.SOS:
        return

    if instance.event_type in SOS_SOURCE_EVENT_TYPES:
        device_id = instance.device_id
        mode = instance.mode
        timestamp = instance.timestamp

        transaction.on_commit(
            lambda: handle_sos_evaluation(
                device_id=device_id,
                mode=mode,
                timestamp=timestamp,
            )
        )

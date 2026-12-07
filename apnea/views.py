
import json
import logging
from datetime import datetime, timezone, timedelta

from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import render
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from .apnea_engine import ApneaEngine, FS
from .chunk_results import save_ppg_chunk_results
from .models import ApneaChunk, ApneaSession, ApneaDeviceConfig, MonitoringSession
from imu.models import ImuData


logger = logging.getLogger(__name__)

WINDOW_SEC = 12
# 워치 timestamp 기준으로 직전 패킷과 이만큼 벌어지면 새 모니터링 세션으로 본다.
SESSION_GAP_SEC = 15
# 대시보드 IMU 카드 이력 길이
IMU_HISTORY_SEC = 180


def _norm(raw: str) -> str:
    cleaned = (
        raw.strip()
        .lower()
        .replace(":", "")
        .replace("-", "")
        .replace("_", "")
    )
    if len(cleaned) > 16:
        cleaned = cleaned[-16:]
    return cleaned


def _get_or_create_session(device_id: str) -> ApneaSession:
    session = (
        ApneaSession.objects
        .filter(device_id=device_id)
        .order_by("-started_at")
        .first()
    )
    if session is None:
        session = ApneaSession.objects.create(
            device_id=device_id,
            started_at=datetime.now(timezone.utc),
        )
    return session


def _resolve_monitoring_session(device_id, mode, packet_ts):
    """패킷이 속할 모니터링 세션. 끊김(15초 이상)이나 모드 전환이면 새 세션을 연다."""
    latest = (
        MonitoringSession.objects
        .filter(device_id=device_id)
        .order_by("-id")
        .first()
    )

    if (
        latest is not None
        and latest.ended_at is None
        and latest.mode == mode
        and packet_ts - latest.last_packet_at < timedelta(seconds=SESSION_GAP_SEC)
    ):
        if packet_ts > latest.last_packet_at:
            latest.last_packet_at = packet_ts
            latest.save(update_fields=["last_packet_at"])
        return latest

    if latest is not None and latest.ended_at is None:
        latest.ended_at = latest.last_packet_at + timedelta(seconds=WINDOW_SEC)
        latest.save(update_fields=["ended_at"])

    session = MonitoringSession.objects.create(
        device_id=device_id,
        mode=mode,
        started_at=packet_ts,
        last_packet_at=packet_ts,
    )
    logger.info(
        "[session] new monitoring session device=%s mode=%s session=%s",
        device_id, mode, session.pk,
    )
    return session


def _get_monitoring_baseline(device_id):
    """추론에 쓸 baseline. 선택된 세션을 우선하고, 없으면 가장 최근 baseline."""
    config = (
        ApneaDeviceConfig.objects
        .select_related("selected_baseline_session")
        .filter(device_id=device_id)
        .first()
    )
    selected = config.selected_baseline_session if config else None

    if (
        selected is not None
        and selected.baseline_ready
        and selected.baseline_stats
    ):
        return selected

    return (
        ApneaSession.objects
        .filter(
            device_id=device_id,
            baseline_ready=True,
            baseline_stats__isnull=False,
        )
        .order_by("-started_at")
        .first()
    )


def _collect_imu_for_packet(device_id, ppg_start, ppg_end):
    """PPG 패킷 구간 [ppg_start, ppg_end)의 IMU 샘플과 샘플별 시각(ms).

    IMU는 12초 윈도우를 6초 간격으로 보내고 윈도우가 끝나야 도착하므로, PPG 도착 시점에는
    패킷 뒤쪽 몇 초분이 아직 없다. 이미 도착한 겹치는 윈도우들을 시간순으로 이어 붙여
    가능한 만큼 채운다. 샘플 시각을 같이 넘겨 착용 판정이 1초 창을 시간 기준으로 나누게 하고,
    라벨이 붙은 1초 창이 6개 미만이면 착용 판정 쪽에서 움직임 판정을 생략한다.
    """
    windows = (
        ImuData.objects
        .filter(
            protectee__device_id=device_id,
            start_timestamp__lt=ppg_end,
            end_timestamp__gt=ppg_start,
        )
        .order_by("start_timestamp")[:10]
    )

    samples = []
    ts_ms = []
    covered_until = ppg_start

    for window in windows:
        if not isinstance(window.samples, list) or window.sample_rate <= 0:
            continue

        step = timedelta(seconds=1 / window.sample_rate)

        for i, v in enumerate(window.samples):
            t = window.start_timestamp + i * step

            # 앞 윈도우와 겹치는 구간은 이미 채웠으므로 건너뛴다
            if t < covered_until or t >= ppg_end:
                continue
            if not (isinstance(v, list) and len(v) >= 3):
                continue

            samples.append(v[:3])
            ts_ms.append(t.timestamp() * 1000.0)
            covered_until = t + step

    if not samples:
        return None, None

    logger.info(
        "[WEAR_IMU] device=%s coverage=%.2fs samples=%d",
        device_id,
        (ts_ms[-1] - ts_ms[0]) / 1000.0,
        len(samples),
    )
    return samples, ts_ms


def _attach_abs_ts(beat_results, extractor, packet_n, packet_ts):
    """beat별 절대 시각(abs_ts). 청크 집계가 이 시각으로 beat를 구간에 배정한다."""
    if not beat_results or extractor is None:
        return

    # 이번 패킷의 첫 샘플이 extractor 전체에서 몇 번째인지
    packet_start_global = extractor.global_sample_idx - packet_n + 1

    for beat in beat_results:
        sp_sample = beat.get("sp_sample")
        if sp_sample is None:
            continue

        # 음수도 허용: rolling buffer 때문에 직전 패킷의 beat일 수 있음
        offset_sample = sp_sample - packet_start_global
        abs_dt = packet_ts + timedelta(seconds=offset_sample / FS)
        beat["abs_ts"] = abs_dt.isoformat()


@method_decorator(csrf_exempt, name="dispatch")
class IngestView(View):
    def post(self, request):
        received_at = datetime.now(timezone.utc)

        try:
            body = json.loads(request.body)
        except Exception:
            return JsonResponse(
                {"ok": False, "error": "invalid json"},
                status=400,
            )

        raw_id = body.get("device_id", "")
        if not raw_id:
            return JsonResponse(
                {"ok": False, "error": "device_id required"},
                status=400,
            )

        device_id = _norm(raw_id)
        ppg_green = body.get("ppg_green", [])
        ppg_ir = body.get("ppg_ir", [])
        ppg_red = body.get("ppg_red", [])
        ts_str = body.get("timestamp")

        if not isinstance(ppg_green, list) or len(ppg_green) == 0:
            return JsonResponse(
                {"ok": False, "error": "ppg_green required"},
                status=400,
            )

        try:
            from dateutil import parser as dtp
            timestamp = dtp.parse(ts_str).astimezone(timezone.utc)
        except Exception:
            timestamp = datetime.now(timezone.utc)

        engine = ApneaEngine.get_instance()

        # 대시보드에서 baseline 측정을 시작했으면 캘리브레이션, 아니면 상시 모니터링
        mode = (
            MonitoringSession.Mode.CALIBRATION
            if engine.is_baseline_active(device_id)
            else MonitoringSession.Mode.THREAT
        )
        monitoring_session = _resolve_monitoring_session(
            device_id, mode, timestamp
        )

        # ================================================
        # IMU DB 조회 및 PPG 측정 시간 매칭
        # ================================================

        imu_sr = 25

        try:
            imu, imu_ts_ms = _collect_imu_for_packet(
                device_id,
                timestamp,
                timestamp + timedelta(seconds=WINDOW_SEC),
            )
        except Exception:
            logger.exception(
                "[WEAR_IMU] lookup failed device=%s",
                device_id,
            )
            imu, imu_ts_ms = None, None

        # ================================================
        # baseline 결정
        # ================================================

        if mode == MonitoringSession.Mode.CALIBRATION:
            session_pk = engine._session_pk.get(device_id)
            session = (
                ApneaSession.objects.filter(pk=session_pk).first()
                if session_pk
                else None
            )
        else:
            session = _get_monitoring_baseline(device_id)

            # 모니터링 세션이나 baseline이 바뀌면 이전 세션의 추론 상태(hysteresis,
            # smoother, beat_window, raw_buffer)를 버리고 baseline 기준으로 다시 시작한다.
            # 그대로 두면 위험 상태로 끝난 세션 직후 새 세션도 위험으로 시작한다.
            if session is not None and (
                engine._baseline_session_pk.get(device_id) != session.pk
                or engine._monitoring_session_pk.get(device_id) != monitoring_session.pk
            ):
                # 복원에 실패했는데 세션 pk를 갱신하면 이전 세션 상태로 추론이 이어지고,
                # 이후 패킷에서도 다시 복원하지 않는다. 이번 패킷은 건너뛰고 다음
                # 패킷에서 다시 시도한다.
                if not engine.restore_baseline(device_id, session):
                    logger.warning(
                        "[ingest] %s: baseline 복원 실패 -> 패킷 건너뜀 "
                        "(monitoring_session=%s)",
                        device_id,
                        monitoring_session.pk,
                    )
                    return JsonResponse(
                        {"ok": False, "error": "baseline restore failed"},
                        status=500,
                    )
                engine._baseline_session_pk[device_id] = session.pk
                engine._monitoring_session_pk[device_id] = monitoring_session.pk

        # ================================================
        # 기존 ApneaEngine + IMU 전달
        # ================================================

        result = engine.process_chunk(
            device_id,
            ppg_green,
            ppg_ir=ppg_ir,
            ppg_red=ppg_red,
            session_db=session,
            packet_timestamp=timestamp,
            imu=imu,
            imu_ts_ms=imu_ts_ms,
            imu_sr=imu_sr,
        )

        beat_results = result.get("beat_results") or []
        _attach_abs_ts(
            beat_results,
            engine._extractors.get(device_id),
            len(ppg_green),
            timestamp,
        )

        wear = result.get("wear", {})

        chunk = ApneaChunk.objects.create(
            session=session,
            monitoring_session=monitoring_session,
            device_id=device_id,
            timestamp=timestamp,
            chunk_index=result["packet_index"],
            ppg_green=ppg_green,
            ppg_ir=ppg_ir,
            ppg_red=ppg_red,
            wear_valid=wear.get("valid"),
            wear_label=wear.get("label"),
            wear_prob=wear.get("prob"),
            r_ratio_series=result.get("r_ratio_series"),
            is_baseline=(result["phase"] == "baseline"),
            beat_results=beat_results or None,
            p_apnea=result.get("p_apnea"),
            p_apnea_smooth=result.get("p_apnea_smooth"),
            pred_label=result.get("pred_label"),
            pred_status=result.get("pred_status"),
            received_at=received_at,
        )

        # ================================================
        # 12초/6초 슬라이딩 청크 → analysis_result
        # (저장 시 analysis 시그널이 SOS를 판정)
        # ================================================

        if (
            monitoring_session.mode in (
                MonitoringSession.Mode.THREAT,
                MonitoringSession.Mode.PERIODIC,
            )
            and result["phase"] == "inference"
        ):
            try:
                saved = save_ppg_chunk_results(
                    device_id, monitoring_session, timestamp
                )
                for start, probability, beat_count in saved:
                    logger.info(
                        "[ppg-chunk] %s %s p=%.3f beats=%d",
                        device_id,
                        start.isoformat(),
                        probability,
                        beat_count,
                    )
            except Exception:
                logger.exception(
                    "[ppg-chunk] 저장 실패 device=%s",
                    device_id,
                )

        # ================================================
        # 기존 전송 지연 계산
        # ================================================

        try:
            watch_end_time = timestamp + timedelta(seconds=12)
            network_delay = (
                received_at - watch_end_time
            ).total_seconds()

            print(
                f"[딜레이] received_at={received_at.isoformat()}, "
                f"watch_end={watch_end_time.isoformat()}, "
                f"전송지연={network_delay:.2f}s",
                flush=True,
            )

        except Exception:
            pass

        return JsonResponse({
            "ok": True,
            "id": chunk.pk,
            "phase": result["phase"],
            "baseline_progress": result["baseline_progress"],
            "baseline_ready": result["baseline_ready"],
            "wear": wear,
            "p_apnea": result.get("p_apnea"),
            "p_apnea_smooth": result.get("p_apnea_smooth"),
            "pred_label": result.get("pred_label"),
            "pred_status": result.get("pred_status"),
        })


@method_decorator(csrf_exempt, name="dispatch")
class BaselineStartView(View):
    def post(self, request):
        try:
            body = json.loads(request.body)
        except Exception:
            return JsonResponse(
                {"ok": False, "error": "invalid json"},
                status=400,
            )

        device_id = _norm(body.get("device_id", "_default_"))

        try:
            from dateutil import parser as dtp
            started_at = dtp.parse(
                body.get("started_at")
            ).astimezone(timezone.utc)
        except Exception:
            started_at = datetime.now(timezone.utc)

        session = ApneaSession.objects.create(
            device_id=device_id,
            started_at=started_at,
            baseline_ready=False,
        )

        ApneaEngine.get_instance().start_session(
            device_id,
            session_pk=session.pk,
        )

        return JsonResponse({
            "ok": True,
            "session_id": session.pk,
            "device_id": device_id,
            "started_at": started_at.isoformat(),
        })


class BaselineListView(View):
    def get(self, request):
        device_id = _norm(
            request.GET.get("device_id", "")
        )

        if not device_id:
            return JsonResponse(
                {
                    "ok": False,
                    "error": "device_id is required",
                },
                status=400,
            )

        sessions = (
            ApneaSession.objects
            .filter(
                device_id=device_id,
                baseline_ready=True,
                baseline_stats__isnull=False,
            )
            .order_by("-started_at")
        )

        config = (
            ApneaDeviceConfig.objects
            .filter(device_id=device_id)
            .first()
        )

        selected_session_id = (
            config.selected_baseline_session_id
            if config
            else None
        )

        items = []

        for session in sessions:
            stats = session.baseline_stats or {}

            items.append({
                "session_id": session.pk,
                "measured_at": session.started_at.isoformat(),
                "num_beats": stats.get("num_beats"),
                "baseline_stats": {
                    "ref_mu": stats.get("ref_mu", []),
                    "ref_sd": stats.get("ref_sd", []),
                },
                "selected": (
                    session.pk == selected_session_id
                ),
            })

        return JsonResponse({
            "ok": True,
            "device_id": device_id,
            "selected_session_id": selected_session_id,
            "items": items,
        })


@method_decorator(csrf_exempt, name="dispatch")
class BaselineSelectView(View):
    def post(self, request):
        try:
            body = json.loads(request.body)
        except Exception:
            return JsonResponse(
                {
                    "ok": False,
                    "error": "invalid json",
                },
                status=400,
            )

        device_id = _norm(
            body.get("device_id", "")
        )

        session_id = body.get("session_id")

        if not device_id or not session_id:
            return JsonResponse(
                {
                    "ok": False,
                    "error": (
                        "device_id and session_id "
                        "are required"
                    ),
                },
                status=400,
            )

        try:
            session = ApneaSession.objects.get(
                pk=session_id,
                device_id=device_id,
                baseline_ready=True,
                baseline_stats__isnull=False,
            )

        except ApneaSession.DoesNotExist:
            return JsonResponse(
                {
                    "ok": False,
                    "error": (
                        "baseline session not found "
                        "for this device"
                    ),
                },
                status=404,
            )

        # 엔진에는 다음 패킷에서 baseline pk 변경을 감지해 반영된다.
        config, _ = (
            ApneaDeviceConfig.objects.get_or_create(
                device_id=device_id
            )
        )

        config.selected_baseline_session = session

        config.save(
            update_fields=[
                "selected_baseline_session",
                "updated_at",
            ]
        )

        return JsonResponse({
            "ok": True,
            "device_id": device_id,
            "session_id": session.pk,
            "measured_at": session.started_at.isoformat(),
        })


class RecordsView(View):
    def get(self, request):
        device_id = request.GET.get("device_id")

        try:
            limit = int(request.GET.get("limit", 120))
        except ValueError:
            limit = 120

        qs = ApneaChunk.objects.order_by("-timestamp")

        if device_id:
            qs = qs.filter(device_id=_norm(device_id))

        qs = list(qs[:limit])
        qs.reverse()

        items = []

        for c in qs:
            predictions = {
                "WEAR_GREEN": {
                    "valid": c.wear_valid,
                    "label": c.wear_label,
                    "prob": c.wear_prob,
                },
                "R_RATIO_SERIES": {
                    "values": c.r_ratio_series or [],
                },
            }

            # invalid / invalid 뒤 새로 모으는 중(warming_up)인 패킷은 확률이 없어도 넣어야
            # 그래프에 invalid beat가 회색 구간으로 표시된다.
            if (
                not c.is_baseline
                and (
                    c.p_apnea_smooth is not None
                    or c.pred_status in ("invalid", "warming_up")
                )
            ):
                predictions["APNEA_RESULT"] = {
                    "prob": c.p_apnea_smooth,
                    "label": c.pred_label,
                    "valid": c.pred_status == "ok",
                    "status": c.pred_status,
                }

            items.append({
                "id": c.pk,
                "device_id": c.device_id,
                "timestamp": c.timestamp.isoformat(),
                "chunk_index": c.chunk_index,
                "is_baseline": c.is_baseline,
                "beat_results": c.beat_results or [],
                "predictions": predictions,
                "received_at": (
                    c.received_at.isoformat()
                    if c.received_at
                    else None
                ),
            })

        return JsonResponse({
            "ok": True,
            "items": items,
            "total": len(items),
        })


class ModelStatusView(View):
    def get(self, request):
        engine = ApneaEngine.get_instance()

        return JsonResponse({
            "model_ready": engine.model_ready,
            "model_config": engine.model_config,
        })


class DashboardView(View):
    def get(self, request):
        return render(
            request,
            "apnea/dashboard.html",
        )


class DeviceDashboardView(View):
    def get(self, request, device_id):
        from django.db import connection

        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT name FROM monitoring_protectee "
                    "WHERE device_id = %s LIMIT 1",
                    [device_id],
                )

                row = cursor.fetchone()
                protectee_name = row[0] if row else device_id

        except Exception:
            protectee_name = device_id

        qs = (
            ApneaChunk.objects
            .filter(device_id=_norm(device_id))
            .order_by("-timestamp")[:120]
        )

        chunks = list(qs)
        chunks.reverse()

        items = []

        for c in chunks:
            predictions = {
                "WEAR_GREEN": {
                    "valid": c.wear_valid,
                    "label": c.wear_label,
                    "prob": c.wear_prob,
                },
                "R_RATIO_SERIES": {
                    "values": c.r_ratio_series or [],
                },
            }

            # invalid / invalid 뒤 새로 모으는 중(warming_up)인 패킷은 확률이 없어도 넣어야
            # 그래프에 invalid beat가 회색 구간으로 표시된다.
            if (
                not c.is_baseline
                and (
                    c.p_apnea_smooth is not None
                    or c.pred_status in ("invalid", "warming_up")
                )
            ):
                predictions["APNEA_RESULT"] = {
                    "prob": c.p_apnea_smooth,
                    "label": c.pred_label,
                    "valid": c.pred_status == "ok",
                    "status": c.pred_status,
                }

            items.append({
                "id": c.pk,
                "device_id": c.device_id,
                "timestamp": c.timestamp.isoformat(),
                "chunk_index": c.chunk_index,
                "is_baseline": c.is_baseline,
                "beat_results": c.beat_results or [],
                "predictions": predictions,
                "received_at": (
                    c.received_at.isoformat()
                    if c.received_at
                    else None
                ),
            })

        return render(
            request,
            "apnea/dashboard_device.html",
            {
                "device_id": device_id,
                "protectee_name": protectee_name,
                "items": items,
            },
        )


class EventStatusView(View):
    """
    GET /apnea/api/event_status/?device_id=...

    최신 IMU 위험 레벨(analysis_result)과 최신 결과 기준 최근 3분의 레벨 이력 반환.
    """

    def get(self, request):
        from django.utils import timezone
        from analysis.models import Result

        device_id = request.GET.get("device_id")

        if not device_id:
            return JsonResponse({
                "ok": False,
                "error": "device_id required",
            }, status=400)

        imu_qs = Result.objects.filter(
            device_id=device_id,
            event_type=Result.EventType.IMU,
        )

        # 3분 이내 데이터만
        since = timezone.now() - timedelta(seconds=IMU_HISTORY_SEC)

        latest = (
            imu_qs
            .filter(timestamp__gte=since)
            .order_by("-timestamp", "-id")
            .first()
        )

        if latest is None:
            return JsonResponse({
                "ok": True,
                "imu_display": "데이터 없음",
                "imu_danger_level": None,
                "timestamp": None,
                "history": [],
            })

        # 윈도우 업로드 지연으로 최신 결과가 now보다 늦으므로, 최신 결과 시각을 기준으로 3분을 자른다.
        # offset_sec: 최신 결과로부터 몇 초 전인지 (막대 슬롯 배치용, 클라이언트 시계와 무관)
        rows = (
            imu_qs
            .filter(
                timestamp__gt=latest.timestamp - timedelta(seconds=IMU_HISTORY_SEC),
                timestamp__lte=latest.timestamp,
            )
            .order_by("timestamp", "id")
            .values(
                "id",
                "timestamp",
                "threat_detected_log",
            )
        )

        history = []

        for row in rows:
            history.append({
                "id": row["id"],
                "timestamp": row["timestamp"].isoformat(),
                "level": row["threat_detected_log"],
                "offset_sec": (
                    latest.timestamp - row["timestamp"]
                ).total_seconds(),
            })

        level = latest.threat_detected_log

        if level is None:
            display = "데이터 없음"
        elif level >= 4:
            display = "위험"
        elif level >= 2:
            display = "주의"
        else:
            display = "안정"

        return JsonResponse({
            "ok": True,
            "imu_display": display,
            "imu_danger_level": level,
            "timestamp": latest.timestamp.isoformat(),
            "result_id": latest.id,
            "history": history,
        })


class SosStatusView(View):
    """
    GET /apnea/api/sos/status/?device_id=...
    """

    def get(self, request):
        from django.utils import timezone
        from .models import SosIncident

        device_id = request.GET.get("device_id")

        if not device_id:
            return JsonResponse({
                "ok": False,
                "error": "device_id required",
            }, status=400)

        incident = (
            SosIncident.objects
            .filter(
                device_id=device_id,
                closed_at__isnull=True,
            )
            .order_by("-occurred_at")
            .first()
        )

        if incident is None:
            return JsonResponse({
                "ok": True,
                "active": False,
                "sos": None,
            })

        return JsonResponse({
            "ok": True,
            "active": True,
            "sos": {
                # 판정 당시 근거(ppg_true, imu_streak, imu/ppg_max_level 등)
                **incident.detail,
                "incident_id": incident.id,
                "rule": incident.rule,
                "detected_at": incident.detected_at.isoformat(),
                "occurred_at": incident.occurred_at.isoformat(),
                "elapsed_sec": max(
                    0.0,
                    (
                        timezone.now() - incident.occurred_at
                    ).total_seconds(),
                ),
            },
        })


@method_decorator(csrf_exempt, name="dispatch")
class SosCloseView(View):
    """
    POST /apnea/api/sos/close/

    body:
    {
        "device_id": "...",
        "incident_id": 1
    }

    해당 SOS까지의 미종결 SOS를 모두 종결한다. 종결 후 다시 기준을 충족하면 새 SOS가 기록된다.
    """

    def post(self, request):
        from django.utils import timezone
        from .models import SosIncident

        try:
            body = json.loads(request.body or b"{}")
        except (ValueError, TypeError):
            return JsonResponse({
                "ok": False,
                "error": "invalid json",
            }, status=400)

        device_id = body.get("device_id")
        incident_id = body.get("incident_id")

        if (
            not device_id
            or type(incident_id) is not int
        ):
            return JsonResponse({
                "ok": False,
                "error": "device_id, incident_id required",
            }, status=400)

        target = (
            SosIncident.objects
            .filter(
                pk=incident_id,
                device_id=device_id,
            )
            .first()
        )

        if target is None:
            return JsonResponse({
                "ok": False,
                "error": "SOS incident not found",
            }, status=404)

        closed_at = timezone.now()
        closed = (
            SosIncident.objects
            .filter(
                device_id=device_id,
                closed_at__isnull=True,
                occurred_at__lte=target.occurred_at,
            )
            .update(closed_at=closed_at)
        )

        logger.info(
            f"[sos] 사건 종결 device={device_id} "
            f"incident_id={incident_id} closed={closed}"
        )

        return JsonResponse({
            "ok": True,
            "closed": closed,
            "incident_id": incident_id,
            "closed_at": closed_at.isoformat(),
        })

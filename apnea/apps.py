import logging
from django.apps import AppConfig

logger = logging.getLogger(__name__)


class ApneaConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name               = "apnea"
    verbose_name       = "Apnea Detection"

    def ready(self):
        # baseline은 모니터링 세션의 첫 패킷에서 DB로부터 복원한다 (views.IngestView).
        try:
            self._load_model()
        except Exception as e:
            logger.error(f"[ApneaConfig] ready() failed: {e}")

    def _load_model(self):
        from pathlib import Path
        from django.conf import settings

        base_dir   = Path(getattr(settings, "BASE_DIR", Path(__file__).resolve().parents[1]))
        model_path = base_dir / "media" / "models" / "ppg" / "best_c_stream_change_model.pt"

        if not model_path.exists():
            logger.warning(f"[ApneaConfig] model not found: {model_path}")
            return

        from .apnea_engine import ApneaEngine
        ok = ApneaEngine.get_instance().load_model(str(model_path))
        if ok:
            logger.info("[ApneaConfig] model ready")
        else:
            logger.error("[ApneaConfig] model load failed")

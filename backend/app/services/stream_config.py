"""Resolve per-camera Protect stream configuration (#691 Phase 3, PR1).

Precedence for each field, highest first:

1. the camera's ``stream_config`` override (``cameras.stream_config`` JSON),
2. an admin system-setting override (``settings_protect_*`` / ``settings_vlm_*``),
3. the global ``Settings`` value (``.env`` or its declared default).

The Protect stream manager (PR2) and the Protect event frame path (PR3,
``protect_ring_frames``) consume the resolved values.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, Mapping, Optional

from pydantic import ValidationError

from app.schemas.stream_config import (
    STREAM_CONFIG_FIELDS,
    CameraStreamConfig,
    EffectiveStreamConfig,
)

logger = logging.getLogger(__name__)

DEFAULT_TRIGGER_SOURCE = "protect_smart_detect"

# Effective field -> global Settings attribute.
SETTINGS_FIELD_MAP: Dict[str, str] = {
    "stream_channel": "PROTECT_STREAM_CHANNEL",
    "sample_fps": "PROTECT_STREAM_SAMPLE_FPS",
    "mode": "PROTECT_STREAM_MODE",
    "ring_enabled": "PROTECT_RING_ENABLED",
    "ring_seconds": "PROTECT_RING_SECONDS",
    "vlm_frames": "VLM_FRAMES",
    "vlm_window_seconds": "VLM_WINDOW_SECONDS",
    "vlm_anchor_offset_seconds": "VLM_ANCHOR_OFFSET_SECONDS",
}

# Effective field -> system_settings key (written by PUT /system/settings as
# ``settings_<SystemSettings field>``).
SYSTEM_SETTING_KEYS: Dict[str, str] = {
    "stream_channel": "settings_protect_stream_channel",
    "sample_fps": "settings_protect_stream_sample_fps",
    "mode": "settings_protect_stream_mode",
    "ring_enabled": "settings_protect_ring_enabled",
    "ring_seconds": "settings_protect_ring_seconds",
    "vlm_frames": "settings_vlm_frames",
    "vlm_window_seconds": "settings_vlm_window_seconds",
    "vlm_anchor_offset_seconds": "settings_vlm_anchor_offset_seconds",
}


def parse_stream_config(raw: Any) -> Optional[CameraStreamConfig]:
    """Parse a stored or submitted override. ``None``, ``""``, ``{}`` and
    stored values that no longer validate all mean "inherit" (``None``)."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, CameraStreamConfig):
        cfg = raw
    else:
        if isinstance(raw, (str, bytes)):
            try:
                raw = json.loads(raw)
            except (TypeError, ValueError):
                logger.warning("stream_config is not valid JSON; inheriting global defaults")
                return None
        if not isinstance(raw, dict):
            logger.warning("stream_config is not an object; inheriting global defaults")
            return None
        try:
            cfg = CameraStreamConfig.model_validate(raw)
        except ValidationError as e:
            logger.warning(
                "stored stream_config failed validation (%d errors); inheriting global defaults",
                e.error_count(),
            )
            return None
    return cfg if cfg.overrides() else None


def serialize_stream_config(value: Any) -> Optional[str]:
    """JSON text for the ``cameras.stream_config`` column. Only overridden
    fields are stored; an empty override is stored as NULL (inherit all)."""
    if value is None:
        return None
    if isinstance(value, CameraStreamConfig):
        cfg = value
    else:
        if isinstance(value, str):
            if not value.strip():
                value = {}
            else:
                try:
                    value = json.loads(value)
                except json.JSONDecodeError as exc:
                    raise ValueError("stream_config must be a JSON object") from exc
        cfg = CameraStreamConfig.model_validate(value)
    overrides = cfg.overrides()
    if not overrides:
        return None
    return json.dumps(overrides, sort_keys=True)


def _camera_override(camera: Any) -> Optional[CameraStreamConfig]:
    if camera is None:
        return None
    if isinstance(camera, (CameraStreamConfig, dict, str)):
        return parse_stream_config(camera)
    return parse_stream_config(getattr(camera, "stream_config", None))


def resolve_stream_config(
    camera: Any = None,
    settings: Any = None,
    *,
    system_overrides: Optional[Mapping[str, Any]] = None,
    db: Any = None,
) -> EffectiveStreamConfig:
    """Merge a camera's non-null overrides over the global defaults.

    Args:
        camera: a ``Camera`` row (or anything with ``stream_config``), a
            ``CameraStreamConfig``, a dict/JSON string override, or ``None``.
        settings: ``Settings`` instance; defaults to the app-wide one.
        system_overrides: already-validated system-setting overrides keyed by
            effective field name. When omitted and ``db`` is given they are read
            through ``SettingsService.get_stream_config_overrides()``.
        db: optional SQLAlchemy session for reading system overrides.
    """
    if settings is None:
        from app.core.config import settings as app_settings

        settings = app_settings

    if system_overrides is None and db is not None:
        from app.services.settings_service import SettingsService

        system_overrides = SettingsService(db).get_stream_config_overrides()
    system_overrides = dict(system_overrides or {})

    override = _camera_override(camera)
    camera_values = override.overrides() if override else {}

    values: Dict[str, Any] = {}
    sources: Dict[str, str] = {}
    for field in STREAM_CONFIG_FIELDS:
        if field in camera_values:
            values[field], sources[field] = camera_values[field], "camera"
        elif field in system_overrides and system_overrides[field] is not None:
            values[field], sources[field] = system_overrides[field], "system"
        elif field == "trigger_source":
            values[field], sources[field] = DEFAULT_TRIGGER_SOURCE, "env"
        else:
            values[field], sources[field] = getattr(settings, SETTINGS_FIELD_MAP[field]), "env"

    max_frames = int(getattr(settings, "LOCAL_VLM_MAX_FRAMES", 8))
    values["vlm_frames"] = max(1, min(int(values["vlm_frames"]), max_frames))

    return EffectiveStreamConfig(
        enabled=bool(getattr(settings, "PROTECT_STREAM_ENABLED", False)),
        frame_max_side=int(getattr(settings, "VLM_FRAME_MAX_SIDE", 1280)),
        sources=sources,
        inherited=not camera_values,
        **values,
    )

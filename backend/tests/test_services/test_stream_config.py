"""#691 Phase 3 PR1: stream config defaults, validation, and resolution."""
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.models.system_setting import SystemSetting
from app.schemas.stream_config import CameraStreamConfig, EffectiveStreamConfig
from app.services.settings_service import SettingsService
from app.services.stream_config import (
    SYSTEM_SETTING_KEYS,
    parse_stream_config,
    resolve_stream_config,
    serialize_stream_config,
)

_REQUIRED = {
    "ENCRYPTION_KEY": "YhLHon9m3QOhb394b-Qa761Vgj9ij3oLlT-moS2oRcg=",
    "JWT_SECRET_KEY": "test-secret-not-for-production",
}

_STREAM_ENV = (
    "PROTECT_STREAM_ENABLED", "PROTECT_STREAM_CHANNEL", "PROTECT_STREAM_SAMPLE_FPS",
    "PROTECT_STREAM_MODE", "PROTECT_RING_ENABLED", "PROTECT_RING_SECONDS",
    "VLM_WINDOW_SECONDS", "VLM_FRAMES", "VLM_FRAME_MAX_SIDE",
    "LOCAL_VLM_RESPONSE_FORMAT", "LOCAL_VLM_MAX_FRAMES",
)


@pytest.fixture(autouse=True)
def _clean_stream_env(monkeypatch):
    for name in _STREAM_ENV:
        monkeypatch.delenv(name, raising=False)


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **{**_REQUIRED, **overrides})


# --- global defaults -------------------------------------------------------

def test_global_defaults():
    s = _settings()
    assert s.PROTECT_STREAM_ENABLED is False
    assert s.PROTECT_STREAM_CHANNEL == "low"
    assert s.PROTECT_STREAM_SAMPLE_FPS == 1.0
    assert s.PROTECT_STREAM_MODE == "motion_gated"
    assert s.PROTECT_RING_ENABLED is False
    assert s.PROTECT_RING_SECONDS == 10
    assert s.VLM_WINDOW_SECONDS == 1.0
    assert s.VLM_FRAMES == 1
    assert s.VLM_FRAME_MAX_SIDE == 1280
    assert s.LOCAL_VLM_RESPONSE_FORMAT == "json_object"
    assert s.LOCAL_VLM_MAX_FRAMES == 8


def test_global_settings_read_from_env(monkeypatch):
    monkeypatch.setenv("PROTECT_STREAM_CHANNEL", "high")
    monkeypatch.setenv("PROTECT_STREAM_SAMPLE_FPS", "2")
    monkeypatch.setenv("PROTECT_RING_ENABLED", "true")
    monkeypatch.setenv("VLM_FRAMES", "4")
    monkeypatch.setenv("LOCAL_VLM_RESPONSE_FORMAT", "json_schema")
    s = Settings(_env_file=None, **_REQUIRED)
    assert (s.PROTECT_STREAM_CHANNEL, s.PROTECT_STREAM_SAMPLE_FPS) == ("high", 2.0)
    assert s.PROTECT_RING_ENABLED is True
    assert s.VLM_FRAMES == 4
    assert s.LOCAL_VLM_RESPONSE_FORMAT == "json_schema"


@pytest.mark.parametrize("field,value", [
    ("PROTECT_STREAM_CHANNEL", "ultra"),
    ("PROTECT_STREAM_SAMPLE_FPS", 0.4),
    ("PROTECT_STREAM_SAMPLE_FPS", 2.5),
    ("PROTECT_STREAM_MODE", "timer"),
    ("PROTECT_RING_SECONDS", 1),
    ("PROTECT_RING_SECONDS", 31),
    ("VLM_WINDOW_SECONDS", 0.1),
    ("VLM_WINDOW_SECONDS", 11),
    ("VLM_FRAMES", 0),
    ("VLM_FRAMES", 9),
    ("VLM_FRAME_MAX_SIDE", 100),
    ("VLM_FRAME_MAX_SIDE", 4096),
    ("LOCAL_VLM_RESPONSE_FORMAT", "text"),
    ("LOCAL_VLM_MAX_FRAMES", 0),
    ("LOCAL_VLM_MAX_FRAMES", 9),
])
def test_global_settings_reject_out_of_range(field, value):
    with pytest.raises(ValidationError):
        _settings(**{field: value})


# --- per-camera override schema -------------------------------------------

def test_override_all_fields_optional():
    cfg = CameraStreamConfig()
    assert cfg.overrides() == {}


def test_override_partial():
    cfg = CameraStreamConfig(vlm_frames=4)
    assert cfg.overrides() == {"vlm_frames": 4}


@pytest.mark.parametrize("payload", [
    {"stream_channel": "ultra"},
    {"sample_fps": 0.25},
    {"sample_fps": 3},
    {"mode": "timer"},
    {"ring_seconds": 1},
    {"ring_seconds": 60},
    {"vlm_frames": 0},
    {"vlm_frames": 9},
    {"vlm_window_seconds": 0.2},
    {"vlm_window_seconds": 12},
    {"vlm_anchor_offset_seconds": -0.1},
    {"vlm_anchor_offset_seconds": 5.5},
    {"trigger_source": "yolox_tiny"},
    {"unknown_key": 1},
])
def test_override_rejects_invalid(payload):
    with pytest.raises(ValidationError):
        CameraStreamConfig.model_validate(payload)


def test_serialize_stores_only_overrides_and_empty_as_null():
    assert serialize_stream_config(None) is None
    assert serialize_stream_config({}) is None
    assert serialize_stream_config({"vlm_frames": None}) is None
    assert json.loads(serialize_stream_config({"vlm_frames": 4, "mode": None})) == {"vlm_frames": 4}
    assert json.loads(serialize_stream_config(CameraStreamConfig(ring_enabled=True))) == {"ring_enabled": True}


def test_parse_tolerates_bad_stored_values():
    assert parse_stream_config(None) is None
    assert parse_stream_config("") is None
    assert parse_stream_config("{not json") is None
    assert parse_stream_config("[1, 2]") is None
    assert parse_stream_config('{"vlm_frames": 99}') is None
    assert parse_stream_config("{}") is None
    assert parse_stream_config('{"vlm_frames": 4}').vlm_frames == 4


# --- resolution ------------------------------------------------------------

def test_null_column_inherits_everything():
    eff = resolve_stream_config(SimpleNamespace(stream_config=None), _settings())
    assert isinstance(eff, EffectiveStreamConfig)
    assert eff.inherited is True
    assert eff.enabled is False
    assert (eff.stream_channel, eff.sample_fps, eff.mode) == ("low", 1.0, "motion_gated")
    assert (eff.ring_enabled, eff.ring_seconds) == (False, 10)
    assert (eff.vlm_frames, eff.vlm_window_seconds) == (1, 1.0)
    assert eff.vlm_anchor_offset_seconds == 1.5
    assert eff.trigger_source == "protect_smart_detect"
    assert eff.frame_max_side == 1280
    assert set(eff.sources.values()) == {"env"}


def test_partial_override_merges_over_defaults():
    camera = SimpleNamespace(stream_config=json.dumps({"vlm_frames": 4, "ring_enabled": True}))
    eff = resolve_stream_config(camera, _settings(PROTECT_STREAM_CHANNEL="medium"))
    assert eff.inherited is False
    assert eff.vlm_frames == 4 and eff.sources["vlm_frames"] == "camera"
    assert eff.ring_enabled is True and eff.sources["ring_enabled"] == "camera"
    assert eff.stream_channel == "medium" and eff.sources["stream_channel"] == "env"
    assert eff.ring_seconds == 10


def test_full_override():
    full = {
        "stream_channel": "high", "sample_fps": 2.0, "mode": "continuous",
        "ring_enabled": True, "ring_seconds": 20, "vlm_frames": 8,
        "vlm_window_seconds": 4.0, "vlm_anchor_offset_seconds": 2.5,
        "trigger_source": "protect_smart_detect",
    }
    eff = resolve_stream_config(full, _settings())
    for key, value in full.items():
        assert getattr(eff, key) == value
        assert eff.sources[key] == "camera"


def test_system_overrides_sit_between_camera_and_env():
    camera = SimpleNamespace(stream_config=json.dumps({"vlm_frames": 2}))
    eff = resolve_stream_config(
        camera, _settings(), system_overrides={"vlm_frames": 6, "ring_seconds": 15}
    )
    assert eff.vlm_frames == 2 and eff.sources["vlm_frames"] == "camera"
    assert eff.ring_seconds == 15 and eff.sources["ring_seconds"] == "system"
    assert eff.sources["sample_fps"] == "env"


def test_vlm_frames_clamped_to_local_max():
    eff = resolve_stream_config({"vlm_frames": 8}, _settings(LOCAL_VLM_MAX_FRAMES=4))
    assert eff.vlm_frames == 4


def test_enabled_reflects_master_switch():
    assert resolve_stream_config(None, _settings(PROTECT_STREAM_ENABLED=True)).enabled is True


def test_invalid_stored_override_falls_back_to_defaults():
    eff = resolve_stream_config(SimpleNamespace(stream_config='{"ring_seconds": 999}'), _settings())
    assert eff.inherited is True and eff.ring_seconds == 10


# --- system-setting overrides ---------------------------------------------

def test_settings_service_reads_valid_stream_overrides(db_session):
    rows = {
        SYSTEM_SETTING_KEYS["stream_channel"]: "medium",
        SYSTEM_SETTING_KEYS["sample_fps"]: "1.5",
        SYSTEM_SETTING_KEYS["ring_enabled"]: "true",
        SYSTEM_SETTING_KEYS["ring_seconds"]: "12",
        SYSTEM_SETTING_KEYS["vlm_frames"]: "99",          # invalid -> skipped
        SYSTEM_SETTING_KEYS["mode"]: "",                  # blank -> skipped
    }
    for key, value in rows.items():
        db_session.add(SystemSetting(key=key, value=value))
    db_session.commit()

    overrides = SettingsService(db_session).get_stream_config_overrides()
    assert overrides == {
        "stream_channel": "medium",
        "sample_fps": 1.5,
        "ring_enabled": True,
        "ring_seconds": 12,
    }

    eff = resolve_stream_config(None, _settings(), db=db_session)
    assert eff.stream_channel == "medium" and eff.sources["stream_channel"] == "system"
    assert eff.vlm_frames == 1 and eff.sources["vlm_frames"] == "env"


def test_serialize_malformed_json_raises_value_error():
    with pytest.raises(ValueError, match="JSON object"):
        serialize_stream_config("{not json")


def test_anchor_offset_precedence_camera_over_system_over_env():
    env = _settings(VLM_ANCHOR_OFFSET_SECONDS=0.5)
    eff = resolve_stream_config(None, env)
    assert (eff.vlm_anchor_offset_seconds, eff.sources["vlm_anchor_offset_seconds"]) == (0.5, "env")

    eff = resolve_stream_config(None, env, system_overrides={"vlm_anchor_offset_seconds": 2.0})
    assert (eff.vlm_anchor_offset_seconds, eff.sources["vlm_anchor_offset_seconds"]) == (2.0, "system")

    camera = SimpleNamespace(stream_config=json.dumps({"vlm_anchor_offset_seconds": 0}))
    eff = resolve_stream_config(camera, env, system_overrides={"vlm_anchor_offset_seconds": 2.0})
    assert (eff.vlm_anchor_offset_seconds, eff.sources["vlm_anchor_offset_seconds"]) == (0.0, "camera")

"""#691 Phase 3 PR1: per-camera stream_config through the camera, Protect,
and system-settings APIs, plus the inactive stream-status stub."""
import json
import os
import tempfile
import uuid
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from main import app
from app.core.database import Base, get_db
from app.models.camera import Camera
from app.models.protect_controller import ProtectController
from app.models.system_setting import SystemSetting

_fd, _db_path = tempfile.mkstemp(suffix=".db")
os.close(_fd)
engine = create_engine(f"sqlite:///{_db_path}", connect_args={"check_same_thread": False})
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@pytest.fixture(scope="module", autouse=True)
def _module_db():
    Base.metadata.create_all(bind=engine)
    previous = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = _override_get_db
    yield
    if previous is None:
        app.dependency_overrides.pop(get_db, None)
    else:
        app.dependency_overrides[get_db] = previous
    Base.metadata.drop_all(bind=engine)
    engine.dispose()
    os.unlink(_db_path)


@pytest.fixture(autouse=True)
def _clean_tables():
    def wipe():
        db = TestingSessionLocal()
        try:
            db.query(Camera).delete()
            db.query(ProtectController).delete()
            db.query(SystemSetting).filter(
                SystemSetting.key.like("settings_protect_%") | SystemSetting.key.like("settings_vlm_%")
            ).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()
    wipe()
    yield
    wipe()


client = TestClient(app)


def _add_camera(**overrides) -> str:
    db = TestingSessionLocal()
    try:
        camera = Camera(
            name=overrides.pop("name", f"cam-{uuid.uuid4().hex[:6]}"),
            type="rtsp",
            rtsp_url=overrides.pop("rtsp_url", "rtsp://camera.invalid:554/stream"),
            is_enabled=overrides.pop("is_enabled", False),
            **overrides,
        )
        db.add(camera)
        db.commit()
        return str(camera.id)
    finally:
        db.close()


def _stored(camera_id: str):
    db = TestingSessionLocal()
    try:
        return db.query(Camera).filter(Camera.id == camera_id).one().stream_config
    finally:
        db.close()


# --- camera CRUD -------------------------------------------------------------

def test_new_camera_has_null_stream_config():
    cam = _add_camera()
    body = client.get(f"/api/v1/cameras/{cam}").json()
    assert body["stream_config"] is None
    assert _stored(cam) is None


def test_put_partial_override_is_stored_and_returned():
    cam = _add_camera()
    r = client.put(f"/api/v1/cameras/{cam}", json={"stream_config": {"vlm_frames": 4}})
    assert r.status_code == 200, r.text
    assert r.json()["stream_config"]["vlm_frames"] == 4
    assert r.json()["stream_config"]["ring_enabled"] is None
    assert json.loads(_stored(cam)) == {"vlm_frames": 4}


def test_put_full_override():
    cam = _add_camera()
    full = {
        "stream_channel": "high", "sample_fps": 0.5, "mode": "continuous",
        "ring_enabled": True, "ring_seconds": 30, "vlm_frames": 8,
        "vlm_window_seconds": 10.0, "vlm_anchor_offset_seconds": 5.0,
        "trigger_source": "protect_smart_detect",
    }
    r = client.put(f"/api/v1/cameras/{cam}", json={"stream_config": full})
    assert r.status_code == 200, r.text
    assert r.json()["stream_config"] == full
    assert json.loads(_stored(cam)) == full


def test_put_json_string_override_accepted():
    cam = _add_camera()
    r = client.put(f"/api/v1/cameras/{cam}", json={"stream_config": '{"ring_enabled": true}'})
    assert r.status_code == 200, r.text
    assert json.loads(_stored(cam)) == {"ring_enabled": True}


@pytest.mark.parametrize("clear", [None, {}])
def test_put_null_or_empty_clears_override(clear):
    cam = _add_camera(stream_config=json.dumps({"vlm_frames": 4}))
    r = client.put(f"/api/v1/cameras/{cam}", json={"stream_config": clear})
    assert r.status_code == 200, r.text
    assert r.json()["stream_config"] is None
    assert _stored(cam) is None


def test_put_other_fields_leaves_override_untouched():
    cam = _add_camera(stream_config=json.dumps({"vlm_frames": 4}))
    r = client.put(f"/api/v1/cameras/{cam}", json={"motion_cooldown": 30})
    assert r.status_code == 200, r.text
    assert json.loads(_stored(cam)) == {"vlm_frames": 4}


@pytest.mark.parametrize("bad", [
    {"vlm_frames": 9},
    {"vlm_frames": 0},
    {"sample_fps": 5},
    {"ring_seconds": 1},
    {"vlm_window_seconds": 0},
    {"stream_channel": "ultra"},
    {"mode": "timer"},
    {"trigger_source": "yolox_tiny"},
    {"typo_field": 1},
    "not json",
    [1, 2],
])
def test_put_invalid_override_is_422(bad):
    cam = _add_camera(stream_config=json.dumps({"vlm_frames": 2}))
    r = client.put(f"/api/v1/cameras/{cam}", json={"stream_config": bad})
    assert r.status_code == 422, r.text
    assert json.loads(_stored(cam)) == {"vlm_frames": 2}


def test_list_tolerates_unreadable_stored_override():
    _add_camera(stream_config="{broken")
    _add_camera(stream_config=json.dumps({"vlm_frames": 99}))
    r = client.get("/api/v1/cameras")
    assert r.status_code == 200, r.text
    assert [c["stream_config"] for c in r.json()] == [None, None]


@patch("app.api.v1.cameras.camera_service")
def test_create_camera_with_stream_config(mock_service):
    mock_service.start_camera.return_value = True
    r = client.post("/api/v1/cameras", json={
        "name": "Create With Stream",
        "type": "rtsp",
        "rtsp_url": "rtsp://camera.invalid:554/stream",
        "is_enabled": False,
        "stream_config": {"ring_enabled": True, "ring_seconds": 10},
    })
    assert r.status_code == 201, r.text
    assert r.json()["stream_config"]["ring_enabled"] is True
    assert json.loads(_stored(r.json()["id"])) == {"ring_enabled": True, "ring_seconds": 10}


def test_create_camera_invalid_stream_config_is_422():
    r = client.post("/api/v1/cameras", json={
        "name": "Bad Stream",
        "type": "rtsp",
        "rtsp_url": "rtsp://camera.invalid:554/stream",
        "stream_config": {"vlm_frames": 20},
    })
    assert r.status_code == 422



@patch("app.api.v1.cameras.camera_service")
def test_updating_or_clearing_stream_config_does_not_restart_enabled_camera(mock_service):
    """L2: stream_config is stored only; an enabled camera is not restarted."""
    cam = _add_camera(is_enabled=True)
    r = client.put(f"/api/v1/cameras/{cam}", json={"stream_config": {"vlm_frames": 4}})
    assert r.status_code == 200, r.text
    assert json.loads(_stored(cam)) == {"vlm_frames": 4}
    mock_service.stop_camera.assert_not_called()
    mock_service.start_camera.assert_not_called()

    r = client.put(f"/api/v1/cameras/{cam}", json={"stream_config": None})
    assert r.status_code == 200, r.text
    assert _stored(cam) is None
    mock_service.stop_camera.assert_not_called()
    mock_service.start_camera.assert_not_called()


# --- stream-status -----------------------------------------------------------

def test_stream_status_inactive_stub_with_inherited_config():
    cam = _add_camera()
    r = client.get(f"/api/v1/cameras/{cam}/stream-status")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["camera_id"] == cam
    assert body["active"] is False
    assert body["connected"] is False
    assert body["measured_fps"] == 0.0
    assert body["ring_depth_seconds"] == 0.0
    assert body["reconnect_count"] == 0
    eff = body["effective_config"]
    assert eff["inherited"] is True
    assert eff["stream_channel"] == "low"
    assert eff["vlm_frames"] == 1
    assert eff["trigger_source"] == "protect_smart_detect"
    assert set(eff["sources"].values()) == {"env"}


def test_stream_status_reflects_camera_override():
    cam = _add_camera(stream_config=json.dumps({"vlm_frames": 4, "ring_enabled": True}))
    eff = client.get(f"/api/v1/cameras/{cam}/stream-status").json()["effective_config"]
    assert eff["inherited"] is False
    assert (eff["vlm_frames"], eff["sources"]["vlm_frames"]) == (4, "camera")
    assert (eff["ring_enabled"], eff["sources"]["ring_enabled"]) == (True, "camera")
    assert eff["sources"]["stream_channel"] == "env"


def test_stream_status_404_for_unknown_camera():
    r = client.get(f"/api/v1/cameras/{uuid.uuid4()}/stream-status")
    assert r.status_code == 404


# --- system-setting overrides ------------------------------------------------

def test_system_settings_round_trip_and_precedence():
    r = client.get("/api/v1/system/settings")
    assert r.status_code == 200, r.text
    assert r.json()["protect_ring_seconds"] is None  # unset = inherit .env

    r = client.put("/api/v1/system/settings", json={
        "protect_ring_enabled": True,
        "protect_ring_seconds": 15,
        "vlm_frames": 2,
        "protect_stream_channel": "medium",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["protect_ring_enabled"] is True
    assert body["protect_ring_seconds"] == 15
    assert body["vlm_frames"] == 2
    assert body["protect_stream_channel"] == "medium"

    cam = _add_camera(stream_config=json.dumps({"vlm_frames": 4}))
    eff = client.get(f"/api/v1/cameras/{cam}/stream-status").json()["effective_config"]
    assert (eff["vlm_frames"], eff["sources"]["vlm_frames"]) == (4, "camera")
    assert (eff["ring_seconds"], eff["sources"]["ring_seconds"]) == (15, "system")
    assert (eff["ring_enabled"], eff["sources"]["ring_enabled"]) == (True, "system")
    assert (eff["stream_channel"], eff["sources"]["stream_channel"]) == ("medium", "system")
    assert eff["sources"]["sample_fps"] == "env"


@pytest.mark.parametrize("bad", [
    {"protect_ring_seconds": 31},
    {"vlm_frames": 9},
    {"protect_stream_sample_fps": 3},
    {"protect_stream_mode": "timer"},
    {"vlm_window_seconds": 20},
    {"vlm_anchor_offset_seconds": 6},
    {"vlm_anchor_offset_seconds": -1},
])
def test_system_settings_invalid_stream_values_are_422(bad):
    assert client.put("/api/v1/system/settings", json=bad).status_code == 422



def test_system_settings_explicit_null_clears_override():
    """Explicit null deletes a stream override; an omitted field is left alone."""
    all_overrides = {
        "protect_stream_channel": "medium",
        "protect_stream_sample_fps": 1.5,
        "protect_stream_mode": "continuous",
        "protect_ring_enabled": True,
        "protect_ring_seconds": 15,
        "vlm_frames": 4,
        "vlm_window_seconds": 2.0,
        "vlm_anchor_offset_seconds": 2.5,
    }
    r = client.put("/api/v1/system/settings", json=all_overrides)
    assert r.status_code == 200, r.text
    body = r.json()
    for key, value in all_overrides.items():
        assert body[key] == value

    # Omitting the fields (and setting an unrelated one) must leave them set.
    r = client.put("/api/v1/system/settings", json={"subject_crop_count": 2})
    assert r.status_code == 200, r.text
    body = r.json()
    for key, value in all_overrides.items():
        assert body[key] == value, key

    # Explicit null on one field deletes only that row.
    r = client.put("/api/v1/system/settings", json={"vlm_frames": None})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["vlm_frames"] is None
    assert body["protect_ring_seconds"] == 15
    assert body["protect_stream_sample_fps"] == 1.5

    db = TestingSessionLocal()
    try:
        keys = {
            row.key
            for row in db.query(SystemSetting).filter(
                SystemSetting.key.in_([
                    "settings_vlm_frames",
                    "settings_protect_ring_seconds",
                    "settings_protect_stream_sample_fps",
                ])
            )
        }
    finally:
        db.close()
    assert "settings_vlm_frames" not in keys
    assert "settings_protect_ring_seconds" in keys

    cam = _add_camera()
    eff = client.get(f"/api/v1/cameras/{cam}/stream-status").json()["effective_config"]
    assert (eff["vlm_frames"], eff["sources"]["vlm_frames"]) == (1, "env")
    assert (eff["ring_seconds"], eff["sources"]["ring_seconds"]) == (15, "system")
    assert (eff["sample_fps"], eff["sources"]["sample_fps"]) == (1.5, "system")

    # Clearing the rest reverts GET and resolution to the .env defaults.
    r = client.put("/api/v1/system/settings", json={
        "protect_stream_channel": None,
        "protect_stream_sample_fps": None,
        "protect_stream_mode": None,
        "protect_ring_enabled": None,
        "protect_ring_seconds": None,
        "vlm_window_seconds": None,
        "vlm_anchor_offset_seconds": None,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    for key in all_overrides:
        assert body[key] is None, key

    eff = client.get(f"/api/v1/cameras/{cam}/stream-status").json()["effective_config"]
    assert eff["vlm_frames"] == 1
    assert eff["ring_seconds"] == 10
    assert eff["sample_fps"] == 1.0
    assert set(eff["sources"].values()) == {"env"}


# --- Protect camera parity ---------------------------------------------------

def _add_protect_camera(stream_config=None):
    db = TestingSessionLocal()
    try:
        controller = ProtectController(
            name=f"ctrl-{uuid.uuid4().hex[:6]}",
            host="protect.invalid",
            port=443,
            username="user",
            password="not-a-real-password",
            verify_ssl=False,
        )
        db.add(controller)
        db.commit()
        camera = Camera(
            name="Protect Test Cam",
            type="rtsp",
            source_type="protect",
            protect_controller_id=controller.id,
            protect_camera_id="protect-cam-1",
            is_enabled=True,
            stream_config=stream_config,
        )
        db.add(camera)
        db.commit()
        return str(controller.id), str(camera.id)
    finally:
        db.close()


@pytest.fixture
def _mock_protect_cache():
    with patch("app.api.v1.protect.container") as container:
        container.protect_service = MagicMock()
        yield container.protect_service


def test_protect_get_stream_config(_mock_protect_cache):
    ctrl, cam = _add_protect_camera(json.dumps({"vlm_frames": 4}))
    r = client.get(f"/api/v1/protect/controllers/{ctrl}/cameras/protect-cam-1/stream-config")
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["camera_id"] == cam
    assert data["stream_config"]["vlm_frames"] == 4
    assert data["effective_stream_config"]["vlm_frames"] == 4


def test_protect_put_stream_config_and_clear(_mock_protect_cache):
    ctrl, cam = _add_protect_camera()
    url = f"/api/v1/protect/controllers/{ctrl}/cameras/protect-cam-1/stream-config"
    r = client.put(url, json={"stream_config": {"ring_enabled": True, "vlm_frames": 4}})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["effective_stream_config"]["ring_enabled"] is True
    assert data["effective_stream_config"]["sources"]["ring_enabled"] == "camera"
    assert json.loads(_stored(cam)) == {"ring_enabled": True, "vlm_frames": 4}
    _mock_protect_cache.clear_camera_cache.assert_called_with(ctrl)

    r = client.put(url, json={"stream_config": None})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["stream_config"] is None
    assert r.json()["data"]["effective_stream_config"]["inherited"] is True
    assert _stored(cam) is None

    # Same camera through the generic camera endpoint
    r = client.put(f"/api/v1/cameras/{cam}", json={"stream_config": {"vlm_frames": 3}})
    assert r.status_code == 200, r.text
    r = client.get(url)
    assert r.json()["data"]["stream_config"]["vlm_frames"] == 3


@pytest.mark.parametrize("bad", [
    {"stream_config": {"vlm_frames": 9}},
    {"stream_config": {"stream_channel": "4k"}},
    {"stream_config": {"extra": True}},
    {},
])
def test_protect_put_invalid_is_422(_mock_protect_cache, bad):
    ctrl, cam = _add_protect_camera(json.dumps({"vlm_frames": 2}))
    r = client.put(f"/api/v1/protect/controllers/{ctrl}/cameras/protect-cam-1/stream-config", json=bad)
    assert r.status_code == 422, r.text
    assert json.loads(_stored(cam)) == {"vlm_frames": 2}


def test_protect_stream_config_404s(_mock_protect_cache):
    ctrl, _ = _add_protect_camera()
    assert client.get(
        "/api/v1/protect/controllers/nope/cameras/protect-cam-1/stream-config"
    ).status_code == 404
    assert client.put(
        f"/api/v1/protect/controllers/{ctrl}/cameras/missing/stream-config",
        json={"stream_config": None},
    ).status_code == 404


def test_discovered_camera_schema_has_stream_config():
    from app.schemas.protect import ProtectDiscoveredCamera

    cam = ProtectDiscoveredCamera(
        protect_camera_id="p1", name="Test", type="camera", model="G4",
        is_online=True, is_doorbell=False, stream_config={"vlm_frames": 4},
    )
    assert cam.stream_config.vlm_frames == 4
    assert ProtectDiscoveredCamera(
        protect_camera_id="p1", name="Test", type="camera", model="G4",
        is_online=True, is_doorbell=False,
    ).stream_config is None


# --- PR2: live stream-status from the Protect stream manager -----------------

from app.core.config import settings as _app_settings  # noqa: E402
from app.services.protect_stream_manager import (  # noqa: E402
    CameraStreamLiveStatus,
    DesiredCameraStream,
    ProtectStreamManager,
)

_INACTIVE = {
    "active": False, "connected": False, "channel": None, "measured_fps": 0.0,
    "ring_depth_seconds": 0.0, "reconnect_count": 0, "last_error": None,
    "ring_active": False, "ring_channel": None, "ring_bytes": 0,
}


def _live_fields(body):
    return {k: body[k] for k in _INACTIVE}


@pytest.fixture
def stream_enabled(monkeypatch):
    monkeypatch.setattr(_app_settings, "PROTECT_STREAM_ENABLED", True)
    yield
    ProtectStreamManager().cleanup()


def test_stream_status_disabled_never_reads_manager(monkeypatch):
    assert _app_settings.PROTECT_STREAM_ENABLED is False
    monkeypatch.setattr(ProtectStreamManager, "get_status",
                        lambda self, cid: pytest.fail("manager must not be read while disabled"))
    _, cam = _add_protect_camera()
    body = client.get(f"/api/v1/cameras/{cam}/stream-status").json()
    assert _live_fields(body) == _INACTIVE
    assert body["effective_config"]["enabled"] is False


def test_stream_status_enabled_but_no_reader_is_inactive(stream_enabled):
    _, cam = _add_protect_camera()
    body = client.get(f"/api/v1/cameras/{cam}/stream-status").json()
    assert _live_fields(body) == _INACTIVE
    assert body["effective_config"]["enabled"] is True


def test_stream_status_active_maps_live_fields(stream_enabled, monkeypatch):
    _, cam = _add_protect_camera(stream_config=json.dumps({"ring_enabled": True}))
    live = CameraStreamLiveStatus(
        active=True, connected=True, channel="low", measured_fps=14.98, ring_active=True,
        ring_channel="high", ring_depth_seconds=9.6, ring_bytes=7_340_032, reconnect_count=3,
        last_error="timeout",
    )
    seen = []
    monkeypatch.setattr(ProtectStreamManager, "get_status", lambda self, cid: seen.append(cid) or live)
    body = client.get(f"/api/v1/cameras/{cam}/stream-status").json()
    assert seen == [cam]
    assert _live_fields(body) == {
        "active": True, "connected": True, "channel": "low", "measured_fps": 14.98,
        "ring_depth_seconds": 9.6, "reconnect_count": 3, "last_error": "timeout",
        "ring_active": True, "ring_channel": "high", "ring_bytes": 7_340_032,
    }
    assert body["effective_config"]["ring_enabled"] is True


def test_stream_status_real_manager_reports_sanitized_error(stream_enabled):
    """A reader whose URL cannot be resolved shows up active, disconnected,
    with a fixed error code and no URL anywhere in the response."""
    import asyncio
    import time as _time

    _, cam = _add_protect_camera()
    mgr = ProtectStreamManager()
    want = DesiredCameraStream(
        camera_id=cam, detector_channel="low", sample_fps=1.0, mode="motion_gated",
        ring_enabled=True, ring_seconds=10, vlm_frames=1, vlm_window_seconds=1.0, frame_max_side=1280,
    )
    mgr.configure(loader=lambda cid: {cam: want}, url_provider=lambda cid, ch: None)
    asyncio.run(mgr.reconcile())
    deadline = _time.time() + 5
    while _time.time() < deadline and mgr.get_status(cam).last_error is None:
        _time.sleep(0.02)
    r = client.get(f"/api/v1/cameras/{cam}/stream-status")
    body = r.json()
    assert body["active"] is True and body["connected"] is False
    assert body["channel"] == "low"
    assert body["ring_active"] is True and body["ring_channel"] == "high"
    assert body["ring_bytes"] == 0 and body["ring_depth_seconds"] == 0.0
    assert body["last_error"] == "stream_url_unavailable"
    assert "rtsp" not in r.text.lower()


def test_camera_put_requests_reconcile_for_that_camera(monkeypatch):
    calls = []
    monkeypatch.setattr(ProtectStreamManager, "request_reconcile", lambda self, cid=None: calls.append(cid))
    _, cam = _add_protect_camera()
    with patch("app.api.v1.cameras.camera_service"):
        r = client.put(f"/api/v1/cameras/{cam}", json={"stream_config": {"ring_enabled": True}})
    assert r.status_code == 200, r.text
    assert calls == [cam]


def test_protect_stream_config_put_requests_reconcile(monkeypatch, _mock_protect_cache):
    calls = []
    monkeypatch.setattr(ProtectStreamManager, "request_reconcile", lambda self, cid=None: calls.append(cid))
    ctrl, cam = _add_protect_camera()
    r = client.put(
        f"/api/v1/protect/controllers/{ctrl}/cameras/protect-cam-1/stream-config",
        json={"stream_config": {"stream_channel": "medium"}},
    )
    assert r.status_code == 200, r.text
    assert calls == [cam]


def test_system_settings_stream_change_requests_full_reconcile(monkeypatch):
    calls = []
    monkeypatch.setattr(ProtectStreamManager, "request_reconcile", lambda self, cid=None: calls.append(cid))
    r = client.put("/api/v1/system/settings", json={"protect_ring_seconds": 5})
    assert r.status_code == 200, r.text
    assert calls == [None]
    calls.clear()
    r = client.put("/api/v1/system/settings", json={"system_name": "unchanged-stream"})
    assert r.status_code == 200, r.text
    assert calls == []


def test_request_reconcile_is_noop_while_disabled():
    """The real hook is safe to call from every route: disabled means no task."""
    _, cam = _add_protect_camera()
    with patch("app.api.v1.cameras.camera_service"):
        r = client.put(f"/api/v1/cameras/{cam}", json={"stream_config": {"vlm_frames": 2}})
    assert r.status_code == 200
    mgr = ProtectStreamManager()
    assert mgr._pending is None and mgr._cameras == {}

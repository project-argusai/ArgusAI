"""Regression coverage for the highest-risk system and API-key role checks."""

from types import SimpleNamespace
import uuid

import pytest

pytestmark = pytest.mark.real_user_roles

from main import app
from app.api.v1.auth import get_current_user
from app.models.camera import Camera
from app.models.protect_controller import ProtectController
from app.core.database import SessionLocal, Base, engine
from app.models.user import User, UserRole
from app.utils.auth import hash_password
from app.utils.jwt import create_access_token


@pytest.fixture
def as_role():
    def set_role(role):
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
            id=f"{role.value}-user", username=f"{role.value}-user", role=role
        )

    yield set_role
    app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.parametrize("role", [UserRole.VIEWER, UserRole.OPERATOR])
@pytest.mark.parametrize(
    "method,path,kwargs",
    [
        ("put", "/api/v1/system/retention", {"json": {"retention_days": 7}}),
        ("get", "/api/v1/system/retention", {}),
        ("put", "/api/v1/system/settings", {"json": {}}),
        ("get", "/api/v1/system/settings", {}),
        ("post", "/api/v1/system/backup", {}),
        ("get", "/api/v1/system/backup/list", {}),
        ("get", "/api/v1/system/backup/missing/download", {}),
        ("post", "/api/v1/system/backup/validate", {"files": {"file": ("backup.zip", b"invalid")}}),
        ("post", "/api/v1/system/restore", {"files": {"file": ("backup.zip", b"invalid")}}),
        ("delete", "/api/v1/system/backup/missing", {}),
        ("delete", "/api/v1/system/data", {}),
        ("post", "/api/v1/api-keys", {"json": {"name": "escalation", "scopes": ["admin"]}}),
        ("get", "/api/v1/api-keys", {}),
    ],
)
def test_non_admin_cannot_reach_privileged_routes(api_client, as_role, role, method, path, kwargs):
    as_role(role)
    response = getattr(api_client, method)(path, **kwargs)
    assert response.status_code == 403


def test_denied_retention_write_leaves_policy_unchanged(api_client, as_role):
    as_role(UserRole.VIEWER)
    denied = api_client.put("/api/v1/system/retention", json={"retention_days": 7})
    assert denied.status_code == 403

    as_role(UserRole.ADMIN)
    response = api_client.get("/api/v1/system/retention")
    assert response.status_code == 200
    assert response.json()["retention_days"] == 30


def test_denied_admin_scope_key_was_not_created(api_client, as_role):
    as_role(UserRole.VIEWER)
    denied = api_client.post(
        "/api/v1/api-keys", json={"name": "escalation", "scopes": ["admin"]}
    )
    assert denied.status_code == 403

    as_role(UserRole.ADMIN)
    assert api_client.get("/api/v1/api-keys").json() == []


@pytest.mark.parametrize("path", ["/api/v1/system/retention", "/api/v1/api-keys"])
def test_anonymous_privileged_reads_are_rejected(api_client, path):
    app.dependency_overrides.pop(get_current_user, None)
    assert api_client.get(path).status_code == 401


def test_admin_can_access_api_key_management(api_client, as_role):
    as_role(UserRole.ADMIN)
    response = api_client.get("/api/v1/api-keys")
    assert response.status_code == 200
    assert response.json() == []


def test_admin_can_update_retention(api_client, as_role):
    as_role(UserRole.ADMIN)
    response = api_client.put("/api/v1/system/retention", json={"retention_days": 7})
    assert response.status_code == 200
    assert response.json()["retention_days"] == 7



# --- #691 Phase 3: stream-config route roles (L1) -----------------------------

@pytest.fixture
def stream_targets(test_db):
    """A Protect camera (and its controller) in the isolated API test DB."""
    SessionLocal = test_db["SessionLocal"]
    db = SessionLocal()
    try:
        controller = ProtectController(
            name="Role Test Controller",
            host="protect.invalid",
            port=443,
            username="user",
            password="not-a-real-password",
            verify_ssl=False,
        )
        db.add(controller)
        db.commit()
        camera = Camera(
            name="Role Test Cam",
            type="rtsp",
            rtsp_url="rtsp://camera.invalid:554/stream",
            source_type="protect",
            protect_controller_id=controller.id,
            protect_camera_id="protect-cam-role",
            is_enabled=True,
        )
        db.add(camera)
        db.commit()
        return {
            "camera_id": str(camera.id),
            "controller_id": str(controller.id),
            "protect_camera_id": "protect-cam-role",
        }
    finally:
        db.close()


def _stream_paths(targets):
    cam = targets["camera_id"]
    ctrl = targets["controller_id"]
    pcam = targets["protect_camera_id"]
    return {
        "camera_status": f"/api/v1/cameras/{cam}/stream-status",
        "camera_put": f"/api/v1/cameras/{cam}",
        "protect_get": f"/api/v1/protect/controllers/{ctrl}/cameras/{pcam}/stream-config",
        "protect_put": f"/api/v1/protect/controllers/{ctrl}/cameras/{pcam}/stream-config",
    }


@pytest.mark.parametrize("role", [UserRole.VIEWER, UserRole.OPERATOR])
def test_non_admin_cannot_write_stream_config(api_client, as_role, stream_targets, role):
    paths = _stream_paths(stream_targets)
    as_role(role)
    camera_put = api_client.put(paths["camera_put"], json={"stream_config": {"vlm_frames": 4}})
    protect_put = api_client.put(paths["protect_put"], json={"stream_config": {"vlm_frames": 4}})
    assert camera_put.status_code == 403, camera_put.text
    assert protect_put.status_code == 403, protect_put.text


@pytest.fixture
def viewer_bearer():
    """A viewer JWT the real AuthMiddleware will accept (user lives in the app DB)."""
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    user = User(
        id=str(uuid.uuid4()),
        username=f"stream_viewer_{uuid.uuid4().hex[:8]}",
        password_hash=hash_password("NotARealPassword123!"),
        role=UserRole.VIEWER,
        is_active=True,
    )
    db.add(user)
    db.commit()
    token = create_access_token(user.id, user.username)
    user_id = user.id
    db.close()
    try:
        yield {"Authorization": f"Bearer {token}"}
    finally:
        db = SessionLocal()
        try:
            db.query(User).filter(User.id == user_id).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()


@pytest.mark.real_auth_middleware
def test_viewer_can_read_stream_config_routes(api_client, stream_targets, viewer_bearer):
    # These GET routes have no role dependency; auth is enforced by middleware.
    app.dependency_overrides.pop(get_current_user, None)
    paths = _stream_paths(stream_targets)
    status = api_client.get(paths["camera_status"], headers=viewer_bearer)
    protect = api_client.get(paths["protect_get"], headers=viewer_bearer)
    assert status.status_code == 200, status.text
    assert protect.status_code == 200, protect.text
    assert status.json()["camera_id"] == stream_targets["camera_id"]
    assert protect.json()["data"]["protect_camera_id"] == stream_targets["protect_camera_id"]


@pytest.mark.real_auth_middleware
def test_anonymous_stream_config_routes_are_rejected(api_client, stream_targets):
    app.dependency_overrides.pop(get_current_user, None)
    paths = _stream_paths(stream_targets)
    assert api_client.get(paths["camera_status"]).status_code == 401
    assert api_client.get(paths["protect_get"]).status_code == 401
    assert api_client.put(paths["camera_put"], json={"stream_config": {"vlm_frames": 4}}).status_code == 401
    assert api_client.put(paths["protect_put"], json={"stream_config": {"vlm_frames": 4}}).status_code == 401


@pytest.mark.real_auth_middleware
def test_viewer_reads_live_stream_status_and_anonymous_cannot(api_client, stream_targets, viewer_bearer, monkeypatch):
    """#691 PR2: live stream-status is readable by any signed-in role and
    still requires authentication."""
    from app.core.config import settings
    from app.services.protect_stream_manager import CameraStreamLiveStatus, ProtectStreamManager

    app.dependency_overrides.pop(get_current_user, None)
    monkeypatch.setattr(settings, "PROTECT_STREAM_ENABLED", True)
    monkeypatch.setattr(
        ProtectStreamManager, "get_status",
        lambda self, cid: CameraStreamLiveStatus(active=True, connected=True, channel="low", measured_fps=15.0),
    )
    path = _stream_paths(stream_targets)["camera_status"]
    assert api_client.get(path).status_code == 401
    r = api_client.get(path, headers=viewer_bearer)
    assert r.status_code == 200, r.text
    assert r.json()["active"] is True and r.json()["connected"] is True

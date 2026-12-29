"""Gallery photo upload: validation, face checks, roles, crop serving, delete/reset."""
import io
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.core.database import Base, get_db
from app.models.entity_gallery_item import EntityGalleryItem
from app.models.system_setting import SystemSetting
from app.models.user import UserRole
from app.services.ai_types import FACE_RECOGNITION_ENABLED
from app.services.face_recognition_service import DetectedFace, FaceIdentity
from main import app
from tests.conftest import make_entity

BASE = "/api/v1/context"


def _vec(dim, seed):
    v = np.random.default_rng(seed).normal(size=dim)
    return v / np.linalg.norm(v)


def _photo(fmt="JPEG", size=(200, 160), exif_orientation=None) -> bytes:
    img = Image.new("RGB", size, (120, 140, 160))
    buf = io.BytesIO()
    kwargs = {}
    if exif_orientation is not None:
        exif = img.getexif()
        exif[0x0112] = exif_orientation
        kwargs["exif"] = exif.tobytes()
    img.save(buf, fmt, **kwargs)
    return buf.getvalue()


def _identity(seed=1):
    row = np.zeros(15, dtype=np.float32)
    face = DetectedFace(10, 10, 80, 80, 0.95, row)
    return FaceIdentity(face=face, embedding=_vec(128, seed), aligned_crop=np.full((112, 112, 3), 90, np.uint8))


class FakeRecognizer:
    model_version = "sface-2021dec-v1"
    dim = 128

    def __init__(self, faces=1, available=True):
        self.faces = faces
        self.available = available
        self.seen_shapes = []

    def is_available(self):
        return self.available

    def identify(self, image):
        self.seen_shapes.append(image.shape)
        return [_identity(i + 1) for i in range(self.faces)]


@pytest.fixture
def db_session(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "MEDIA_ENTITY_CROPS_DIR", str(tmp_path / "crops"), raising=False)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)
        engine.dispose()


@pytest.fixture
def client(db_session):
    previous = app.dependency_overrides.get(get_db)

    def _override():
        yield db_session

    app.dependency_overrides[get_db] = _override
    yield TestClient(app)
    if previous is None:
        app.dependency_overrides.pop(get_db, None)
    else:
        app.dependency_overrides[get_db] = previous


@pytest.fixture
def seeded(db_session):
    db_session.add(SystemSetting(key=FACE_RECOGNITION_ENABLED, value="true"))
    db_session.commit()
    make_entity(db_session, id="person-a", entity_type="person", name="Person A")
    make_entity(db_session, id="vehicle-a", entity_type="vehicle", name="Vehicle A")
    return db_session


@pytest.fixture
def recognizer(monkeypatch):
    fake = FakeRecognizer()
    monkeypatch.setattr("app.services.face_recognition_service.get_face_recognition_service", lambda: fake)
    return fake


def _upload(client, entity_id, data, name="photo.jpg", ctype="image/jpeg"):
    return client.post(
        f"{BASE}/entities/{entity_id}/gallery/upload",
        files={"file": (name, data, ctype)},
    )


def test_upload_success_stores_face_item_and_serves_crop(client, seeded, recognizer):
    r = _upload(client, "person-a", _photo())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "enrolled"
    item = body["items"][0]
    assert item["kind"] == "face"
    assert item["source_event_id"] is None and item["source_observation_id"] is None
    assert item["model_version"] == "sface-2021dec-v1"
    assert item["has_crop"] is True

    listed = client.get(f"{BASE}/entities/person-a/gallery").json()["items"]
    assert [i["id"] for i in listed] == [item["id"]]

    crop = client.get(f"{BASE}/entities/person-a/gallery/{item['id']}/crop")
    assert crop.status_code == 200
    assert crop.headers["content-type"] == "image/jpeg"
    assert crop.headers["cache-control"] == "private, max-age=3600"
    assert crop.content[:3] == b"\xff\xd8\xff"

    row = seeded.query(EntityGalleryItem).filter(EntityGalleryItem.id == item["id"]).one()
    assert len(row.embedding) > 10


@pytest.mark.parametrize("fmt,name,ctype", [
    ("PNG", "photo.png", "image/png"),
    ("WEBP", "photo.webp", "image/webp"),
    ("JPEG", "photo.bin", "application/octet-stream"),
])
def test_upload_accepts_png_webp_and_ignores_declared_type(client, seeded, recognizer, fmt, name, ctype):
    r = _upload(client, "person-a", _photo(fmt), name=name, ctype=ctype)
    assert r.status_code == 200, r.text


def test_upload_applies_exif_orientation(client, seeded, recognizer):
    r = _upload(client, "person-a", _photo(size=(200, 160), exif_orientation=6))
    assert r.status_code == 200, r.text
    # Orientation 6 rotates 90 degrees: 200x160 becomes 160 wide x 200 tall.
    assert recognizer.seen_shapes == [(200, 160, 3)]


def test_same_photo_twice_is_already_enrolled(client, seeded, recognizer):
    first = _upload(client, "person-a", _photo()).json()["items"][0]["id"]
    r = _upload(client, "person-a", _photo())
    assert r.status_code == 200
    assert r.json()["status"] == "already_enrolled"
    assert r.json()["items"][0]["id"] == first
    assert len(client.get(f"{BASE}/entities/person-a/gallery").json()["items"]) == 1


def test_no_face(client, seeded, recognizer):
    recognizer.faces = 0
    r = _upload(client, "person-a", _photo())
    assert r.status_code == 422
    assert "No clear face" in r.json()["detail"]
    assert client.get(f"{BASE}/entities/person-a/gallery").json()["items"] == []


def test_multiple_faces(client, seeded, recognizer):
    recognizer.faces = 2
    r = _upload(client, "person-a", _photo())
    assert r.status_code == 422
    assert "only one person" in r.json()["detail"]
    assert client.get(f"{BASE}/entities/person-a/gallery").json()["items"] == []


def test_non_person_entity(client, seeded, recognizer):
    r = _upload(client, "vehicle-a", _photo())
    assert r.status_code == 400
    assert "person entities" in r.json()["detail"]


def test_unknown_entity(client, seeded, recognizer):
    assert _upload(client, "missing", _photo()).status_code == 404


def test_missing_file_field(client, seeded, recognizer):
    assert client.post(f"{BASE}/entities/person-a/gallery/upload").status_code == 422


@pytest.mark.parametrize("data", [
    b"not an image at all",
    b"GIF89a" + b"\x00" * 40,
    _photo()[:60],  # truncated JPEG
    b"",
])
def test_invalid_or_corrupt_file(client, seeded, recognizer, data):
    r = _upload(client, "person-a", data)
    assert r.status_code == 400, r.text
    assert recognizer.seen_shapes == []


def test_spoofed_content_type_is_rejected(client, seeded, recognizer):
    r = _upload(client, "person-a", b"<svg xmlns='http://www.w3.org/2000/svg'></svg>", ctype="image/jpeg")
    assert r.status_code == 400


def test_oversize_file(client, seeded, recognizer):
    big = _photo() + b"\x00" * (10 * 1024 * 1024)
    r = _upload(client, "person-a", big)
    assert r.status_code == 413
    assert "10 MB" in r.json()["detail"]


def test_pixel_bomb_rejected(client, seeded, recognizer):
    # A flat PNG compresses tiny but declares a huge canvas.
    img = Image.new("L", (9000, 9000), 0)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    assert len(buf.getvalue()) < 1024 * 1024
    r = _upload(client, "person-a", buf.getvalue(), name="big.png", ctype="image/png")
    assert r.status_code == 413


def test_face_recognition_disabled(client, seeded, recognizer):
    seeded.query(SystemSetting).filter(SystemSetting.key == FACE_RECOGNITION_ENABLED).update({"value": "false"})
    seeded.commit()
    r = _upload(client, "person-a", _photo())
    assert r.status_code == 409


def test_models_unavailable(client, seeded, recognizer):
    recognizer.available = False
    assert _upload(client, "person-a", _photo()).status_code == 503


def test_delete_uploaded_item_and_reset(client, seeded, recognizer):
    item = _upload(client, "person-a", _photo()).json()["items"][0]
    crop_url = f"{BASE}/entities/person-a/gallery/{item['id']}/crop"
    assert client.delete(f"{BASE}/entities/person-a/gallery/{item['id']}").json() == {"deleted_count": 1}
    assert client.get(crop_url).status_code == 404

    _upload(client, "person-a", _photo())
    assert client.delete(f"{BASE}/entities/person-a/gallery").json() == {"deleted_count": 1}
    assert client.get(f"{BASE}/entities/person-a/gallery").json()["items"] == []


@pytest.mark.real_user_roles
@pytest.mark.parametrize("role,upload,delete,reset", [
    (UserRole.VIEWER, 403, 403, 403),
    (UserRole.OPERATOR, 200, 200, 403),
    (UserRole.ADMIN, 200, 200, 200),
])
def test_roles(client, seeded, recognizer, role, upload, delete, reset):
    from app.api.v1.auth import get_current_user

    # Seed one uploaded reference directly so crop/delete checks have an item.
    from app.models.recognized_entity import RecognizedEntity
    from app.services.entity_gallery_service import get_entity_gallery_service

    person = seeded.query(RecognizedEntity).filter(RecognizedEntity.id == "person-a").one()
    assert get_entity_gallery_service().enroll_uploaded_face(
        seeded, person, [_identity()], model_version="sface-2021dec-v1"
    ).status == "enrolled"
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="u", username="u", role=role)
    try:
        r = _upload(client, "person-a", _photo())
        assert r.status_code == upload, r.text
        listed = client.get(f"{BASE}/entities/person-a/gallery").json()["items"]
        assert client.get(f"{BASE}/entities/person-a/gallery/{listed[0]['id']}/crop").status_code == 200
        assert client.delete(f"{BASE}/entities/person-a/gallery/{listed[0]['id']}").status_code == delete
        assert client.delete(f"{BASE}/entities/person-a/gallery").status_code == reset
    finally:
        app.dependency_overrides.pop(get_current_user, None)

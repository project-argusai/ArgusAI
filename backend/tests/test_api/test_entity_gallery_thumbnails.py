"""Fallback entity thumbnails from the reference gallery."""
import io
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy import event as sa_event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.core.database import Base, get_db
from app.models.entity_gallery_item import EntityGalleryItem
from app.models.recognized_entity import RecognizedEntity
from app.models.system_setting import SystemSetting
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


@pytest.fixture
def seeded(db_session):
    db_session.add(SystemSetting(key=FACE_RECOGNITION_ENABLED, value="true"))
    db_session.commit()
    return db_session


def _crop(db, entity_id, item_id, *, kind="face", age=0, path="auto"):
    db.add(EntityGalleryItem(
        id=item_id,
        entity_id=entity_id,
        kind=kind,
        model_version="test",
        embedding="[0.1]",
        crop_path=f"{item_id}.jpg" if path == "auto" else path,
        created_at=datetime(2026, 1, 10, tzinfo=timezone.utc) - timedelta(days=age),
    ))
    db.commit()


def _url(entity_id, item_id):
    return f"{BASE}/entities/{entity_id}/gallery/{item_id}/crop"


def _list(client):
    r = client.get(f"{BASE}/entities")
    assert r.status_code == 200, r.text
    return {e["id"]: e for e in r.json()["entities"]}


def test_list_returns_newest_gallery_crop_and_preserves_event_thumbnail(client, seeded):
    make_entity(seeded, id="person-a", entity_type="person", name="Person A",
                thumbnail_path="/api/v1/thumbnails/2025-01-01/old.jpg")
    make_entity(seeded, id="person-b", entity_type="person", name="Person B")
    make_entity(seeded, id="vehicle-a", entity_type="vehicle", name="Vehicle A")

    _crop(seeded, "person-a", "a-old", age=3)
    _crop(seeded, "person-a", "a-new", age=1)
    _crop(seeded, "person-a", "a-no-crop", age=0, path=None)
    _crop(seeded, "vehicle-a", "v-vehicle", kind="vehicle", age=2)
    _crop(seeded, "vehicle-a", "v-other", kind="face", age=0)

    entities = _list(client)
    assert entities["person-a"]["thumbnail_path"] == "/api/v1/thumbnails/2025-01-01/old.jpg"
    assert entities["person-a"]["gallery_thumbnail_url"] == _url("person-a", "a-new")
    assert entities["person-b"]["thumbnail_path"] is None
    assert entities["person-b"]["gallery_thumbnail_url"] is None
    assert entities["vehicle-a"]["gallery_thumbnail_url"] == _url("vehicle-a", "v-vehicle")


def test_list_loads_gallery_thumbnails_in_one_query(client, seeded):
    for n in range(6):
        make_entity(seeded, id=f"person-{n}", entity_type="person", name=f"Person {n}")
        _crop(seeded, f"person-{n}", f"crop-{n}")

    queries = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "entity_gallery_items" in statement.lower():
            queries.append(statement)

    engine = seeded.get_bind()
    sa_event.listen(engine, "before_cursor_execute", record)
    try:
        entities = _list(client)
    finally:
        sa_event.remove(engine, "before_cursor_execute", record)

    assert len(entities) == 6
    assert all(e["gallery_thumbnail_url"] for e in entities.values())
    assert len(queries) == 1


def test_upload_provides_fallback_without_changing_sightings(client, seeded, monkeypatch):
    fake = FakeRecognizer()
    monkeypatch.setattr("app.services.face_recognition_service.get_face_recognition_service", lambda: fake)
    seen = datetime(2025, 10, 12, 12, 0, tzinfo=timezone.utc)
    make_entity(seeded, id="person-a", entity_type="person", name="Person A",
                occurrence_count=7, first_seen_at=seen, last_seen_at=seen)

    r = client.post(
        f"{BASE}/entities/person-a/gallery/upload",
        files={"file": ("photo.jpg", _photo(), "image/jpeg")},
    )
    assert r.status_code == 200, r.text
    item_id = r.json()["items"][0]["id"]

    listed = _list(client)["person-a"]
    assert listed["gallery_thumbnail_url"] == _url("person-a", item_id)
    assert client.get(listed["gallery_thumbnail_url"]).status_code == 200

    seeded.expire_all()
    person = seeded.query(RecognizedEntity).filter(RecognizedEntity.id == "person-a").one()
    assert person.occurrence_count == 7
    assert person.last_seen_at.replace(tzinfo=timezone.utc) == seen

    assert client.delete(_url("person-a", item_id).removesuffix("/crop")).status_code == 200
    assert _list(client)["person-a"]["gallery_thumbnail_url"] is None

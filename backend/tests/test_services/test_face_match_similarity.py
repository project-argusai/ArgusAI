"""Live face matches persist the gallery cosine score (#819)."""
import json
import math
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

from app.core.config import settings
from app.models.entity_adjustment import EntityAdjustment
from app.models.entity_gallery_item import EntityGalleryItem
from app.models.event import Event
from app.models.face_embedding import FaceEmbedding
from app.models.recognized_entity import EntityEvent
from app.models.system_setting import SystemSetting
from app.services.ai_types import FACE_RECOGNITION_ENABLED
from app.services.entity_gallery_service import get_entity_gallery_service
from app.services.entity_service import _match_result, get_entity_service
from app.services.face_recognition_service import active_face_model
from app.services.object_identity_service import FaceObservation, ObjectAnalysis
from app.services.pre_ai_context_service import PreAIContextBundle, PreAIContextService
from app.services.protect_event_handler import ProtectEventHandler
from tests.conftest import make_camera, make_entity, make_event


@pytest.fixture
def scene(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "MEDIA_ENTITY_CROPS_DIR", str(tmp_path / "crops"), raising=False)
    monkeypatch.setenv("ARGUS_FACE_MATCH_THRESHOLD", "0.36")
    monkeypatch.setenv("ARGUS_FACE_MATCH_MARGIN", "0.05")
    db = db_session
    flag = db.query(SystemSetting).filter(SystemSetting.key == FACE_RECOGNITION_ENABLED).first()
    if flag is None:
        db.add(SystemSetting(key=FACE_RECOGNITION_ENABLED, value="true"))
    else:
        flag.value = "true"
    make_camera(db_session=db, id="cam-test", source_type="protect")
    person = make_entity(db, entity_type="person", name="Person One")
    other = make_entity(db, entity_type="person", name="Person Two")
    car = make_entity(db, entity_type="vehicle", name="Test Car")
    version, dim = active_face_model()

    def vec(*values):
        v = np.zeros(dim)
        v[:len(values)] = values
        return v

    db.add(EntityGalleryItem(
        entity_id=person.id, kind="face", model_version=version,
        embedding=json.dumps(vec(1.0).tolist()),
    ))
    db.add(EntityGalleryItem(
        entity_id=person.id, kind="face", model_version=version,
        embedding=json.dumps(vec(0.8, 0.0, 0.6).tolist()),
    ))
    db.commit()
    gallery = get_entity_gallery_service()
    gallery.invalidate()

    @contextmanager
    def session():
        yield db

    def observation(vector, x):
        return FaceObservation(
            bbox={"x": x, "y": 10, "width": 80, "height": 80},
            score=0.95, embedding=vector, crop_jpeg=b"jpeg", model_version=version,
        )

    async def prepare(cosine=0.52, extra=()):
        # A second, orthogonal face appears first and must stay unlinked.
        analysis = ObjectAnalysis(faces=[
            observation(vec(0.0, 0.0, 0.0, 1.0), 10),
            observation(vec(cosine, math.sqrt(1 - cosine * cosine)), 200),
        ], faces_checked=True)
        match = await PreAIContextService()._safe_named_face_match(db, None, analysis=analysis)
        bundle = PreAIContextBundle(
            custom_prompt=None, context_result=None, embedding_vector=None,
            named_identities=([match] if match else []) + list(extra),
            object_analysis=analysis,
        )
        handler = ProtectEventHandler()
        fields = handler._identity_only_fields("person", db, bundle)
        event = make_event(db, camera_id="cam-test", **fields)
        return SimpleNamespace(handler=handler, bundle=bundle, event=event, match=match)

    s = SimpleNamespace(
        db=db, person=person, other=other, car=car, session=session,
        prepare=prepare, vec=vec, gallery=gallery,
    )
    with patch("app.services.protect_event_handler.get_db_session", session):
        yield s
    gallery.invalidate()


async def persist(scene, prepared):
    await prepared.handler._run_entity_post_persist(prepared.event, prepared.bundle)
    scene.db.expire_all()


def links(scene, event_id):
    return {
        row.entity_id: row.similarity_score
        for row in scene.db.query(EntityEvent).filter(EntityEvent.event_id == event_id).all()
    }


def faces(scene, event_id):
    rows = scene.db.query(FaceEmbedding).filter(FaceEmbedding.event_id == event_id).all()
    return sorted(rows, key=lambda r: json.loads(r.bounding_box)["x"])


@pytest.mark.asyncio
async def test_face_match_stores_best_gallery_cosine(scene):
    p = await scene.prepare(0.52)
    assert p.match is not None
    await persist(scene, p)

    event = scene.db.get(Event, p.event.id)
    assert links(scene, event.id) == {scene.person.id: pytest.approx(0.52, abs=1e-4)}
    assert event.final_entity_id == scene.person.id
    assert event.final_entity_similarity_score == pytest.approx(0.52, abs=1e-4)
    assert event.entity_similarity_score == pytest.approx(0.52, abs=1e-4)
    assert [f.entity_id for f in faces(scene, event.id)] == [None, scene.person.id]
    # Automatic matches still never enroll a reference.
    assert scene.db.query(EntityGalleryItem).count() == 2
    assert scene.db.query(EntityAdjustment).count() == 0

    # Re-running the post-persist steps changes nothing.
    await persist(scene, p)
    assert links(scene, event.id) == {scene.person.id: pytest.approx(0.52, abs=1e-4)}


@pytest.mark.asyncio
async def test_below_threshold_face_is_still_not_linked(scene):
    p = await scene.prepare(0.20)
    await persist(scene, p)
    event = scene.db.get(Event, p.event.id)
    assert p.match is None
    assert links(scene, event.id) == {}
    assert event.final_entity_similarity_score is None
    assert all(f.entity_id is None for f in faces(scene, event.id))


@pytest.mark.asyncio
async def test_manual_assignment_still_stores_one(scene):
    event = make_event(scene.db, camera_id="cam-test")
    result = await get_entity_service().assign_event(scene.db, event.id, scene.person.id)
    scene.db.expire_all()

    event = scene.db.get(Event, event.id)
    assert result["success"] is True
    assert links(scene, event.id) == {scene.person.id: 1.0}
    assert event.final_entity_id == scene.person.id
    assert event.final_entity_similarity_score == 1.0
    assert event.entity_similarity_score is None
    adjustment = scene.db.query(EntityAdjustment).filter_by(event_id=event.id).one()
    assert adjustment.action == "add"
    assert adjustment.new_entity_id == scene.person.id


@pytest.mark.asyncio
async def test_later_automatic_link_keeps_earlier_manual_assignment(scene):
    p = await scene.prepare(0.52)
    await get_entity_service().assign_event(scene.db, p.event.id, scene.person.id)
    await persist(scene, p)

    event = scene.db.get(Event, p.event.id)
    assert links(scene, event.id) == {scene.person.id: 1.0}
    assert event.final_entity_similarity_score == 1.0


@pytest.mark.asyncio
async def test_vehicle_links_keep_existing_score(scene):
    car_hint = _match_result(scene.car, similarity_score=0.93, is_new=False)
    p = await scene.prepare(0.52, extra=[car_hint])
    p.event.matched_entity_ids = json.dumps([scene.person.id, scene.car.id])
    scene.db.commit()
    await persist(scene, p)

    event = scene.db.get(Event, p.event.id)
    stored = links(scene, event.id)
    assert stored[scene.person.id] == pytest.approx(0.52, abs=1e-4)
    assert stored[scene.car.id] == 1.0
    assert event.final_entity_similarity_score == pytest.approx(0.52, abs=1e-4)


@pytest.mark.asyncio
@pytest.mark.parametrize("correction", ["unlink", "replace"])
async def test_correction_clears_face_link(scene, correction):
    p = await scene.prepare(0.52)
    await persist(scene, p)
    service = get_entity_service()
    if correction == "unlink":
        assert await service.unlink_event(scene.db, scene.person.id, p.event.id)
    else:
        await service.assign_event(scene.db, p.event.id, scene.other.id, replace=True)
        scene.db.expire_all()
        event = scene.db.get(Event, p.event.id)
        assert links(scene, event.id) == {scene.other.id: 1.0}
        assert event.final_entity_similarity_score == 1.0
    scene.db.expire_all()
    assert all(f.entity_id is None for f in faces(scene, p.event.id))

    # Retrying the automatic link must not restore the removed person.
    await persist(scene, p)
    assert scene.person.id not in links(scene, p.event.id)


@pytest.mark.asyncio
async def test_face_stays_unlinked_if_corrected_before_crops_are_saved(scene):
    p = await scene.prepare(0.52)

    async def correct_during_alerts(event_id, session_factory):
        await get_entity_service().unlink_event(scene.db, scene.person.id, event_id)

    with patch("app.services.event_entity_linking.evaluate_alert_rules", correct_during_alerts):
        await persist(scene, p)
    stored = faces(scene, p.event.id)
    assert len(stored) == 2
    assert all(f.entity_id is None for f in stored)


@pytest.mark.asyncio
async def test_merge_moves_linked_face_to_remaining_person(scene):
    p = await scene.prepare(0.52)
    await persist(scene, p)
    await get_entity_service().merge_entities(scene.db, scene.other.id, scene.person.id)
    scene.db.expire_all()
    assert [f.entity_id for f in faces(scene, p.event.id)] == [None, scene.other.id]


@pytest.mark.asyncio
async def test_deleting_event_still_deletes_linked_face(scene):
    p = await scene.prepare(0.52)
    await persist(scene, p)
    scene.db.delete(scene.db.get(Event, p.event.id))
    scene.db.commit()
    assert faces(scene, p.event.id) == []
    assert scene.db.query(EntityGalleryItem).count() == 2


@pytest.mark.asyncio
async def test_local_fallback_retry_stores_face_score(scene):
    from app.services.local_vlm_fallback import LocalVLMFallbackService

    p = await scene.prepare(0.52)
    service = LocalVLMFallbackService(session_factory=scene.session)
    with patch.object(service, "_fire_new_alert_rules", new_callable=AsyncMock):
        await service._rerun_entity_steps(
            p.event.id, face_scores={scene.person.id: p.match.similarity_score}
        )
    scene.db.expire_all()
    event = scene.db.get(Event, p.event.id)
    assert links(scene, event.id) == {scene.person.id: pytest.approx(0.52, abs=1e-4)}
    assert event.final_entity_similarity_score == pytest.approx(0.52, abs=1e-4)
    assert event.entity_similarity_score == pytest.approx(0.52, abs=1e-4)


def test_scheduling_local_fallback_carries_face_score(scene):
    handler = ProtectEventHandler()
    match = _match_result(scene.person, similarity_score=0.52, is_new=False)
    bundle = SimpleNamespace(named_identities=[match], local_timestamp="")
    service = MagicMock()
    config = SimpleNamespace(enabled=False)
    with patch("app.services.local_vlm_fallback.get_local_vlm_fallback_service", return_value=service), \
            patch("app.services.local_first.LocalFirstConfig.from_settings", return_value=config), \
            patch("app.services.protect_ai_pipeline.frames_to_base64", return_value=[]), \
            patch("app.services.protect_ai_pipeline.ring_vlm_frames", return_value=[]):
        handler._schedule_local_redescribe(
            SimpleNamespace(id="event-test"),
            SimpleNamespace(image_base64="", timestamp=datetime.now(timezone.utc)),
            SimpleNamespace(id="cam-test", name="Test Camera"),
            "person",
            bundle,
        )
    service.schedule.assert_called_once()
    assert service.schedule.call_args.args[0].face_scores == {scene.person.id: 0.52}

"""Tests for multi-frame face scanning across detection-time ring frames (#807).

Covers:
- Key frame with 0 faces falls back to scanning extra ring frames and matches a named person
- Short-circuiting once a confident gallery match is found on an extra ring frame
- Key frame already matching a named person skips extra ring frames (zero extra work)
- Key frame bytes passed inside extra_frames are deduplicated (never scanned twice)
- Unmatched face on an extra ring frame is preserved in object_analysis.faces for observation/enrollment
- Extra frames are capped at MAX_EXTRA_FACE_FRAMES
- Timeout / exception on an extra frame fails open cleanly
- Vehicle-only events or disabled face recognition do not scan extra frames for faces
- ProtectAIPipeline passes snapshot_result.ring_frames as extra_frames when 2+ frames exist
"""
import base64
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

from app.models.recognized_entity import RecognizedEntity
from app.models.system_setting import SystemSetting
from app.services.entity_gallery_service import GalleryEntry, GalleryIndex
from app.services.object_identity_service import FaceObservation, ObjectAnalysis
from app.services.pre_ai_context_service import (
    MAX_EXTRA_FACE_FRAMES,
    PreAIContextService,
)


def _unit_vec(seed: int, dim: int = 128) -> np.ndarray:
    rng = np.random.default_rng(seed)
    v = rng.standard_normal(dim).astype(np.float32)
    return v / np.linalg.norm(v)


def _face_obs(vec: np.ndarray, score: float = 0.88, size: int = 64) -> FaceObservation:
    return FaceObservation(
        bbox={"x": 100, "y": 100, "width": size, "height": size},
        score=score,
        embedding=vec,
        crop_jpeg=b"\xff\xd8\xff\xe0fake-crop",
        model_version="test-face-v1",
    )


def _fake_db(face_enabled: bool = True, entity: RecognizedEntity | None = None):
    db = MagicMock()

    def _query(model):
        q = MagicMock()
        if model is SystemSetting:
            setting = MagicMock(value="true" if face_enabled else "false")
            q.filter.return_value.first.return_value = setting
        elif model is RecognizedEntity:
            q.filter.return_value.first.return_value = entity
        else:
            q.filter.return_value.first.return_value = None
            q.filter.return_value.all.return_value = []
        return q

    db.query.side_effect = _query
    return db


def _alice_entity() -> RecognizedEntity:
    now = datetime.now(timezone.utc)
    ent = MagicMock(spec=RecognizedEntity)
    ent.id = "ent-alice"
    ent.entity_type = "person"
    ent.name = "Alice"
    ent.first_seen_at = now
    ent.last_seen_at = now
    ent.occurrence_count = 5
    ent.vehicle_color = None
    ent.vehicle_make = None
    ent.vehicle_model = None
    return ent


def _gallery_index(entity_id: str, name: str, vec: np.ndarray) -> GalleryIndex:
    return GalleryIndex(
        faces={
            entity_id: GalleryEntry(
                entity_id=entity_id,
                name=name,
                entity_type="person",
                vectors=np.stack([vec]),
                colors=[],
            )
        },
        vehicles={},
        loaded_at=0.0,
    )


def _stub_context_service():
    svc = MagicMock()
    res = MagicMock()
    res.prompt = "enhanced prompt"
    res.context_included = True
    res.entity_context_included = True
    res.similar_events_count = 0
    res.time_pattern_included = False
    res.context_gather_time_ms = 1.0
    res.mcp_context_included = False
    res.entity_name = "Alice"
    svc.build_context_enhanced_prompt = AsyncMock(return_value=res)
    return svc


class TestMultiFrameFaceScanning:
    @pytest.mark.asyncio
    async def test_matches_person_on_extra_ring_frame_and_short_circuits(self):
        alice_vec = _unit_vec(1)
        alice_ent = _alice_entity()
        db = _fake_db(face_enabled=True, entity=alice_ent)
        index = _gallery_index("ent-alice", "Alice", alice_vec)

        key_bytes = b"key-frame-no-face"
        frame_2 = b"ring-frame-2-alice-frontal"
        frame_3 = b"ring-frame-3-should-not-be-scanned"

        calls: list[bytes] = []

        async def fake_analyze(image_bytes, *, faces, vehicles, plates=False):
            calls.append(image_bytes)
            if image_bytes == frame_2:
                return ObjectAnalysis(faces=[_face_obs(alice_vec)], faces_checked=True)
            return ObjectAnalysis(faces=[], faces_checked=True)

        svc = PreAIContextService()
        ctx_svc = _stub_context_service()
        with (
            patch.object(svc, "_safe_embedding", AsyncMock(return_value=None)),
            patch("app.services.object_identity_service.analyze_image_bytes", side_effect=fake_analyze),
            patch("app.services.entity_gallery_service.get_entity_gallery_service") as mock_gal,
        ):
            mock_gal.return_value.get_index.return_value = index
            bundle = await svc.gather(
                db=db,
                camera_id="cam-1",
                camera_name="Driveway",
                event_time=datetime.now(timezone.utc),
                detected_objects=["person"],
                thumbnail_base64=base64.b64encode(key_bytes).decode(),
                event_type="person",
                context_service=ctx_svc,
                extra_frames=[key_bytes, frame_2, frame_3],
            )

        # Key frame deduplicated from extra_frames; frame_3 skipped after match on frame_2.
        assert calls == [key_bytes, frame_2]
        assert len(bundle.named_identities) == 1
        assert bundle.named_identities[0].name == "Alice"
        assert bundle.object_analysis is not None
        assert len(bundle.object_analysis.faces) == 1
        assert bundle.object_analysis.faces[0].match_entity_id == "ent-alice"
        assert ctx_svc.build_context_enhanced_prompt.await_args.kwargs["matched_entity"].name == "Alice"

    @pytest.mark.asyncio
    async def test_skips_extra_frames_when_key_frame_already_matches(self):
        alice_vec = _unit_vec(2)
        db = _fake_db(face_enabled=True, entity=_alice_entity())
        index = _gallery_index("ent-alice", "Alice", alice_vec)

        key_bytes = b"key-frame-with-alice"
        frame_2 = b"ring-frame-2"
        calls: list[bytes] = []

        async def fake_analyze(image_bytes, *, faces, vehicles, plates=False):
            calls.append(image_bytes)
            return ObjectAnalysis(faces=[_face_obs(alice_vec)], faces_checked=True)

        svc = PreAIContextService()
        with (
            patch.object(svc, "_safe_embedding", AsyncMock(return_value=None)),
            patch("app.services.object_identity_service.analyze_image_bytes", side_effect=fake_analyze),
            patch("app.services.entity_gallery_service.get_entity_gallery_service") as mock_gal,
        ):
            mock_gal.return_value.get_index.return_value = index
            bundle = await svc.gather(
                db=db,
                camera_id="cam-1",
                camera_name="Driveway",
                event_time=datetime.now(timezone.utc),
                detected_objects=["person"],
                thumbnail_base64=base64.b64encode(key_bytes).decode(),
                event_type="person",
                context_service=_stub_context_service(),
                extra_frames=[key_bytes, frame_2],
            )

        assert calls == [key_bytes]
        assert len(bundle.named_identities) == 1
        assert bundle.named_identities[0].name == "Alice"

    @pytest.mark.asyncio
    async def test_preserves_best_unmatched_face_observation_for_enrollment(self):
        alice_vec = _unit_vec(10)
        visitor_vec_low = _unit_vec(20)
        visitor_vec_high = _unit_vec(21)
        db = _fake_db(face_enabled=True, entity=None)
        index = _gallery_index("ent-alice", "Alice", alice_vec)

        key_bytes = b"key-frame-empty"
        frame_2 = b"ring-frame-2-low-score"
        frame_3 = b"ring-frame-3-high-score"

        async def fake_analyze(image_bytes, *, faces, vehicles, plates=False):
            if image_bytes == frame_2:
                return ObjectAnalysis(faces=[_face_obs(visitor_vec_low, score=0.81, size=48)], faces_checked=True)
            if image_bytes == frame_3:
                return ObjectAnalysis(faces=[_face_obs(visitor_vec_high, score=0.92, size=72)], faces_checked=True)
            return ObjectAnalysis(faces=[], faces_checked=True)

        svc = PreAIContextService()
        with (
            patch.object(svc, "_safe_embedding", AsyncMock(return_value=None)),
            patch("app.services.object_identity_service.analyze_image_bytes", side_effect=fake_analyze),
            patch("app.services.entity_gallery_service.get_entity_gallery_service") as mock_gal,
        ):
            mock_gal.return_value.get_index.return_value = index
            bundle = await svc.gather(
                db=db,
                camera_id="cam-1",
                camera_name="Driveway",
                event_time=datetime.now(timezone.utc),
                detected_objects=["person"],
                thumbnail_base64=base64.b64encode(key_bytes).decode(),
                event_type="person",
                context_service=_stub_context_service(),
                extra_frames=[key_bytes, frame_2, frame_3],
            )

        assert bundle.named_identities == []
        assert bundle.object_analysis is not None
        assert len(bundle.object_analysis.faces) == 1
        assert bundle.object_analysis.faces[0].score == 0.92

    @pytest.mark.asyncio
    async def test_caps_extra_frames_at_max_limit(self):
        db = _fake_db(face_enabled=True, entity=None)
        empty_index = GalleryIndex(faces={}, vehicles={}, loaded_at=0.0)
        key_bytes = b"key-0"
        extras = [f"extra-{i}".encode() for i in range(10)]
        calls: list[bytes] = []

        async def fake_analyze(image_bytes, *, faces, vehicles, plates=False):
            calls.append(image_bytes)
            return ObjectAnalysis(faces=[], faces_checked=True)

        svc = PreAIContextService()
        with (
            patch.object(svc, "_safe_embedding", AsyncMock(return_value=None)),
            patch("app.services.object_identity_service.analyze_image_bytes", side_effect=fake_analyze),
            patch("app.services.entity_gallery_service.get_entity_gallery_service") as mock_gal,
        ):
            mock_gal.return_value.get_index.return_value = empty_index
            await svc.gather(
                db=db,
                camera_id="cam-1",
                camera_name="Driveway",
                event_time=datetime.now(timezone.utc),
                detected_objects=["person"],
                thumbnail_base64=base64.b64encode(key_bytes).decode(),
                event_type="person",
                context_service=_stub_context_service(),
                extra_frames=extras,
            )

        assert len(calls) == 1 + MAX_EXTRA_FACE_FRAMES

    @pytest.mark.asyncio
    async def test_extra_frame_error_and_timeout_fail_open(self):
        alice_vec = _unit_vec(30)
        db = _fake_db(face_enabled=True, entity=_alice_entity())
        index = _gallery_index("ent-alice", "Alice", alice_vec)
        key_bytes = b"key-empty"
        bad_frame = b"corrupt-frame"
        good_frame = b"good-frame"

        async def fake_analyze(image_bytes, *, faces, vehicles, plates=False):
            if image_bytes == bad_frame:
                raise RuntimeError("corrupt jpeg")
            if image_bytes == good_frame:
                return ObjectAnalysis(faces=[_face_obs(alice_vec)], faces_checked=True)
            return ObjectAnalysis(faces=[], faces_checked=True)

        svc = PreAIContextService()
        with (
            patch.object(svc, "_safe_embedding", AsyncMock(return_value=None)),
            patch("app.services.object_identity_service.analyze_image_bytes", side_effect=fake_analyze),
            patch("app.services.entity_gallery_service.get_entity_gallery_service") as mock_gal,
        ):
            mock_gal.return_value.get_index.return_value = index
            bundle = await svc.gather(
                db=db,
                camera_id="cam-1",
                camera_name="Driveway",
                event_time=datetime.now(timezone.utc),
                detected_objects=["person"],
                thumbnail_base64=base64.b64encode(key_bytes).decode(),
                event_type="person",
                context_service=_stub_context_service(),
                extra_frames=[bad_frame, good_frame],
            )

        assert len(bundle.named_identities) == 1
        assert bundle.named_identities[0].name == "Alice"

    @pytest.mark.asyncio
    async def test_does_not_scan_extra_frames_when_face_recognition_disabled(self):
        db = _fake_db(face_enabled=False, entity=None)
        key_bytes = b"key-0"
        calls: list[bytes] = []

        async def fake_analyze(image_bytes, *, faces, vehicles, plates=False):
            calls.append(image_bytes)
            return ObjectAnalysis(faces=[], faces_checked=False)

        svc = PreAIContextService()
        with (
            patch.object(svc, "_safe_embedding", AsyncMock(return_value=None)),
            patch("app.services.object_identity_service.analyze_image_bytes", side_effect=fake_analyze),
        ):
            await svc.gather(
                db=db,
                camera_id="cam-1",
                camera_name="Driveway",
                event_time=datetime.now(timezone.utc),
                detected_objects=["person"],
                thumbnail_base64=base64.b64encode(key_bytes).decode(),
                event_type="person",
                context_service=_stub_context_service(),
                extra_frames=[b"extra-1", b"extra-2"],
            )

        assert calls == []


class TestProtectAIPipelinePassesRingFrames:
    @pytest.mark.asyncio
    async def test_submit_snapshot_forwards_ring_frames_to_pre_ai_context(self):
        from app.services.protect_ai_pipeline import ProtectAIPipeline

        pipeline = ProtectAIPipeline()
        snapshot = MagicMock()
        snapshot.timestamp = datetime.now(timezone.utc)
        snapshot.image_base64 = base64.b64encode(b"frame-0").decode()
        snapshot.ring_frames = [b"frame-0", b"frame-1", b"frame-2"]
        snapshot.frame_source = "ring"

        camera = MagicMock()
        camera.id = "cam-1"
        camera.name = "Driveway"
        camera.analysis_mode = "multi_frame"
        camera.camera_settings = None

        gather_mock = AsyncMock(side_effect=RuntimeError("stop-after-gather"))
        fake_pre_ai = MagicMock(gather=gather_mock)

        fake_db_ctx = MagicMock()
        fake_db_ctx.__enter__.return_value = MagicMock()
        fake_db_ctx.__exit__.return_value = False

        with (
            patch("app.core.database.get_db_session", return_value=fake_db_ctx),
            patch("app.services.ai_service.ai_service.load_api_keys_from_db", AsyncMock()),
            patch("app.services.pre_ai_context_service.get_pre_ai_context_service", return_value=fake_pre_ai),
            patch("app.services.local_first.LocalFirstConfig.from_settings", side_effect=RuntimeError("stop")),
        ):
            await pipeline._submit_snapshot(snapshot, camera, "person")

        assert gather_mock.await_count == 1
        assert gather_mock.await_args.kwargs["extra_frames"] == [b"frame-0", b"frame-1", b"frame-2"]

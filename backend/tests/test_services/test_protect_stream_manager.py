"""#691 Phase 3 PR2: Protect stream manager (readers, backoff, ring wiring)."""
import asyncio
import io
import logging
import threading
import time
from types import SimpleNamespace

import av
import pytest

from app.core.config import settings
from app.services import protect_stream_manager as psm
from app.services.protect_stream_manager import (
    DesiredCameraStream,
    NoVideoStream,
    ProtectStreamManager,
    ReaderSettings,
    StreamEnded,
    StreamReader,
    StreamUrlUnavailable,
    build_protect_rtsps_url,
    compute_backoff,
    desired_stream_for,
    sanitize_stream_error,
)
from app.services.packet_ring_buffer import PacketRingBuffer
from app.services.stream_config import resolve_stream_config
from tests.test_services._synthetic_video import make_container_bytes

SECRET_URL = "rtsps://protect.invalid:7441/SeCrEtAlIaStOkEn?enableSrtp"


@pytest.fixture(scope="module")
def media():
    return make_container_bytes(seconds=4, fps=15, gop=15, width=640, height=360)


class StepClock:
    """Deterministic wall clock: advances one frame interval per call."""

    def __init__(self, start=1_000.0, step=1 / 15):
        self.t, self.step = start, step
        self._lock = threading.Lock()

    def __call__(self):
        with self._lock:
            self.t += self.step
            return self.t


def _wait_for(predicate, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _desired(camera_id="cam-1", channel="low", ring=False, mode="motion_gated", **kw):
    base = dict(camera_id=camera_id, detector_channel=channel, sample_fps=1.0, mode=mode,
                ring_enabled=ring, ring_seconds=10, vlm_frames=2, vlm_window_seconds=1.0,
                frame_max_side=320)
    base.update(kw)
    return DesiredCameraStream(**base)


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(settings, "PROTECT_STREAM_ENABLED", True)
    yield
    ProtectStreamManager().cleanup()


# --- pure helpers -------------------------------------------------------------

def test_backoff_is_exponential_and_capped():
    delays = [compute_backoff(a, base=1.0, cap=60.0, jitter=0.0) for a in range(10)]
    assert delays[:7] == [1, 2, 4, 8, 16, 32, 60]
    assert all(d == 60 for d in delays[6:])
    assert compute_backoff(-3, jitter=0.0) == 1.0
    assert compute_backoff(10_000, jitter=0.0) == 60.0


def test_backoff_jitter_bounded():
    assert compute_backoff(2, base=1.0, cap=60.0, jitter=0.1, rng=lambda: 1.0) == pytest.approx(4.4)
    assert compute_backoff(9, base=1.0, cap=60.0, jitter=0.1, rng=lambda: 1.0) == 60.0


@pytest.mark.parametrize("exc,code", [
    (StreamUrlUnavailable(), "stream_url_unavailable"),
    (NoVideoStream(), "no_video_stream"),
    (StreamEnded(), "stream_ended"),
    (TimeoutError(f"timed out opening {SECRET_URL}"), "timeout"),
    (ConnectionRefusedError(f"refused {SECRET_URL}"), "connection_error"),
    (OSError(f"io {SECRET_URL}"), "io_error"),
    (ValueError(f"bad {SECRET_URL}"), "error:ValueError"),
])
def test_sanitize_stream_error_never_leaks_message(exc, code):
    out = sanitize_stream_error(exc)
    assert out == code
    assert "SeCrEt" not in out and "rtsps" not in out


def test_sanitize_pyav_errors():
    err = av.error.InvalidDataError(1094995529, "Invalid data", SECRET_URL)
    assert sanitize_stream_error(err) == "invalid_data"
    assert "SeCrEt" not in sanitize_stream_error(err)


def _protect_camera(enabled=(True, True, True), with_url=False):
    channels = []
    for idx, name in enumerate(("High", "Medium", "Low")):
        ch = SimpleNamespace(id=idx, name=name, is_rtsp_enabled=enabled[idx], rtsp_alias=f"alias{idx}")
        if with_url:
            ch.rtsps_url = f"rtsps://nvr.invalid:7441/alias{idx}?enableSrtp"
        channels.append(ch)
    return SimpleNamespace(channels=channels)


def test_build_url_maps_channels():
    cam = _protect_camera()
    assert build_protect_rtsps_url(cam, "high", "protect.invalid") == "rtsps://protect.invalid:7441/alias0?enableSrtp"
    assert build_protect_rtsps_url(cam, "medium", "protect.invalid").endswith("/alias1?enableSrtp")
    assert build_protect_rtsps_url(cam, "low", "protect.invalid").endswith("/alias2?enableSrtp")


def test_build_url_prefers_library_url_and_requires_rtsp_enabled():
    assert build_protect_rtsps_url(_protect_camera(with_url=True), "low", "x.invalid") == \
        "rtsps://nvr.invalid:7441/alias2?enableSrtp"
    assert build_protect_rtsps_url(_protect_camera(enabled=(True, True, False)), "low", "h.invalid") is None
    assert build_protect_rtsps_url(_protect_camera(), "ultra", "h.invalid") is None
    assert build_protect_rtsps_url(None, "low", "h.invalid") is None
    assert build_protect_rtsps_url(SimpleNamespace(channels=[]), "low", "h.invalid") is None
    no_alias = SimpleNamespace(channels=[SimpleNamespace(id=0, is_rtsp_enabled=True, rtsp_alias=None)])
    assert build_protect_rtsps_url(no_alias, "high", "h.invalid") is None


def _camera(**kw):
    base = dict(id="cam-1", source_type="protect", is_enabled=True, protect_controller_id="ctrl",
                protect_camera_id="pcam", stream_config=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_desired_stream_respects_master_switch_and_camera_state(monkeypatch):
    monkeypatch.setattr(settings, "PROTECT_STREAM_ENABLED", False)
    assert desired_stream_for(_camera(), resolve_stream_config(_camera())) is None
    monkeypatch.setattr(settings, "PROTECT_STREAM_ENABLED", True)
    eff = resolve_stream_config(_camera())
    assert desired_stream_for(_camera(), eff).channel_roles() == {"low": {"detector"}}
    assert desired_stream_for(_camera(source_type="rtsp"), eff) is None
    assert desired_stream_for(_camera(is_enabled=False), eff) is None
    assert desired_stream_for(_camera(protect_camera_id=None), eff) is None


def test_desired_ring_roles(monkeypatch):
    monkeypatch.setattr(settings, "PROTECT_STREAM_ENABLED", True)
    cam = _camera(stream_config='{"ring_enabled": true, "ring_seconds": 5}')
    want = desired_stream_for(cam, resolve_stream_config(cam))
    assert want.ring_seconds == 5
    assert want.channel_roles() == {"low": {"detector"}, "high": {"ring"}}
    cam = _camera(stream_config='{"ring_enabled": true, "stream_channel": "high"}')
    want = desired_stream_for(cam, resolve_stream_config(cam))
    assert want.channel_roles() == {"high": {"detector", "ring"}}  # one connection


# --- default off --------------------------------------------------------------------

def test_default_off_starts_nothing(monkeypatch):
    assert settings.PROTECT_STREAM_ENABLED is False
    assert settings.PROTECT_RING_ENABLED is False
    calls = []
    mgr = ProtectStreamManager()
    mgr.configure(loader=lambda cid: calls.append(cid) or {}, opener=lambda url: calls.append(url))
    before = {t.name for t in threading.enumerate()}

    async def go():
        await mgr.start()
        mgr.request_reconcile("cam-1")
        mgr.request_reconcile()
        await asyncio.sleep(0)
        await mgr.stop()

    asyncio.run(go())
    assert calls == []  # no DB read, no stream opened
    assert mgr._pending is None and mgr._periodic_task is None
    after = {t.name for t in threading.enumerate()}
    assert not any(n.startswith("protect-stream-") for n in after - before)
    assert mgr.get_status("cam-1").active is False


def test_request_reconcile_without_start_is_noop(enabled):
    mgr = ProtectStreamManager()
    mgr.configure(loader=lambda cid: pytest.fail("loader must not run"))

    async def go():
        mgr.request_reconcile("cam-1")
        await asyncio.sleep(0)

    asyncio.run(go())
    assert mgr._pending is None


# --- reader -------------------------------------------------------------------

def _opener_for(media, record=None):
    def opener(url):
        if record is not None:
            record.append(url)
        return av.open(io.BytesIO(media), format="matroska")
    return opener


def test_reader_fills_ring_and_reports_status(media):
    ring = PacketRingBuffer(max_seconds=10)
    reader = StreamReader(
        "cam-1", "high", {"ring", "detector"}, url_provider=lambda c, ch: SECRET_URL, ring=ring,
        opener=_opener_for(media), clock=StepClock(), backoff=lambda a: 30.0,
    )
    reader.start()
    try:
        assert _wait_for(lambda: reader.reconnect_count >= 1)  # file ends -> stream_ended
        assert reader.last_error == "stream_ended"
        assert reader.packets_received == 60
        assert ring.gop_count >= 3
        assert 3.0 <= ring.depth_seconds <= 4.0
        frames = ring.extract_frames(timestamp=None, num_frames=1, max_side=320)
        assert len(frames) == 1 and max(frames[0].width, frames[0].height) <= 320
    finally:
        reader.request_stop()
        assert reader.join(5)


def test_reader_backoff_and_sanitized_errors(caplog):
    attempts = []

    def failing_opener(url):
        raise OSError(f"Connection refused: '{url}'")

    def backoff(attempt):
        attempts.append(attempt)
        return 0.0 if len(attempts) < 4 else 30.0

    reader = StreamReader("cam-1", "low", {"detector"}, url_provider=lambda c, ch: SECRET_URL,
                          opener=failing_opener, backoff=backoff)
    with caplog.at_level(logging.DEBUG, logger="app.services.protect_stream_manager"):
        reader.start()
        assert _wait_for(lambda: len(attempts) >= 4)
        reader.request_stop()
        assert reader.join(5)
    assert attempts[:4] == [0, 1, 2, 3]  # exponential attempt counter grows
    assert reader.reconnect_count >= 4
    assert reader.last_error == "io_error"
    assert reader.connected is False and reader.measured_fps == 0.0
    text = caplog.text + "".join(str(getattr(r, "error", "")) for r in caplog.records)
    assert "SeCrEt" not in text and "rtsps://" not in text


def test_reader_url_unavailable():
    attempts = []
    reader = StreamReader("cam-1", "low", {"detector"}, url_provider=lambda c, ch: None,
                          opener=lambda url: pytest.fail("must not open"),
                          backoff=lambda a: attempts.append(a) or 30.0)
    reader.start()
    assert _wait_for(lambda: attempts)
    reader.request_stop()
    assert reader.join(5)
    assert reader.last_error == "stream_url_unavailable"


def test_reader_stops_promptly_during_backoff():
    reader = StreamReader("cam-1", "low", {"detector"}, url_provider=lambda c, ch: None,
                          backoff=lambda a: 60.0)
    reader.start()
    assert _wait_for(lambda: reader.reconnect_count >= 1)
    t0 = time.time()
    reader.request_stop()
    assert reader.join(5)
    assert time.time() - t0 < 2


def test_sampling_gate_logic():
    gate = {"until": 0.0}
    listeners = []
    reader = StreamReader("cam-1", "low", {"detector"}, url_provider=lambda c, ch: None,
                          listeners=lambda: listeners, gate_until=lambda: gate["until"],
                          settings=ReaderSettings(sample_fps=1.0, mode="motion_gated"))
    now = 1_000.0
    assert reader.sampling_active(now) is False  # no consumers: never decode
    listeners.append(lambda *a: None)
    assert reader.sampling_active(now) is False  # gate closed
    gate["until"] = now + 5
    assert reader.sampling_active(now) is True
    assert reader.sampling_active(now + 6) is False
    reader.settings = ReaderSettings(sample_fps=1.0, mode="continuous")
    assert reader.sampling_active(now + 6) is True
    ring_only = StreamReader("cam-1", "high", {"ring"}, url_provider=lambda c, ch: None,
                             listeners=lambda: listeners, settings=ReaderSettings(mode="continuous"))
    assert ring_only.sampling_active(now) is False  # continuous never applies to the ring


def test_continuous_mode_delivers_sampled_frames(media):
    got = []
    reader = StreamReader(
        "cam-1", "low", {"detector"}, url_provider=lambda c, ch: SECRET_URL, opener=_opener_for(media),
        listeners=lambda: [lambda cid, img, ts: got.append((cid, img.shape, ts))],
        settings=ReaderSettings(sample_fps=2.0, mode="continuous"), clock=StepClock(),
        backoff=lambda a: 30.0,
    )
    reader.start()
    try:
        assert _wait_for(lambda: reader.reconnect_count >= 1)
    finally:
        reader.request_stop()
        reader.join(5)
    # 4 s of video at 2 fps sampling -> about 8 frames, never one per packet.
    assert 6 <= len(got) <= 9
    assert all(cid == "cam-1" and shape == (360, 640, 3) for cid, shape, _ in got)
    ts = [t for *_, t in got]
    assert all(b - a >= 0.5 - 1e-6 for a, b in zip(ts, ts[1:]))


# --- manager ------------------------------------------------------------------

def test_manager_reconcile_start_status_extract_stop(enabled, media):
    opened = []
    desired = {"cam-1": _desired(ring=True)}
    mgr = ProtectStreamManager()
    mgr.configure(loader=lambda cid: dict(desired) if cid is None else {cid: desired.get(cid)},
                  opener=_opener_for(media, opened), url_provider=lambda cid, ch: f"{SECRET_URL}#{ch}")

    async def go():
        await mgr.reconcile()
        state = mgr._cameras["cam-1"]
        assert set(state.readers) == {"low", "high"}
        assert state.readers["high"].roles == {"ring"}
        # Pin the clock so the 4 s file maps to 4 s of wall time.
        for r in state.readers.values():
            r._clock = StepClock()
        assert await asyncio.to_thread(_wait_for, lambda: all(r.reconnect_count >= 1 for r in state.readers.values()))
        status = mgr.get_status("cam-1")
        assert status.active and status.ring_active and status.ring_channel == "high"
        assert status.channel == "low"
        assert status.ring_bytes > 0 and status.ring_depth_seconds > 0
        assert status.reconnect_count >= 2
        assert status.last_error == "stream_ended"
        frames = await mgr.extract_frames("cam-1")  # defaults: vlm_frames=2, max_side=320
        assert len(frames) == 2 and all(max(f.width, f.height) <= 320 for f in frames)
        assert await mgr.extract_frames("cam-1", timestamp=1.0) == []  # out of range
        assert await mgr.extract_frames("nope") == []
        desired["cam-1"] = None
        await mgr.reconcile("cam-1")
        assert mgr.get_status("cam-1").active is False

    asyncio.run(go())
    assert {u.rsplit("#", 1)[1] for u in opened} == {"low", "high"}


def test_manager_reconcile_only_touches_that_camera(enabled):
    desired = {"cam-1": _desired("cam-1"), "cam-2": _desired("cam-2")}
    mgr = ProtectStreamManager()
    mgr.configure(loader=lambda cid: dict(desired) if cid is None else {cid: desired.get(cid)},
                  url_provider=lambda cid, ch: None)

    async def go():
        await mgr.reconcile()
        cam2_reader = mgr._cameras["cam-2"].readers["low"]
        desired["cam-1"] = _desired("cam-1", channel="medium", ring=True)
        await mgr.reconcile("cam-1")
        assert set(mgr._cameras["cam-1"].readers) == {"medium", "high"}
        assert mgr._cameras["cam-2"].readers["low"] is cam2_reader and cam2_reader.alive
        # Live settings change without a restart.
        reader = mgr._cameras["cam-1"].readers["medium"]
        desired["cam-1"] = _desired("cam-1", channel="medium", ring=True, sample_fps=2.0, ring_seconds=4)
        await mgr.reconcile("cam-1")
        assert mgr._cameras["cam-1"].readers["medium"] is reader
        assert reader.settings.sample_fps == 2.0
        assert mgr._cameras["cam-1"].ring.max_seconds == 4
        # Removing a camera from the full set stops it.
        del desired["cam-2"]
        await mgr.reconcile()
        assert "cam-2" not in mgr._cameras
        await mgr.stop()
        assert mgr._cameras == {}

    asyncio.run(go())


def test_ring_memory_cap_from_settings(enabled, monkeypatch):
    monkeypatch.setattr(settings, "PROTECT_RING_MAX_MB", 4)
    mgr = ProtectStreamManager()
    mgr.configure(loader=lambda cid: {"cam-1": _desired(ring=True)}, url_provider=lambda cid, ch: None)

    async def go():
        await mgr.reconcile()
        assert mgr.get_ring("cam-1").max_bytes == 4 * 1024 * 1024
        await mgr.stop()

    asyncio.run(go())


def test_disabling_master_switch_stops_everything(enabled, monkeypatch):
    mgr = ProtectStreamManager()
    mgr.configure(loader=lambda cid: {"cam-1": _desired()}, url_provider=lambda cid, ch: None)

    async def go():
        await mgr.reconcile()
        assert mgr.is_active("cam-1")
        monkeypatch.setattr(settings, "PROTECT_STREAM_ENABLED", False)
        await mgr.reconcile()
        assert not mgr.is_active("cam-1")

    asyncio.run(go())


def test_start_and_debounced_reconcile(enabled, monkeypatch):
    monkeypatch.setattr(psm, "RECONCILE_DEBOUNCE_SECONDS", 0.01)
    calls = []
    mgr = ProtectStreamManager()
    mgr.configure(loader=lambda cid: calls.append(cid) or {}, url_provider=lambda cid, ch: None)

    async def go():
        await mgr.start()
        assert calls == [None]
        mgr.request_reconcile("cam-a")
        mgr.request_reconcile("cam-b")
        await asyncio.sleep(0.1)
        assert sorted(calls[1:]) == ["cam-a", "cam-b"]
        await mgr.stop()
        assert mgr._periodic_task is None

    asyncio.run(go())


def test_notify_motion_opens_gate(enabled):
    mgr = ProtectStreamManager()
    mgr.configure(loader=lambda cid: {"cam-1": _desired()}, url_provider=lambda cid, ch: None)

    async def go():
        await mgr.reconcile()
        mgr.notify_motion("cam-1", seconds=5)
        assert mgr._cameras["cam-1"].gate_until > time.time()
        mgr.notify_motion("unknown")  # ignored
        await mgr.stop()

    asyncio.run(go())


@pytest.fixture
def url_db(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    import app.core.database as database
    from app.core.database import Base

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", Session)
    yield Session
    engine.dispose()


def test_resolve_protect_stream_url_from_db_and_bootstrap(url_db, monkeypatch):
    from app.models.camera import Camera
    from app.models.protect_controller import ProtectController
    from app.services.protect_service import get_protect_service

    db = url_db()
    ctrl = ProtectController(name="c", host="protect.invalid", port=443, username="u",
                             password="not-a-real-password", verify_ssl=False)
    db.add(ctrl)
    db.commit()
    cam = Camera(name="p", type="rtsp", source_type="protect", protect_controller_id=ctrl.id,
                 protect_camera_id="pcam-1", is_enabled=True)
    plain = Camera(name="r", type="rtsp", rtsp_url="rtsp://camera.invalid:554/s", source_type="rtsp")
    db.add_all([cam, plain])
    db.commit()
    cam_id, plain_id, ctrl_id = str(cam.id), str(plain.id), str(ctrl.id)
    db.close()

    # Controller not connected -> None
    assert psm.resolve_protect_stream_url(cam_id, "low") is None
    client = SimpleNamespace(bootstrap=SimpleNamespace(cameras={"pcam-1": _protect_camera()}))
    monkeypatch.setitem(get_protect_service()._connections, ctrl_id, client)
    url = psm.resolve_protect_stream_url(cam_id, "low")
    assert url == "rtsps://protect.invalid:7441/alias2?enableSrtp"
    assert "not-a-real-password" not in url  # alias token only, no account credentials
    assert psm.resolve_protect_stream_url(plain_id, "low") is None
    assert psm.resolve_protect_stream_url("00000000-0000-0000-0000-000000000000", "low") is None


def test_resolve_protect_stream_url_db_error_returns_none(monkeypatch):
    import app.core.database as database

    class Boom:
        def query(self, *a):
            raise RuntimeError("db down")

        def close(self):
            pass

    monkeypatch.setattr(database, "SessionLocal", lambda: Boom())
    assert psm.resolve_protect_stream_url("cam", "low") is None


def test_start_is_idempotent_and_failed_start_is_not_started(enabled, monkeypatch):
    mgr = ProtectStreamManager()
    mgr.configure(loader=lambda cid: {}, url_provider=lambda cid, ch: None)

    async def go():
        await mgr.start()
        task = mgr._periodic_task
        assert mgr._started is True and task is not None
        await mgr.start()
        assert mgr._periodic_task is task
        await mgr.stop()

        async def boom(camera_id=None):
            raise RuntimeError("db down")

        monkeypatch.setattr(mgr, "reconcile", boom)
        with pytest.raises(RuntimeError, match="db down"):
            await mgr.start()
        assert mgr._started is False
        assert mgr._periodic_task is None
        mgr.request_reconcile("cam-1")
        assert mgr._pending is None

    asyncio.run(go())


def test_reconcile_requested_during_running_pass_is_rescheduled(enabled, monkeypatch):
    """A request that arrives while a debounced pass is in flight must run
    promptly after that pass, not wait for the 60 s periodic tick (#785 M2)."""
    monkeypatch.setattr(psm, "RECONCILE_DEBOUNCE_SECONDS", 0.01)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []
    real = ProtectStreamManager.reconcile
    pass_no = {"n": 0}

    async def slow(self, camera_id=None):
        pass_no["n"] += 1
        calls.append(camera_id)
        # Block only the first post-start reconcile so we can interleave a request.
        if pass_no["n"] == 2:
            started.set()
            await release.wait()
        return await real(self, camera_id)

    monkeypatch.setattr(ProtectStreamManager, "reconcile", slow)
    mgr = ProtectStreamManager()
    mgr.configure(loader=lambda cid: {}, url_provider=lambda cid, ch: None)

    async def go():
        await mgr.start()
        assert calls == [None]
        t0 = time.monotonic()
        mgr.request_reconcile("cam-a")
        await asyncio.wait_for(started.wait(), timeout=2)
        mgr.request_reconcile("cam-b")
        # The in-flight pass is still running; cam-b is only queued.
        assert "cam-b" not in calls
        release.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and "cam-b" not in calls:
            await asyncio.sleep(0.01)
        assert "cam-b" in calls
        assert time.monotonic() - t0 < 5  # not delayed to the 60 s periodic tick
        await mgr.stop()

    asyncio.run(go())

"""Protect RTSPS stream manager (#691 Phase 3, PR2).

Runs per-camera stream readers for UniFi Protect cameras, driven by each
camera's resolved stream configuration (``resolve_stream_config``):

* a *detector* reader on the configured ``stream_channel`` (``low`` by
  default). It tracks connection state and measured fps and, when frame
  listeners are registered, decodes ``sample_fps`` frames for them. In
  ``continuous`` mode it samples all the time; in ``motion_gated`` mode it only
  decodes while a motion gate opened by ``notify_motion`` is open. ``continuous``
  only affects this motion/detector loop; it never schedules VLM calls.
* a *ring* role on the ``high`` channel when ``ring_enabled`` resolves true. It
  fills a bounded compressed-packet :class:`PacketRingBuffer` (``ring_seconds``
  deep, capped at ``PROTECT_RING_MAX_MB``) for detection-time frame extraction.
  When the detector channel is also ``high`` one connection serves both roles.

Nothing runs unless ``PROTECT_STREAM_ENABLED`` is true; with the defaults
(``PROTECT_STREAM_ENABLED=false``, ``PROTECT_RING_ENABLED=false``) the manager
starts no thread and opens no stream. Live event/VLM processing does not use
this yet (PR3).

Readers are daemon threads (PyAV demux is blocking). Reconnects use capped
exponential backoff. Stream URLs embed a secret token, so they are never logged
or returned, and errors are reported only as short fixed codes (exception
messages from FFmpeg can contain the URL).
"""
from __future__ import annotations

import asyncio
import logging
import random
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional, Set

from app.core.decorators import singleton
from app.services.packet_ring_buffer import ExtractedFrame, PacketRingBuffer

logger = logging.getLogger(__name__)

try:
    import av  # type: ignore

    PYAV_AVAILABLE = True
except ImportError:  # pragma: no cover
    av = None  # type: ignore
    PYAV_AVAILABLE = False

# Protect camera channel ids: 0 = High, 1 = Medium, 2 = Low.
CHANNEL_INDEX: Dict[str, int] = {"high": 0, "medium": 1, "low": 2}
RING_CHANNEL = "high"
ROLE_DETECTOR = "detector"
ROLE_RING = "ring"

BACKOFF_BASE_SECONDS = 1.0
BACKOFF_MAX_SECONDS = 60.0
BACKOFF_JITTER = 0.1
STABLE_CONNECTION_SECONDS = 30.0
OPEN_TIMEOUT_SECONDS = 10.0
READ_TIMEOUT_SECONDS = 5.0
FPS_WINDOW_SECONDS = 5.0
MOTION_GATE_SECONDS = 10.0
RECONCILE_DEBOUNCE_SECONDS = 1.0
RECONCILE_INTERVAL_SECONDS = 60.0
READER_JOIN_TIMEOUT_SECONDS = READ_TIMEOUT_SECONDS + 2.0
# Re-anchor packet wall time if pts-derived time drifts this far from the clock.
MAX_CLOCK_DRIFT_SECONDS = 2.0

FrameListener = Callable[[str, Any, float], None]
UrlProvider = Callable[[str, str], Optional[str]]


class StreamUrlUnavailable(Exception):
    """No usable RTSPS URL (controller offline, channel not RTSP-enabled...)."""


class NoVideoStream(Exception):
    """The container has no video stream."""


class StreamEnded(Exception):
    """The demuxer stopped returning packets."""


def compute_backoff(
    attempt: int,
    base: float = BACKOFF_BASE_SECONDS,
    cap: float = BACKOFF_MAX_SECONDS,
    jitter: float = BACKOFF_JITTER,
    rng: Callable[[], float] = random.random,
) -> float:
    """Capped exponential backoff: ``base * 2**attempt`` up to ``cap``, plus up
    to ``jitter`` (fraction) random spread, never above ``cap``."""
    attempt = max(0, int(attempt))
    delay = min(float(cap), float(base) * (2 ** min(attempt, 30)))
    if jitter > 0:
        delay *= 1.0 + float(jitter) * rng()
    return min(float(cap), delay)


def sanitize_stream_error(exc: BaseException) -> str:
    """Short fixed code for an error. Never includes the exception message,
    which for FFmpeg/PyAV errors can contain the stream URL and its token."""
    if isinstance(exc, StreamUrlUnavailable):
        return "stream_url_unavailable"
    if isinstance(exc, NoVideoStream):
        return "no_video_stream"
    if isinstance(exc, StreamEnded):
        return "stream_ended"
    if isinstance(exc, TimeoutError) or type(exc).__name__ in {"TimeoutError", "ExitError"}:
        return "timeout"
    if PYAV_AVAILABLE:
        if isinstance(exc, getattr(av.error, "InvalidDataError", ())):
            return "invalid_data"
        if isinstance(exc, getattr(av.error, "HTTPUnauthorizedError", ())) or isinstance(
            exc, getattr(av.error, "HTTPForbiddenError", ())
        ):
            return "unauthorized"
    if isinstance(exc, ConnectionError):
        return "connection_error"
    if isinstance(exc, OSError):
        return "io_error"
    return f"error:{type(exc).__name__}"


# ---------------------------------------------------------------------------
# URL resolution
# ---------------------------------------------------------------------------

def _find_channel(protect_camera: Any, channel: str) -> Any:
    idx = CHANNEL_INDEX[channel]
    channels = list(getattr(protect_camera, "channels", None) or [])
    for ch in channels:
        if getattr(ch, "id", None) == idx:
            return ch
    if idx < len(channels):
        return channels[idx]
    return None


def build_protect_rtsps_url(protect_camera: Any, channel: str, host: Optional[str]) -> Optional[str]:
    """RTSPS URL for one channel of a uiprotect camera object, or None if the
    channel does not exist or is not RTSP-enabled. Protect authenticates the
    stream with the channel alias token, so no account credentials are used."""
    if channel not in CHANNEL_INDEX or protect_camera is None:
        return None
    ch = _find_channel(protect_camera, channel)
    if ch is None or not getattr(ch, "is_rtsp_enabled", False):
        return None
    url = getattr(ch, "rtsps_url", None)
    if isinstance(url, str) and url.startswith("rtsps://"):
        return url
    alias = getattr(ch, "rtsp_alias", None)
    if not alias or not host:
        return None
    return f"rtsps://{host}:7441/{alias}?enableSrtp"


def resolve_protect_stream_url(camera_id: str, channel: str) -> Optional[str]:
    """Default URL provider: look the camera up in the DB and its Protect
    controller's bootstrap. Returns None when anything is missing."""
    from app.core.database import SessionLocal
    from app.models.camera import Camera
    from app.models.protect_controller import ProtectController
    from app.services.protect_service import get_protect_service

    db = SessionLocal()
    try:
        camera = db.query(Camera).filter(Camera.id == camera_id).first()
        if camera is None or camera.source_type != "protect":
            return None
        if not camera.protect_controller_id or not camera.protect_camera_id:
            return None
        controller = db.query(ProtectController).filter(
            ProtectController.id == camera.protect_controller_id
        ).first()
        host = getattr(controller, "host", None) if controller else None
        protect_camera_id = str(camera.protect_camera_id)
        controller_id = str(camera.protect_controller_id)
    except Exception as exc:  # noqa: BLE001 - reported as url unavailable
        logger.warning("Protect stream URL lookup failed (%s)", type(exc).__name__)
        return None
    finally:
        db.close()

    client = get_protect_service()._connections.get(controller_id)
    bootstrap = getattr(client, "bootstrap", None) if client else None
    cameras = getattr(bootstrap, "cameras", None) if bootstrap else None
    if not cameras:
        return None
    protect_camera = cameras.get(protect_camera_id) if hasattr(cameras, "get") else None
    return build_protect_rtsps_url(protect_camera, channel, host)


def _default_opener(url: str) -> Any:
    return av.open(
        url,
        options={"rtsp_transport": "tcp"},
        timeout=(OPEN_TIMEOUT_SECONDS, READ_TIMEOUT_SECONDS),
    )


# ---------------------------------------------------------------------------
# Reader
# ---------------------------------------------------------------------------

@dataclass
class ReaderSettings:
    sample_fps: float = 1.0
    mode: str = "motion_gated"


class StreamReader:
    """One RTSPS connection for one camera channel, on a daemon thread."""

    def __init__(
        self,
        camera_id: str,
        channel: str,
        roles: Set[str],
        *,
        url_provider: UrlProvider,
        ring: Optional[PacketRingBuffer] = None,
        settings: Optional[ReaderSettings] = None,
        opener: Optional[Callable[[str], Any]] = None,
        listeners: Optional[Callable[[], List[FrameListener]]] = None,
        gate_until: Optional[Callable[[], float]] = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        backoff: Callable[[int], float] = compute_backoff,
    ) -> None:
        self.camera_id = camera_id
        self.channel = channel
        self.roles = set(roles)
        self.ring = ring
        self.settings = settings or ReaderSettings()
        self._url_provider = url_provider
        self._opener = opener or _default_opener
        self._listeners = listeners or (lambda: [])
        self._gate_until = gate_until or (lambda: 0.0)
        self._clock = clock
        self._monotonic = monotonic
        self._backoff = backoff
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        # status
        self.connected = False
        self.reconnect_count = 0
        self.last_error: Optional[str] = None
        self.last_error_at: Optional[float] = None
        self.packets_received = 0
        self._arrivals: Deque[float] = deque()
        # timing
        self._anchor_wall: Optional[float] = None
        self._anchor_pts: Optional[float] = None
        # detector sampling
        self._decoder: Any = None
        self._decoder_primed = False
        self._last_sample_wall = 0.0

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name=f"protect-stream-{self.camera_id[:8]}-{self.channel}", daemon=True
        )
        self._thread.start()

    def request_stop(self) -> None:
        self._stop.set()

    def join(self, timeout: float = READER_JOIN_TIMEOUT_SECONDS) -> bool:
        t = self._thread
        if t is None:
            return True
        t.join(timeout)
        return not t.is_alive()

    @property
    def alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    # -- metrics ------------------------------------------------------------

    @property
    def measured_fps(self) -> float:
        with self._lock:
            if not self.connected or len(self._arrivals) < 2:
                return 0.0
            span = self._arrivals[-1] - self._arrivals[0]
            if span <= 0:
                return 0.0
            return round((len(self._arrivals) - 1) / span, 2)

    def _record_error(self, code: str) -> None:
        self.last_error = code
        self.last_error_at = self._clock()

    # -- main loop ------------------------------------------------------------

    def _run(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            connected_at: Optional[float] = None
            container = None
            try:
                url = self._url_provider(self.camera_id, self.channel)
                if not url:
                    raise StreamUrlUnavailable()
                container = self._opener(url)
                url = None  # do not keep the secret around longer than needed
                video = next((s for s in container.streams if getattr(s, "type", None) == "video"), None)
                if video is None:
                    raise NoVideoStream()
                self._on_connected(video)
                connected_at = self._monotonic()
                logger.info(
                    "Protect stream connected",
                    extra={"event_type": "protect_stream_connected", "camera_id": self.camera_id,
                           "channel": self.channel, "roles": sorted(self.roles)},
                )
                for packet in container.demux(video):
                    if self._stop.is_set():
                        break
                    self.handle_packet(packet, getattr(video, "time_base", None))
                    if attempt and self._monotonic() - connected_at >= STABLE_CONNECTION_SECONDS:
                        attempt = 0
                if not self._stop.is_set():
                    raise StreamEnded()
            except Exception as exc:  # noqa: BLE001 - every failure means reconnect
                code = sanitize_stream_error(exc)
                self._record_error(code)
                logger.warning(
                    "Protect stream reader error",
                    extra={"event_type": "protect_stream_error", "camera_id": self.camera_id,
                           "channel": self.channel, "error": code},
                )
            finally:
                self._on_disconnected()
                if container is not None:
                    try:
                        container.close()
                    except Exception:  # noqa: BLE001
                        pass
            if self._stop.is_set():
                break
            if connected_at is not None and self._monotonic() - connected_at >= STABLE_CONNECTION_SECONDS:
                attempt = 0
            delay = self._backoff(attempt)
            attempt += 1
            self.reconnect_count += 1
            self._stop.wait(delay)
        logger.info(
            "Protect stream reader stopped",
            extra={"event_type": "protect_stream_stopped", "camera_id": self.camera_id, "channel": self.channel},
        )

    def _on_connected(self, video: Any) -> None:
        with self._lock:
            self.connected = True
            self._arrivals.clear()
        self._anchor_wall = self._anchor_pts = None
        self._reset_decoder()
        ctx = getattr(video, "codec_context", None)
        if self.ring is not None and ROLE_RING in self.roles:
            # Always mark a discontinuity, even when the codec is unchanged:
            # mid-GOP packets from the new session must not attach to the
            # previous GOP, and PTS often restarts at 0 after a reconnect.
            self.ring.mark_discontinuity()
            if ctx is not None:
                self.ring.set_codec(
                    getattr(ctx, "name", None) or getattr(getattr(video, "codec", None), "name", "h264"),
                    getattr(ctx, "extradata", None),
                    getattr(video, "time_base", None),
                )

    def _on_disconnected(self) -> None:
        with self._lock:
            self.connected = False
            self._arrivals.clear()
        self._reset_decoder()

    # -- packets --------------------------------------------------------------

    def _wall_time(self, pts: Optional[int], time_base: Any, now: float) -> float:
        if pts is None or time_base is None:
            return now
        pts_sec = float(pts * time_base)
        if self._anchor_wall is None or self._anchor_pts is None:
            self._anchor_wall, self._anchor_pts = now, pts_sec
            return now
        wall = self._anchor_wall + (pts_sec - self._anchor_pts)
        if abs(wall - now) > MAX_CLOCK_DRIFT_SECONDS:
            self._anchor_wall, self._anchor_pts = now, pts_sec
            return now
        return wall

    def handle_packet(self, packet: Any, time_base: Any = None) -> None:
        """Process one demuxed video packet (public for tests)."""
        size = getattr(packet, "size", None)
        if size is None:
            try:
                size = len(bytes(packet))
            except Exception:  # noqa: BLE001
                size = 0
        if not size:
            return  # flush/empty packets carry no data
        now = self._clock()
        mono = self._monotonic()
        with self._lock:
            self.packets_received += 1
            self._arrivals.append(mono)
            while self._arrivals and mono - self._arrivals[0] > FPS_WINDOW_SECONDS:
                self._arrivals.popleft()
        tb = time_base if time_base is not None else getattr(packet, "time_base", None)
        wall = self._wall_time(getattr(packet, "pts", None), tb, now)
        is_key = bool(getattr(packet, "is_keyframe", False))
        if self.ring is not None and ROLE_RING in self.roles:
            self.ring.append(bytes(packet), pts=packet.pts, dts=packet.dts, is_keyframe=is_key, wall_ts=wall)
        if ROLE_DETECTOR in self.roles:
            self._maybe_sample(packet, is_key, wall, now)

    def sampling_active(self, now: Optional[float] = None) -> bool:
        """Whether the detector loop should decode right now."""
        if ROLE_DETECTOR not in self.roles or not self._listeners():
            return False  # nobody consumes frames: skip decoding entirely
        if self.settings.mode == "continuous":
            return True
        now = self._clock() if now is None else now
        return now < self._gate_until()

    def _reset_decoder(self) -> None:
        self._decoder = None
        self._decoder_primed = False

    def _maybe_sample(self, packet: Any, is_key: bool, wall: float, now: float) -> None:
        if not self.sampling_active(now):
            if self._decoder is not None:
                self._reset_decoder()
            return
        if not self._decoder_primed:
            if not is_key:
                return  # start decoding on a keyframe
            try:
                stream = getattr(packet, "stream", None)
                ctx = getattr(stream, "codec_context", None)
                self._decoder = av.CodecContext.create(ctx.name, "r")
                if getattr(ctx, "extradata", None):
                    self._decoder.extradata = ctx.extradata
                self._decoder_primed = True
            except Exception as exc:  # noqa: BLE001
                self._record_error(f"decoder:{type(exc).__name__}")
                return
        try:
            frames = self._decoder.decode(packet)
        except Exception as exc:  # noqa: BLE001
            self._record_error("decode_error")
            logger.debug("detector decode failed (%s)", type(exc).__name__)
            self._reset_decoder()
            return
        interval = 1.0 / max(0.1, float(self.settings.sample_fps))
        for frame in frames:
            if wall - self._last_sample_wall < interval:
                continue
            self._last_sample_wall = wall
            try:
                image = frame.to_ndarray(format="rgb24")
            except Exception:  # noqa: BLE001
                continue
            for listener in list(self._listeners()):
                try:
                    listener(self.camera_id, image, wall)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("stream frame listener failed (%s)", type(exc).__name__)


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------

@dataclass
class CameraStreamLiveStatus:
    """Live, URL-free status for one camera."""

    active: bool = False
    connected: bool = False
    channel: Optional[str] = None
    measured_fps: float = 0.0
    ring_active: bool = False
    ring_channel: Optional[str] = None
    ring_depth_seconds: float = 0.0
    ring_bytes: int = 0
    reconnect_count: int = 0
    last_error: Optional[str] = None


@dataclass
class _CameraState:
    camera_id: str
    readers: Dict[str, StreamReader] = field(default_factory=dict)  # channel -> reader
    ring: Optional[PacketRingBuffer] = None
    detector_channel: Optional[str] = None
    ring_enabled: bool = False
    vlm_frames: int = 1
    vlm_window_seconds: float = 1.0
    frame_max_side: int = 1280
    gate_until: float = 0.0


@dataclass
class DesiredCameraStream:
    """What should run for one camera after resolving its config."""

    camera_id: str
    detector_channel: str
    sample_fps: float
    mode: str
    ring_enabled: bool
    ring_seconds: int
    vlm_frames: int
    vlm_window_seconds: float
    frame_max_side: int

    def channel_roles(self) -> Dict[str, Set[str]]:
        roles: Dict[str, Set[str]] = {self.detector_channel: {ROLE_DETECTOR}}
        if self.ring_enabled:
            roles.setdefault(RING_CHANNEL, set()).add(ROLE_RING)
        return roles


def desired_stream_for(camera: Any, effective: Any) -> Optional[DesiredCameraStream]:
    """Desired readers for a camera, or None when nothing should run."""
    if not getattr(effective, "enabled", False):
        return None
    if getattr(camera, "source_type", None) != "protect" or not getattr(camera, "is_enabled", False):
        return None
    if not getattr(camera, "protect_controller_id", None) or not getattr(camera, "protect_camera_id", None):
        return None
    return DesiredCameraStream(
        camera_id=str(camera.id),
        detector_channel=effective.stream_channel,
        sample_fps=float(effective.sample_fps),
        mode=effective.mode,
        ring_enabled=bool(effective.ring_enabled),
        ring_seconds=int(effective.ring_seconds),
        vlm_frames=int(effective.vlm_frames),
        vlm_window_seconds=float(effective.vlm_window_seconds),
        frame_max_side=int(effective.frame_max_side),
    )


def _load_desired(camera_id: Optional[str]) -> Dict[str, Optional[DesiredCameraStream]]:
    """Read cameras and resolve their config (blocking DB access)."""
    from app.core.database import SessionLocal
    from app.models.camera import Camera
    from app.services.settings_service import SettingsService
    from app.services.stream_config import resolve_stream_config

    db = SessionLocal()
    try:
        overrides = SettingsService(db).get_stream_config_overrides()
        query = db.query(Camera)
        if camera_id is not None:
            query = query.filter(Camera.id == camera_id)
        else:
            query = query.filter(Camera.source_type == "protect")
        out: Dict[str, Optional[DesiredCameraStream]] = {}
        for camera in query.all():
            effective = resolve_stream_config(camera, system_overrides=overrides)
            out[str(camera.id)] = desired_stream_for(camera, effective)
        if camera_id is not None and camera_id not in out:
            out[camera_id] = None  # deleted camera
        return out
    finally:
        db.close()


def _settings() -> Any:
    from app.core.config import settings

    return settings


@singleton
class ProtectStreamManager:
    """Owns the per-camera Protect stream readers and rings."""

    def __init__(self) -> None:
        self._cameras: Dict[str, _CameraState] = {}
        self._lock = threading.RLock()
        self._listeners: List[FrameListener] = []
        self._url_provider: UrlProvider = resolve_protect_stream_url
        self._opener: Optional[Callable[[str], Any]] = None
        self._loader: Callable[[Optional[str]], Dict[str, Optional[DesiredCameraStream]]] = _load_desired
        self._started = False
        self._periodic_task: Optional[asyncio.Task] = None
        self._pending: Optional[asyncio.Task] = None
        self._pending_ids: Optional[Set[str]] = set()  # None = all cameras

    # -- configuration hooks (tests / future wiring) -------------------------

    def configure(
        self,
        *,
        url_provider: Optional[UrlProvider] = None,
        opener: Optional[Callable[[str], Any]] = None,
        loader: Optional[Callable[[Optional[str]], Dict[str, Optional[DesiredCameraStream]]]] = None,
    ) -> None:
        if url_provider is not None:
            self._url_provider = url_provider
        if opener is not None:
            self._opener = opener
        if loader is not None:
            self._loader = loader

    def add_frame_listener(self, listener: FrameListener) -> None:
        """Register a consumer for sampled detector frames (called on reader
        threads with ``(camera_id, rgb_ndarray, wall_ts)``)."""
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def remove_frame_listener(self, listener: FrameListener) -> None:
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def _get_listeners(self) -> List[FrameListener]:
        return list(self._listeners)

    @staticmethod
    def enabled() -> bool:
        return bool(getattr(_settings(), "PROTECT_STREAM_ENABLED", False))

    # -- lifecycle ------------------------------------------------------------

    async def start(self) -> None:
        """Start readers for every eligible camera. No-op when disabled
        or already started. ``_started`` is set only after the initial
        reconcile succeeds, so a failed start does not accept reconcile
        requests or leave a periodic task unscheduled."""
        if not self.enabled():
            logger.info(
                "Protect stream manager disabled (PROTECT_STREAM_ENABLED=false)",
                extra={"event_type": "protect_stream_manager_disabled"},
            )
            return
        if self._started:
            return
        await self.reconcile()
        self._periodic_task = asyncio.create_task(self._periodic_reconcile())
        self._started = True
        logger.info(
            "Protect stream manager started",
            extra={"event_type": "protect_stream_manager_started", "camera_count": len(self._cameras)},
        )

    async def stop(self) -> None:
        """Stop every reader and drop the rings."""
        self._started = False
        for task in (self._periodic_task, self._pending):
            if task is not None and not task.done():
                task.cancel()
        self._periodic_task = self._pending = None
        with self._lock:
            states = list(self._cameras.values())
            self._cameras.clear()
        readers = [r for s in states for r in s.readers.values()]
        for r in readers:
            r.request_stop()
        if readers:
            await asyncio.to_thread(self._join_all, readers)

    def cleanup(self) -> None:
        """Synchronous stop (singleton reset in tests)."""
        self._started = False
        for task in (self._periodic_task, self._pending):
            if task is not None and not task.done():
                task.cancel()
        with self._lock:
            states = list(self._cameras.values())
            self._cameras.clear()
        for s in states:
            for r in s.readers.values():
                r.request_stop()

    @staticmethod
    def _join_all(readers: List[StreamReader]) -> None:
        for r in readers:
            r.join()

    async def _periodic_reconcile(self) -> None:
        try:
            while self._started:
                await asyncio.sleep(RECONCILE_INTERVAL_SECONDS)
                try:
                    await self.reconcile()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Protect stream reconcile failed (%s)", type(exc).__name__)
        except asyncio.CancelledError:
            pass

    # -- reconcile --------------------------------------------------------------

    def request_reconcile(self, camera_id: Optional[str] = None) -> None:
        """Debounced reconcile after a config change. ``camera_id=None`` means
        all cameras. No-op (no task, no DB read) while the manager is disabled
        or not started, so API calls never start streams by themselves."""
        if not self.enabled() or not self._started:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if camera_id is None:
            self._pending_ids = None
        elif self._pending_ids is not None:
            self._pending_ids.add(str(camera_id))
        if self._pending is None or self._pending.done():
            self._pending = loop.create_task(self._debounced_reconcile())

    async def _debounced_reconcile(self) -> None:
        """Run pending reconciles, then immediately follow up if more
        requests arrived while a pass was already in flight (so a change
        is not delayed until the 60 s periodic tick)."""
        try:
            while self._started:
                await asyncio.sleep(RECONCILE_DEBOUNCE_SECONDS)
                ids, self._pending_ids = self._pending_ids, set()
                try:
                    if ids is None:
                        await self.reconcile()
                    else:
                        for cid in sorted(ids):
                            await self.reconcile(cid)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Protect stream reconcile failed (%s)", type(exc).__name__)
                # More work arrived during the pass: debounce once more and go again.
                if self._pending_ids is None or self._pending_ids:
                    continue
                break
        except asyncio.CancelledError:
            pass

    async def reconcile(self, camera_id: Optional[str] = None) -> None:
        """Bring readers in line with the resolved config for one camera (or
        all Protect cameras). Only that camera's readers are touched."""
        if not self.enabled():
            await self.stop()
            return
        desired = await asyncio.to_thread(self._loader, camera_id)
        to_join: List[StreamReader] = []
        with self._lock:
            if camera_id is None:
                for cid in list(self._cameras):
                    if cid not in desired:
                        desired[cid] = None
            for cid, want in desired.items():
                to_join.extend(self._apply_locked(cid, want))
        if to_join:
            await asyncio.to_thread(self._join_all, to_join)

    def _apply_locked(self, camera_id: str, want: Optional[DesiredCameraStream]) -> List[StreamReader]:
        """Apply one camera's desired state; returns readers being stopped."""
        state = self._cameras.get(camera_id)
        stopped: List[StreamReader] = []
        if want is None:
            if state is not None:
                for r in state.readers.values():
                    r.request_stop()
                    stopped.append(r)
                del self._cameras[camera_id]
            return stopped

        if state is None:
            state = _CameraState(camera_id=camera_id)
            self._cameras[camera_id] = state
        max_bytes = int(getattr(_settings(), "PROTECT_RING_MAX_MB", 48)) * 1024 * 1024
        if want.ring_enabled:
            if state.ring is None:
                state.ring = PacketRingBuffer(max_seconds=want.ring_seconds, max_bytes=max_bytes)
            else:
                state.ring.configure(max_seconds=want.ring_seconds, max_bytes=max_bytes)
        else:
            state.ring = None
        state.detector_channel = want.detector_channel
        state.ring_enabled = want.ring_enabled
        state.vlm_frames = want.vlm_frames
        state.vlm_window_seconds = want.vlm_window_seconds
        state.frame_max_side = want.frame_max_side

        wanted = want.channel_roles()
        for channel, reader in list(state.readers.items()):
            if wanted.get(channel) != reader.roles:
                reader.request_stop()
                stopped.append(reader)
                del state.readers[channel]
        for channel, roles in wanted.items():
            reader = state.readers.get(channel)
            settings = ReaderSettings(sample_fps=want.sample_fps, mode=want.mode)
            if reader is None:
                reader = StreamReader(
                    camera_id,
                    channel,
                    roles,
                    url_provider=self._url_provider,
                    ring=state.ring if ROLE_RING in roles else None,
                    settings=settings,
                    opener=self._opener,
                    listeners=self._get_listeners,
                    gate_until=lambda s=state: s.gate_until,
                )
                state.readers[channel] = reader
                reader.start()
            else:
                reader.settings = settings  # sample_fps / mode apply live
                if ROLE_RING in roles:
                    reader.ring = state.ring
        return stopped

    # -- motion gate ------------------------------------------------------------

    def notify_motion(self, camera_id: str, seconds: float = MOTION_GATE_SECONDS) -> None:
        """Open the motion gate for a camera (motion_gated detector sampling)."""
        with self._lock:
            state = self._cameras.get(str(camera_id))
            if state is not None:
                state.gate_until = max(state.gate_until, time.time() + max(0.0, float(seconds)))

    # -- status / extraction ------------------------------------------------------

    def is_active(self, camera_id: str) -> bool:
        with self._lock:
            return str(camera_id) in self._cameras

    def get_status(self, camera_id: str) -> CameraStreamLiveStatus:
        with self._lock:
            state = self._cameras.get(str(camera_id))
            if state is None or not state.readers:
                return CameraStreamLiveStatus()
            readers = list(state.readers.values())
            detector = state.readers.get(state.detector_channel) if state.detector_channel else None
            ring = state.ring
        errors = [(r.last_error_at or 0.0, r.last_error) for r in readers if r.last_error]
        ring_reader = next((r for r in readers if ROLE_RING in r.roles), None)
        return CameraStreamLiveStatus(
            active=True,
            connected=bool(detector and detector.connected),
            channel=detector.channel if detector else None,
            measured_fps=detector.measured_fps if detector else 0.0,
            ring_active=ring is not None and ring_reader is not None,
            ring_channel=RING_CHANNEL if ring is not None and ring_reader is not None else None,
            ring_depth_seconds=round(ring.depth_seconds, 2) if ring is not None else 0.0,
            ring_bytes=ring.total_bytes if ring is not None else 0,
            reconnect_count=sum(r.reconnect_count for r in readers),
            last_error=max(errors)[1] if errors else None,
        )

    def get_ring(self, camera_id: str) -> Optional[PacketRingBuffer]:
        with self._lock:
            state = self._cameras.get(str(camera_id))
            return state.ring if state else None

    async def extract_frames(
        self,
        camera_id: str,
        timestamp: Optional[float] = None,
        num_frames: Optional[int] = None,
        window_seconds: Optional[float] = None,
        max_side: Optional[int] = None,
    ) -> List[ExtractedFrame]:
        """Frames from a camera's ring (decoded on a worker thread). Defaults
        come from the camera's resolved config. Empty when the ring is off,
        empty, or the window is out of range."""
        with self._lock:
            state = self._cameras.get(str(camera_id))
            ring = state.ring if state else None
            if state is None or ring is None:
                return []
            n = state.vlm_frames if num_frames is None else num_frames
            w = state.vlm_window_seconds if window_seconds is None else window_seconds
            side = state.frame_max_side if max_side is None else max_side
        max_frames = int(getattr(_settings(), "LOCAL_VLM_MAX_FRAMES", 8))
        return await asyncio.to_thread(
            ring.extract_frames, timestamp, n, w, side, max_frames=max_frames
        )


def get_protect_stream_manager() -> ProtectStreamManager:
    return ProtectStreamManager()

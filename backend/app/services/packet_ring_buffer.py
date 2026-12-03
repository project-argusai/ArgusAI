"""Bounded compressed-packet ring buffer for one camera (#691 Phase 3, PR2).

The ring keeps the most recent ``max_seconds`` of *compressed* video packets
(H.264/H.265 as delivered by the camera), grouped into GOPs that each start at
a keyframe. Nothing is decoded while packets are stored, so the steady-state
cost is a ``bytes`` copy per packet and the memory use is roughly
``bitrate x seconds``.

Two limits apply:

* time: whole GOPs are dropped from the old end once the next GOP still covers
  ``newest - max_seconds``, so any retained moment stays decodable from its
  keyframe;
* memory (hard cap): whole GOPs are dropped from the old end while the ring is
  over ``max_bytes``. If a single GOP grows past the cap on its own, the ring is
  emptied and waits for the next keyframe, so the cap is never exceeded.

``extract_frames`` decodes only the keyframe-anchored run of packets that covers
the requested window, keeps at most ``num_frames`` decoded frames (resized so
the long side is ``<= max_side``) and returns them as RGB arrays.

Timestamps are wall-clock seconds (``time.time()`` scale) supplied by the
reader for each packet; the ring itself never reads the clock.
"""
from __future__ import annotations

import io
import logging
import threading
from collections import deque
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Deque, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

try:  # PyAV is a hard dependency (requirements.txt) but keep imports lazy-safe.
    import av  # type: ignore

    PYAV_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised only without PyAV installed
    av = None  # type: ignore
    PYAV_AVAILABLE = False

DEFAULT_MAX_SECONDS = 10.0
DEFAULT_MAX_BYTES = 48 * 1024 * 1024
DEFAULT_MAX_SIDE = 1280
DEFAULT_MAX_FRAMES = 8


@dataclass(frozen=True)
class RingPacket:
    """One stored compressed packet."""

    data: bytes
    pts: Optional[int]
    dts: Optional[int]
    is_keyframe: bool
    wall_ts: float
    generation: int = 0  # increments on each stream discontinuity

    @property
    def size(self) -> int:
        return len(self.data)


@dataclass
class _Gop:
    packets: List[RingPacket] = field(default_factory=list)
    nbytes: int = 0

    @property
    def start_ts(self) -> float:
        return self.packets[0].wall_ts

    @property
    def end_ts(self) -> float:
        return self.packets[-1].wall_ts


@dataclass(frozen=True)
class CodecInfo:
    """What a decoder needs to decode the stored packets."""

    name: str
    extradata: Optional[bytes]
    time_base: Optional[Fraction]


@dataclass
class ExtractedFrame:
    """A decoded frame. ``image`` is an RGB ``uint8`` array (H x W x 3)."""

    timestamp: float
    width: int
    height: int
    image: Any

    def to_jpeg(self, quality: int = 85) -> bytes:
        from PIL import Image

        buf = io.BytesIO()
        Image.fromarray(self.image).save(buf, format="JPEG", quality=int(quality))
        return buf.getvalue()


def scaled_size(width: int, height: int, max_side: int) -> Tuple[int, int]:
    """Size with the long side ``<= max_side`` (aspect kept, even dimensions,
    never upscaled). ``max_side`` must be at least 2."""
    width, height, max_side = int(width), int(height), int(max_side)
    if max_side < 2:
        raise ValueError("max_side must be >= 2")
    long_side = max(width, height)
    if long_side <= max_side:
        return width, height
    scale = max_side / float(long_side)
    new_w = max(2, int(width * scale) // 2 * 2)
    new_h = max(2, int(height * scale) // 2 * 2)
    return min(new_w, max_side), min(new_h, max_side)


def evenly_spaced(items: Sequence[Any], count: int) -> List[Any]:
    """Pick ``count`` items evenly spaced across ``items`` (first and last
    included), keeping order and never repeating an item."""
    n = len(items)
    if count <= 0 or n == 0:
        return []
    if count >= n:
        return list(items)
    if count == 1:
        return [items[n // 2]]
    idx = sorted({round(i * (n - 1) / (count - 1)) for i in range(count)})
    return [items[i] for i in idx]


class PacketRingBuffer:
    """Thread-safe GOP-aligned ring of compressed packets for one camera."""

    def __init__(
        self,
        max_seconds: float = DEFAULT_MAX_SECONDS,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> None:
        if max_seconds <= 0:
            raise ValueError("max_seconds must be positive")
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        self._lock = threading.Lock()
        self._max_seconds = float(max_seconds)
        self._max_bytes = int(max_bytes)
        self._gops: Deque[_Gop] = deque()
        self._total_bytes = 0
        self._codec: Optional[CodecInfo] = None
        self._overflow_count = 0
        self._dropped_packets = 0
        self._generation = 0
        self._awaiting_keyframe = False

    # -- configuration ----------------------------------------------------

    def configure(self, max_seconds: Optional[float] = None, max_bytes: Optional[int] = None) -> None:
        """Change the limits in place (a shrink prunes immediately)."""
        with self._lock:
            if max_seconds is not None:
                if max_seconds <= 0:
                    raise ValueError("max_seconds must be positive")
                self._max_seconds = float(max_seconds)
            if max_bytes is not None:
                if max_bytes <= 0:
                    raise ValueError("max_bytes must be positive")
                self._max_bytes = int(max_bytes)
            self._prune_locked()

    def set_codec(self, name: str, extradata: Optional[bytes] = None, time_base: Optional[Fraction] = None) -> None:
        """Record the stream's codec. A different codec empties the ring so
        packets from two encoders are never decoded together."""
        info = CodecInfo(name=str(name), extradata=bytes(extradata) if extradata else None, time_base=time_base)
        with self._lock:
            if self._codec is not None and self._codec != info:
                self._clear_locked()
            self._codec = info

    def mark_discontinuity(self) -> None:
        """A stream reconnect (or any break in the packet sequence).

        Inter frames that arrive after this call are dropped until the next
        keyframe starts a fresh GOP, and packets from the new session are
        tagged with a new generation so extraction never merges or collides
        PTS values with the previous session (Protect PTS often restarts at 0).
        """
        with self._lock:
            self._generation += 1
            self._awaiting_keyframe = True

    def clear(self) -> None:
        with self._lock:
            self._clear_locked()

    # -- write path -------------------------------------------------------

    def append(
        self,
        data: bytes,
        *,
        pts: Optional[int],
        dts: Optional[int],
        is_keyframe: bool,
        wall_ts: float,
    ) -> bool:
        """Store one packet. Returns False when it was dropped (no keyframe
        yet, empty, or it would break the memory cap)."""
        size = len(data)
        if size == 0:
            return False
        with self._lock:
            if self._gops:
                # Keep stored wall time monotonic even if the reader re-anchors.
                wall_ts = max(float(wall_ts), self._gops[-1].end_ts)
            packet = RingPacket(
                bytes(data), pts, dts, bool(is_keyframe), float(wall_ts), self._generation
            )
            if size > self._max_bytes:
                self._overflow_locked()
                return False
            if packet.is_keyframe:
                self._awaiting_keyframe = False
                self._gops.append(_Gop())
            elif self._awaiting_keyframe or not self._gops:
                self._dropped_packets += 1
                return False  # wait for a keyframe; inter frames alone are undecodable
            gop = self._gops[-1]
            gop.packets.append(packet)
            gop.nbytes += size
            self._total_bytes += size
            if len(self._gops) == 1 and self._total_bytes > self._max_bytes:
                # One GOP alone is over the cap: drop it and wait for a keyframe.
                self._overflow_locked()
                return False
            self._prune_locked()
            return True

    def _overflow_locked(self) -> None:
        self._overflow_count += 1
        self._clear_locked()

    def _clear_locked(self) -> None:
        self._gops.clear()
        self._total_bytes = 0

    def _prune_locked(self) -> None:
        if not self._gops:
            return
        newest = self._gops[-1].end_ts
        cutoff = newest - self._max_seconds
        # Time: drop the oldest GOP while the next one still starts at/before
        # the cutoff, so [newest - max_seconds, newest] stays decodable.
        while len(self._gops) >= 2 and self._gops[1].start_ts <= cutoff:
            self._drop_oldest_locked()
        # Memory (hard cap): drop whole GOPs from the old end.
        while len(self._gops) >= 2 and self._total_bytes > self._max_bytes:
            self._drop_oldest_locked()
        if self._total_bytes > self._max_bytes:
            self._overflow_locked()

    def _drop_oldest_locked(self) -> None:
        gop = self._gops.popleft()
        self._total_bytes -= gop.nbytes

    # -- metrics ------------------------------------------------------------

    @property
    def max_seconds(self) -> float:
        return self._max_seconds

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes

    @property
    def depth_seconds(self) -> float:
        with self._lock:
            if not self._gops:
                return 0.0
            return max(0.0, self._gops[-1].end_ts - self._gops[0].start_ts)

    @property
    def gop_count(self) -> int:
        with self._lock:
            return len(self._gops)

    @property
    def packet_count(self) -> int:
        with self._lock:
            return sum(len(g.packets) for g in self._gops)

    @property
    def overflow_count(self) -> int:
        return self._overflow_count

    @property
    def codec(self) -> Optional[CodecInfo]:
        return self._codec

    def time_range(self) -> Optional[Tuple[float, float]]:
        with self._lock:
            if not self._gops:
                return None
            return self._gops[0].start_ts, self._gops[-1].end_ts

    # -- read path ----------------------------------------------------------

    def window_bounds(
        self, timestamp: Optional[float], window_seconds: float
    ) -> Optional[Tuple[float, float, float]]:
        """``(start, end, centre)`` of the requested window, or None when the
        ring is empty or the window does not overlap what is retained.

        With ``timestamp`` the window is centred on it; without, it is the
        latest ``window_seconds`` and the centre is the newest packet."""
        rng = self.time_range()
        if rng is None:
            return None
        oldest, newest = rng
        window = max(0.0, float(window_seconds))
        if timestamp is None:
            start, end, centre = newest - window, newest, newest
        else:
            t = float(timestamp)
            start, end, centre = t - window / 2.0, t + window / 2.0, t
        if end < oldest or start > newest:
            return None
        return start, end, centre

    def packets_for_window(self, start: float, end: float) -> Tuple[Optional[CodecInfo], List[RingPacket]]:
        """Keyframe-anchored run of packets covering ``[start, end]``: from the
        start of the GOP that contains ``start`` up to the first packet after
        ``end`` (one packet of slack for decoder delay)."""
        with self._lock:
            if not self._gops:
                return self._codec, []
            gops = list(self._gops)
            first = 0
            for i, gop in enumerate(gops):
                if gop.start_ts <= start:
                    first = i
                else:
                    break
            out: List[RingPacket] = []
            done = False
            for gop in gops[first:]:
                for pkt in gop.packets:
                    out.append(pkt)
                    if pkt.wall_ts > end:
                        done = True
                        break
                if done:
                    break
            return self._codec, out

    def extract_frames(
        self,
        timestamp: Optional[float] = None,
        num_frames: int = 1,
        window_seconds: float = 1.0,
        max_side: int = DEFAULT_MAX_SIDE,
        *,
        max_frames: int = DEFAULT_MAX_FRAMES,
    ) -> List[ExtractedFrame]:
        """Decode up to ``num_frames`` evenly spaced frames from the window.

        Args:
            timestamp: wall-clock seconds to centre the window on; ``None``
                means the latest ``window_seconds``.
            num_frames: frames wanted (clamped to 1..``max_frames``).
            window_seconds: width of the window.
            max_side: long side of each returned frame (never upscaled).
            max_frames: hard cap (``LOCAL_VLM_MAX_FRAMES``).

        Returns an empty list when the ring is empty, the window is out of
        range, or nothing could be decoded. Blocking (decodes on the calling
        thread); call it from a worker thread in async code.
        """
        if not PYAV_AVAILABLE:
            return []
        if int(max_side) < 2:
            return []
        count = max(1, min(int(num_frames), max(1, int(max_frames))))
        bounds = self.window_bounds(timestamp, window_seconds)
        if bounds is None:
            return []
        start, end, centre = bounds
        codec, packets = self.packets_for_window(start, end)
        if codec is None or not packets:
            return []

        in_window = [p for p in packets if start <= p.wall_ts <= end]
        if not in_window:
            in_window = [min(packets, key=lambda p: abs(p.wall_ts - centre))]
        if count == 1:
            targets = [min(in_window, key=lambda p: abs(p.wall_ts - centre))]
        else:
            targets = evenly_spaced(in_window, count)
        return _decode_targets(codec, packets, targets, max_side)


def _decode_targets(
    codec: CodecInfo,
    packets: Sequence[RingPacket],
    targets: Sequence[RingPacket],
    max_side: int,
) -> List[ExtractedFrame]:
    """Decode ``packets`` in order, keeping only the frames for ``targets``.

    Only the selected frames are converted to RGB, so peak memory is bounded by
    ``len(targets)`` frames at ``max_side`` plus the decoder's own buffers.
    Packets from different stream generations are decoded independently.
    """
    # Decode each stream generation on its own decoder so a reconnect that
    # restarts PTS at 0 cannot collide with packets from the previous session,
    # and so decoder state never carries across a discontinuity.
    groups: List[List[RingPacket]] = []
    for pkt in packets:
        if not groups or groups[-1][-1].generation != pkt.generation:
            groups.append([])
        groups[-1].append(pkt)

    target_ids = {id(p) for p in targets}
    results: dict = {}
    for group in groups:
        if any(id(p) in target_ids for p in group):
            _decode_group(codec, group, target_ids, results, max_side)

    frames = [results[id(t)] for t in targets if id(t) in results]
    frames.sort(key=lambda f: f.timestamp)
    return frames


def _decode_group(
    codec: CodecInfo,
    packets: Sequence[RingPacket],
    target_ids: set,
    results: dict,
    max_side: int,
) -> None:
    """Decode one generation of packets into ``results`` (keyed by packet id)."""
    try:
        ctx = av.CodecContext.create(codec.name, "r")
        if codec.extradata:
            ctx.extradata = codec.extradata
    except Exception as exc:
        logger.warning("ring decoder could not be created (%s)", type(exc).__name__)
        return

    # PTS is unique only within a generation; key by (generation, pts).
    by_pts = {(p.generation, p.pts): p for p in packets if p.pts is not None}
    # Fallback when the decoder returns frames without pts: decode order equals
    # presentation order for the no-B-frame streams Protect cameras send.
    order = list(packets)
    produced = 0

    def handle(frame: Any) -> None:
        nonlocal produced
        src = None
        if frame.pts is not None and packets:
            src = by_pts.get((packets[0].generation, frame.pts))
        if src is None and produced < len(order):
            src = order[produced]
        produced += 1
        if src is None or id(src) not in target_ids or id(src) in results:
            return
        w, h = scaled_size(frame.width, frame.height, max_side)
        image = frame.to_ndarray(format="rgb24", width=w, height=h)
        results[id(src)] = ExtractedFrame(timestamp=src.wall_ts, width=w, height=h, image=image)

    for pkt in packets:
        if len(results) == len(target_ids):
            break
        try:
            avpkt = av.Packet(pkt.data)
            avpkt.pts = pkt.pts
            avpkt.dts = pkt.dts
            if codec.time_base is not None:
                avpkt.time_base = codec.time_base
            for frame in ctx.decode(avpkt):
                handle(frame)
        except Exception as exc:  # corrupt packet: skip it, keep going
            logger.debug("ring packet decode failed (%s)", type(exc).__name__)
    if len(results) < len(target_ids):
        try:
            for frame in ctx.decode(None):
                handle(frame)
        except Exception as exc:
            logger.debug("ring decoder flush failed (%s)", type(exc).__name__)

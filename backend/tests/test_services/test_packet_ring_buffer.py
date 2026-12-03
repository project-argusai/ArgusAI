"""#691 Phase 3 PR2: compressed-packet GOP ring buffer."""
import av
import pytest

from app.services.packet_ring_buffer import (
    PacketRingBuffer,
    evenly_spaced,
    scaled_size,
)
from tests.test_services._synthetic_video import encode_packets, level_for

FPS = 15
T0 = 1_000.0


def _fill(ring, packets, fps=FPS, t0=T0):
    for p in packets:
        ring.append(bytes(p), pts=p.pts, dts=p.dts, is_keyframe=p.is_keyframe, wall_ts=t0 + p.pts / fps)


@pytest.fixture(scope="module")
def h264():
    return encode_packets(seconds=6, fps=FPS, gop=FPS, width=640, height=360)


def _ring_with(h264, **kw):
    packets, name, extradata, tb = h264
    ring = PacketRingBuffer(**kw)
    ring.set_codec(name, extradata, tb)
    _fill(ring, packets)
    return ring


# --- pure helpers -------------------------------------------------------------

@pytest.mark.parametrize("size,side,expected", [
    ((1920, 1080), 1280, (1280, 720)),
    ((2688, 1512), 1280, (1280, 720)),
    ((1600, 1200), 1280, (1280, 960)),
    ((640, 360), 1280, (640, 360)),       # never upscaled
    ((1080, 1920), 1280, (720, 1280)),    # portrait
    ((1920, 1080), 320, (320, 180)),
])
def test_scaled_size(size, side, expected):
    w, h = scaled_size(*size, side)
    assert (w, h) == expected
    assert max(w, h) <= side


def test_evenly_spaced():
    items = list(range(10))
    assert evenly_spaced(items, 1) == [5]
    assert evenly_spaced(items, 2) == [0, 9]
    assert evenly_spaced(items, 4) == [0, 3, 6, 9]
    assert evenly_spaced(items, 20) == items
    assert evenly_spaced([], 3) == []
    assert evenly_spaced(items, 0) == []


# --- write path / pruning -------------------------------------------------------

def test_rejects_bad_limits():
    with pytest.raises(ValueError):
        PacketRingBuffer(max_seconds=0)
    with pytest.raises(ValueError):
        PacketRingBuffer(max_bytes=0)


def test_inter_frames_before_first_keyframe_are_dropped():
    ring = PacketRingBuffer(max_seconds=5)
    assert ring.append(b"x" * 10, pts=0, dts=0, is_keyframe=False, wall_ts=T0) is False
    assert ring.packet_count == 0
    assert ring.append(b"k" * 10, pts=1, dts=1, is_keyframe=True, wall_ts=T0 + 0.1) is True
    assert ring.append(b"p" * 10, pts=2, dts=2, is_keyframe=False, wall_ts=T0 + 0.2) is True
    assert ring.packet_count == 2 and ring.gop_count == 1
    assert ring.append(b"", pts=3, dts=3, is_keyframe=False, wall_ts=T0 + 0.3) is False


def _synthetic(ring, seconds, fps=10, gop_seconds=1.0, size=1000, t0=T0):
    gop = int(fps * gop_seconds)
    for i in range(int(seconds * fps)):
        ring.append(b"\0" * size, pts=i, dts=i, is_keyframe=(i % gop == 0), wall_ts=t0 + i / fps)


def test_time_pruning_keeps_gop_aligned_window():
    ring = PacketRingBuffer(max_seconds=3, max_bytes=10**9)
    _synthetic(ring, seconds=20, fps=10, gop_seconds=1.0)
    oldest, newest = ring.time_range()
    # The window [newest-3, newest] is covered, starting on a keyframe, with at
    # most one extra GOP of slack.
    assert oldest <= newest - 3
    assert newest - oldest < 3 + 1.0
    assert 3.0 <= ring.depth_seconds < 4.0
    assert ring.gop_count in (4, 5)


def test_memory_cap_is_never_exceeded():
    cap = 50_000
    ring = PacketRingBuffer(max_seconds=30, max_bytes=cap)
    # 10 fps x 2000 B = 20 KB/s, so 30 s would need 600 KB: the cap must win.
    for i in range(300):
        ring.append(b"\0" * 2000, pts=i, dts=i, is_keyframe=(i % 10 == 0), wall_ts=T0 + i / 10)
        assert ring.total_bytes <= cap
    assert ring.total_bytes > 0
    assert ring.depth_seconds < 30
    # Whatever is left still starts on a keyframe.
    _, packets = ring.packets_for_window(*ring.time_range())
    assert packets[0].is_keyframe


def test_single_gop_over_cap_resets_and_waits_for_keyframe():
    ring = PacketRingBuffer(max_seconds=30, max_bytes=5_000)
    ring.append(b"\0" * 1000, pts=0, dts=0, is_keyframe=True, wall_ts=T0)
    for i in range(1, 10):  # one long GOP, 10 KB total
        ring.append(b"\0" * 1000, pts=i, dts=i, is_keyframe=False, wall_ts=T0 + i)
        assert ring.total_bytes <= 5_000
    assert ring.overflow_count >= 1
    # Inter frames after the overflow are dropped until the next keyframe.
    assert ring.append(b"\0" * 10, pts=11, dts=11, is_keyframe=False, wall_ts=T0 + 11) is False
    assert ring.append(b"\0" * 10, pts=12, dts=12, is_keyframe=True, wall_ts=T0 + 12) is True


def test_packet_larger_than_cap_is_dropped():
    ring = PacketRingBuffer(max_seconds=10, max_bytes=100)
    assert ring.append(b"\0" * 101, pts=0, dts=0, is_keyframe=True, wall_ts=T0) is False
    assert ring.total_bytes == 0


def test_configure_shrink_prunes_immediately():
    ring = PacketRingBuffer(max_seconds=30, max_bytes=10**9)
    _synthetic(ring, seconds=20)
    assert ring.depth_seconds > 15
    ring.configure(max_seconds=2)
    assert ring.depth_seconds < 3
    ring.configure(max_bytes=3_000)
    assert ring.total_bytes <= 3_000
    with pytest.raises(ValueError):
        ring.configure(max_seconds=-1)


def test_codec_change_clears_ring():
    ring = PacketRingBuffer()
    ring.set_codec("h264", None, None)
    _synthetic(ring, seconds=3)
    assert ring.packet_count > 0
    ring.set_codec("h264", None, None)  # same codec: kept
    assert ring.packet_count > 0
    ring.set_codec("hevc", None, None)
    assert ring.packet_count == 0


def test_wall_time_is_monotonic():
    ring = PacketRingBuffer()
    ring.append(b"k", pts=0, dts=0, is_keyframe=True, wall_ts=T0 + 5)
    ring.append(b"p", pts=1, dts=1, is_keyframe=False, wall_ts=T0)  # clock went back
    oldest, newest = ring.time_range()
    assert newest >= oldest == T0 + 5


# --- extraction ---------------------------------------------------------------------

def _assert_matches_source(frame, tolerance=12, t0=T0):
    index = round((frame.timestamp - t0) * FPS)
    assert abs(int(frame.image.mean()) - level_for(index)) <= tolerance


def test_extract_frames_window_count_and_size(h264):
    ring = _ring_with(h264, max_seconds=10)
    frames = ring.extract_frames(timestamp=T0 + 3.0, num_frames=4, window_seconds=1.0, max_side=320)
    assert len(frames) == 4
    ts = [f.timestamp for f in frames]
    assert ts == sorted(ts)
    assert all(T0 + 2.5 <= t <= T0 + 3.5 for t in ts)
    # evenly spaced across the window, including both ends
    assert ts[0] == pytest.approx(T0 + 2.5, abs=1 / FPS)
    assert ts[-1] == pytest.approx(T0 + 3.5, abs=1 / FPS)
    for f in frames:
        assert max(f.width, f.height) <= 320
        assert f.image.shape == (f.height, f.width, 3)
        _assert_matches_source(f)


def test_extract_single_frame_nearest_to_timestamp(h264):
    ring = _ring_with(h264, max_seconds=10)
    # Mid-GOP target: decoding must start from that GOP's keyframe.
    frames = ring.extract_frames(timestamp=T0 + 2.6, num_frames=1, window_seconds=1.0, max_side=1280)
    assert len(frames) == 1
    assert frames[0].timestamp == pytest.approx(T0 + 2.6, abs=0.5 / FPS)
    assert (frames[0].width, frames[0].height) == (640, 360)  # not upscaled
    _assert_matches_source(frames[0])


def test_extract_latest_when_no_timestamp(h264):
    ring = _ring_with(h264, max_seconds=10)
    _, newest = ring.time_range()
    frames = ring.extract_frames()
    assert len(frames) == 1 and frames[0].timestamp == pytest.approx(newest)
    _assert_matches_source(frames[0])


def test_extract_caps_frames_at_max_frames(h264):
    ring = _ring_with(h264, max_seconds=10)
    frames = ring.extract_frames(timestamp=T0 + 3, num_frames=50, window_seconds=4.0, max_side=160, max_frames=8)
    assert len(frames) == 8
    frames = ring.extract_frames(timestamp=T0 + 3, num_frames=0, window_seconds=1.0, max_side=160)
    assert len(frames) == 1


def test_extract_out_of_range_or_empty(h264):
    ring = _ring_with(h264, max_seconds=10)
    assert ring.extract_frames(timestamp=T0 - 60, num_frames=2) == []
    assert ring.extract_frames(timestamp=T0 + 600, num_frames=2) == []
    assert PacketRingBuffer().extract_frames(timestamp=T0) == []
    no_codec = PacketRingBuffer()
    no_codec.append(b"k", pts=0, dts=0, is_keyframe=True, wall_ts=T0)
    assert no_codec.extract_frames(timestamp=T0) == []


def test_extract_after_pruning_only_returns_retained(h264):
    ring = _ring_with(h264, max_seconds=2)
    oldest, newest = ring.time_range()
    assert oldest > T0 + 2  # early GOPs were pruned
    assert ring.extract_frames(timestamp=T0 + 0.5, window_seconds=0.5) == []
    frames = ring.extract_frames(timestamp=newest - 0.5, num_frames=2, window_seconds=1.0)
    assert len(frames) == 2


def test_corrupt_packets_do_not_raise(h264):
    packets, name, extradata, tb = h264
    ring = PacketRingBuffer(max_seconds=10)
    ring.set_codec(name, extradata, tb)
    for p in packets:
        data = bytes(p)
        if not p.is_keyframe and p.pts % 3 == 0:
            data = b"\x00\x00\x01" + b"\xff" * 64  # garbage
        ring.append(data, pts=p.pts, dts=p.dts, is_keyframe=p.is_keyframe, wall_ts=T0 + p.pts / FPS)
    frames = ring.extract_frames(timestamp=T0 + 3, num_frames=3, window_seconds=1.0, max_side=320)
    assert isinstance(frames, list)


def test_unknown_codec_returns_empty():
    ring = PacketRingBuffer()
    ring.set_codec("definitely-not-a-codec", None, None)
    ring.append(b"k" * 10, pts=0, dts=0, is_keyframe=True, wall_ts=T0)
    assert ring.extract_frames(timestamp=T0) == []


def test_extracted_frame_to_jpeg(h264):
    ring = _ring_with(h264, max_seconds=10)
    jpeg = ring.extract_frames(timestamp=T0 + 3, max_side=320)[0].to_jpeg()
    assert jpeg[:2] == b"\xff\xd8"


@pytest.mark.skipif("libx265" not in av.codecs_available, reason="no H.265 encoder in this PyAV build")
def test_extract_hevc():
    packets, name, extradata, tb = encode_packets(seconds=3, fps=FPS, gop=FPS, width=640, height=360, codec="libx265")
    ring = PacketRingBuffer(max_seconds=10)
    ring.set_codec(name, extradata, tb)
    _fill(ring, packets)
    frames = ring.extract_frames(timestamp=T0 + 1.5, num_frames=2, window_seconds=1.0, max_side=320)
    assert len(frames) == 2
    assert all(max(f.width, f.height) <= 320 for f in frames)
    for f in frames:
        _assert_matches_source(f)


def test_extract_rejects_invalid_max_side(h264):
    ring = _ring_with(h264, max_seconds=10)
    assert ring.extract_frames(timestamp=T0 + 3, max_side=1) == []
    assert ring.extract_frames(timestamp=T0 + 3, max_side=0) == []
    with pytest.raises(ValueError, match="max_side"):
        scaled_size(640, 360, 1)


def test_reconnect_discontinuity_drops_midgop_and_avoids_pts_collision(h264):
    """A reconnect without a codec change must not attach mid-GOP packets to
    the previous session or collide when PTS restarts at 0 (#785 M1)."""
    packets, name, extradata, tb = h264
    first = [p for p in packets if p.pts is not None and p.pts < 2 * FPS]
    assert first and first[0].is_keyframe
    ring = PacketRingBuffer(max_seconds=10)
    ring.set_codec(name, extradata, tb)
    _fill(ring, first)
    before = ring.packet_count
    assert before > 0
    gen0 = ring.time_range()

    ring.mark_discontinuity()
    # Same codec, PTS restarting at 0, mid-GOP stray packet: must be dropped.
    stray = next(p for p in packets if not p.is_keyframe)
    assert ring.append(bytes(stray), pts=0, dts=0, is_keyframe=False, wall_ts=T0 + 2.5) is False
    assert ring.packet_count == before
    assert ring.time_range() == gen0

    # New session: keyframe + following packets, PTS from 0, later wall time.
    t1 = T0 + 3.0
    _fill(ring, first, t0=t1)
    assert ring.packet_count > before

    # Overlapping PTS (e.g. 15) in both sessions must decode to the right frame.
    old = ring.extract_frames(timestamp=T0 + 1.0, num_frames=3, window_seconds=1.0, max_side=320)
    new = ring.extract_frames(timestamp=t1 + 1.0, num_frames=3, window_seconds=1.0, max_side=320)
    assert len(old) == 3 and len(new) == 3
    for f in old:
        _assert_matches_source(f, t0=T0)
        assert f.timestamp < t1
    for f in new:
        _assert_matches_source(f, t0=t1)
        assert f.timestamp >= t1
    # The two windows are distinct moments, not a collided decode of one GOP.
    assert [round(f.timestamp, 3) for f in old] != [round(f.timestamp, 3) for f in new]

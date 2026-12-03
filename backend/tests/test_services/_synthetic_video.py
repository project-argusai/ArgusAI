"""Synthetic H.264/H.265 media for the #691 Phase 3 PR2 ring/stream tests.

Frames are flat grey images whose level encodes the frame index, so a decoded
frame can be matched back to the packet it came from. Nothing touches a
camera or the network.
"""
import io
from fractions import Fraction

import av
import numpy as np


def pick_encoder(preferred=("libx264", "mpeg4")):
    for name in preferred:
        if name in av.codecs_available:
            return name
    raise RuntimeError("no usable video encoder in this PyAV build")


def level_for(index: int) -> int:
    return (index * 7) % 200 + 20


def frame_image(index: int, width: int, height: int):
    return np.full((height, width, 3), level_for(index), np.uint8)


def encode_packets(seconds=4, fps=15, gop=15, width=640, height=360, codec=None):
    """Encode and return ``(packets, codec_name_for_decoder, extradata, time_base)``."""
    enc_name = codec or pick_encoder()
    enc = av.CodecContext.create(enc_name, "w")
    enc.width, enc.height, enc.pix_fmt = width, height, "yuv420p"
    enc.time_base = Fraction(1, fps)
    enc.framerate = Fraction(fps, 1)
    enc.gop_size = gop
    enc.max_b_frames = 0
    if enc_name == "libx264":
        enc.options = {"preset": "ultrafast", "tune": "zerolatency", "bf": "0", "keyint": str(gop),
                       "min-keyint": str(gop), "scenecut": "0"}
    elif enc_name == "libx265":
        enc.options = {"preset": "ultrafast", "x265-params": f"keyint={gop}:min-keyint={gop}:bframes=0:scenecut=0:log-level=none"}
    packets = []
    for i in range(int(seconds * fps)):
        f = av.VideoFrame.from_ndarray(frame_image(i, width, height), format="rgb24").reformat(format="yuv420p")
        f.pts = i
        f.time_base = enc.time_base
        packets.extend(enc.encode(f))
    packets.extend(enc.encode(None))
    dec_name = {"libx264": "h264", "libx265": "hevc"}.get(enc_name, enc_name)
    return packets, dec_name, enc.extradata, enc.time_base


def make_container_bytes(seconds=4, fps=15, gop=15, width=640, height=360):
    """An in-memory Matroska file (what a demuxer would hand the reader)."""
    enc_name = pick_encoder()
    buf = io.BytesIO()
    out = av.open(buf, "w", format="matroska")
    stream = out.add_stream(enc_name, rate=fps)
    stream.width, stream.height, stream.pix_fmt = width, height, "yuv420p"
    stream.codec_context.gop_size = gop
    stream.codec_context.max_b_frames = 0
    if enc_name == "libx264":
        stream.codec_context.options = {"preset": "ultrafast", "tune": "zerolatency", "bf": "0",
                                        "keyint": str(gop), "min-keyint": str(gop), "scenecut": "0"}
    for i in range(int(seconds * fps)):
        f = av.VideoFrame.from_ndarray(frame_image(i, width, height), format="rgb24").reformat(format="yuv420p")
        f.pts = i
        f.time_base = Fraction(1, fps)
        for p in stream.encode(f):
            out.mux(p)
    for p in stream.encode(None):
        out.mux(p)
    out.close()
    return buf.getvalue()

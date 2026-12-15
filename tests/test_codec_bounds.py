"""Codec-level limits from the security audit: restart intervals cannot carry data through --jpeg-lossless, trailing
data, scans and frames cannot make the work grow beyond the file, and the 16-bit PNM reader agrees with Pillow."""

import io
import struct
import time

import numpy as np
import pytest
from PIL import Image

from imgstrip import Options, StripError, codecs, core, dct, fixtures, jpeg, strip_image


def _jpeg(**kwargs) -> bytes:
    buf = io.BytesIO()
    Image.fromarray(fixtures.photo(64, 48)).save(buf, "JPEG", quality=88, **kwargs)
    return buf.getvalue()


def _segments_before_scan(data: bytes) -> list[tuple[int, bytes]]:
    """(marker, payload) of each segment from SOI to the first SOS."""
    out, pos = [], 2
    while True:
        marker = data[pos + 1]
        (length,) = struct.unpack_from(">H", data, pos + 2)
        out.append((marker, data[pos + 4 : pos + 2 + length]))
        if marker == 0xDA:
            return out
        pos += 2 + length


def _with_dead_dri(data: bytes, values: list[bytes]) -> bytes:
    sos = data.index(b"\xff\xda")
    dead = b"".join(b"\xff\xdd\x00\x04" + v for v in values)
    return data[:sos] + dead + data[sos:]


@pytest.mark.parametrize("restart", [0, 2])
def test_restart_intervals_overridden_before_a_scan_are_not_copied(restart):
    src = _jpeg(restart_marker_blocks=restart) if restart else _jpeg()
    in_force = [p for m, p in _segments_before_scan(src) if m == 0xDD]
    payloads = [bytes((0xCA, i)) for i in range(40)]
    if in_force:
        # The dead ones go before the real DRI, so the value in force at the scan is unchanged.
        pos = src.index(b"\xff\xdd")
        dirty = src[:pos] + b"".join(b"\xff\xdd\x00\x04" + v for v in payloads) + src[pos:]
    else:
        dirty = _with_dead_dri(src, payloads + [b"\x00\x00"])  # ...and a last one back to "no restarts"
    out = strip_image(dirty, Options(jpeg_lossless=True)).data
    dri = [p for m, p in _segments_before_scan(out) if m == 0xDD]
    assert dri == in_force
    assert np.array_equal(np.asarray(Image.open(io.BytesIO(out))), np.asarray(Image.open(io.BytesIO(src))))


def test_trailing_chain_of_fake_images_is_walked_once():
    src = _jpeg()
    trailer = b"\xff\xfe\x00\x05\xff\xd8\xff" * 30000  # comments, each holding a start-of-image pattern
    data = src + trailer
    start = time.monotonic()
    jpeg._count_images(data, len(src))
    assert time.monotonic() - start < 5


def test_pnm_comment_ends_at_carriage_return_as_in_pillow():
    raster = np.arange(6, dtype=">u2").reshape(2, 3, 1)
    data = b"P5\n# made by\r3 2\n1023\n" + raster.tobytes()
    assert Image.open(io.BytesIO(data)).size == (3, 2)
    got = codecs.decode_pnm16(io.BytesIO(data), expected=(3, 2))
    assert got.shape == (2, 3, 1)


def test_pnm_header_read_two_ways_is_refused():
    data = b"P5\n4 4\n65535\n" + b"\0" * 32
    with pytest.raises(ValueError, match="two ways"):
        codecs.decode_pnm16(io.BytesIO(data), expected=(1, 1))


def test_animation_frame_count_has_a_limit(in_process, monkeypatch):
    monkeypatch.setattr(core, "MAX_FRAMES", 5)
    frames = [Image.new("RGB", (1, 1), (i * 40, 0, 0)) for i in range(6)]
    buf = io.BytesIO()
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=50, loop=0)
    with pytest.raises(StripError, match="too many frames"):
        strip_image(buf.getvalue(), Options())
    buf = io.BytesIO()
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:5], duration=50, loop=0)
    assert strip_image(buf.getvalue(), Options()).frames == 5


def test_progressive_jpeg_scan_count_has_a_limit(monkeypatch):
    data = _jpeg(progressive=True)
    scans = data.count(b"\xff\xda")
    assert dct.read(data).scans == scans
    monkeypatch.setattr(dct, "_MAX_SCANS", scans - 1)
    with pytest.raises(jpeg.JpegError, match="scans"):
        dct.read(data)

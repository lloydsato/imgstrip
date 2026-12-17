"""``--scrub-lsb``: every least-significant bit is replaced with one worked out from the pair values ``x >> 1``.

What has to hold:

* the new bit never depends on a sample's old one, so a message kept in the low bits is gone: two pictures that differ
  only there come out byte for byte the same, at 8 and 16 bits, with and without alpha;
* nothing moves by more than one level, and the pair values are kept;
* the picture's own structure survives: flat areas stay flat (and compress as before), pure white and pure black stay
  exact, and a smooth gradient loses less than random bits would cost (half a level squared);
* the result does not read as a payload to steganalysis, as random bits do;
* a picture done strip by strip comes out the same as one done whole, and two runs give the same file.
"""

from __future__ import annotations

import io

import numpy as np
import pytest
from conftest import decode
from PIL import Image, ImageDraw

from imgstrip import core, fixtures
from imgstrip.analysis import lsb_payload_estimate
from imgstrip.codecs import encode_png
from imgstrip.core import Options, _lsb_from_pairs, strip_image


def png(arr: np.ndarray) -> bytes:
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, "PNG")
    return buf.getvalue()


def with_payload(arr: np.ndarray, seed: int = 5, channels: slice = slice(None)) -> np.ndarray:
    """``arr`` with random bits in the low bit of the given channels (an LSB-replacement message)."""
    out = arr.copy()
    part = out[..., channels]
    bits = np.random.default_rng(seed).integers(0, 2, part.shape).astype(arr.dtype)
    out[..., channels] = (part & ~arr.dtype.type(1)) | bits
    return out


def scrubbed(data: bytes) -> bytes:
    return strip_image(data, Options(scrub_lsb=True)).data


def screenshot() -> np.ndarray:
    im = Image.new("RGB", (480, 320), "white")
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, 480, 40], fill=(16, 26, 23))
    d.rectangle([0, 40, 140, 320], fill=(243, 245, 244))
    d.rectangle([360, 280, 470, 310], fill=(0, 0, 0))  # a button: pure black (the default font is anti-aliased)
    for i in range(8):
        d.text((12, 56 + 30 * i), f"Item {i:02d}  photo_{i}.jpg", fill=(0, 0, 0))
        d.line([(150, 60 + 30 * i), (470, 60 + 30 * i)], fill=(217, 224, 221))
    return np.asarray(im)


def gradient() -> np.ndarray:
    """A smooth sky: a gradient worked out at high precision and rounded once, with a trace of sensor noise."""
    y, x = np.mgrid[0:240, 0:320]
    v = 110 + 80 * y / 240 + 6 * np.sin(x / 50)
    rgb = np.stack([v * 0.75, v * 0.9, v], -1) + np.random.default_rng(2).normal(0, 0.3, (240, 320, 3))
    return np.clip(np.rint(rgb), 0, 255).astype(np.uint8)


# --------------------------------------------------------------------------
# The guarantee
# --------------------------------------------------------------------------


def _rgba(alpha_low: int, alpha_high: int) -> np.ndarray:
    arr = np.dstack([fixtures.photo(96, 72, 3), np.zeros((72, 96), np.uint8)])
    arr[..., 3] = np.random.default_rng(4).integers(alpha_low, alpha_high + 1, (72, 96))
    return arr


CASES = {
    "rgb": lambda: (png(fixtures.photo(96, 72, 1)), png(with_payload(fixtures.photo(96, 72, 1)))),
    "grey": lambda: (png(fixtures.photo(96, 72, 2)[..., 0]), png(with_payload(fixtures.photo(96, 72, 2)[..., 0]))),
    # Opaque alpha is kept exactly, so the message goes in the colour; partial alpha (2..253) carries one too.
    "rgba-opaque": lambda: (png(_rgba(255, 255)), png(with_payload(_rgba(255, 255), channels=slice(0, 3)))),
    "rgba-partial": lambda: (png(_rgba(2, 253)), png(with_payload(_rgba(2, 253)))),
    "rgb-16bit": lambda: (
        encode_png(fixtures.photo(64, 48, 1).astype(np.uint16) * 257 + 77, 16, 2),
        encode_png(with_payload(fixtures.photo(64, 48, 1).astype(np.uint16) * 257 + 77), 16, 2),
    ),
    "grey-16bit": lambda: (
        encode_png((fixtures.photo(64, 48, 2)[..., 0].astype(np.uint16) * 257)[..., None], 16, 0),
        encode_png(with_payload(fixtures.photo(64, 48, 2)[..., 0].astype(np.uint16) * 257)[..., None], 16, 0),
    ),
}


@pytest.mark.parametrize("case", CASES)
def test_a_message_in_the_low_bits_is_gone(case):
    clean, carrying = CASES[case]()
    assert clean != carrying
    assert scrubbed(clean) == scrubbed(carrying), "the output still depends on the low bits of the input"


def test_nothing_moves_more_than_one_level_and_the_pairs_are_kept():
    src = fixtures.photo(200, 150, 4)
    out = np.asarray(decode(scrubbed(png(src))))
    assert np.abs(out.astype(int) - src).max() == 1
    assert np.array_equal(out >> 1, src >> 1)


def test_two_runs_give_the_same_file():
    data = png(fixtures.photo(120, 90, 6))
    assert scrubbed(data) == scrubbed(data)


# --------------------------------------------------------------------------
# The picture
# --------------------------------------------------------------------------


def test_flat_areas_stay_flat_and_white_and_black_stay_exact():
    src = screenshot()
    out = np.asarray(decode(scrubbed(png(src))).convert("RGB"))
    for value in (0, 255):
        where = (src == value).all(axis=-1)
        assert where.any() and (out[where] == value).all()
    panel = out[60:300, 2:10]  # the grey side panel's margin, left of the text
    assert len(np.unique(panel.reshape(-1, 3), axis=0)) == 1


def test_a_screenshot_stays_as_small_as_it_was():
    data = png(screenshot())
    plain = len(strip_image(data).data)
    assert len(scrubbed(data)) <= 1.5 * plain  # random bits made it about 14 times larger


def test_a_smooth_gradient_loses_less_than_random_bits_would():
    src = gradient()
    out = np.asarray(decode(scrubbed(png(src)))).astype(float)
    assert np.mean((out - src) ** 2) < 0.4  # random bits cost 0.5 on average, anywhere


def test_the_result_does_not_read_as_a_payload():
    out = np.asarray(decode(scrubbed(png(with_payload(fixtures.photo(240, 180, 7))))))
    assert max(lsb_payload_estimate(out[..., c]) for c in range(3)) < 0.12  # imgstrip's "possible" threshold


# --------------------------------------------------------------------------
# The rule and the strips
# --------------------------------------------------------------------------


def _bit(centre: int, neighbours: list[int], full: int = 0xFF) -> int:
    grid = np.array([[neighbours[0], neighbours[1], neighbours[2]],
                     [neighbours[3], centre, neighbours[4]],
                     [neighbours[5], neighbours[6], neighbours[7]]], np.uint8)  # fmt: skip
    return int(_lsb_from_pairs(grid[..., None], full)[1, 1, 0])


def test_the_bit_leans_towards_the_side_most_neighbours_are_on():
    assert _bit(40, [41, 41, 41, 40, 40, 39, 40, 40]) == 1  # more above: the upper member of the pair
    assert _bit(40, [39, 39, 41, 40, 40, 40, 40, 40]) == 0  # more below: the lower member
    # Neighbours more than one pair away (an edge) do not count, so a flat side of an edge stays flat: a tie, which
    # goes to the member nearer the end of the range.
    assert _bit(40, [90, 90, 90, 40, 40, 40, 40, 40]) == 0
    assert _bit(100, [10, 10, 10, 100, 100, 100, 100, 100]) == 1


@pytest.mark.parametrize("data", [png(fixtures.photo(64, 160, 8)), encode_png(fixtures.photo(64, 160, 8).astype(np.uint16) * 257, 16, 2)])
def test_strips_give_the_same_result_as_the_whole_picture(monkeypatch, data):
    whole = scrubbed(data)
    monkeypatch.setattr(core, "_STRIP_BYTES", 64 * 4 * 3)  # three rows per strip
    assert scrubbed(data) == whole


# --------------------------------------------------------------------------
# Animations: frames that cleaning makes identical
# --------------------------------------------------------------------------


def animation(frames: list[np.ndarray], fmt: str = "PNG", duration: int = 40) -> bytes:
    ims = [Image.fromarray(f) for f in frames]
    buf = io.BytesIO()
    ims[0].save(buf, fmt, save_all=True, append_images=ims[1:], duration=duration, loop=0)
    return buf.getvalue()


def test_frames_that_differed_only_in_their_low_bits_are_folded_into_one():
    """A message spread over the low bits of near-identical frames: after the scrub they are the same picture, which
    the animation writers would fold on their own; the engine folds them first, so the file is still verified."""
    still = fixtures.photo(96, 72, 1)
    other = fixtures.photo(96, 72, 2)
    src = animation([still, with_payload(still, 1), with_payload(still, 2), other])
    assert Image.open(io.BytesIO(src)).n_frames == 4
    result = strip_image(src, Options(scrub_lsb=True))
    assert result.frames == 4 and result.kept["frames"] == 2  # frames read, frames written
    assert result.kept["durations"] == [120, 40]  # the folded frames' time is kept, so the animation plays as long
    assert any("folded 2 animation frames" in a for a in result.actions)
    out = Image.open(io.BytesIO(result.data))
    assert out.n_frames == 2


def test_frames_that_differed_only_under_transparent_pixels_are_folded_too():
    """Not only the scrub: clearing colour hidden under fully transparent pixels can make frames identical as well,
    and such an animated PNG used to be refused ("output has 1 frame(s), expected 2")."""
    a = np.dstack([fixtures.photo(64, 48, 1), np.full((48, 64), 255, np.uint8)])
    a[:10, :10] = 0
    b = a.copy()
    b[:10, :10, :3] = 200  # the same picture, with colour hidden where nothing shows
    result = strip_image(animation([a, b]))
    assert result.frames == 2 and "frames" not in result.kept  # two read, a still picture written
    assert getattr(Image.open(io.BytesIO(result.data)), "n_frames", 1) == 1
    assert any("folded 1 animation frame " in a for a in result.actions)


def test_frames_that_still_differ_are_never_folded():
    frames = [fixtures.photo(64, 48, s) for s in (1, 2, 3)]
    result = strip_image(animation(frames), Options(scrub_lsb=True))
    assert result.kept["frames"] == 3
    assert not any("folded" in a for a in result.actions)

"""Disrupting the camera sensor fingerprint (PRNU).

Every image sensor has a tiny, fixed, multiplicative pattern of pixel-to-pixel
sensitivity differences, the photo-response non-uniformity (PRNU).  It is
close to white noise, it survives JPEG compression and colour conversion, and
anyone holding other photos from the same camera (or the camera itself) can
estimate it and test whether a given image came from that sensor, with the
same confidence as a fingerprint match.  No metadata remover touches it:
it is not metadata, it is in the pixels.

What does *not* work: adding noise.  The pattern is detected by correlating
over millions of pixels, so imperceptible noise (a few grey levels) leaves the
correlation essentially intact, and even clearly visible noise only halves it.

What does work is taking the pattern out, then desynchronising what is left.

*Regrain.*  The pattern rides on the finest detail of the picture, the grain,
and the grain is replaced with fresh noise of the same local strength: the
picture keeps its grain, but not the camera's.  The hard part is what to keep.
Splitting the picture into a smooth part and the grain (thresholding a wavelet
at the camera's noise level) is not enough: at edges and in strong texture the
smooth part has to hold each pixel's own value, and with it the pixel's share
of the pattern, which an attacker who undoes the warp then reads back.  So each
pixel's new value is *predicted from its neighbours alone*: a weighted mean of
the pixels around it whose neighbourhoods look like its own (non-local means),
with every comparison that would involve the pixel's own value left out, and
the nearest ring of pixels left out too, because a phone's demosaicing and
compression spread each pixel's share of the pattern into them.  Detail the
neighbours cannot predict, well above the noise (an edge, a line), is kept, but
taken from the two neighbours along it, never from the pixel itself.  On real
phones an attacker who undid the warp exactly was left at the level of an
unrelated camera on most photos and just above it on the rest; the price is
that dense fine texture comes out slightly softer and grainier.

*Desynchronisation.*  The detector is a matched filter that needs each pixel's
noise at the pixel position the fingerprint expects.  A smooth, random,
non-rigid warp moves every part of the picture by a different fraction of a
pixel to a few pixels, so what the regrain left no longer lines up, and no
single global shift or rotation can bring it back.  A rigid shift is useless
(the detector searches over shifts).  Without the regrain the warp is the only
defence, so an attacker who can undo it (by registering the picture to another
photo of the same scene) gets the whole pattern back, and a strong pattern on a
smooth scene survives even without that; with the regrain there is little to
get back, and the warp can be half as large.  The amplitude was calibrated
against simulated attackers and checked against real webcams and phones (see
``tests/test_prnu.py`` and docs/REFERENCE.md).

To keep the picture looking the same, the random motion is made
*edge-parallel*: near strong, coherent edges (straight lines, building
corners, horizons) the component of the motion perpendicular to the edge is
removed, so an edge slides along itself instead of bending.  In flat and
textured regions, where any displacement is invisible and where the sensor
pattern is easiest to read, the motion is left free.

The module is deliberately independent of the rest of the engine: it works on
Pillow images and numpy arrays and touches no files.  The regrain works in
strips of rows, so its memory does not grow with the picture.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import numpy as np
from PIL import Image

# RMS displacement per axis (pixels; the vector RMS is sqrt(2) larger) and
# correlation length (pixels) of the random field for a 1 megapixel image.
# Before the regrain the warp worked alone at 3.5; after it, half as much
# defeats the same attackers (and registration, which 3.5 alone did not), and
# 0.875 let a strong pattern through.
# Both grow with the fourth root of the pixel count:
# a bigger image has more pixels that happen to stay aligned, and a detector
# gains sqrt(N), so the warp has to be larger in absolute pixels to leave the
# same (undetectable) amount of coherent signal.  Relative to the picture the
# movement is, if anything, smaller on large images.
BASE_RMS = 1.75
BASE_CORR = 28.0
MAX_SCALE = 3.0
MIN_SIDE = 48  # below this the image is too small to hold a usable fingerprint (or a warp)

# Edge-normal motion is suppressed where the block-scale gradient (grey levels
# per block of ``cell`` pixels) rises from EDGE_LO to EDGE_HI.  Block averaging
# makes this insensitive to sensor noise and to the image resolution.
EDGE_LO = 1.0
EDGE_HI = 4.0


def new_rng() -> np.random.Generator:
    """A generator seeded from the operating system.  The warp must be
    unpredictable: anyone who could reproduce it could undo it.  (Tests replace
    this function to get reproducible output.)"""
    return np.random.default_rng(int.from_bytes(os.urandom(16), "big"))


@dataclass
class Warp:
    """A planned warp: the mesh for Pillow's transform plus statistics for the report."""

    size: tuple[int, int]
    mesh: list
    rms: float  # root-mean-square displacement over the image, in pixels
    max_shift: float  # largest displacement, in pixels
    edge_shift: float  # mean displacement *across* strong edges, in pixels (0 if there are none)
    corr: float  # correlation length of the field, in pixels


def parameters(width: int, height: int) -> tuple[float, float, int]:
    """(rms displacement, correlation length, vertex spacing) in pixels for an image of this size."""
    scale = min(max(width * height / 1e6, 1.0) ** 0.25, MAX_SCALE)
    corr = BASE_CORR * scale
    cell = max(8, 2 * round(corr / 4))  # even, so block statistics stay aligned
    return BASE_RMS * scale, corr, cell


def supported(width: int, height: int) -> bool:
    return min(width, height) >= MIN_SIDE


def _gauss(a: np.ndarray, sigma: float) -> np.ndarray:
    """Gaussian blur of a 2-D grid with reflected borders (FFT; sigma in grid cells)."""
    pad = int(3 * sigma) + 1
    p = np.pad(a, pad, mode="reflect")
    ky = np.fft.fftfreq(p.shape[0])[:, None]
    kx = np.fft.rfftfreq(p.shape[1])[None, :]
    g = np.exp(-2 * (np.pi * sigma) ** 2 * (kx**2 + ky**2))
    out = np.fft.irfft2(np.fft.rfft2(p) * g, s=p.shape)
    return out[pad:-pad, pad:-pad]


def _smoothstep(x: np.ndarray, lo: float, hi: float) -> np.ndarray:
    t = np.clip((x - lo) / (hi - lo), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def _structure(luma: Image.Image, cell: int, corr: float, grid: tuple[int, int]):
    """Edge normal, coherence and strength on the vertex grid.

    The luminance is box-averaged to one value per ``cell`` x ``cell`` block,
    which removes sensor noise, and the gradient structure tensor of that small
    image is smoothed at the scale of the displacement field.  Returns
    ``(nx, ny, coherence, strength)``; ``strength`` is the block-scale gradient
    magnitude in grey levels.
    """
    gh, gw = grid
    small = np.asarray(luma.reduce(cell), dtype=np.float64)
    # Pad to the vertex grid by replicating the last block row/column.
    small = np.pad(small, ((0, max(gh - small.shape[0], 0)), (0, max(gw - small.shape[1], 0))), mode="edge")
    small = small[:gh, :gw]
    gy, gx = np.gradient(small)
    sigma = corr / cell
    jxx, jyy, jxy = _gauss(gx * gx, sigma), _gauss(gy * gy, sigma), _gauss(gx * gy, sigma)
    trace = jxx + jyy
    coherence = np.sqrt((jxx - jyy) ** 2 + 4 * jxy**2) / (trace + 1e-9)
    theta = 0.5 * np.arctan2(2 * jxy, jxx - jyy)  # direction of the steepest change: the edge normal
    return np.cos(theta), np.sin(theta), coherence, np.sqrt(np.maximum(trace, 0.0))


def plan(width: int, height: int, luma: Image.Image | None, rng: np.random.Generator, project: bool = True) -> Warp:
    """Plan a random smooth warp for an image of this size.

    ``luma`` (an ``L`` image of the same size) steers the edge-parallel
    projection; with ``luma=None`` or ``project=False`` the motion is free (the
    edge statistic is still measured when ``luma`` is given, which lets tests
    compare the two).
    """
    rms, corr, cell = parameters(width, height)
    gw, gh = -(-width // cell) + 1, -(-height // cell) + 1  # vertex grid
    sigma = corr / cell

    def field() -> np.ndarray:
        # A smooth Gaussian field, then flattened to a *uniform* distribution of the same RMS
        # (an exact rank transform, which keeps it smooth).  What decides whether the detector
        # still sees the pattern is how many pixels stay close to their original position, and
        # a uniform field has about half the density near zero of a Gaussian one, so the same
        # protection needs a smaller motion.  It also bounds the displacement (at sqrt(3) RMS).
        f = _gauss(rng.normal(0.0, 1.0, (gh, gw)), sigma).ravel()
        order = np.argsort(f, kind="stable")
        u = np.empty(f.size)
        u[order] = (np.arange(f.size) + 0.5) / f.size
        return ((u - 0.5) * (2.0 * np.sqrt(3.0) * rms)).reshape(gh, gw)

    dx, dy = field(), field()

    vx = np.minimum(np.arange(gw) * cell, width).astype(np.float64)
    vy = np.minimum(np.arange(gh) * cell, height).astype(np.float64)

    strength = None
    if luma is not None:
        nx, ny, coherence, strength = _structure(luma, cell, corr, (gh, gw))
        if project:
            kappa = coherence * _smoothstep(strength, EDGE_LO, EDGE_HI)
            normal = dx * nx + dy * ny
            dx, dy = dx - kappa * normal * nx, dy - kappa * normal * ny

    # Pin the border: displacements fade to zero over 3 RMS, and a displacement vector is at
    # most sqrt(6) RMS long, so no sample ever lands outside the image (which would leave a
    # black rim).
    fade = np.clip(
        np.minimum.reduce(
            [
                np.broadcast_to(vx[None, :], (gh, gw)),
                np.broadcast_to(width - vx[None, :], (gh, gw)),
                np.broadcast_to(vy[:, None], (gh, gw)),
                np.broadcast_to(height - vy[:, None], (gh, gw)),
            ]
        )
        / (3.0 * rms),
        0.0,
        1.0,
    )
    dx, dy = dx * fade, dy * fade

    # Pillow's MESH transform maps each target rectangle to a source quadrilateral
    # (corner order NW, SW, SE, NE); shared vertices keep the warp continuous.
    x0, x1 = vx[:-1][None, :], vx[1:][None, :]
    y0, y1 = vy[:-1][:, None], vy[1:][:, None]
    quads = np.stack(
        np.broadcast_arrays(
            x0 + dx[:-1, :-1], y0 + dy[:-1, :-1],
            x0 + dx[1:, :-1], y1 + dy[1:, :-1],
            x1 + dx[1:, 1:], y1 + dy[1:, 1:],
            x1 + dx[:-1, 1:], y0 + dy[:-1, 1:],
        ),
        axis=-1,
    ).reshape(-1, 8)  # fmt: skip
    boxes = np.stack(np.broadcast_arrays(x0, y0, x1, y1), axis=-1).reshape(-1, 4).astype(int)
    mesh = list(zip(map(tuple, boxes.tolist()), quads.tolist(), strict=True))

    magnitude = np.hypot(dx, dy)
    edge_shift = 0.0
    if strength is not None:
        strong = strength > EDGE_HI
        if strong.any():
            edge_shift = float(np.abs(dx * nx + dy * ny)[strong].mean())
    return Warp(
        size=(width, height),
        mesh=mesh,
        rms=float(np.sqrt((magnitude**2).mean())),
        max_shift=float(magnitude.max()),
        edge_shift=edge_shift,
        corr=corr,
    )


def _transform(im: Image.Image, warp: Warp) -> Image.Image:
    return im.transform(warp.size, Image.Transform.MESH, warp.mesh, Image.Resampling.BICUBIC)


def warp_image(im: Image.Image, warp: Warp) -> Image.Image | None:
    """Warp an 8-bit L / LA / RGB / RGBA / CMYK image; None for modes that cannot carry a fingerprint
    (palette, bilevel, 32-bit)."""
    if im.size != warp.size:
        raise ValueError("warp planned for a different image size")
    if im.mode in ("L", "RGB", "CMYK"):
        return _transform(im, warp)
    if im.mode in ("LA", "RGBA"):
        alpha = im.getchannel("A")
        if alpha.getextrema() == (255, 255):
            # Opaque (the usual case for photos): warp the colour and put the alpha back untouched.
            out = _transform(im.convert(im.mode[:-1]), warp)
            out.putalpha(alpha)
            return out
        premultiplied = "La" if im.mode == "LA" else "RGBa"
        return _transform(im.convert(premultiplied), warp).convert(im.mode)
    return None


# --------------------------------------------------------------------------
# Regrain: replace the fine residual, where the sensor pattern lives
# --------------------------------------------------------------------------

# Each pixel's new value is a prediction made from its neighbours only, never from the pixel itself: a weighted mean
# of the pixels around it in a (2 SEARCH + 1)^2 window, each weighted by how much its neighbourhood looks like the
# pixel's own (non-local means), with every comparison that would involve the pixel's own value left out.  So the
# prediction cannot depend on the pixel's share of the sensor pattern, whatever the picture does around it: no
# "smooth part" that holds the pixel, at edges and in texture where a smooth part has to hold the pixel, carries the
# pattern through.  The neighbourhoods are compared on a guide, a first denoised picture (an undecimated B3-spline
# wavelet, "a trous" or starlet, its detail at the finest GRAIN_LEVELS scales shrunk by the garrote below GRAIN_K
# noise levels), so that noise does not decide which neighbours look alike, and in units of the camera's noise at
# each brightness, so one strictness fits dark and bright regions alike.  Real detail the neighbours cannot predict
# (an edge or a line they straddle), where the pixel differs from the prediction by more than GRAIN_K noise levels,
# is kept, shrunk only by t^2/d (the non-negative garrote, which leaves strong detail almost exactly as it was), but
# taken from the neighbours along it (see _ALONG below).  What is left is the grain: camera noise, the sensor pattern
# riding on it, and texture too faint to tell from noise.  It is replaced with fresh noise of the same local strength.
GRAIN_LEVELS = 3
GRAIN_K = 3.0
SEARCH = 4  # radius of the window the prediction draws from; 3 let a strong pattern through, 5 gained nothing
# The prediction leaves out the pixels within BLIND of the pixel too, not just the pixel itself.  A phone's sensor
# pattern does not stay in its own pixel: demosaicing and compression spread it into the next ones (in the measured
# fingerprints the correlation between neighbours is +0.2 to +0.4), so a prediction that leans on them carries part
# of the pixel's pattern with it.
BLIND = 1
PATCH = 2  # neighbourhoods are compared over (2 PATCH + 1)^2 pixels
# How alike two neighbourhoods have to be, in noise levels: a neighbour whose neighbourhood differs from the pixel's
# by no more than the noise counts fully, then its weight falls off as exp(-excess / SIMILARITY^2).
SIMILARITY = 0.6
# The fresh grain matches the local strength of what was taken out, but never more than GRAIN_CAP times the camera's
# noise at that brightness: beside a strong edge part of the "fine detail" is the edge itself, and grain that strong
# would make edges look noisy.  How strong the new grain is does not matter for the sensor pattern, only its removal.
GRAIN_CAP = 1.5
# Kept detail would bring the sensor pattern at that very pixel with it, so none of it is the pixel's own: it is the
# mean of the kept detail of the two neighbours along the local line or edge (of the four directions, the one across
# which the guide changes least, judged from those neighbours alone).  A line or edge is the same along itself, so it
# stays where it was, and with BLIND 1 what those two carry of the pixel's pattern cancels what the prediction from
# further out takes away: on real phones about none of it was left.  What it costs is fine texture: the pattern
# multiplies the picture, so texture kept exactly to the pixel is pattern kept, and dense fine texture (foliage,
# gravel) comes out a little softer and grainier, the tip of a pixel-sharp corner rounds off, and a lone bright or
# dark pixel fades into its surroundings.  Keeping even half of each pixel's own detail where texture is dense left
# up to a fifth of the pattern on textured phone photos.
_ALONG = ((0, 1), (1, 0), (1, 1), (1, -1))
# White-noise standard deviation of starlet detail scales 1, 2 and 3 for unit-variance input (measured).
_STARLET_NOISE = (0.8907, 0.2007, 0.0856)
# The noise level is a function of brightness (camera noise grows with the signal), measured in each of _NLF_BINS
# brightness bands from blocks of _NLF_BLOCK^2 pixels that look like noise and nothing else.  The test needs no
# noise level: noise has little energy at the second-finest scale compared with the finest (5 % for white noise, up
# to about 80 % for a phone's demosaiced, compressed noise), edges and texture far more.  So a block counts when its
# ratio of the two is at most _NLF_SPREAD times the ratio below which the picture's quietest _NLF_QUIET of blocks lie.
# That alone is not enough: fine texture (foliage on a 12 MP phone photo) passes it, and a band that holds nothing
# but texture read as noise five times too strong, so the regrain swapped the leaves for coloured speckle.  So a
# band's median counts only where its block levels are as tight as noise makes them (see _NoiseLevel.curve).
# A block's level is measured as the regrain will use it: how far each pixel lies from the mean of the others in
# its search window, which is what the prediction's error is made of where the picture is flat.  The finest scale
# alone reads 30 to 50 % low on a phone's photos (demosaicing and compression leave its noise little of the finest
# detail), and a threshold set from it keeps several per cent of pure noise as "detail", fingerprint and all.
_NLF_BINS = 16
_NLF_BLOCK = 8
_NLF_QUIET = 0.2
_NLF_SPREAD = 2.0
_NLF_RATIOS = 40  # histogram bins of log2(ratio), over 1/64 .. 16
_NLF_STEPS = 1024  # histogram resolution of a block's noise level, over 0 .. full/8
_NLF_MIN = 16  # blocks a band needs before its median counts
_NLF_TIGHT = 0.6  # a band's quietest tenth of blocks at least this share of its median: mostly noise
_NLF_LOW = 0.78  # the quietest tenth over the median in pure noise (phone flat fields: 0.74 to 0.81)
_NLF_CONTEXT = max(2 + 4, SEARCH)  # rows the two finest smoothing passes and the search window reach
_NOISE_FLOOR = 1 / 510  # of full scale (half a grey level at 8 bits): the least noise neighbourhoods are compared at
_UNITS = 1024  # steps of the table that converts brightness into noise units
# Rows of context a strip needs on each side so that strip by strip equals the whole picture at once: the guide's
# three smoothing passes reach 2 + 4 + 8 rows, the prediction SEARCH + PATCH more, kept detail is taken from the
# next row, and the strength of the fresh grain is averaged over 2 + 4 more.
_REACH = 1 + 2 + 4
_HALO = 2 + 4 + 8 + SEARCH + PATCH + _REACH
STRIP_PIXELS = 1 << 20  # pixels per strip (plus the halo), which bounds the memory the regrain needs
_BAND_PIXELS = 1 << 18  # pixels the prediction works on at a time, so that its many passes stay in the CPU's cache
_GRAIN_BLOCK = 64  # rows of fresh noise drawn at a time, so the noise does not depend on the strip size


class Grain:
    """Fresh standard-normal noise for one picture, the same for every channel and every frame.

    It is drawn in fixed blocks of rows from a seed taken from ``rng``, so any range of rows can be produced on
    demand and comes out the same whatever the strip size.  One field for every channel makes the new grain grey
    (luminance) grain like a demosaiced camera's, not coloured speckle.  One field for every frame, and the noise
    level measured on the first frame and kept for the rest (``levels``), keep the static parts of an animation
    identical from frame to frame.
    """

    def __init__(self, width: int, rng: np.random.Generator):
        self.width = width
        self._seed = [int(s) for s in rng.integers(0, 1 << 63, size=2)]
        self._cache: tuple[int, np.ndarray] | None = None
        self.levels: list[tuple[np.ndarray, np.ndarray]] | None = None

    def _block(self, b: int) -> np.ndarray:
        cache = self._cache  # one read: strips regrained side by side may replace it meanwhile
        if cache is None or cache[0] != b:
            gen = np.random.default_rng([*self._seed, b])
            cache = self._cache = (b, gen.standard_normal((_GRAIN_BLOCK, self.width), dtype=np.float32))
        return cache[1]

    def rows(self, top: int, bottom: int) -> np.ndarray:
        parts = []
        for b in range(top // _GRAIN_BLOCK, (bottom - 1) // _GRAIN_BLOCK + 1):
            lo, hi = max(top, b * _GRAIN_BLOCK), min(bottom, (b + 1) * _GRAIN_BLOCK)
            parts.append(self._block(b)[lo - b * _GRAIN_BLOCK : hi - b * _GRAIN_BLOCK])
        return np.concatenate(parts) if len(parts) > 1 else parts[0]


def _smooth_pass(a: np.ndarray, step: int, axis: int) -> np.ndarray:
    """One B3-spline smoothing pass (taps 1 4 6 4 1, ``step`` apart) along ``axis``, reflected at the edges."""
    n = a.shape[axis]
    width = [(0, 0), (0, 0)]
    width[axis] = (2 * step, 2 * step)
    p = np.pad(a, width, mode="reflect" if n > 2 * step else "symmetric")

    def at(off: int) -> np.ndarray:
        return p[off : off + n] if axis == 0 else p[:, off : off + n]

    return (
        (at(0) + at(4 * step)) * np.float32(1 / 16)
        + (at(step) + at(3 * step)) * np.float32(4 / 16)
        + at(2 * step) * np.float32(6 / 16)
    )


def _smooth(a: np.ndarray, step: int) -> np.ndarray:
    return _smooth_pass(_smooth_pass(a, step, 0), step, 1)


class _NoiseLevel:
    """Accumulates one plane's noise-like blocks by brightness and turns them into a noise level function."""

    def __init__(self, full: float):
        self.full = full
        self.counts = np.zeros(_NLF_BINS * _NLF_RATIOS * _NLF_STEPS, np.int32)
        self.flat = np.zeros(_NLF_BINS, np.int64)  # blocks without any detail at all (flat colour, clipped light)

    def add(self, plane: np.ndarray, first: int, last: int) -> None:
        """The blocks in rows ``first:last`` of ``plane``, which holds _NLF_CONTEXT rows of context each side (fewer at
        the picture's edges) and starts its blocks at ``first``; a block cut off by ``last`` or the right edge is
        left out."""
        c1 = _smooth(plane, 1)
        c2 = _smooth(c1, 2)
        n = _NLF_BLOCK
        h, w = (last - first) // n * n, plane.shape[1] // n * n
        if not h or not w:
            return

        def mean(a: np.ndarray) -> np.ndarray:
            return a[first : first + h, :w].reshape(h // n, n, w // n, n).mean(axis=(1, 3)).ravel()

        # each pixel against the mean of the rest of its search window (k^2 - 1 pixels), mirrored at the edges
        k = 2 * SEARCH + 1
        box = _box_sum(plane, SEARCH)
        alone = (plane - (box - plane) * np.float32(1 / (k * k - 1))) ** 2
        e1, e2, bright = mean((plane - c1) ** 2), mean((c1 - c2) ** 2), mean(c1)
        er = mean(alone)
        band = np.clip((bright * (_NLF_BINS / self.full)).astype(np.int64), 0, _NLF_BINS - 1)
        flat = e1 <= 0
        self.flat += np.bincount(band[flat], minlength=_NLF_BINS)
        e1, e2, er, band = e1[~flat], e2[~flat], er[~flat], band[~flat]
        ratio = (np.log2(np.maximum(e2, 1e-30) / e1) + 6) * (_NLF_RATIOS / 10)
        ratio = np.clip(ratio.astype(np.int64), 0, _NLF_RATIOS - 1)
        level = np.sqrt(er * ((k * k - 1) / (k * k)))  # white noise of std s reads s * sqrt(1 + 1 / (n^2 - 1))
        step = np.clip((level * (8 * _NLF_STEPS / self.full)).astype(np.int64), 0, _NLF_STEPS - 1)
        index = (band * _NLF_RATIOS + ratio) * _NLF_STEPS + step
        self.counts += np.bincount(index, minlength=self.counts.size).astype(np.int32)

    def curve(self) -> tuple[np.ndarray, np.ndarray]:
        """(band centres, noise standard deviation); all zero when nothing could be measured, which turns the regrain
        off for this plane.

        A band's median block level is its noise level only where noise blocks are the majority of the band, which
        shows in how tight the levels are: in pure noise the quietest tenth of the blocks reads _NLF_LOW of the
        median, while a band of mostly texture spreads far wider.  Every band is also held to what its quietest
        tenth allows (that over _NLF_LOW), so texture never passes for strong noise; bands without a trustworthy
        median are interpolated between those that have one.  Where no band has one (a picture that is texture
        throughout), each band takes what its quietest tenth allows.  Below the darkest measured band the level
        falls in proportion to brightness (shadows carry little of a multiplicative pattern, and guessing low leaves
        the picture alone), above the brightest it stays level, and no band is noisier than a measured darker one by
        more than their brightness ratio (photo noise grows at most in proportion to the signal)."""
        centres = (np.arange(_NLF_BINS) + 0.5) * (self.full / _NLF_BINS)
        counts = self.counts.reshape(_NLF_BINS, _NLF_RATIOS, _NLF_STEPS).astype(np.int64)
        by_ratio = counts.sum(axis=(0, 2))
        total = int(by_ratio.sum())
        if total:
            quiet = int(np.searchsorted(np.cumsum(by_ratio), _NLF_QUIET * total))
            keep = quiet + 1 + int(np.log2(_NLF_SPREAD) * (_NLF_RATIOS / 10))  # ratio bins that count as noise
        else:
            keep = 0
        step = self.full / (8 * _NLF_STEPS)
        sigma = np.full(_NLF_BINS, np.nan)  # where the median can be trusted
        bound = np.full(_NLF_BINS, np.inf)  # what the quietest tenth allows
        for i in range(_NLF_BINS):
            h = counts[i, :keep].sum(axis=0)
            n, flat = int(h.sum()), int(self.flat[i])
            if n + flat < _NLF_MIN:
                continue
            if flat * 2 > n + flat:
                sigma[i] = bound[i] = 0.0  # mostly flat: no noise to speak of
                continue
            cs = np.cumsum(h)
            low = (np.searchsorted(cs, (n + 9) // 10) + 0.5) * step
            mid = (np.searchsorted(cs, (n + 1) // 2) + 0.5) * step
            bound[i] = low / _NLF_LOW
            if low >= _NLF_TIGHT * mid:
                sigma[i] = min(mid, bound[i])
        ok = ~np.isnan(sigma)
        if not sigma[ok].any():
            sigma = np.where(np.isfinite(bound), bound, np.nan)
            ok = ~np.isnan(sigma)
            if not sigma[ok].any():
                return centres, np.zeros(_NLF_BINS)
        first = int(np.flatnonzero(ok)[0])
        out = np.interp(centres, centres[ok], sigma[ok])
        out[:first] = sigma[first] * centres[:first] / centres[first]
        out = np.minimum(out, bound)
        per_level = np.where(ok & (sigma > 0), sigma / centres, np.inf)
        return centres, np.minimum(out, np.minimum.accumulate(per_level) * centres)


def _box_sum(a: np.ndarray, r: int) -> np.ndarray:
    """Sums of ``a`` over the (2r + 1)^2 window around each pixel, mirrored at the edges."""
    k = 2 * r + 1
    p = np.pad(a, r, mode="reflect")
    rows, cols = a.shape
    col = p[0:rows].copy()
    for i in range(1, k):
        col += p[i : i + rows]
    box = col[:, 0:cols].copy()
    for j in range(1, k):
        box += col[:, j : j + cols]
    return box


def _garrote(d: np.ndarray, t2: np.ndarray) -> np.ndarray:
    """``d`` where it is beyond the threshold (squared: ``t2``), shrunk by t^2/d; zero below it."""
    keep = d * d > t2
    return np.where(keep, d - t2 / np.where(keep, d, np.float32(1)), np.float32(0))


def _guide(plane: np.ndarray, nlf: tuple[np.ndarray, np.ndarray], full: float):
    """(guide, noise level) of one float32 plane: the guide in noise units, see _units."""
    centres, sigma_of = nlf
    c = plane
    smooth_part = None
    sigma = None
    details = []
    for j in range(GRAIN_LEVELS):
        nxt = _smooth(c, 1 << j)
        details.append(c - nxt)
        if j == 0:
            sigma = np.interp(nxt, centres, sigma_of).astype(np.float32)
        c = nxt
    smooth_part = c
    for j, d in enumerate(details):
        smooth_part = smooth_part + _garrote(d, (np.float32(GRAIN_K * _STARLET_NOISE[j]) * sigma) ** 2)
    return _units(smooth_part, nlf, full), sigma


def _units(a: np.ndarray, nlf: tuple[np.ndarray, np.ndarray], full: float) -> np.ndarray:
    """Brightness converted into noise units: the integral of 1 / noise level, so that a difference of one unit is
    one noise level at any brightness (a variance-stabilising transform)."""
    centres, sigma_of = nlf
    at = np.linspace(-full / 8, full * 9 / 8, _UNITS + 1)
    inv = 1 / np.maximum(np.interp(at, centres, sigma_of), full * _NOISE_FLOOR)
    units = np.concatenate([[0.0], np.cumsum((inv[1:] + inv[:-1]) * (0.5 * (at[1] - at[0])))])
    return np.interp(a, at, units).astype(np.float32)


def _window(a: np.ndarray, lo: int, hi: int, m: int) -> np.ndarray:
    """Rows ``lo - m : hi + m`` of ``a`` with ``m`` columns more each side, mirrored where they fall outside it."""
    top, bottom = max(0, lo - m), min(a.shape[0], hi + m)
    return np.pad(a[top:bottom], ((top - (lo - m), hi + m - bottom), (m, m)), mode="reflect")


def _box(a: np.ndarray, h: int, w: int) -> np.ndarray:
    """Sums over (2 PATCH + 1)^2 windows: ``a`` is (h + 2 PATCH, w + 2 PATCH), the result (h, w)."""
    s = a[0:h] + a[1 : h + 1]
    for i in range(2, 2 * PATCH + 1):
        s += a[i : i + h]
    t = s[:, 0:w] + s[:, 1 : w + 1]
    for j in range(2, 2 * PATCH + 1):
        t += s[:, j : j + w]
    return t


def _predict(planes: list[np.ndarray], guides: list[np.ndarray], lo: int, hi: int) -> list[np.ndarray]:
    """Rows ``lo:hi`` of each plane predicted from the neighbours of each pixel further than BLIND from it, never
    from the pixel itself.

    The weights are shared by all planes (a colour picture keeps its colours together) and compare neighbourhoods
    over all the guides at once.  The patch distance between pixel p and its neighbour p + o sums
    (g(p + u) - g(p + o + u))^2 over the patch; the terms that hold g(p), u = 0 and u = -o, are left out, so neither
    the weights nor the mean they weigh depend on the pixel's own value.

    Offsets come in pairs: the squared differences for -o are those for o moved by o, and so are their patch sums,
    so each pair is worked out once, for every pixel within SEARCH of the rows, and read at p for o and at p - o for
    -o.  Beyond the patch the left-out terms match too, and so do the weights.
    """
    s, m = SEARCH, 2 * SEARCH + PATCH
    h, w = hi - lo, planes[0].shape[1]
    he, we = h + 2 * s, w + 2 * s  # pixels within SEARCH of the rows, where the weights are worked out
    gs = [_window(g, lo, hi, m) for g in guides]
    xs = [_window(p, lo, hi, s) for p in planes]
    span = (he + 2 * PATCH, we + 2 * PATCH)  # and their patches
    here = (slice(s, s + h), slice(s, s + w))
    d = np.empty(span, np.float32)
    tmp = np.empty_like(d)
    acc = [np.zeros((h, w), np.float32) for _ in planes]
    wsum = np.zeros((h, w), np.float32)
    patch = (2 * PATCH + 1) ** 2
    lean = np.float32(2 / SIMILARITY**2)  # the noise two independent pixels differ by, which costs nothing

    def weigh(total: np.ndarray, n: int) -> np.ndarray:
        # exp(-max(distance - 2, 0) / SIMILARITY^2), the distance being the mean squared difference in noise units
        total *= np.float32(-1 / (n * len(gs) * SIMILARITY**2))
        total += lean
        np.minimum(total, 0, out=total)
        return np.exp(total, out=total)

    for dy in range(0, s + 1):
        for dx in range(-s if dy else 1, s + 1):
            if max(abs(dy), abs(dx)) <= BLIND:
                continue
            there = (slice(s + dy, s + dy + span[0]), slice(s + dx, s + dx + span[1]))
            for i, g in enumerate(gs):
                np.subtract(g[s : s + span[0], s : s + span[1]], g[there], out=tmp if i else d)
                if i:
                    tmp *= tmp
                    d += tmp
                else:
                    d *= d
            own = d[PATCH : PATCH + he, PATCH : PATCH + we]  # the term u = 0, at each pixel
            total = _box(d, he, we)
            total -= own
            back = (slice(s - dy, s - dy + h), slice(s - dx, s - dx + w))  # p - o
            if abs(dy) <= PATCH and abs(dx) <= PATCH:
                plus = weigh(total[here] - own[back], patch - 2)
                minus = weigh(total[back] - own[here], patch - 2)
            else:
                total = weigh(total, patch - 1)
                plus, minus = total[here], total[back]
            wsum += plus
            wsum += minus
            for a, x in zip(acc, xs, strict=True):
                a += plus * x[s + dy : s + dy + h, s + dx : s + dx + w]
                a += minus * x[s - dy : s - dy + h, s - dx : s - dx + w]
    # Where every neighbour is unlike the pixel (all the weights vanished) the nearest ones it may use stand in.
    ok = wsum > np.float32(1e-30)
    out = []
    q = BLIND + 1
    near = [(dy, dx) for dy in range(-q, q + 1) for dx in range(-q, q + 1) if max(abs(dy), abs(dx)) == q]
    for a, x in zip(acc, xs, strict=True):
        p = a / np.where(ok, wsum, np.float32(1))
        if not ok.all():
            ring = sum(x[s + dy : s + dy + h, s + dx : s + dx + w] for dy, dx in near) * np.float32(1 / len(near))
            p = np.where(ok, p, ring)
        out.append(p)
    return out


def _along(details: list[np.ndarray], guides: list[np.ndarray]) -> list[np.ndarray]:
    """Each plane of ``details``, at each pixel, the mean of its two neighbours p + o and p - o, o being the direction
    of _ALONG across which ``guides`` (all of them, so a colour picture keeps its colours together) change least."""
    h, w = details[0].shape
    gs = [np.pad(g, 1, mode="reflect") for g in guides]
    ds = [np.pad(d, 1, mode="reflect") for d in details]
    out = [np.zeros_like(d) for d in details]
    best = np.full((h, w), np.inf, np.float32)
    for dy, dx in _ALONG:
        ahead = (slice(1 + dy, 1 + dy + h), slice(1 + dx, 1 + dx + w))
        behind = (slice(1 - dy, 1 - dy + h), slice(1 - dx, 1 - dx + w))
        change = sum(np.abs(g[ahead] - g[behind]) for g in gs)
        if dy and dx:
            change *= np.float32(0.5**0.5)  # the diagonal neighbours are further apart
        take = change < best
        np.copyto(best, change, where=take)
        for o, d in zip(out, ds, strict=True):
            np.copyto(o, (d[ahead] + d[behind]) * np.float32(0.5), where=take)
    return out


def _regrain_block(block: np.ndarray, curves, noise: np.ndarray, first: int, last: int, full: float) -> np.ndarray:
    """Rows ``first:last`` of a float32 (rows, width, channels) block (which holds its halo) with the grain
    replaced.  Channels whose noise could not be measured are passed through."""
    h, w, c = block.shape
    out = block[first:last].copy()
    live = [i for i in range(c) if curves[i][1].any()]
    if not live:
        return out
    guides, sigmas = zip(*(_guide(block[..., i], curves[i], full) for i in live), strict=True)
    lo, hi = max(0, first - _REACH), min(h, last + _REACH)
    predicted = [[] for _ in live]
    band = max(8, _BAND_PIXELS // max(1, w))
    for top in range(lo, hi, band):
        for k, p in enumerate(_predict([block[..., i] for i in live], guides, top, min(hi, top + band))):
            predicted[k].append(p)
    a, b = first - lo, last - lo
    preds = [np.concatenate(p) if len(p) > 1 else p[0] for p in predicted]
    details = [
        _garrote(block[lo:hi, :, i] - pred, (np.float32(GRAIN_K) * s[lo:hi]) ** 2)
        for i, pred, s in zip(live, preds, sigmas, strict=True)
    ]
    details = _along(details, [g[lo:hi] for g in guides])  # never the pixel's own
    for k, i in enumerate(live):
        x = block[lo:hi, :, i]
        sigma = sigmas[k][lo:hi]
        kept = preds[k] + details[k]
        energy = _smooth(_smooth((x - kept) ** 2, 1), 2)
        strength = np.minimum(np.sqrt(energy[a:b]), np.float32(GRAIN_CAP) * sigma[a:b])
        out[..., i] = kept[a:b] + noise * strength
    return out


def _one_by_one(work, items) -> list:
    return [work(item) for item in items]


def _regrain(read, write, height: int, width: int, channels: int, full: float, grain: Grain, each=None) -> None:
    """Regrain a picture strip by strip.

    ``read(top, bottom)`` returns rows ``top:bottom`` as float32 (rows, width, channels) colour, premultiplied by
    alpha where the picture has partial transparency; ``write(top, bottom, colour)`` stores the result.  The first
    pass measures each channel's noise level function (once per picture: the first frame's is kept in ``grain``), the
    second replaces the grain.  The strips are independent: ``each(work, strips)``, given, may regrain them side by
    side (numpy does its work outside the interpreter lock), as long as it returns once they are all done.
    """
    rows = max(2 * _HALO, STRIP_PIXELS // max(1, width))
    strips = [(top, min(height, top + rows)) for top in range(0, height, rows)]
    if grain.levels is None or len(grain.levels) != channels:
        levels = [_NoiseLevel(full) for _ in range(channels)]
        step = rows // _NLF_BLOCK * _NLF_BLOCK  # whole blocks, counted from the top
        for top in range(0, height, step):
            bottom = min(height, top + step)
            lo, hi = max(0, top - _NLF_CONTEXT), min(height, bottom + _NLF_CONTEXT)
            block = read(lo, hi)
            for i in range(channels):
                levels[i].add(block[..., i], top - lo, bottom - lo)
        grain.levels = [lv.curve() for lv in levels]
    levels = grain.levels

    def work(strip: tuple[int, int]) -> None:
        top, bottom = strip
        lo, hi = max(0, top - _HALO), min(height, bottom + _HALO)
        write(top, bottom, _regrain_block(read(lo, hi), levels, grain.rows(top, bottom), top - lo, bottom - lo, full))

    (each or _one_by_one)(work, strips)


def _regrain_planes(colour: np.ndarray, alpha: np.ndarray | None, full: float, grain: Grain, each=None) -> np.ndarray:
    """Regrain an (H, W, C) integer colour array, with an (H, W) alpha plane when it is partly transparent; returns
    the new colour as the same dtype.  Partly transparent colour is regrained premultiplied, so the colour of clear
    pixels never bleeds into the visible ones."""
    h, w, c = colour.shape
    out = np.empty_like(colour)

    def read(top: int, bottom: int) -> np.ndarray:
        block = colour[top:bottom].astype(np.float32)
        if alpha is not None:
            block *= alpha[top:bottom, :, None].astype(np.float32) * np.float32(1 / full)
        return block

    def write(top: int, bottom: int, new: np.ndarray) -> None:
        if alpha is not None:
            a = alpha[top:bottom, :, None].astype(np.float32) * np.float32(1 / full)
            new = np.where(a > 0, new / np.maximum(a, np.float32(1e-6)), colour[top:bottom])
        out[top:bottom] = np.rint(np.clip(new, 0.0, full)).astype(colour.dtype)

    _regrain(read, write, h, w, c, full, grain, each)
    return out


def regrain_image(im: Image.Image, grain: Grain, each=None) -> Image.Image | None:
    """Replace the fine grain of an 8-bit L / LA / RGB / RGBA / CMYK image (alpha is kept as it is); None for modes
    that cannot carry a fingerprint.  ``each(work, items)``, given, runs the strips (see _regrain)."""
    if im.mode not in ("L", "LA", "RGB", "RGBA", "CMYK"):
        return None
    if im.width != grain.width:
        raise ValueError("grain drawn for a different image size")
    arr = np.asarray(im)
    if arr.ndim == 2:
        arr = arr[..., None]
    has_alpha = im.mode in ("LA", "RGBA")
    colour = arr[..., :-1] if has_alpha else arr
    alpha = arr[..., -1] if has_alpha and not (arr[..., -1] == 255).all() else None
    new = _regrain_planes(colour, alpha, 255.0, grain, each)
    if has_alpha:
        new = np.concatenate([new, arr[..., -1:]], axis=2)
    return Image.fromarray(new[..., 0] if new.shape[2] == 1 else new, im.mode)


def regrain_array16(arr: np.ndarray, grain: Grain, each=None) -> np.ndarray:
    """Replace the fine grain of a uint16 (H, W, C) array (colour, grey, grey+alpha or colour+alpha)."""
    if arr.shape[1] != grain.width:
        raise ValueError("grain drawn for a different image size")
    has_alpha = arr.shape[2] in (2, 4)
    colour = arr[..., :-1] if has_alpha else arr
    alpha = arr[..., -1] if has_alpha and not (arr[..., -1] == 65535).all() else None
    new = _regrain_planes(colour, alpha, 65535.0, grain, each)
    return np.concatenate([new, arr[..., -1:]], axis=2) if has_alpha else new


def warp_array16(arr: np.ndarray, warp: Warp) -> np.ndarray:
    """Warp a uint16 (H, W, C) array at full precision (colour, grey, grey+alpha or colour+alpha)."""
    h, w, c = arr.shape
    if (w, h) != warp.size:
        raise ValueError("warp planned for a different image size")
    has_alpha = c in (2, 4)
    colour = arr[..., :-1] if has_alpha else arr
    planes = [colour[..., i].astype(np.float32) for i in range(colour.shape[2])]
    alpha = arr[..., -1].astype(np.float32) / 65535.0 if has_alpha else None
    premultiply = alpha is not None and not (arr[..., -1] == 65535).all()
    if premultiply:
        planes = [p * alpha for p in planes]
    out = [np.asarray(_transform(Image.fromarray(p, "F"), warp)) for p in planes]
    result = np.empty_like(arr)
    if premultiply:
        a_out = np.asarray(_transform(Image.fromarray(alpha, "F"), warp)).clip(0.0, 1.0)
        out = [np.where(a_out > 0, p / np.maximum(a_out, 1e-6), 0.0) for p in out]
        result[..., -1] = np.rint(a_out * 65535.0).astype(np.uint16)
    elif has_alpha:
        result[..., -1] = arr[..., -1]
    for i, p in enumerate(out):
        result[..., i] = np.rint(np.clip(p, 0.0, 65535.0)).astype(np.uint16)
    return result

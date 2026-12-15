"""JPEG coefficient codec: read the quantised DCT coefficients, normalise them, write them back canonically.

JPEG steganography (JSteg, JPHide, OutGuess, steghide, F3/F4/F5, nsF5, MME, J-UNIWARD, UERD, ...) hides data
in the quantised DCT coefficients, which a bit-exact copy of the compressed data carries along.  This module
decodes a JPEG down to those coefficients with no dependency beyond numpy, so they can be normalised and the
file rebuilt from them:

``read``                 baseline, extended and progressive Huffman JPEGs (8-bit) to a ``Frame``.
``write``                a ``Frame`` to one canonical baseline scan.  The bytes are a pure function of the
                         coefficients, the quantisation tables and the geometry, so every other place a
                         payload could sit (Huffman table layout, unused tables, redundant tokens, padding
                         bits, restart markers, scan scripts, blocks outside the picture) is gone.  The
                         decoded pixels do not change.
``scrub``                destroys payloads stored in coefficient parities (see its docstring).

Anything this module cannot represent exactly (arithmetic coding, 12-bit samples, lossless or hierarchical
JPEG, coefficients no 8-bit image can produce) raises ``JpegError``; callers must fail closed or say so.
"""

from __future__ import annotations

import re
import sys
from array import array
from dataclasses import dataclass, field

import numpy as np

from .jpeg import JpegError, _scan_end

# Natural (row-major) index of the k-th coefficient in zig-zag order.
ZIGZAG = (
    0, 1, 8, 16, 9, 2, 3, 10,
    17, 24, 32, 25, 18, 11, 4, 5,
    12, 19, 26, 33, 40, 48, 41, 34,
    27, 20, 13, 6, 7, 14, 21, 28,
    35, 42, 49, 56, 57, 50, 43, 36,
    29, 22, 15, 23, 30, 37, 44, 51,
    58, 59, 52, 45, 38, 31, 39, 46,
    53, 60, 61, 54, 47, 55, 62, 63,
)  # fmt: skip
_ZIG = np.array(ZIGZAG, dtype=np.intp)

_SOF = {0xC0, 0xC1, 0xC2}  # Huffman baseline, extended sequential, progressive
_UNSUPPORTED_SOF = {0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
_RST_SPLIT = re.compile(rb"\xff+[\xd0-\xd7]")
_STUFFED = re.compile(rb"\xff+\x00")
_FILL = re.compile(rb"\xff{2,}")
# The canonical writer works through the picture in bands of about this many blocks, so its working arrays stay
# small; what it keeps for the whole picture is 4 bytes per Huffman symbol (one per non-zero coefficient, plus
# about two per block).  Anything above the budget is refused rather than left to exhaust the machine.
DCT_MEMORY_BUDGET = 3 << 30
_WRITE_BAND_BLOCKS = 4096
_WRITE_BYTES_PER_SYMBOL = 4
_MAX_DC_DIFF = 2048  # an 8-bit image cannot produce a DC difference or an AC coefficient beyond these
_MAX_AC = 1024
# Progressive JPEGs from real encoders have about 10 scans; each scan costs a pass over every block in Python, so a
# file of a few KB with thousands of tiny scans would keep a decoder busy for minutes (libjpeg-turbo limits the scan
# count for the same reason).
_MAX_SCANS = 100


@dataclass
class Component:
    ident: int
    h: int
    v: int
    qt: np.ndarray  # (64,) uint16 quantisation steps, natural order
    blocks_w: int  # blocks that cover the picture
    blocks_h: int
    coef: np.ndarray  # (padded_h, padded_w, 64) int16, natural order; padded to whole MCUs


@dataclass
class Frame:
    width: int
    height: int
    comps: list[Component]
    mcus_x: int
    mcus_y: int
    progressive: bool = False
    scans: int = 0
    # Bytes inside the entropy-coded data that the decoder never used (beyond the final byte's padding bits); a
    # well-formed file has none, so anything here is data a decoder ignores.
    slack: int = 0
    tq: list[int] = field(default_factory=list, repr=False)  # quantisation table id each component names


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------


def _build_lut(counts: list[int], symbols: list[int]) -> list[int]:
    """16-bit look-ahead table: (code length << 8) | symbol, 0 where no code starts."""
    if sum(counts) != len(symbols) or len(symbols) > 256:
        raise JpegError("malformed Huffman table")
    lut = np.zeros(65536, dtype=np.uint16)
    code = 0
    k = 0
    for length in range(1, 17):
        for _ in range(counts[length - 1]):
            if code >= (1 << length):
                raise JpegError("oversubscribed Huffman table")
            lo = code << (16 - length)
            lut[lo : lo + (1 << (16 - length))] = (length << 8) | symbols[k]
            k += 1
            code += 1
        code <<= 1
    return lut.tolist()


def _build_fast(counts: list[int], symbols: list[int], ac: bool) -> list:
    """16-bit look-ahead table that also resolves the value bits that follow a code, when they fit in the window.

    Each entry is None where no code starts (an invalid code), or a tuple (bits, run, value):

    * DC, value bits fit:     (code length + size, 0, the difference, 0 for size 0)
    * DC, they do not:        (code length, size, None)
    * AC, value bits fit:     (code length + size, run + 1, the coefficient)
    * AC, they do not:        (code length, the symbol, None)
    * AC, size 0:             (code length, 16 for ZRL or the run of an end-of-band, 0)

    The decoders read the same bits in the same order as with ``_build_lut``; this only saves the steps of reading
    a short value separately.  It refuses the same tables as ``_build_lut``, with the same errors.
    """
    if sum(counts) != len(symbols) or len(symbols) > 256:
        raise JpegError("malformed Huffman table")
    out: list = []
    code = 0
    k = 0
    for length in range(1, 17):
        for _ in range(counts[length - 1]):
            if code >= (1 << length):
                raise JpegError("oversubscribed Huffman table")
            code += 1
            sym = symbols[k]
            k += 1
            span = 1 << (16 - length)
            size, run = (sym & 15, sym >> 4) if ac else (sym, 0)
            if not size:
                out += [(length, (16 if run == 15 else run) if ac else 0, 0)] * span
            elif length + size <= 16:
                reps = 1 << (16 - length - size)
                half, top = 1 << (size - 1), (1 << size) - 1
                advance = run + 1 if ac else 0
                for raw in range(1 << size):
                    out += [(length + size, advance, raw if raw >= half else raw - top)] * reps
            else:
                out += [(length, sym if ac else size, None)] * span
        code <<= 1
    out += [None] * (65536 - len(out))
    return out


class _Huffman:
    """One Huffman table, in the two forms the decoders use: ``fast`` (built, and the table checked, when it is
    defined) and ``lut`` (built when a progressive refinement scan first needs it)."""

    __slots__ = ("counts", "symbols", "fast", "_lut")

    def __init__(self, counts: list[int], symbols: list[int], ac: bool):
        self.counts, self.symbols = counts, symbols
        self.fast = _build_fast(counts, symbols, ac)
        self._lut: list[int] | None = None

    @property
    def lut(self) -> list[int]:
        if self._lut is None:
            self._lut = _build_lut(self.counts, self.symbols)
        return self._lut


_WORD = next(code for code in "IL" if array(code).itemsize == 4)


def _words(part: bytes) -> array:
    """Entropy-coded data as big-endian 32-bit words, the last one padded with zero bits.

    The decoders read zeros past the end (as from padding), and ``_refill_check`` then tells data that ran out.
    """
    words = array(_WORD)
    words.frombytes(part + bytes(-len(part) % 4))
    if sys.byteorder == "little":
        words.byteswap()
    return words


def _parse_dht(payload: bytes, dc: dict, ac: dict) -> None:
    pos = 0
    while pos < len(payload):
        if pos + 17 > len(payload):
            raise JpegError("truncated Huffman table")
        tc, th = payload[pos] >> 4, payload[pos] & 15
        if tc > 1 or th > 3:
            raise JpegError("bad Huffman table class or id")
        counts = list(payload[pos + 1 : pos + 17])
        n = sum(counts)
        symbols = list(payload[pos + 17 : pos + 17 + n])
        if len(symbols) != n:
            raise JpegError("truncated Huffman table")
        if tc == 0 and any(s > 15 for s in symbols):
            raise JpegError("bad DC Huffman symbol")
        (dc if tc == 0 else ac)[th] = _Huffman(counts, symbols, tc == 1)
        pos += 17 + n


def _parse_dqt(payload: bytes, tables: dict) -> None:
    pos = 0
    while pos < len(payload):
        pq, tq = payload[pos] >> 4, payload[pos] & 15
        if pq > 1 or tq > 3:
            raise JpegError("bad quantisation table")
        size = 64 * (pq + 1)
        raw = payload[pos + 1 : pos + 1 + size]
        if len(raw) != size:
            raise JpegError("truncated quantisation table")
        zz = np.frombuffer(raw, dtype=">u2" if pq else "u1").astype(np.uint16)
        nat = np.empty(64, dtype=np.uint16)
        nat[_ZIG] = zz
        tables[tq] = nat
        pos += 1 + size


def _parse_sof(marker: int, payload: bytes, max_pixels: int) -> Frame:
    if marker in _UNSUPPORTED_SOF:
        raise JpegError("arithmetic-coded, lossless and hierarchical JPEG are not supported")
    if len(payload) < 6:
        raise JpegError("truncated frame header")
    precision = payload[0]
    height = int.from_bytes(payload[1:3], "big")
    width = int.from_bytes(payload[3:5], "big")
    n = payload[5]
    if precision != 8:
        raise JpegError(f"{precision}-bit JPEG is not supported")
    if not width or not height:
        raise JpegError("zero image dimension (DNL) is not supported")
    if width * height > max_pixels:
        raise JpegError(f"image is larger than {max_pixels / 1e6:.0f} MP")
    if n < 1 or n > 4 or len(payload) != 6 + 3 * n:
        raise JpegError("malformed frame header")
    raw = []
    for i in range(n):
        ident, hv, tq = payload[6 + 3 * i], payload[7 + 3 * i], payload[8 + 3 * i]
        h, v = hv >> 4, hv & 15
        if not (1 <= h <= 4 and 1 <= v <= 4) or tq > 3:
            raise JpegError("bad sampling factors")
        raw.append((ident, h, v, tq))
    if len({r[0] for r in raw}) != n:
        raise JpegError("duplicate component identifiers")
    if n == 1:  # a single-component scan has one block per MCU whatever the stated factors
        raw = [(raw[0][0], 1, 1, raw[0][3])]
    hmax = max(r[1] for r in raw)
    vmax = max(r[2] for r in raw)
    mcus_x = -(-width // (8 * hmax))
    mcus_y = -(-height // (8 * vmax))
    comps = []
    for ident, h, v, _tq in raw:
        cw = -(-width * h // hmax)
        ch = -(-height * v // vmax)
        coef = np.zeros((mcus_y * v, mcus_x * h, 64), dtype=np.int16)
        comps.append(
            Component(ident, h, v, np.zeros(64, np.uint16), -(-cw // 8), -(-ch // 8), coef)
        )
    return Frame(width, height, comps, mcus_x, mcus_y, progressive=marker == 0xC2, tq=[r[3] for r in raw])


def _scan_items(frame: Frame, slots: list[int]) -> tuple[list[int], list[int], int]:
    """Block visiting order of a scan: (component slot per block, flat coefficient offset, blocks per MCU)."""
    if len(slots) == 1:
        c = frame.comps[slots[0]]
        pw = c.coef.shape[1]
        flat = (np.arange(c.blocks_h)[:, None] * pw + np.arange(c.blocks_w)[None, :]).reshape(-1) * 64
        return [0] * flat.size, flat.tolist(), 1
    parts, slot_parts = [], []
    per_mcu = 0
    for s, i in enumerate(slots):
        c = frame.comps[i]
        ph, pw = c.coef.shape[:2]
        idx = np.arange(ph * pw).reshape(frame.mcus_y, c.v, frame.mcus_x, c.h)
        idx = idx.transpose(0, 2, 1, 3).reshape(frame.mcus_y, frame.mcus_x, c.v * c.h) * 64
        parts.append(idx)
        slot_parts.append(np.full((frame.mcus_y, frame.mcus_x, c.v * c.h), s, dtype=np.intp))
        per_mcu += c.v * c.h
    base = np.concatenate(parts, axis=2).reshape(-1)
    slot = np.concatenate(slot_parts, axis=2).reshape(-1)
    return slot.tolist(), base.tolist(), per_mcu


def _refill_check(pos: int, cnt: int, real: int) -> int:
    """Raise if the data ran out early; otherwise return how many whole bytes the decoder did not need."""
    used = pos * 8 - cnt
    if used > real * 8:
        raise JpegError("entropy-coded data ends early")
    return real - (used + 7) // 8


# The scan decoders.  ``words`` is the scan's data as ``_words`` gives it and ``real`` its length in bytes; each keeps
# a bit buffer refilled 32 bits at a time, so the look-ahead window and the value bits that follow a code (at most 31
# bits together) are always in it, and returns ``_refill_check``'s count of bytes it did not use.  ``k`` is the zig-zag
# index of the next coefficient; _ZZ1[k] is the natural index of coefficient k - 1, so stepping over a run and past
# the coefficient written is one addition.
_ZZ1 = (0,) + ZIGZAG


def _decode_sequential(words, real, slots, bases, dcl, acl, planes):
    zz1 = _ZZ1
    nw = len(words)
    buf = cnt = wi = 0
    preds = [0] * len(planes)
    try:
        for slot, base in zip(slots, bases, strict=True):
            plane = planes[slot]
            if cnt < 32:
                buf = ((buf & ((1 << cnt) - 1)) << 32) | (words[wi] if wi < nw else 0)
                wi += 1
                cnt += 32
            n, s, v = dcl[slot][(buf >> (cnt - 16)) & 0xFFFF]
            cnt -= n
            if v is None:  # the value bits go past the look-ahead window
                cnt -= s
                v = (buf >> cnt) & ((1 << s) - 1)
                if v < (1 << (s - 1)):
                    v -= (1 << s) - 1
            if v:
                preds[slot] += v
            plane[base] = preds[slot]
            ac = acl[slot]
            k = 1
            while k < 64:
                if cnt < 32:
                    buf = ((buf & ((1 << cnt) - 1)) << 32) | (words[wi] if wi < nw else 0)
                    wi += 1
                    cnt += 32
                n, r, v = ac[(buf >> (cnt - 16)) & 0xFFFF]
                cnt -= n
                if v:
                    k += r
                    if k > 64:
                        raise JpegError("coefficient index out of range")
                    plane[base + zz1[k]] = v
                elif v is None:  # the value bits go past the look-ahead window
                    s = r & 15
                    k += (r >> 4) + 1
                    if k > 64:
                        raise JpegError("coefficient index out of range")
                    cnt -= s
                    v = (buf >> cnt) & ((1 << s) - 1)
                    if v < (1 << (s - 1)):
                        v -= (1 << s) - 1
                    plane[base + zz1[k]] = v
                elif r == 16:  # ZRL
                    k += 16
                else:  # EOB (libjpeg also ends the block on 0x10..0xE0)
                    break
    except OverflowError:
        raise JpegError("coefficient out of range") from None
    except TypeError:  # an entry of None: no code starts with these bits
        raise JpegError("invalid Huffman code") from None
    return _refill_check(wi * 4, cnt, real)


def _decode_dc_first(words, real, slots, bases, dcl, planes, al):
    nw = len(words)
    buf = cnt = wi = 0
    preds = [0] * len(planes)
    try:
        for slot, base in zip(slots, bases, strict=True):
            if cnt < 32:
                buf = ((buf & ((1 << cnt) - 1)) << 32) | (words[wi] if wi < nw else 0)
                wi += 1
                cnt += 32
            n, s, v = dcl[slot][(buf >> (cnt - 16)) & 0xFFFF]
            cnt -= n
            if v is None:
                cnt -= s
                v = (buf >> cnt) & ((1 << s) - 1)
                if v < (1 << (s - 1)):
                    v -= (1 << s) - 1
            if v:
                preds[slot] += v
            planes[slot][base] = preds[slot] << al
    except OverflowError:
        raise JpegError("coefficient out of range") from None
    except TypeError:
        raise JpegError("invalid Huffman code") from None
    return _refill_check(wi * 4, cnt, real)


def _decode_dc_refine(words, real, slots, bases, planes, al):
    nw = len(words)
    buf = cnt = wi = 0
    p1 = 1 << al
    for slot, base in zip(slots, bases, strict=True):
        if cnt < 1:
            buf = words[wi] if wi < nw else 0
            wi += 1
            cnt = 32
        cnt -= 1
        if (buf >> cnt) & 1:
            planes[slot][base] |= p1
    return _refill_check(wi * 4, cnt, real)


def _decode_ac_first(words, real, bases, ac, plane, ss, se, al):
    zz1 = _ZZ1
    nw = len(words)
    buf = cnt = wi = 0
    eobrun = 0
    end = se + 1
    try:
        for base in bases:
            if eobrun:
                eobrun -= 1
                continue
            k = ss
            while k <= se:
                if cnt < 32:
                    buf = ((buf & ((1 << cnt) - 1)) << 32) | (words[wi] if wi < nw else 0)
                    wi += 1
                    cnt += 32
                n, r, v = ac[(buf >> (cnt - 16)) & 0xFFFF]
                cnt -= n
                if v:
                    k += r
                    if k > end:
                        raise JpegError("coefficient index out of range")
                    plane[base + zz1[k]] = v << al
                elif v is None:
                    s = r & 15
                    k += (r >> 4) + 1
                    if k > end:
                        raise JpegError("coefficient index out of range")
                    cnt -= s
                    v = (buf >> cnt) & ((1 << s) - 1)
                    if v < (1 << (s - 1)):
                        v -= (1 << s) - 1
                    plane[base + zz1[k]] = v << al
                elif r == 16:  # ZRL
                    k += 16
                else:  # end of band, and a run of further blocks that have none in this band
                    eobrun = 1 << r
                    if r:
                        cnt -= r
                        eobrun += (buf >> cnt) & ((1 << r) - 1)
                    eobrun -= 1
                    break
    except OverflowError:
        raise JpegError("coefficient out of range") from None
    except TypeError:
        raise JpegError("invalid Huffman code") from None
    return _refill_check(wi * 4, cnt, real)


def _decode_ac_refine(words, real, bases, ac, plane, ss, se, al):
    zz = ZIGZAG
    nw = len(words)
    buf = cnt = wi = 0
    eobrun = 0
    p1 = 1 << al
    m1 = -1 << al
    try:
        for base in bases:
            k = ss
            if not eobrun:
                while k <= se:
                    if cnt < 32:
                        buf = ((buf & ((1 << cnt) - 1)) << 32) | (words[wi] if wi < nw else 0)
                        wi += 1
                        cnt += 32
                    e = ac[(buf >> (cnt - 16)) & 0xFFFF]
                    if not e:
                        raise JpegError("invalid Huffman code")
                    cnt -= e >> 8
                    rs = e & 0xFF
                    r, s = rs >> 4, rs & 15
                    if s:
                        if s != 1:
                            raise JpegError("bad refinement symbol")
                        cnt -= 1
                        s = p1 if (buf >> cnt) & 1 else m1
                    elif r != 15:
                        eobrun = 1 << r
                        if r:
                            cnt -= r
                            eobrun += (buf >> cnt) & ((1 << r) - 1)
                        break
                    while k <= se:
                        i = base + zz[k]
                        cur = plane[i]
                        if cur:
                            if cnt < 1:
                                buf = (words[wi] if wi < nw else 0)
                                wi += 1
                                cnt = 32
                            cnt -= 1
                            if (buf >> cnt) & 1 and not cur & p1:
                                plane[i] = cur + (p1 if cur >= 0 else m1)
                        else:
                            r -= 1
                            if r < 0:
                                break
                        k += 1
                    if s:
                        if k > se:
                            raise JpegError("coefficient index out of range")
                        plane[base + zz[k]] = s
                    k += 1
            if eobrun:
                while k <= se:
                    i = base + zz[k]
                    cur = plane[i]
                    if cur:
                        if cnt < 1:
                            buf = (words[wi] if wi < nw else 0)
                            wi += 1
                            cnt = 32
                        cnt -= 1
                        if (buf >> cnt) & 1 and not cur & p1:
                            plane[i] = cur + (p1 if cur >= 0 else m1)
                    k += 1
                eobrun -= 1
    except OverflowError:
        raise JpegError("coefficient out of range") from None
    return _refill_check(wi * 4, cnt, real)


def _decode_scan(frame: Frame, payload: bytes, entropy: bytes, ri: int, dct: dict, act: dict, qts: dict, planes):
    if len(payload) < 1:
        raise JpegError("truncated scan header")
    ns = payload[0]
    if ns < 1 or ns > 4 or len(payload) != 4 + 2 * ns:
        raise JpegError("malformed scan header")
    ids = [c.ident for c in frame.comps]
    slots, td, ta = [], [], []
    for i in range(ns):
        cs, t = payload[1 + 2 * i], payload[2 + 2 * i]
        if cs not in ids:
            raise JpegError("scan names an unknown component")
        idx = ids.index(cs)
        if idx in slots:
            raise JpegError("component repeated in a scan")
        slots.append(idx)
        td.append(t >> 4)
        ta.append(t & 15)
    ss, se, a = payload[1 + 2 * ns], payload[2 + 2 * ns], payload[3 + 2 * ns]
    ah, al = a >> 4, a & 15
    for idx in slots:  # latch the quantisation table the way decoders do: when the component is first coded
        comp = frame.comps[idx]
        if not comp.qt.any():
            tq = frame.tq[idx]
            if tq not in qts:
                raise JpegError("missing quantisation table")
            comp.qt = qts[tq].copy()
    if len(slots) > 1 and sum(frame.comps[i].h * frame.comps[i].v for i in slots) > 10:
        raise JpegError("too many blocks in an MCU")
    slot_list, base_list, bpm = _scan_items(frame, slots)
    progressive = frame.progressive
    if progressive:
        if ss > se or se > 63 or ah > 13 or al > 13:
            raise JpegError("bad progressive scan parameters")
        if ss == 0 and se != 0:
            raise JpegError("progressive DC scan with AC coefficients")
        if ss > 0 and ns != 1:
            raise JpegError("progressive AC scan with several components")
        if ah and ah != al + 1:
            raise JpegError("bad successive approximation")
    n_mcus = len(base_list) // bpm
    # Every 0xFF of a run but the last is fill that decoders skip (libjpeg reads FF FF 00 as one data byte), so it
    # is room for data no decoder reads.
    frame.slack += sum(len(m) - 1 for m in _FILL.findall(entropy))
    parts = _RST_SPLIT.split(entropy)
    expected = -(-n_mcus // ri) if ri else 1
    if len(parts) != expected:
        raise JpegError("restart markers do not match the restart interval")
    per = ri * bpm if ri else len(base_list)
    scan_planes = [planes[i] for i in slots]
    for n, part in enumerate(parts):
        part = _STUFFED.sub(b"\xff", part.rstrip(b"\xff"))
        real = len(part)
        words = _words(part)
        sl = slot_list[n * per : (n + 1) * per]
        bs = base_list[n * per : (n + 1) * per]
        if not progressive:
            try:
                dcl = [dct[t].fast for t in td]
                acl = [act[t].fast for t in ta]
            except KeyError:
                raise JpegError("scan uses an undefined Huffman table") from None
            frame.slack += _decode_sequential(words, real, sl, bs, dcl, acl, scan_planes)
        elif ss == 0:
            if ah:
                frame.slack += _decode_dc_refine(words, real, sl, bs, scan_planes, al)
            else:
                try:
                    dcl = [dct[t].fast for t in td]
                except KeyError:
                    raise JpegError("scan uses an undefined Huffman table") from None
                frame.slack += _decode_dc_first(words, real, sl, bs, dcl, scan_planes, al)
        else:
            try:
                ac = act[ta[0]]
            except KeyError:
                raise JpegError("scan uses an undefined Huffman table") from None
            if ah:
                frame.slack += _decode_ac_refine(words, real, bs, ac.lut, scan_planes[0], ss, se, al)
            else:
                frame.slack += _decode_ac_first(words, real, bs, ac.fast, scan_planes[0], ss, se, al)
    return set(slots)


def read(data: bytes, max_pixels: int = 150_000_000) -> Frame:
    """Decode the first image in ``data`` to its quantised coefficients."""
    if not data.startswith(b"\xff\xd8"):
        raise JpegError("not a JPEG file")
    n = len(data)
    pos = 2
    qts: dict[int, np.ndarray] = {}
    dct: dict[int, _Huffman] = {}
    act: dict[int, _Huffman] = {}
    ri = 0
    frame: Frame | None = None
    planes: list[array] = []
    seen: set[int] = set()
    while True:
        if pos >= n:
            raise JpegError("missing end-of-image marker")
        if data[pos] != 0xFF:
            nxt = data.find(b"\xff", pos)
            if nxt < 0:
                raise JpegError("garbage after last segment")
            pos = nxt
            continue
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            raise JpegError("truncated marker")
        marker = data[pos]
        pos += 1
        if marker == 0xD9:
            break
        if 0xD0 <= marker <= 0xD7 or marker == 0x01:
            continue
        if marker in (0x00, 0xD8):
            raise JpegError(f"unexpected marker 0xFF{marker:02X}")
        if pos + 2 > n:
            raise JpegError("truncated segment")
        length = int.from_bytes(data[pos : pos + 2], "big")
        if length < 2 or pos + length > n:
            raise JpegError("segment overruns the file")
        payload = data[pos + 2 : pos + length]
        pos += length
        if marker in _SOF or marker in _UNSUPPORTED_SOF:
            if frame is not None:
                raise JpegError("more than one frame header")
            frame = _parse_sof(marker, payload, max_pixels)
            planes = [array("h", [0]) * c.coef.size for c in frame.comps]
        elif marker == 0xDB:
            _parse_dqt(payload, qts)
        elif marker == 0xC4:
            _parse_dht(payload, dct, act)
        elif marker == 0xDD:
            if len(payload) != 2:
                raise JpegError("bad restart interval")
            ri = int.from_bytes(payload, "big")
        elif marker == 0xDC:
            raise JpegError("DNL is not supported")
        elif marker == 0xDA:
            if frame is None:
                raise JpegError("scan before frame header")
            if frame.scans >= _MAX_SCANS:
                raise JpegError(f"more than {_MAX_SCANS} scans (a crafted file?)")
            end = _scan_end(data, pos)
            seen |= _decode_scan(frame, payload, data[pos:end], ri, dct, act, qts, planes)
            frame.scans += 1
            pos = end
    if frame is None or not frame.scans:
        raise JpegError("no image data")
    if len(seen) != len(frame.comps):
        raise JpegError("a component has no scan data")
    for comp, plane in zip(frame.comps, planes, strict=True):
        comp.coef = np.frombuffer(plane, dtype=np.int16).reshape(comp.coef.shape)  # a writable view, not a copy
    return frame


# --------------------------------------------------------------------------
# Canonical form
# --------------------------------------------------------------------------


def canonicalise_padding(frame: Frame) -> None:
    """Blocks past the edge of the picture are never shown; give them the same plain content everywhere.

    They keep the DC of the nearest visible block (so they cost almost nothing) and no AC coefficients.
    """
    for c in frame.comps:
        ph, pw = c.coef.shape[:2]
        if ph == c.blocks_h and pw == c.blocks_w:
            continue
        dc = np.pad(c.coef[: c.blocks_h, : c.blocks_w, 0], ((0, ph - c.blocks_h), (0, pw - c.blocks_w)), mode="edge")
        mask = np.ones((ph, pw), dtype=bool)
        mask[: c.blocks_h, : c.blocks_w] = False
        c.coef[mask] = 0
        c.coef[mask, 0] = dc[mask]


def _bitlen(a: np.ndarray) -> np.ndarray:
    return np.frexp(a.astype(np.float64))[1].astype(np.int64)


def _optimal_table(freq: np.ndarray) -> tuple[list[int], list[int]]:
    """Annex K.2 optimal Huffman table (the procedure libjpeg uses): (code-length counts, symbols)."""
    f = [int(x) for x in freq] + [1]  # symbol 256 reserves the all-ones code
    codesize = [0] * 257
    others = [-1] * 257
    while True:
        c1, v = -1, 1_000_000_000
        for i in range(257):
            if f[i] and f[i] <= v:
                v, c1 = f[i], i
        c2, v = -1, 1_000_000_000
        for i in range(257):
            if f[i] and f[i] <= v and i != c1:
                v, c2 = f[i], i
        if c2 < 0:
            break
        f[c1] += f[c2]
        f[c2] = 0
        codesize[c1] += 1
        while others[c1] >= 0:
            c1 = others[c1]
            codesize[c1] += 1
        others[c1] = c2
        codesize[c2] += 1
        while others[c2] >= 0:
            c2 = others[c2]
            codesize[c2] += 1
    bits = [0] * 33
    for i in range(257):
        if codesize[i]:
            bits[codesize[i]] += 1
    for i in range(32, 16, -1):
        while bits[i] > 0:
            j = i - 2
            while bits[j] == 0:
                j -= 1
            bits[i] -= 2
            bits[i - 1] += 1
            bits[j + 1] += 2
            bits[j] -= 1
    i = 16
    while bits[i] == 0:
        i -= 1
    bits[i] -= 1  # drop the reserved symbol
    symbols = [j for size in range(1, 33) for j in range(256) if codesize[j] == size]
    return bits[1:17], symbols


def _codes(counts: list[int], symbols: list[int]) -> tuple[np.ndarray, np.ndarray]:
    code = np.zeros(256, dtype=np.int64)
    size = np.zeros(256, dtype=np.int64)
    c = k = 0
    for length in range(1, 17):
        for _ in range(counts[length - 1]):
            code[symbols[k]] = c
            size[symbols[k]] = length
            k += 1
            c += 1
        c <<= 1
    return code, size


def _extra(vals: np.ndarray, sizes: np.ndarray) -> np.ndarray:
    return np.where(vals < 0, vals + (1 << sizes) - 1, vals)


def _emissions(zz: np.ndarray, seq: np.ndarray, prev_dc: int = 0):
    """Huffman symbols and raw bits of a run of blocks of one component, with keys that restore scan order.

    ``prev_dc`` is the DC value of the component's block just before the run (the DC predictor).
    """
    dc = zz[:, 0].astype(np.int64)
    diff = np.diff(dc, prepend=prev_dc)
    if np.abs(diff).max(initial=0) >= _MAX_DC_DIFF:
        raise JpegError("DC difference is too large for an 8-bit image")
    ds = _bitlen(np.abs(diff))
    dc_part = (ds, _extra(diff, ds), ds, seq * 512)
    ac = zz[:, 1:]
    nzb, nzk = np.nonzero(ac)
    k = nzk.astype(np.int64) + 1
    vals = ac[nzb, nzk].astype(np.int64)
    if np.abs(vals).max(initial=0) >= _MAX_AC:
        raise JpegError("AC coefficient is too large for an 8-bit image")
    sz = _bitlen(np.abs(vals))
    nz_seq = seq[nzb]
    prev = np.zeros_like(k)
    if k.size > 1:
        prev[1:] = np.where(nzb[1:] == nzb[:-1], k[:-1], 0)
    run = k - prev - 1
    syms = ((run & 15) << 4) | sz
    zrl = run >> 4
    last = np.zeros(zz.shape[0], dtype=np.int64)
    if k.size:
        is_last = np.ones(k.size, dtype=bool)
        is_last[:-1] = nzb[1:] != nzb[:-1]
        last[nzb[is_last]] = k[is_last]
    eob_blocks = np.nonzero(last < 63)[0]
    rep = np.repeat(np.arange(k.size), zrl)
    ac_part = (
        np.concatenate([syms, np.full(rep.size, 0xF0), np.zeros(eob_blocks.size, dtype=np.int64)]),
        np.concatenate([_extra(vals, sz), np.zeros(rep.size + eob_blocks.size, dtype=np.int64)]),
        np.concatenate([sz, np.zeros(rep.size + eob_blocks.size, dtype=np.int64)]),
        np.concatenate([nz_seq * 512 + 4 * k + 1, nz_seq[rep] * 512 + 4 * k[rep], seq[eob_blocks] * 512 + 256]),
    )
    return dc_part, ac_part


def _pack(vals: np.ndarray, lens: np.ndarray, carry: int = 0, carry_len: int = 0) -> tuple[bytes, int, int]:
    """Concatenate (value, bit length) tokens, most significant bit first, after ``carry_len`` pending bits.

    Every length must be between 1 and 32.  Returns the whole bytes and the bits left over, as (value, count),
    to pass on to the next call.
    """
    if carry_len:
        vals = np.concatenate(([carry], vals))
        lens = np.concatenate(([carry_len], lens))
    vals = vals.astype(np.uint64)
    lens = lens.astype(np.int64)
    end = np.cumsum(lens)
    total = int(end[-1])
    start = end - lens
    word = start >> 5
    # Each token lands in the 64-bit window of the 32-bit word it starts in and the next one.  Tokens never share
    # a bit, so adding their parts word by word is the same as OR-ing them.
    shifted = vals << (64 - (start & 31) - lens).astype(np.uint64)
    first = np.flatnonzero(np.diff(word, prepend=-1))
    words = np.zeros(int(word[-1]) + 2, dtype=np.uint64)
    words[word[first]] = np.add.reduceat(shifted >> np.uint64(32), first)
    words[word[first] + 1] += np.add.reduceat(shifted & np.uint64(0xFFFFFFFF), first)
    raw = words.astype(">u4").tobytes()
    whole, left = divmod(total, 8)
    return raw[:whole], (raw[whole] >> (8 - left)) if left else 0, left


def _bands(frame: Frame, per_mcu: int):
    """Rectangles of MCUs (y0, y1, x0, x1) that cover the picture in scan order, about ``_WRITE_BAND_BLOCKS`` blocks
    each: whole rows of MCUs, or pieces of one row when a row alone is larger than that."""
    row = frame.mcus_x * per_mcu
    if row <= _WRITE_BAND_BLOCKS:
        step = _WRITE_BAND_BLOCKS // row
        for y0 in range(0, frame.mcus_y, step):
            yield y0, min(frame.mcus_y, y0 + step), 0, frame.mcus_x
        return
    step = max(1, _WRITE_BAND_BLOCKS // per_mcu)
    for y in range(frame.mcus_y):
        for x0 in range(0, frame.mcus_x, step):
            yield y, y + 1, x0, min(frame.mcus_x, x0 + step)


def _segment(marker: int, payload: bytes) -> bytes:
    return bytes((0xFF, marker)) + (len(payload) + 2).to_bytes(2, "big") + payload


def write(frame: Frame) -> bytes:
    """The canonical form of ``frame``: DQT, SOF, DHT and one interleaved baseline scan (no markers around it)."""
    comps = frame.comps
    if sum(c.h * c.v for c in comps) > 10:
        raise JpegError("too many blocks in an MCU for an interleaved scan")
    canonicalise_padding(frame)
    nonzero = sum(int(np.count_nonzero(c.coef)) for c in comps)
    blocks = sum(c.coef.shape[0] * c.coef.shape[1] for c in comps)
    need = _WRITE_BYTES_PER_SYMBOL * (2 * nonzero + 2 * blocks)  # zero runs and end-of-block marks included
    if need > DCT_MEMORY_BUDGET:
        raise JpegError(
            f"too large for the canonical writer ({frame.width}x{frame.height} pixels, {nonzero / 1e6:.1f} million "
            f"non-zero coefficients would need about {need / (1 << 30):.1f} GiB of memory)"
        )
    per_mcu = sum(c.h * c.v for c in comps)
    sets = [0 if i == 0 else 1 for i in range(len(comps))]
    dc_hist = [np.zeros(256, dtype=np.int64) for _ in range(2)]
    ac_hist = [np.zeros(256, dtype=np.int64) for _ in range(2)]
    # First pass, band by band: every symbol in scan order, as (table * 256 + symbol, extra bits), and the
    # histograms the optimal tables are built from.  Table 2s is set s's DC table, 2s + 1 its AC table.
    bands = []
    last_dc = [0] * len(comps)
    for y0, y1, x0, x1 in _bands(frame, per_mcu):
        n_mcus = (y1 - y0) * (x1 - x0)
        index, extra, key = [], [], []
        offset = 0
        for i, c in enumerate(comps):
            hv = c.h * c.v
            band = c.coef[y0 * c.v : y1 * c.v, x0 * c.h : x1 * c.h]
            zz = band.reshape(y1 - y0, c.v, x1 - x0, c.h, 64).transpose(0, 2, 1, 3, 4).reshape(-1, 64)[:, _ZIG]
            t = np.arange(n_mcus * hv, dtype=np.int64)
            seq = (t // hv) * per_mcu + offset + t % hv
            offset += hv
            dc_part, ac_part = _emissions(zz, seq, last_dc[i])
            last_dc[i] = int(zz[-1, 0])
            dc_hist[sets[i]] += np.bincount(dc_part[0], minlength=256)
            ac_hist[sets[i]] += np.bincount(ac_part[0], minlength=256)
            for table, (sym, ex, _bits, ky) in ((2 * sets[i], dc_part), (2 * sets[i] + 1, ac_part)):
                index.append(sym + 256 * table)
                extra.append(ex)
                key.append(ky)
        order = np.argsort(np.concatenate(key), kind="stable")
        bands.append((np.concatenate(index)[order].astype(np.uint16), np.concatenate(extra)[order].astype(np.uint16)))
    used = sorted(set(sets))
    dc_tabs = {s: _optimal_table(dc_hist[s]) for s in used}
    ac_tabs = {s: _optimal_table(ac_hist[s]) for s in used}
    # Lookup tables over (table * 256 + symbol): the code, its length, and how many extra bits follow it (a DC
    # symbol is that count; an AC symbol keeps it in its low four bits).
    code_of = np.zeros(1024, dtype=np.uint64)
    code_len = np.zeros(1024, dtype=np.int64)
    sym = np.arange(256, dtype=np.int64)
    extra_len = np.concatenate([sym, sym & 15] * 2)
    for s in used:
        for table, tab in ((2 * s, dc_tabs[s]), (2 * s + 1, ac_tabs[s])):
            cv, cs = _codes(*tab)
            code_of[256 * table : 256 * table + 256] = cv
            code_len[256 * table : 256 * table + 256] = cs
    # Second pass: each code followed by its extra bits as one token (at most 16 + 11 bits), packed band by band.
    pieces = []
    carry = carry_len = 0
    for n in range(len(bands)):
        index, extra = bands[n]
        bands[n] = None
        bits = extra_len[index]
        tokens = (code_of[index] << bits.astype(np.uint64)) | extra
        packed, carry, carry_len = _pack(tokens, code_len[index] + bits, carry, carry_len)
        pieces.append(packed)
    if carry_len:
        pad = 8 - carry_len
        pieces.append(bytes(((carry << pad) | ((1 << pad) - 1),)))  # pad the last byte with ones
    entropy = b"".join(pieces).replace(b"\xff", b"\xff\x00")

    tables: list[np.ndarray] = []
    tq_of = []
    for c in comps:
        for j, t in enumerate(tables):
            if np.array_equal(t, c.qt):
                tq_of.append(j)
                break
        else:
            tq_of.append(len(tables))
            tables.append(c.qt)
    if len(tables) > 4:
        raise JpegError("too many distinct quantisation tables")
    wide = any(int(t.max()) > 255 for t in tables)
    out = bytearray()
    for j, t in enumerate(tables):
        zzq = t[_ZIG]
        if wide:
            out += _segment(0xDB, bytes((0x10 | j,)) + zzq.astype(">u2").tobytes())
        else:
            out += _segment(0xDB, bytes((j,)) + zzq.astype(np.uint8).tobytes())
    rgb = [c.ident for c in comps] == [82, 71, 66]
    ids = [c.ident for c in comps] if rgb else list(range(1, len(comps) + 1))
    sof = bytes((8,)) + frame.height.to_bytes(2, "big") + frame.width.to_bytes(2, "big") + bytes((len(comps),))
    for c, ident, tq in zip(comps, ids, tq_of, strict=True):
        sof += bytes((ident, (c.h << 4) | c.v, tq))
    out += _segment(0xC1 if wide else 0xC0, sof)
    for s in used:
        for tc, tab in ((0, dc_tabs[s]), (1, ac_tabs[s])):
            counts, symbols = tab
            out += _segment(0xC4, bytes(((tc << 4) | s,)) + bytes(counts) + bytes(symbols))
    sos = bytes((len(comps),))
    for ident, s in zip(ids, sets, strict=True):
        sos += bytes((ident, (s << 4) | s))
    sos += bytes((0, 63, 0))
    out += _segment(0xDA, sos)
    out += entropy
    return bytes(out)


# --------------------------------------------------------------------------
# Scrubbing
# --------------------------------------------------------------------------


@dataclass
class ScrubStats:
    changed: int = 0  # coefficients whose value changed
    nonzero: int = 0  # non-zero coefficients before
    psnr: float | None = None  # estimated PSNR (dB) of the scrubbed picture against the input, None if unchanged
    per_component: list[float] = field(default_factory=list)
    before: list[np.ndarray] = field(default_factory=list, repr=False)  # each component's coefficients before


def scrub(frame: Frame, rng: np.random.Generator) -> ScrubStats:
    """Destroy payloads stored in the parity of quantised DCT coefficients, in place.

    Every coefficient (DC and AC, every component) is mapped so that its low bit no longer depends on the
    input, which is all any LSB-reading extractor sees.  Coefficients are grouped in the pairs ``{2k, 2k+1}``
    that a two's-complement LSB flip (``c ^ 1``) moves between, and the output depends on the pair only:

    * the pairs ``{-2, -1}`` and ``{0, 1}`` become 0.  This keeps the pair intact and is also the cheapest map
      that makes the *support* of the coefficients (which zeros became +-1) independent of the payload, the
      channel used by embedders that also change zeros (J-UNIWARD, UERD).  It costs one or two quantisation
      steps on each such coefficient and shrinks the file.
    * every other pair is re-drawn: ``(c & ~1) | r`` with ``r`` a fresh random bit.  The pair (everything an
      LSB replacement leaves alone) is kept and the low bit, in both the two's-complement and the
      sign-magnitude reading, is uniformly random.

    The picture error is exactly ``sum((dc * q)**2)`` per block (the JPEG DCT is orthonormal); the estimate
    in ``ScrubStats.psnr`` converts it to RGB for YCbCr images.  Blocks outside the picture are left to
    ``canonicalise_padding``.
    """
    stats = ScrubStats()
    mse = []
    for c in frame.comps:
        old = c.coef
        flip = rng.integers(0, 2, size=old.shape, dtype=np.int16)
        new = np.empty_like(old)
        q = c.qt.astype(np.int64)
        squared = 0  # the error is a whole number of quantisation steps, so it is summed exactly
        for top, bottom in _block_rows(old):
            o = old[top:bottom]
            pair = o >> 1
            n = np.where((pair == 0) | (pair == -1), 0, (o & np.int16(-2)) | flip[top:bottom]).astype(np.int16)
            # The pair {-1024, -1023} would let the draw land on -1024, which no 8-bit picture can hold in an AC
            # position; it stays -1023, still a function of the pair alone.
            n[..., 1:] = np.maximum(n[..., 1:], -(_MAX_AC - 1))
            new[top:bottom] = n
            seen = max(0, min(bottom, c.blocks_h) - top)
            err = (n[:seen, : c.blocks_w].astype(np.int64) - o[:seen, : c.blocks_w]) * q
            squared += int((err * err).sum())
            stats.changed += int(np.count_nonzero(n != o))
            stats.nonzero += int(np.count_nonzero(o))
        mse.append(squared / (c.blocks_h * c.blocks_w * 64))
        stats.before.append(old)
        c.coef = new
    stats.per_component = mse
    if len(frame.comps) == 3:  # YCbCr to RGB: the squared gains of each channel on Y, Cb, Cr
        total = (3 * mse[0] + 3.258 * mse[1] + 2.475 * mse[2]) / 3
    else:
        total = sum(mse) / len(mse)
    stats.psnr = round(10 * float(np.log10(255.0**2 / total)), 2) if total > 0 else None
    return stats


def visible_equal(a: Frame, b: Frame) -> bool:
    """Same geometry, tables and every coefficient of every block that is part of the picture."""
    if (a.width, a.height, a.mcus_x, a.mcus_y, len(a.comps)) != (b.width, b.height, b.mcus_x, b.mcus_y, len(b.comps)):
        return False
    return all(
        x.h == y.h
        and x.v == y.v
        and np.array_equal(x.qt, y.qt)
        and np.array_equal(x.coef[: x.blocks_h, : x.blocks_w], y.coef[: y.blocks_h, : y.blocks_w])
        for x, y in zip(a.comps, b.comps, strict=True)
    )


def check_scrub(frame: Frame, before: list[np.ndarray]) -> str | None:
    """None when ``frame`` (read back from the written file) is exactly what ``scrub`` promises, else why not.

    Every visible coefficient must be 0 where the input was -2..1, and elsewhere must share its two's-complement
    pair with the input (``c >> 1``), so only the low bit may differ.
    """
    for i, (c, old) in enumerate(zip(frame.comps, before, strict=True)):
        survived = moved = False
        for top, bottom in _block_rows(c.coef[: c.blocks_h]):
            new = c.coef[top:bottom, : c.blocks_w].astype(np.int32)
            was = old[top:bottom, : c.blocks_w].astype(np.int32)
            small = (was >= -2) & (was <= 1)
            survived = survived or bool((new[small] != 0).any())
            moved = moved or bool(((new[~small] >> 1) != (was[~small] >> 1)).any())
        if survived:
            return f"component {i}: a coefficient between -2 and 1 survived"
        if moved:
            return f"component {i}: a coefficient moved by more than its low bit"
    return None


def _block_rows(coef: np.ndarray, budget: int = 1 << 18):
    """Row ranges of a (rows, cols, 64) coefficient array, about ``budget`` coefficients each."""
    step = max(1, budget // max(1, coef.shape[1] * 64))
    for top in range(0, coef.shape[0], step):
        yield top, min(coef.shape[0], top + step)


def squared_error(a: np.ndarray, b: np.ndarray) -> int:
    """Sum of squared differences between two integer pictures (or parts of them) of the same shape."""
    if a.shape != b.shape:
        raise ValueError("pictures differ in shape")
    sse = 0
    rows = max(1, (1 << 20) // max(1, a[0].size))
    for top in range(0, a.shape[0], rows):
        d = a[top : top + rows].astype(np.int64) - b[top : top + rows]
        sse += int((d * d).sum())
    return sse


def psnr_of(sse: int, samples: int) -> float | None:
    """PSNR in dB of 8-bit samples with this total squared error (None when it is zero)."""
    if sse == 0:
        return None
    return round(10 * float(np.log10(255.0**2 / (sse / samples))), 2)


def psnr(a: np.ndarray, b: np.ndarray) -> float | None:
    """PSNR in dB between two decoded 8-bit pictures of the same shape (None when identical)."""
    return psnr_of(squared_error(a, b), a.size)

"""The inspector's work stays bounded by the size of the file: counts read from a file are checked against the box or
directory that holds them, and every loop over them ticks the parse deadline."""

import struct
import time

from imgstrip import cli, inspect
from imgstrip.inspect import inspect_bytes


def box(typ: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + typ + payload


def heif(meta_children: bytes, tail: int = 200 * 1024) -> bytes:
    ftyp = box(b"ftyp", b"heic" + b"\0\0\0\0" + b"mif1heic")
    hdlr = box(b"hdlr", b"\0" * 8 + b"pict" + b"\0" * 13)
    meta = box(b"meta", b"\0\0\0\0" + hdlr + meta_children)
    return ftyp + meta + box(b"mdat", b"\0" * tail)


def timed(data: bytes):
    start = time.monotonic()
    report = inspect_bytes(data)
    return report, time.monotonic() - start


def test_item_reference_count_must_fit_its_box():
    # 2,000 reference boxes of 12 bytes, each declaring 65,535 targets read from the bytes after it.
    refs = b"".join(struct.pack(">I4sHH", 12, b"dimg", 1, 0xFFFF) for _ in range(2000))
    report, took = timed(heif(box(b"iref", b"\0\0\0\0" + refs)))
    assert report.error and "item reference overruns its box" in report.error
    assert took < 5


def test_item_property_association_count_must_fit_its_box():
    ipma = box(b"ipma", b"\0\0\0\0" + struct.pack(">I", 0x10000000) + struct.pack(">HB", 1, 0))
    report, took = timed(heif(box(b"iprp", ipma * 300)))
    assert report.error and "item property associations overrun their box" in report.error
    assert took < 5


def test_reversed_chain_of_derived_image_references_resolves_in_linear_time():
    k = 20000
    items = {i: {"type": b"hvc1", "name": b"", "ctype": b""} for i in range(k + 1)}
    refs = [(b"dimg", i, [i + 1]) for i in reversed(range(k))]
    ctx = {"items": items, "props": [], "assoc": {}, "refs": refs, "primary": 0, "iloc": {}, "mdat": []}
    report = inspect.Report("HEIF")
    start = time.monotonic()
    inspect._heif_items(b"", report, ctx)
    assert time.monotonic() - start < 5
    assert not [f for f in report.findings if "image" in f.label.lower()]  # every item is a tile of the primary


def tiff(entries: list[tuple[int, int, int, int]], data: bytes) -> bytes:
    """A little-endian TIFF with one IFD at offset 8 and ``data`` after it; values are (tag, type, count, value)."""
    ifd = struct.pack("<H", len(entries))
    for tag, typ, count, value in sorted(entries):
        ifd += struct.pack("<HHII", tag, typ, count, value)
    ifd += struct.pack("<I", 0)
    return b"II*\0" + struct.pack("<I", 8) + ifd + data


def test_compression_tag_is_read_once_not_once_per_strip():
    strips = compressions = 50000
    data_at = 8 + 2 + 12 * 5 + 4
    region = data_at
    blob = tiff(
        [
            (256, 3, 1, 1),
            (257, 3, 1, 1),
            (259, 3, compressions, region),  # a Compression tag with 50,000 values over a zero region
            (273, 4, strips, region),  # 50,000 strips, all at offset 0
            (279, 4, strips, region),
        ],
        b"\0" * (4 * strips),
    )
    report, took = timed(blob)
    assert took < 10, f"{took:.1f}s"
    assert report.info.get("size") == (1, 1)


def test_overlapping_sub_directories_are_refused():
    pattern = b"\xff\x0f" + b"\x01\x00\x01\x00" + b"\0" * 6  # every 12-byte step reads as an IFD of 4,095 entries
    region = pattern * 25000
    pointers = 20000
    header = 8 + 2 + 12 + 4
    region_at = header + 4 * pointers
    blob = tiff(
        [(330, 4, pointers, header)],
        struct.pack(f"<{pointers}I", *(region_at + 12 * i for i in range(pointers))) + region,
    )
    report, took = timed(blob)
    assert report.error and "image directories overlap far beyond the size of the file" in report.error
    assert took < 10, f"{took:.1f}s"


def test_batch_memory_estimate_parses_file_heads_in_the_sandbox(monkeypatch):
    seen = []

    def isolated(data):
        seen.append(len(data))
        return inspect.Report("PNG")

    monkeypatch.setattr(cli, "inspect_isolated", isolated)
    assert cli._header_size(b"\x89PNG\r\n\x1a\n") is None
    assert seen == [8]

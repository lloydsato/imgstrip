"""Command-line interface."""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import errno
import functools
import getpass
import hashlib
import itertools
import json
import os
import re
import secrets
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

from . import __version__, sandbox, stego
from .core import (
    DEFAULT_MAX_PIXELS,
    EXTENSIONS,
    OUTPUT_FORMATS,
    Options,
    StripError,
    check_accepted,
    inspect_isolated,
    set_accepted,
    set_trial_threads,
    strip_image,
)
from .fileio import replace_atomic, write_new

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_FOUND = 0, 1, 2, 3
STDIO = "-"
RAW_EXTENSIONS = {
    ".cr2",
    ".cr3",
    ".crw",
    ".nef",
    ".nrw",
    ".arw",
    ".srf",
    ".sr2",
    ".dng",
    ".orf",
    ".rw2",
    ".raf",
    ".pef",
    ".ptx",
    ".srw",
    ".x3f",
    ".3fr",
    ".fff",
    ".iiq",
    ".mos",
    ".mrw",
    ".erf",
    ".kdc",
    ".dcr",
    ".rwl",
}
IMAGE_EXTENSIONS = (
    RAW_EXTENSIONS
    | {e for exts in EXTENSIONS.values() for e in exts}
    | {
        ".psd",
        ".psb",
        ".ico",
        ".cur",
        ".icns",
        ".tga",
        ".qoi",
        ".jp2",
        ".j2k",
        ".jpx",
        ".pcx",
        ".sgi",
        ".rgb",
        ".ppm",
        ".pgm",
        ".pbm",
        ".pnm",
        ".dds",
        ".jxl",
        ".svg",
        ".eps",
        ".xcf",
        ".exr",
        ".hdr",
    }
)
_IMAGE_MAGIC = (
    b"8BPS",
    b"\x00\x00\x01\x00",
    b"\x00\x00\x02\x00",
    b"qoif",
    b"\x00\x00\x00\x0cjP  ",
    b"\xff\x4f\xff\x51",
    b"\xff\x0a",
    b"\x00\x00\x00\x0cJXL ",
    b"icns",
    b"DDS ",
    b"P1",
    b"P2",
    b"P3",
    b"P4",
    b"P5",
    b"P6",
    b"FUJIFILM",
)


def looks_like_image(path: str, data: bytes) -> bool:
    """Used to decide whether a failure during a directory walk is worth reporting."""
    from .inspect import sniff_format

    if Path(path).suffix.lower() in IMAGE_EXTENSIONS or sniff_format(data):
        return True
    return any(data.startswith(m) for m in _IMAGE_MAGIC) or data[4:8] == b"ftyp"


@dataclass
class Task:
    source: str  # path or "-"
    root: Path | None  # directory the file was discovered in (for mirroring)
    from_walk: bool = False
    # (st_dev, st_ino) of the file and of its folder when -r found them: a walked entry that is later swapped for a
    # link, a pipe or another file or folder no longer matches, and is refused instead of followed.
    ident: tuple[int, int] | None = None
    dir_ident: tuple[int, int] | None = None


@dataclass
class Outcome:
    task: Task
    status: str  # cleaned | checked | skipped | failed
    destination: str | None = None
    message: str = ""
    payload: dict = field(default_factory=dict)


# --------------------------------------------------------------------------
# Argument parsing
# --------------------------------------------------------------------------


# Text that came from a file name, a path or a file's own contents must never act on the terminal that shows it:
# an escape sequence in a name could clear the screen, retitle the window or forge a "cleaned" line, and a right-to-left
# override could make a name read backwards.  Every human-readable line is passed through ``safe_text``; ``--json``
# output is escaped by the JSON encoder instead.
_UNSAFE_TEXT = re.compile("[\x00-\x1f\x7f-\x9f\ud800-\udfff\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def safe_text(text: str) -> str:
    """``text`` with control characters, lone surrogates (bytes of a name that is not UTF-8) and bidirectional
    overrides written out as ``\\x1b`` or ``\\u202e``, so they show up instead of acting."""

    def write_out(match: re.Match) -> str:
        code = ord(match.group())
        return f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}"

    return _UNSAFE_TEXT.sub(write_out, text)


def _say(text: str = "", file=None) -> None:
    """``print`` for lines meant for a person's terminal."""
    print(safe_text(text), file=file if file is not None else sys.stdout)


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="imgstrip",
        description=(
            "Remove ALL metadata and hidden data from images by rebuilding them from their pixels. "
            "Every output is re-parsed and re-decoded to prove it is clean before it is written."
        ),
        epilog=(
            "examples:\n"
            "  imgstrip photo.jpg                 -> photo.clean.jpg\n"
            "  imgstrip -r ~/Pictures -o ~/clean  mirror a folder tree\n"
            "  imgstrip -i *.png                  replace files in place (atomically)\n"
            "  imgstrip --check --deep img.png    report metadata and run steganalysis\n"
            "  imgstrip --scrub-lsb img.png       also destroy LSB steganography\n"
            "  imgstrip --scrub-alpha logo.png    also clean data hidden in the transparency channel\n"
            "  imgstrip --scrub-dct photo.jpg     also destroy JPEG DCT steganography (JSteg, F5, ...)\n"
            "  cat a.heic | imgstrip - --format jpeg > a.jpg\n"
            "\nexit status: 0 success/clean, 1 errors, 2 usage, 3 --check found data"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("paths", nargs="*", metavar="PATH", help="image files or directories ('-' reads stdin)")
    out = p.add_argument_group("output")
    out.add_argument("-o", "--output", metavar="PATH", help="output file (single input) or directory ('-' = stdout)")
    out.add_argument("-i", "--in-place", action="store_true", help="replace the original files (atomic rename)")
    out.add_argument("-s", "--suffix", default=".clean", help="suffix added before the extension (default: .clean)")
    out.add_argument(
        "--random-name", action="store_true", help="give outputs random file names (original names can leak dates)"
    )
    out.add_argument("-f", "--force", action="store_true", help="overwrite existing output files")
    out.add_argument(
        "-r",
        "--recursive",
        action="store_true",
        help="process directories recursively (hidden directories are skipped)",
    )
    proc = p.add_argument_group("processing")
    proc.add_argument(
        "--format",
        type=str.lower,
        choices=sorted({f.lower() for f in OUTPUT_FORMATS} | {"jpg", "tif", "heic"}),
        help="output format (default: same as input)",
    )
    proc.add_argument(
        "-q",
        "--quality",
        type=int,
        metavar="1-100",
        help="quality for lossy formats (default: JPEG/WebP 95, AVIF/HEIF 90)",
    )
    proc.add_argument(
        "--jpeg-lossless",
        action="store_true",
        help="strip JPEGs without re-encoding (bit-exact image data; keeps DCT-domain content)",
    )
    proc.add_argument(
        "--icc",
        choices=("convert", "sanitize", "drop"),
        default="convert",
        help="colour profiles: convert pixels to sRGB (default), embed a rebuilt anonymous profile, or drop",
    )
    proc.add_argument("--no-auto-orient", action="store_true", help="do not bake EXIF orientation into the pixels")
    proc.add_argument(
        "--scrub-lsb",
        action="store_true",
        help="replace least-significant bits to destroy LSB steganography (changes pixels by at most 1)",
    )
    proc.add_argument(
        "--scrub-alpha",
        action="store_true",
        help="clean data hidden in the transparency (alpha) channel, which --scrub-lsb leaves alone where alpha is exactly "
        "clear or opaque: alpha within --alpha-tolerance levels of fully opaque becomes exactly opaque, alpha near fully "
        "clear becomes exactly clear, and the lowest bit of the rest is randomised. Colour is not touched; off unless given",
    )
    proc.add_argument(
        "--alpha-tolerance",
        type=int,
        default=None,
        metavar="N",
        help=f"with --scrub-alpha: how many levels (of 255) from fully opaque or clear still count as such, "
        f"{stego.ALPHA_TOLERANCE_MIN} to {stego.ALPHA_TOLERANCE_MAX} (default {stego.ALPHA_TOLERANCE_DEFAULT}; an even number "
        "is rounded up to the next odd one). Larger values close wider hiding places but change faint pixels more",
    )
    proc.add_argument(
        "--scrub-dct",
        action="store_true",
        help="JPEG only: destroy steganography hidden in the DCT coefficients (JSteg, F5, steghide, J-UNIWARD, ...) "
        "by randomising coefficient parities and removing the smallest coefficients, with no pixel re-encode. Costs picture "
        "quality (the report gives the PSNR); off unless given",
    )
    proc.add_argument(
        "--jpeg-canonical",
        action="store_true",
        help="JPEG only: rebuild the compressed data from its DCT coefficients in one canonical form (removes "
        "data hidden in table layouts, padding, markers). Pixels are unchanged; coefficients are kept, so DCT "
        "steganography survives (use --scrub-dct for that)",
    )
    proc.add_argument(
        "--dct-min-psnr",
        type=float,
        default=25.0,
        metavar="DB",
        help="with --scrub-dct, refuse a picture the scrub would change by more than this (default: 25; 0 = never)",
    )
    proc.add_argument(
        "--scrub-prnu",
        action="store_true",
        help="disrupt the camera sensor fingerprint (PRNU): replace the finest grain with fresh grain, then apply a "
        "smooth random warp (moves pixels by a pixel or a few; cannot be combined with --jpeg-lossless, "
        "--jpeg-canonical or --scrub-dct)",
    )
    proc.add_argument("--optimize", action="store_true", help="try extra compression strategies for PNG output")
    proc.add_argument(
        "--independent-jpeg-check",
        action="store_true",
        help="also verify JPEG output with imgstrip's own JPEG decoder, which shares no code with the encoder "
        "(pure Python: about 0.3 s per megapixel; PNG and BMP output always get an independent reader)",
    )
    proc.add_argument(
        "--no-sandbox",
        action="store_true",
        help="decode inputs in this process instead of a separate, restricted one (faster for many small files; "
        "a decoder bug triggered by a hostile file then runs with everything this process holds)",
    )
    proc.add_argument(
        "--require-sandbox",
        action="store_true",
        help="refuse to decode unless the decoder sandbox confines its workers completely (Linux 5.13 or later with "
        "Landlock and seccomp; also IMGSTRIP_REQUIRE_SANDBOX=1); the default is to warn once and go on",
    )
    proc.add_argument(
        "--max-bytes",
        type=_positive_int,
        default=_MAX_BYTES,
        metavar="N",
        help=f"refuse input files (and standard input) larger than N bytes (default: {_MAX_BYTES >> 20} MB)",
    )
    proc.add_argument(
        "--accept",
        metavar="FORMATS",
        help="decode only these input formats, a comma-separated list such as jpeg,png (default: all supported); "
        "the others are refused before any decoder sees them",
    )
    proc.add_argument(
        "--backup-suffix",
        metavar="SUFFIX",
        help="with --in-place, keep each original next to its replacement under this suffix (the backup still holds "
        "all the metadata)",
    )
    proc.add_argument(
        "--max-pixels",
        type=_positive_int,
        default=DEFAULT_MAX_PIXELS,
        metavar="N",
        help=f"refuse images larger than N pixels (default: {DEFAULT_MAX_PIXELS // 1_000_000}M)",
    )
    cred = p.add_argument_group(
        "content credentials (C2PA, optional)",
        "Sign each cleaned image with a Content Credential that says it was sanitised by you, and how "
        "the pixels relate to the file you received. Off unless --c2pa is given. Needs: pip install 'imgstrip[c2pa]'",
    )
    cred.add_argument("--c2pa", action="store_true", help="sign each cleaned image with a Content Credential")
    cred.add_argument(
        "--c2pa-cert",
        metavar="FILE",
        help="your signing certificate chain (PEM; may also hold the key) or a PKCS#12 (.p12/.pfx) bundle",
    )
    cred.add_argument("--c2pa-key", metavar="FILE", help="the private key (PEM), if it is not in the certificate file")
    cred.add_argument(
        "--c2pa-passphrase-file",
        metavar="FILE",
        help="read the key passphrase from this file (otherwise IMGSTRIP_C2PA_PASSPHRASE, or you are asked)",
    )
    cred.add_argument("--c2pa-passphrase", metavar="TEXT", help=argparse.SUPPRESS)  # only to refuse it, see below
    cred.add_argument(
        "--c2pa-date",
        choices=("day", "minute"),
        default="day",
        help="how exactly the signing time is recorded (default: day; less is safer)",
    )
    cred.add_argument(
        "--c2pa-detail",
        choices=("minimal", "full"),
        default="minimal",
        help="full also lists what was done to the pixels and the measured fidelity",
    )
    cred.add_argument(
        "--c2pa-commit-source",
        action="store_true",
        help="add a salted commitment to the original's pixels so you can prove later which original this came "
        "from (requires --c2pa-receipt)",
    )
    cred.add_argument(
        "--c2pa-receipt",
        metavar="FILE",
        help="PRIVATE file that records the secrets needed to open each commitment (created 0600, appended to)",
    )
    cred.add_argument(
        "--c2pa-trust-anchors",
        metavar="FILE",
        help="CA certificate(s) (PEM) to treat as trusted, e.g. the C2PA Trust List or your own root",
    )
    cred.add_argument(
        "--c2pa-test-identity",
        metavar="DIR",
        help="create a throw-away TEST certificate and key in DIR and exit (credentials from it show as Unverified)",
    )
    cred.add_argument(
        "--c2pa-test-name", metavar="NAME", default="Test Newsroom", help="organisation for the test certificate"
    )
    cred.add_argument(
        "--c2pa-verify",
        action="store_true",
        help="report and verify each file's Content Credential (changes nothing); with --c2pa-original and "
        "--c2pa-receipt also audits it against the original",
    )
    cred.add_argument("--c2pa-original", metavar="FILE", help="with --c2pa-verify: the original file, for an audit")
    rec = p.add_argument_group(
        "processing record (optional)",
        "Write a small signed JSON record next to each cleaned file's evidence: SHA-256 of the original and of the "
        "cleaned file, the versions, the options, what was removed, the checks passed, the time, and an optional "
        "case reference and operator. The record names the original file: keep it with the evidence and never "
        "publish it with the image. Off unless --record is given. Signing needs: pip install 'imgstrip[record]'",
    )
    rec.add_argument(
        "--record",
        metavar="DIR",
        help="write one record per cleaned file into DIR (not the folder the cleaned files go to)",
    )
    rec.add_argument(
        "--record-key",
        metavar="FILE",
        help="your Ed25519 signing key (PEM, made by --new-record-key); without it the records are unsigned",
    )
    rec.add_argument(
        "--record-passphrase-file",
        metavar="FILE",
        help="read the key passphrase from this file (otherwise IMGSTRIP_RECORD_PASSPHRASE, or you are asked)",
    )
    rec.add_argument("--record-passphrase", metavar="TEXT", help=argparse.SUPPRESS)  # only to refuse it
    rec.add_argument("--case", metavar="TEXT", help="a case or exhibit reference to write into each record")
    rec.add_argument("--operator", metavar="TEXT", help="the name of the person running imgstrip, for each record")
    rec.add_argument(
        "--new-record-key",
        metavar="FILE",
        help="create a signing key: the private key in FILE (0600) and the public key in FILE.pub, then exit",
    )
    rec.add_argument(
        "--verify-record",
        action="store_true",
        help="check the given record files (changes nothing): is the signature intact, and does it match the key",
    )
    rec.add_argument("--record-pubkey", metavar="FILE", help="with --verify-record: the public key you trust")
    rec.add_argument("--record-original", metavar="FILE", help="with --verify-record: also compare this original")
    rec.add_argument("--record-cleaned", metavar="FILE", help="with --verify-record: also compare this cleaned file")
    mode = p.add_argument_group("modes")
    mode.add_argument("--check", action="store_true", help="only report metadata/hidden data; write nothing")
    mode.add_argument(
        "--deep",
        action="store_true",
        help="also decode the pixels (steganalysis, hidden colour, palettes), with --check or when cleaning; "
        "'not detected' is never proof that nothing is hidden",
    )
    mode.add_argument("-n", "--dry-run", action="store_true", help="process everything in memory but write nothing")
    mode.add_argument("--json", action="store_true", help="machine-readable JSON output")
    mode.add_argument("-v", "--verbose", action="store_true", help="list every removed item and action")
    mode.add_argument("--quiet", action="store_true", help="only print errors")
    mode.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=None,
        metavar="N",
        help="process N files in parallel (default: one per CPU core for batches of %d or more files)" % AUTO_PARALLEL_MIN,
    )
    mode.add_argument("--self-test", action="store_true", help="run the built-in end-to-end self test")
    mode.add_argument("--version", action="version", version=f"imgstrip {__version__}")
    return p


def options_from_args(args) -> Options:
    return Options(
        format=args.format,
        quality=args.quality,
        jpeg_lossless=args.jpeg_lossless,
        icc=args.icc,
        auto_orient=not args.no_auto_orient,
        scrub_lsb=args.scrub_lsb,
        scrub_alpha=args.scrub_alpha,
        alpha_tolerance=stego.ALPHA_TOLERANCE_DEFAULT if args.alpha_tolerance is None else args.alpha_tolerance,
        scrub_dct="full" if args.scrub_dct else "canonical" if args.jpeg_canonical else "off",
        dct_min_psnr=args.dct_min_psnr,
        scrub_prnu=args.scrub_prnu,
        optimize=args.optimize,
        max_pixels=args.max_pixels,
        independent_jpeg=args.independent_jpeg_check,
        sandbox=False if args.no_sandbox else None,
    )


# --------------------------------------------------------------------------
# File discovery and output planning
# --------------------------------------------------------------------------


def discover(paths: list[str], recursive: bool, suffix: str, problems: list[Outcome]) -> list[Task]:
    """The files to work on; a path that cannot be used is added to ``problems`` as a failed outcome."""
    tasks: list[Task] = []
    seen: set[str] = set()

    def fail(raw: str, message: str) -> None:
        problems.append(Outcome(Task(raw, None), "failed", message=message))

    for raw in paths:
        if raw == STDIO:
            tasks.append(Task(STDIO, None))
            continue
        path = Path(raw)
        if path.is_dir():
            if not recursive:
                fail(raw, "is a directory (use -r to process directories)")
                continue
            for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
                # Skip hidden directories (.git, .thumbnails, ...) and keep a stable order.
                dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
                try:
                    dir_ident = _ident(os.stat(dirpath))
                except OSError:
                    continue
                for name in sorted(filenames):
                    full = Path(dirpath) / name
                    try:
                        st = os.lstat(full)
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue  # a link, a pipe, a device: never followed or opened
                    stem = Path(name).stem
                    if suffix and stem.endswith(suffix):
                        continue  # our own output from an earlier run
                    key = os.path.realpath(full)
                    if key not in seen:
                        seen.add(key)
                        tasks.append(Task(str(full), path, from_walk=True, ident=_ident(st), dir_ident=dir_ident))
        elif path.exists():
            if not path.is_file():
                fail(raw, "not a regular file")
                continue
            key = os.path.realpath(path)
            if key not in seen:
                seen.add(key)
                tasks.append(Task(str(path), None))
        else:
            fail(raw, _why_missing(raw))
    return tasks


def _why_missing(raw: str) -> str:
    """Why ``raw`` is not there: it may be a symbolic link that goes nowhere or round in a circle."""
    try:
        os.stat(raw)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return "symbolic links lead round in a circle"
        if os.path.islink(raw):
            return "symbolic link to a file that does not exist"
    return "no such file or directory"


def _ident(st: os.stat_result) -> tuple[int, int]:
    return (st.st_dev, st.st_ino)


# Walked files are opened by walking down from the folder the user named, one name at a time, relative to the folder
# opened before it and never through a symbolic link.  Without this, a name that -r found could be swapped for a link
# (to a file or a folder elsewhere) between the walk and the read or the write, and imgstrip would follow it.
_PINNED = (
    hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd
)
_CHANGED = "changed since the folder was searched (a link, a pipe or another file took its place); skipped"


def _changed() -> OSError:
    return OSError(errno.ESTALE, _CHANGED)


def _open_walked_dir(task: Task) -> int:
    """A descriptor of the folder a walked file is in, reached from ``task.root`` without following any link, and
    still the folder that the walk saw."""
    rel = Path(task.source).relative_to(task.root)
    fd = os.open(task.root, os.O_RDONLY | os.O_DIRECTORY)  # the folder the user named: theirs to point anywhere
    try:
        for part in rel.parts[:-1]:
            try:
                nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENOENT):
                    raise _changed() from None
                raise
            os.close(fd)
            fd = nfd
        if task.dir_ident is not None and _ident(os.fstat(fd)) != task.dir_ident:
            raise _changed()
    except BaseException:
        os.close(fd)
        raise
    return fd


def _walked(task: Task) -> bool:
    return _PINNED and task.from_walk and task.root is not None and task.source != STDIO


def _open_input(task: Task) -> int:
    """Open an input file for reading: never waiting on a pipe, and, for a walked file, never through a link and only
    if it is still the file that the walk found."""
    # O_NONBLOCK: opening a named pipe must not wait for a writer that never comes (it does nothing to a file).
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if not _walked(task):
        return os.open(task.source, flags)
    dfd = _open_walked_dir(task)
    try:
        try:
            fd = os.open(Path(task.source).name, flags | os.O_NOFOLLOW, dir_fd=dfd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOENT):
                raise _changed() from None
            raise
    finally:
        os.close(dfd)
    if task.ident is not None and _ident(os.fstat(fd)) != task.ident:
        os.close(fd)
        raise _changed()
    return fd


def _fd_path(fd: int) -> str | None:
    """The path of an open folder, or None where the system cannot say."""
    try:
        if sys.platform.startswith("linux"):
            return os.readlink(f"/proc/self/fd/{fd}")
        if fcntl is not None and hasattr(fcntl, "F_GETPATH"):
            return fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024).split(b"\0", 1)[0].decode(errors="surrogateescape")
    except OSError:
        return None
    return None


def output_extension(source: str, fmt: str) -> str:
    ext = Path(source).suffix if source != STDIO else ""
    if ext.lower() in EXTENSIONS[fmt]:
        return ext
    return EXTENSIONS[fmt][0]


def names_output_file(args, single: bool) -> bool:
    """True when ``-o`` names the one output file (rather than a directory to write into)."""
    if not args.output or args.output == STDIO or not single or args.random_name:
        return False
    return not Path(args.output).is_dir() and not args.output.endswith(os.sep)


def format_from_name(path: str) -> str | None:
    """The output format a file name's extension asks for, if it names one."""
    ext = Path(path).suffix.lower()
    return next((fmt for fmt, exts in EXTENSIONS.items() if ext in exts), None)


def plan_destination(task: Task, fmt: str, args, single: bool, input_format: str | None = None) -> str:
    if args.output == STDIO or (task.source == STDIO and not args.output):
        return STDIO
    ext = output_extension(task.source, fmt)
    if args.in_place:
        # A path the user named is resolved (REFERENCE.md: -i follows a link you give it); a file that -r found is not
        # a link, and is never resolved: its name may have been swapped for one since (_write_outcome pins it).
        src = Path(os.path.abspath(task.source) if _walked(task) else os.path.realpath(task.source))
        same_format = input_format == fmt
        if not same_format and Path(task.source).suffix.lower() not in EXTENSIONS.get(fmt, ()):
            raise StripError(f"cannot replace in place: output would be {fmt}; use --output")
        return str(src)
    stem = Path(task.source).stem if task.source != STDIO else "stdin"
    if args.output:
        out = Path(args.output)
        if names_output_file(args, single):
            return str(out)
        if args.random_name:
            return str(out / (secrets.token_hex(8) + ext))
        if task.root is not None:
            rel = Path(task.source).relative_to(task.root)
            return str(out / rel.with_name(rel.stem + ext))
        return str(out / (stem + ext))
    if task.source == STDIO:
        return STDIO
    name = (secrets.token_hex(8) if args.random_name else stem + args.suffix) + ext
    return str(Path(task.source).with_name(name))


# --------------------------------------------------------------------------
# Per-file work (runs in worker processes when -j > 1)
# --------------------------------------------------------------------------


# Spawning workers costs about an interpreter start-up each, so small batches stay in-process unless -j asks.
AUTO_PARALLEL_MIN = 4


def _worker_count(requested: int | None, tasks: int, per_job: int | None = None) -> int:
    """Workers to use for `tasks` files: an explicit -j wins, otherwise one per core for real batches, but no more
    than the available memory holds when each may need ``per_job`` bytes at its peak (review item 12)."""
    if tasks < 2:
        return 1
    if requested is not None:
        return requested
    if tasks < AUTO_PARALLEL_MIN:
        return 1
    workers = max(1, min(os.cpu_count() or 1, tasks))
    available = _available_memory() if per_job else None
    if available:
        workers = max(1, min(workers, int(available * 0.75) // (per_job + WORKER_OVERHEAD)))
    return workers


def _in_process(args, tasks: list) -> bool:
    """Whether the files will certainly be worked on in this process, one at a time (see ``_worker_count``)."""
    if STDIO in args.paths or len(tasks) < 2:
        return True
    if args.jobs is not None:
        return args.jobs == 1
    return len(tasks) < AUTO_PARALLEL_MIN


# Measured with scripts/memory_table.py (docs/REFERENCE.md): the larger of the two processes' peaks, per pixel, with
# some room, and what a worker process and its decoder zygote hold before they start on a file.
PEAK_BYTES_PER_PIXEL = 12
PEAK_BYTES_PER_PIXEL_16BIT = 44
WORKER_OVERHEAD = 200 << 20
# --scrub-prnu regrains a strip at a time in a batch worker (core.set_trial_threads(1)).  Measured with
# scripts/memory_table.py --scrub-prnu, an 8-bit picture then needs about 5 to 7 bytes per pixel, which
# PEAK_BYTES_PER_PIXEL still covers, plus the strip's working memory whatever the picture's size (about 190 MB for RGB,
# 240 MB for CMYK); a 16-bit one needs about 62 bytes per pixel plus 90 MB.
PEAK_BYTES_PER_PIXEL_16BIT_PRNU = 68
PRNU_STRIP_BYTES = 256 << 20
_LARGEST = 16  # the batch's largest files (by size) whose headers are read for the estimate
_HEADER = 1 << 18


def _available_memory() -> int | None:
    """Bytes of memory available to new processes, or None when this system does not say."""
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    if sys.platform == "win32":  # pragma: no cover - Windows
        import ctypes

        class Status(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                (name, ctypes.c_ulonglong)
                for name in ("total", "avail", "page_total", "page_avail", "virt_total", "virt_avail", "ext")
            ]

        status = Status()
        status.length = ctypes.sizeof(Status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return int(status.avail)
        return None
    try:  # macOS and the other POSIX systems: half the physical memory, as a cautious stand-in
        return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 2
    except (OSError, ValueError, AttributeError):
        return None


def _header_size(head: bytes) -> tuple[int, int] | None:
    """The picture size that a file's head declares, read in the decoder sandbox (unless it is switched off) like any
    other parse of a file somebody else made: this runs before a file reaches the sandbox otherwise, in the process
    that drives the batch.  None when it cannot be read."""
    try:
        return inspect_isolated(head).info.get("size")
    except (StripError, MemoryError):
        return None


def _peak_estimate(tasks: list, max_pixels: int, scrub_prnu: bool = False) -> int | None:
    """The memory the batch's largest picture may need at its peak, from the headers of its largest files (read by
    imgstrip's pure-Python inspector, never a decoder); None when no file can be looked at.  ``scrub_prnu``: cleaned
    with --scrub-prnu, which needs more."""
    sized = []
    for index, task in enumerate(tasks):
        try:
            sized.append((os.stat(task.source).st_size, index))
        except OSError:
            continue
    peak = None
    for size, index in sorted(sized, reverse=True)[:_LARGEST]:
        # The same opening rules as _read: no waiting on a pipe, no link followed for a walked file, regular files only.
        try:
            with os.fdopen(_open_input(tasks[index]), "rb") as fh:
                if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                    continue
                head = fh.read(_HEADER)
        except OSError:
            continue
        dims = _header_size(head)
        pixels = dims[0] * dims[1] if dims else max(size * 4, 1_000_000)  # unknown: a generous guess from the size
        wide = head[:8] == b"\x89PNG\r\n\x1a\n" and len(head) > 24 and head[24] == 16
        if wide or head[:4] in (b"II*\x00", b"MM\x00*"):
            per_pixel = PEAK_BYTES_PER_PIXEL_16BIT_PRNU if scrub_prnu else PEAK_BYTES_PER_PIXEL_16BIT
        else:
            per_pixel = PEAK_BYTES_PER_PIXEL
        need = min(pixels, max_pixels) * per_pixel + (PRNU_STRIP_BYTES if scrub_prnu else 0)
        peak = need if peak is None else max(peak, need)
    return peak


_MAX_BYTES = 1 << 30  # --max-bytes: the largest input file read


def _read(source: str, task: Task | None = None) -> bytes:
    """An input file's bytes: a regular file (not a device, a pipe or a directory) or standard input, no larger than
    ``--max-bytes``; and, with ``--accept``, of a format that is accepted.  ``task`` (when ``source`` is its file)
    makes a file that -r found open only if it is still the file the walk saw (``_open_input``)."""
    if source == STDIO:
        data = sys.stdin.buffer.read(_MAX_BYTES + 1)
    else:
        fd = _open_input(task if task is not None and task.source == source else Task(source, None))
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise OSError(errno.EINVAL, "not a regular file (to read a pipe or a device, give - and use standard input)")
            if st.st_size > _MAX_BYTES:
                raise OSError(errno.EFBIG, f"larger than --max-bytes ({_MAX_BYTES >> 20} MB)")
            data = fh.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise OSError(errno.EFBIG, f"larger than --max-bytes ({_MAX_BYTES >> 20} MB)")
    try:
        check_accepted(data)
    except StripError as exc:
        raise OSError(errno.EPERM, str(exc)) from None
    return data


def _findings_payload(findings) -> list[dict]:
    return [{"category": f.category, "label": f.label, "detail": f.detail} for f in findings]


def pixel_scan(data: bytes):
    """Scan the pixels; a failure becomes a 'not scanned' verdict instead of an error."""
    from .analysis import PixelScan, scan

    try:
        return scan(data)
    except StripError as exc:
        return PixelScan([], stego.not_scanned(f"pixel analysis failed: {exc}"))
    except MemoryError:
        return PixelScan([], stego.not_scanned("pixel analysis ran out of memory"))


def check_one(task: Task, deep: bool) -> Outcome:
    try:
        data = _read(task.source, task)
    except OSError as exc:
        return Outcome(task, "failed", message=exc.strerror or str(exc))
    if not data:
        return Outcome(task, "failed", message="file is empty")
    try:
        report = inspect_isolated(data)
    except StripError as exc:
        return Outcome(task, "failed", message=str(exc))
    findings = list(report.findings)
    notes = []
    if report.format is None:
        if task.from_walk:
            return Outcome(task, "skipped", message="not a recognised image container")
        notes.append("container format not inspected (only pixel analysis available)")
    verdict = stego.not_scanned("the pixels were not scanned (add --deep to test them)")
    if deep:
        scan = pixel_scan(data)
        findings += scan.findings
        verdict = scan.verdict
    payload = {
        "format": report.format,
        "size": report.info.get("size"),
        "clean": not findings and report.error is None,
        "error": report.error,
        "findings": _findings_payload(findings),
        "steganography": verdict.as_dict(),
        "notes": notes,
    }
    if any("C2PA content credentials" in f.label for f in findings):
        try:
            from . import credentials

            if credentials.available():
                payload["credential"] = credentials.read_credential_isolated(data).as_dict()
        except Exception as exc:  # the extra verdict is informational
            notes.append(f"credential could not be read: {exc}")
    return Outcome(task, "checked", payload=payload)


def strip_one(task: Task, options: Options, args, single: bool) -> Outcome:
    try:
        data = _read(task.source, task)
    except OSError as exc:
        return Outcome(task, "failed", message=exc.strerror or str(exc))
    if task.source != STDIO and Path(task.source).suffix.lower() in RAW_EXTENSIONS:
        return Outcome(
            task, "failed", message="camera RAW files are not supported; export the photo to TIFF, PNG or JPEG first"
        )
    try:
        result = strip_image(data, options)
    except StripError as exc:
        if task.from_walk and not looks_like_image(task.source, data):
            return Outcome(task, "skipped", message="not an image")
        return Outcome(task, "failed", message=str(exc))
    except MemoryError:
        return Outcome(task, "failed", message="out of memory")
    scan = pixel_scan(data) if args.deep else None
    verdict = stego.for_output(scan.verdict if scan else None, result.lsb_scrub, copied=result.verified_exact)
    evidence = None
    if args.c2pa:
        from . import credentials

        reason = credentials.unsignable_reason(result.output_format)
        if reason:
            return Outcome(task, "failed", message=reason)
        try:
            evidence = credentials.gather_evidence(data, result, options)
        except StripError as exc:
            return Outcome(task, "failed", message=f"could not prepare the credential: {exc}")
    try:
        dest = plan_destination(task, result.output_format, args, single, result.input_format)
    except StripError as exc:
        return Outcome(task, "failed", message=str(exc))
    payload = {
        "input_format": result.input_format,
        "output_format": result.output_format,
        "size": list(result.size),
        "frames": result.frames,
        "pixels_exact": result.pixels_exact,
        "verified_by": list(result.verified_by),
        "kept": dict(result.kept),
        "bytes_in": len(data),
        "bytes_out": len(result.data),
        "removed": _findings_payload(result.removed),
        "actions": result.actions,
        "warnings": list(result.warnings),
        "steganography": verdict.as_dict(),
    }
    dct_state = stego.dct_report(result.dct_scrub, result.dct_psnr)
    if dct_state:
        payload["dct"] = dct_state
    alpha_state = stego.alpha_report(result.alpha_scrub, result.alpha_tolerance, result.alpha_pixels)
    if alpha_state:
        payload["alpha"] = alpha_state
    if verdict.payload_kept:
        payload["warnings"].append(
            "a pixel payload was detected and is still in the cleaned file: run again with --scrub-lsb to destroy it"
        )
    outcome = Outcome(task, "cleaned", destination=dest, payload=payload)
    outcome.payload["_data"] = result.data
    if args.record:
        outcome.payload["_record_input"] = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    if evidence is not None:
        outcome.payload["_evidence"] = evidence
    return outcome


def _write_outcome(outcome: Outcome, args, planned: set[str]) -> None:
    data = outcome.payload.pop("_data", None)
    if outcome.status != "cleaned" or data is None:
        return
    dest = outcome.destination
    task = outcome.task
    if dest == STDIO:
        if args.dry_run:
            return
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
        return
    pin = None
    if _walked(task) and not args.output:  # the output goes beside a file that -r found, or replaces it
        try:
            pin = _pin_walked_dir(task)
        except OSError as exc:
            outcome.status, outcome.message = "failed", exc.strerror or str(exc)
            return
    try:
        _write_file(outcome, args, planned, data, pin[1] if pin else None)
    finally:
        if pin:
            os.close(pin[0])


def _pin_walked_dir(task: Task) -> tuple[int, str]:
    """Hold open the folder of a walked file (reached without links, still the folder the walk saw) and return a
    path that keeps leading to it, whatever is done to the names above it meanwhile: on Linux the descriptor's own
    path under /proc, elsewhere the folder's real path as the system reports it."""
    fd = _open_walked_dir(task)
    actual = _fd_path(fd)
    if sys.platform.startswith("linux") and actual:
        return fd, f"/proc/self/fd/{fd}"
    return fd, actual or os.path.dirname(os.path.abspath(task.source))


def _write_file(outcome: Outcome, args, planned: set[str], data: bytes, base: str | None) -> None:
    """Write a cleaned file.  ``base``: the pinned folder of a walked file, through which every name is resolved."""
    dest = outcome.destination
    task = outcome.task
    fs_dest = os.path.join(base, os.path.basename(dest)) if base else dest
    fs_source = os.path.join(base, os.path.basename(task.source)) if base else task.source
    key = os.path.realpath(fs_dest)
    if key in planned:
        outcome.status, outcome.message = "failed", f"another input already maps to {dest}"
        return
    planned.add(key)
    source_real = os.path.realpath(fs_source) if task.source != STDIO else None
    mode = None
    if args.in_place:
        st = os.lstat(fs_source) if base else os.stat(task.source)
        if base and (not stat.S_ISREG(st.st_mode) or (task.ident is not None and _ident(st) != task.ident)):
            outcome.status, outcome.message = "failed", _CHANGED
            return
        mode = stat.S_IMODE(st.st_mode)
        if st.st_nlink > 1:
            outcome.payload["warnings"].append(
                f"{st.st_nlink - 1} other hard link(s) still point to the original, uncleaned data"
            )
    else:
        if source_real is not None and os.path.exists(fs_dest) and os.path.samefile(fs_dest, fs_source):
            outcome.status, outcome.message = "failed", "output would overwrite the input (use --in-place)"
            return
        if os.path.lexists(fs_dest) and not args.force:
            outcome.status, outcome.message = "failed", f"{dest} already exists (use --force)"
            return
    if args.dry_run:
        return
    try:
        # A new file never replaces anything, even one that appears while this file is being written; --force and
        # --in-place replace the destination with one rename.  Neither ever writes into an existing file.
        if args.in_place and args.backup_suffix:
            backup = fs_dest + args.backup_suffix
            # The original's data lives on under this name; it is not copied, so not changed.  A walked file is linked
            # as the entry itself, never through a link that took its place.
            os.link(fs_dest, backup, **({"follow_symlinks": False} if base else {}))
        if args.in_place or args.force:
            replace_atomic(fs_dest, data, mode, like=fs_dest if args.in_place else None, verify=True)
        else:
            write_new(fs_dest, data, mode)
    except FileExistsError as exc:
        if args.in_place and args.backup_suffix and exc.filename and exc.filename.endswith(args.backup_suffix):
            backup_name = dest + args.backup_suffix
            outcome.status, outcome.message = "failed", f"{backup_name} already exists; nothing was replaced"
        else:
            outcome.status, outcome.message = "failed", f"{dest} already exists (use --force)"
    except OSError as exc:
        outcome.status, outcome.message = "failed", f"cannot write {dest}: {exc.strerror or exc}"


def _work(task: Task, options: Options, args, single: bool, anchors: bytes | None = None) -> Outcome:
    if args.c2pa_verify:
        return verify_one(task, args, anchors)
    if args.check:
        return check_one(task, args.deep)
    return strip_one(task, options, args, single)


# --------------------------------------------------------------------------
# Content Credentials (optional; nothing below runs without --c2pa / --c2pa-verify)
# --------------------------------------------------------------------------


class _Usage(Exception):
    """A problem with the command line itself (reported as a usage error)."""


def _read_file(path: str, what: str) -> bytes:
    try:
        with open(path, "rb") as fh:
            return fh.read(16 << 20)
    except OSError as exc:
        raise _Usage(f"cannot read {what} {path}: {exc.strerror or exc}") from None


def _tty_prompt(prompt: str) -> str | None:
    if not sys.stdin.isatty():
        return None
    try:
        return getpass.getpass(prompt)
    except (EOFError, KeyboardInterrupt):
        return None


def _passphrase(args) -> bytes | None:
    """The key passphrase from a file or the environment, never from the command line."""
    if args.c2pa_passphrase_file:
        text = _read_file(args.c2pa_passphrase_file, "passphrase file").decode("utf-8", "replace")
        return text.rstrip("\r\n").encode("utf-8")
    env = os.environ.get("IMGSTRIP_C2PA_PASSPHRASE")
    return env.encode("utf-8") if env else None


def _warn_key_permissions(path: str) -> None:
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        return
    if os.name == "posix" and mode & 0o077:
        _say(f"warning: {path} can be read by other users (mode {mode:04o}); run: chmod 600 {path}", file=sys.stderr)


def load_signing_identity(args):
    from . import credentials

    sandbox.harden_process()  # a key is about to live in this process's memory
    if not args.c2pa_cert:
        raise _Usage(
            "--c2pa needs your signing certificate: --c2pa-cert FILE (and --c2pa-key FILE if the key is separate)"
        )
    cert = _read_file(args.c2pa_cert, "certificate")
    key = _read_file(args.c2pa_key, "key") if args.c2pa_key else None
    if args.c2pa_key:
        _warn_key_permissions(args.c2pa_key)
    if b"PRIVATE KEY" in cert or b"-----BEGIN" not in cert:  # a certificate file that also holds the key, or a .p12
        _warn_key_permissions(args.c2pa_cert)
    passphrase = _passphrase(args)
    try:
        try:
            return credentials.load_identity(cert, key, passphrase)
        except credentials.PassphraseRequired:
            if passphrase is not None:
                raise
            typed = _tty_prompt("Passphrase for the signing key: ")
            if typed is None:
                raise _Usage(
                    "the key is protected: set IMGSTRIP_C2PA_PASSPHRASE or use --c2pa-passphrase-file "
                    "(a passphrase is never accepted on the command line)"
                ) from None
            return credentials.load_identity(cert, key, typed.encode("utf-8"))
    except credentials.CredentialError as exc:
        raise _Usage(str(exc)) from None


def load_anchors(args) -> bytes | None:
    if not args.c2pa_trust_anchors:
        return None
    from . import credentials

    try:
        return credentials.load_anchors(_read_file(args.c2pa_trust_anchors, "trust-anchor file"))
    except credentials.CredentialError as exc:
        raise _Usage(str(exc)) from None


class ReceiptFile:
    """The signer's private receipts, rewritten atomically after every signed file."""

    def __init__(self, path: str):
        from . import credentials

        self.path = path
        self.items: list[dict] = []
        if os.path.exists(path):
            try:
                doc = json.loads(_read_file(path, "receipt file"))
                items = doc["receipts"]
                if doc["imgstrip_receipts"] != credentials.RECEIPT_VERSION or not isinstance(items, list):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                raise _Usage(f"{path} exists and is not an imgstrip receipt file; choose another name") from None
            self.items = items

    def add(self, receipt: dict) -> None:
        from . import credentials

        self.items.append(receipt)
        doc = json.dumps(credentials.receipts_document(self.items), indent=2).encode("utf-8")
        replace_atomic(self.path, doc, 0o600)


@dataclass
class Signing:
    identity: object
    config: object
    receipts: ReceiptFile | None
    assessment: object


def setup_signing(args) -> Signing:
    from . import credentials

    if not credentials.available():
        raise _Usage(credentials.INSTALL_HINT)
    if args.c2pa_commit_source and not args.c2pa_receipt:
        raise _Usage(
            "--c2pa-commit-source needs --c2pa-receipt FILE: without the receipt the commitment can never be opened"
        )
    if args.c2pa_receipt and not args.c2pa_commit_source:
        raise _Usage("--c2pa-receipt only makes sense with --c2pa-commit-source")
    anchors = load_anchors(args)
    identity = load_signing_identity(args)
    try:
        assessment = credentials.assess(identity, anchors)
    except credentials.CredentialError as exc:
        raise _Usage(str(exc)) from None
    errors = [n for n in assessment.notices if n.severity == "error"]
    if errors:
        raise _Usage(errors[0].message)
    receipts = ReceiptFile(args.c2pa_receipt) if args.c2pa_receipt else None
    config = credentials.Config(
        date_precision=args.c2pa_date, detail=args.c2pa_detail, commit_source=args.c2pa_commit_source, anchors=anchors
    )
    return Signing(identity, config, receipts, assessment)


def _credential_summary(signed) -> dict:
    c = signed.credential
    s = c.sanitization or {}
    return {
        "signed": True,
        "signer": c.signer,
        "signer_name": c.signer_name,
        "state": c.state,
        "label": c.label,
        "date": s.get("date"),
        "pixel_integrity": s.get("pixel_integrity"),
        "committed": "source_commitment" in s,
    }


def seal_outcome(outcome: Outcome, signing: Signing, args) -> None:
    """Sign a cleaned outcome in this (parent) process; on any failure nothing is written."""
    from . import credentials

    evidence = outcome.payload.pop("_evidence", None)
    if outcome.status != "cleaned" or evidence is None:
        return
    try:
        signed = credentials.sign(outcome.payload["_data"], evidence, signing.identity, signing.config)
    except credentials.CredentialError as exc:
        outcome.status, outcome.message = "failed", f"could not sign: {exc}"
        outcome.payload.pop("_data", None)
        return
    outcome.payload["_data"] = signed.data
    outcome.payload["bytes_out"] = len(signed.data)
    outcome.payload["credentials"] = _credential_summary(signed)
    if signed.receipt:
        outcome.payload["_receipt"] = signed.receipt
    outcome.payload["warnings"].extend(credentials.source_warnings(evidence))


def make_test_identity_files(args) -> int:
    from . import credentials

    if not credentials.available():
        raise _Usage(credentials.INSTALL_HINT)
    folder = Path(args.c2pa_test_identity)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise _Usage(f"cannot create {folder}: {exc.strerror or exc}") from None
    names = {
        "chain": folder / "test-signer-chain.pem",
        "key": folder / "test-signer-key.pem",
        "root": folder / "test-root-ca.pem",
    }
    clash = [str(p) for p in names.values() if p.exists()]
    if clash:
        raise _Usage("will not overwrite: " + ", ".join(clash))
    test = credentials.make_test_identity(args.c2pa_test_name)
    try:
        write_new(names["chain"], test.chain_pem)
        write_new(names["key"], test.key_pem, 0o600)
        write_new(names["root"], test.root_pem)
    except FileExistsError as exc:
        raise _Usage(f"will not overwrite: {exc.filename}") from None
    _say(f"created a TEST identity for '{args.c2pa_test_name}' in {folder}:")
    _say(f"  {names['chain'].name}   signing certificate   (--c2pa-cert)")
    _say(f"  {names['key'].name}     private key           (--c2pa-key)")
    _say(f"  {names['root'].name}        test root CA          (--c2pa-trust-anchors)")
    print("Credentials made with it are cryptographically valid but UNTRUSTED: public viewers show 'Unverified'.")
    print("Use it to try the feature. For publication, use a certificate from an authority on the C2PA Trust List.")
    return EXIT_OK


def verify_one(task: Task, args, anchors: bytes | None) -> Outcome:
    from . import credentials

    try:
        data = _read(task.source, task)
    except OSError as exc:
        return Outcome(task, "failed", message=exc.strerror or str(exc))
    if not data:
        return Outcome(task, "failed", message="file is empty")
    try:
        cred = credentials.read_credential_isolated(data, anchors)
    except credentials.CredentialError as exc:
        return Outcome(task, "failed", message=str(exc))
    if not cred.present and task.from_walk and credentials.sniff_format(data) is None:
        return Outcome(task, "skipped", message="not a recognised image container")
    payload = {"format": cred.format, "credential": cred.as_dict()}
    ok = cred.present and cred.state in ("Valid", "Trusted") and cred.imgstrip and cred.pixels_only
    if args.c2pa_original:
        try:
            original = _read(args.c2pa_original)
            receipts = json.loads(_read_file(args.c2pa_receipt, "receipt file")) if args.c2pa_receipt else {}
            audit = credentials.audit(data, original, receipts, anchors, args.max_pixels)
        except (OSError, _Usage, ValueError, StripError) as exc:
            return Outcome(task, "failed", message=f"audit failed: {exc}")
        payload["audit"] = {
            "receipt_found": audit.receipt_found,
            "commitment_ok": audit.commitment_ok,
            "claimed": audit.claimed,
            "measured": audit.measured,
            "consistent": audit.consistent,
            "psnr_db": audit.psnr_db,
            "ok": audit.ok,
            "problems": audit.problems,
        }
        ok = ok and audit.ok
    return Outcome(task, "verified" if ok else "unverified", payload=payload)


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------


def _human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def _credential_lines(cred: dict) -> list[str]:
    """Plain-language lines about one credential, as a public viewer would see it."""
    if not cred.get("present"):
        return ["no Content Credentials"]
    lines = []
    who = cred.get("signer") or "an unknown signer"
    if cred.get("signer_name") and cred["signer_name"] != cred.get("signer"):
        who += f" ({cred['signer_name']})"
    lines.append(f"credential: {cred['label']}; signed by {who}")
    s = cred.get("sanitization")
    if s:
        lines.append(f"sanitised {s['date']}; pixels: {_PIXEL_WORDS[s['pixel_integrity']]}")
        if s.get("operations"):
            lines.append("operations: " + ", ".join(s["operations"]))
        if s.get("psnr_db") is not None:
            lines.append(f"measured fidelity: {s['psnr_db']} dB PSNR")
        if s.get("source_declared_ai_generated"):
            lines.append("the original's credentials declared the image AI-generated")
        if "source_commitment" in s:
            lines.append("holds a sealed commitment to the original (auditable with its receipt)")
        lines.append("this credential vouches for the processing only, not for the image's origin or authenticity")
    if cred.get("declared_ai") and not s:
        lines.append("declares the image AI-generated")
    if cred.get("pixels_only"):
        lines.append("the file holds nothing but the picture and this credential")
    for item in cred.get("other", []):
        lines.append(f"also in the file: [{item['category']}] {item['label']}")
    for p in cred.get("problems", []):
        lines.append(f"problem: {p}")
    for n in cred.get("notes", []):
        lines.append(f"note: {n}")
    return lines


def _stego_line(v: dict) -> str:
    """One report line for a steganography verdict (see stego.py for the four states)."""
    text = f"steganography: {v['headline']}: {v['summary']}"
    if v["state"] != stego.NOT_SCANNED:  # the reason already says nothing was tested
        text += f". {v['caveat']}"
    return text


_PIXEL_WORDS = {
    "identical": "identical to the file received",
    "equivalent": "same picture, re-encoded (not bit-identical)",
    "altered": "deliberately altered to protect the source",
}


class Reporter:
    def __init__(self, args):
        self.args = args
        self.stream = sys.stderr if (args.output == STDIO or STDIO in args.paths) and not args.check else sys.stdout
        self.records: list[dict] = []
        self.extra: dict = {}

    def emit(self, o: Outcome) -> None:
        name = "<stdin>" if o.task.source == STDIO else o.task.source
        record = {"file": name, "status": o.status}
        if o.destination:
            record["output"] = "<stdout>" if o.destination == STDIO else o.destination
        if o.message:
            record["message"] = o.message
        record.update({k: v for k, v in o.payload.items() if not k.startswith("_")})
        self.records.append(record)
        if self.args.json:
            return
        a = self.args
        p = self.stream
        if o.status == "failed":
            _say(f"FAILED   {name}: {o.message}", file=sys.stderr)
            return
        if a.quiet:
            return
        if o.status == "skipped":
            if a.verbose:
                _say(f"skipped  {name}: {o.message}", file=p)
            return
        if o.status in ("verified", "unverified"):
            pl = o.payload
            word = "ok" if o.status == "verified" else "PROBLEM"
            _say(f"{word:<8} {name} ({pl.get('format') or 'unknown'})", file=p)
            for line in _credential_lines(pl["credential"]):
                _say(f"           {line}", file=p)
            audit = pl.get("audit")
            if audit:
                if audit["ok"]:
                    _say(
                        f"           audit: the original matches; pixels {_PIXEL_WORDS.get(audit['measured'], audit['measured'])}",
                        file=p,
                    )
                else:
                    for problem in audit["problems"] or ["the audit did not pass"]:
                        _say(f"           audit problem: {problem}", file=p)
            return
        if o.status == "checked":
            pl = o.payload
            size = f" {pl['size'][0]}x{pl['size'][1]}" if pl.get("size") else ""
            fmt = pl.get("format") or "unknown"
            if pl["clean"]:
                _say(f"clean    {name} ({fmt}{size})", file=p)
            else:
                n = len(pl["findings"])
                _say(f"FOUND    {name} ({fmt}{size}): {n} item(s)", file=p)
                for f in pl["findings"]:
                    detail = f": {f['detail']}" if f["detail"] else ""
                    _say(f"           [{f['category']}] {f['label']}{detail}", file=p)
            if pl.get("error"):
                _say(f"           [structure] {pl['error']}", file=p)
            for note in pl.get("notes", []):
                _say(f"           note: {note}", file=p)
            _say(f"           {_stego_line(pl['steganography'])}", file=p)
            if pl.get("credential"):
                for line in _credential_lines(pl["credential"]):
                    _say(f"           {line}", file=p)
            return
        pl = o.payload
        dest = "<stdout>" if o.destination == STDIO else ("(in place)" if a.in_place else o.destination)
        verb = "would clean" if a.dry_run else "cleaned"
        sizes = f"{_human_size(pl['bytes_in'])} -> {_human_size(pl['bytes_out'])}"
        _say(f"{verb:<8} {name} -> {dest}  ({pl['output_format']} {pl['size'][0]}x{pl['size'][1]}, {sizes})", file=p)
        removed = pl["removed"]
        if a.verbose:
            for f in removed:
                detail = f": {f['detail']}" if f["detail"] else ""
                _say(f"           - removed [{f['category']}] {f['label']}{detail}", file=p)
            for act in pl["actions"]:
                _say(f"           * {act}", file=p)
            _say(f"           verified by: {', '.join(pl['verified_by'])}", file=p)
            if pl["kept"]:
                kept = ", ".join(f"{k} {v}" for k, v in pl["kept"].items())
                _say(f"           kept from the input: {kept}", file=p)
        elif removed:
            labels = []
            for f in removed:
                if f["label"] not in labels:
                    labels.append(f["label"])
            _say(f"           removed: {', '.join(labels)}", file=p)
        verdict = pl["steganography"]
        if a.deep or a.verbose or verdict["state"] in (stego.SCRUBBED, stego.DETECTED):
            _say(f"           {_stego_line(verdict)}", file=p)
        if pl.get("dct"):
            d = pl["dct"]
            _say(f"           jpeg coefficients: {d['headline']}: {d['summary']}. {d['caveat']}", file=p)
        if pl.get("alpha"):
            al = pl["alpha"]
            _say(f"           transparency: {al['headline']}: {al['summary']}. {al['caveat']}", file=p)
        for w in pl["warnings"]:
            _say(f"           warning: {w}", file=p)
        rec = pl.get("record")
        if rec:
            how = f"signed, key {rec['key_id'][:16]}" if rec["signed"] else "UNSIGNED"
            _say(f"           record: {rec['path']} ({how})", file=p)
        cred = pl.get("credentials")
        if cred:
            who = cred["signer"] or "unknown signer"
            _say(
                f"           signed: {who}, {cred['date']}, pixels {_PIXEL_WORDS[cred['pixel_integrity']]} [{cred['label']}]",
                file=p,
            )

    def summary(self, counts: dict[str, int]) -> None:
        if self.args.json:
            json.dump(
                {"files": self.records, "summary": counts, **self.extra},
                sys.stdout if self.stream is sys.stdout else sys.stderr,
                indent=2,
                default=str,
            )
            print(file=sys.stdout if self.stream is sys.stdout else sys.stderr)
            return
        if self.args.quiet or sum(counts.values()) <= 1:
            return
        parts = [f"{v} {k}" for k, v in counts.items() if v]
        print("summary: " + ", ".join(parts), file=self.stream)


# --------------------------------------------------------------------------
# Processing record (optional; nothing below runs without --record, --new-record-key or --verify-record)
# --------------------------------------------------------------------------


@dataclass
class Recording:
    directory: str
    signer: object | None  # a record.Signer, or None for unsigned records


def _record_passphrase(args) -> bytes | None:
    """The record-key passphrase from a file or the environment, never from the command line."""
    if args.record_passphrase_file:
        text = _read_file(args.record_passphrase_file, "passphrase file").decode("utf-8", "replace")
        return text.rstrip("\r\n").encode("utf-8")
    env = os.environ.get("IMGSTRIP_RECORD_PASSPHRASE")
    return env.encode("utf-8") if env else None


def _folder_clash(record_dir: str, dest: str) -> bool:
    """True when the records would sit in the very folder the cleaned file goes to."""
    return Path(os.path.realpath(record_dir)) == Path(os.path.realpath(dest)).parent


_CLASH = (
    "the record folder is the folder the cleaned files go to: a record names the original file, "
    "so keep it apart from the images (choose another --record folder)"
)


def load_record_signer(args):
    """The signing key named by ``--record-key`` (None when there is none); shared with imgstrip-web."""
    from . import record

    if not args.record_key:
        return None
    if not record.available():
        raise _Usage(record.INSTALL_HINT)
    sandbox.harden_process()  # a key is about to live in this process's memory
    _warn_key_permissions(args.record_key)
    pem = _read_file(args.record_key, "record key")
    passphrase = _record_passphrase(args)
    try:
        try:
            return record.load_signer(pem, passphrase)
        except record.PassphraseRequired:
            if passphrase is not None:
                raise
            typed = _tty_prompt("Passphrase for the record key: ")
            if typed is None:
                raise _Usage(
                    "the record key is protected: set IMGSTRIP_RECORD_PASSPHRASE or use --record-passphrase-file "
                    "(a passphrase is never accepted on the command line)"
                ) from None
            return record.load_signer(pem, typed.encode("utf-8"))
    except record.RecordError as exc:
        raise _Usage(str(exc)) from None


def setup_recording(args) -> Recording:
    directory = args.record
    if os.path.lexists(directory) and not os.path.isdir(directory):
        raise _Usage(f"--record {directory} exists and is not a folder")
    signer = load_record_signer(args)
    if args.output and args.output != STDIO and Path(args.output).is_dir():  # a file's own folder is checked per file
        if _folder_clash(directory, os.path.join(args.output, "x")):
            raise _Usage(_CLASH)
    if not args.dry_run:
        try:
            os.makedirs(directory, mode=0o700, exist_ok=True)
        except OSError as exc:
            raise _Usage(f"cannot create the record folder {directory}: {exc.strerror or exc}") from None
    return Recording(directory, signer)


def _record_names(outcome: Outcome) -> tuple[str, str]:
    task, dest = outcome.task, outcome.destination
    source = "stdin" if task.source == STDIO else os.path.basename(task.source)
    return source, "stdout" if dest == STDIO else os.path.basename(dest)


def _record_clash(outcome: Outcome, recording: Recording) -> bool:
    return outcome.destination != STDIO and _folder_clash(recording.directory, outcome.destination)


def _write_record(outcome: Outcome, data: bytes, recording: Recording, args, options: Options) -> None:
    """Write the record of a cleaned file whose bytes have just been written.  A failure is the file's failure."""
    from . import record

    info = outcome.payload.pop("_record_input", None)
    if info is None:
        return
    source_name, output_name = _record_names(outcome)
    try:
        body = record.build(
            input_name=source_name if outcome.task.source != STDIO else "<stdin>",
            input_data_sha256=info["sha256"],
            input_bytes=info["bytes"],
            input_format=outcome.payload["input_format"],
            output_name=output_name if outcome.destination != STDIO else "<stdout>",
            output_data=data,
            output_format=outcome.payload["output_format"],
            options=options,
            result=record.result_facts(outcome.payload),
            case=args.case,
            operator=args.operator,
        )
        document = record.seal(body, recording.signer)
        path = os.path.join(recording.directory, record.file_name(output_name, body["output"]["sha256"]))
        if args.force:
            replace_atomic(path, document, 0o600)
        else:
            write_new(path, document, 0o600)
    except FileExistsError:
        outcome.status, outcome.message = "failed", f"cleaned, but its record {path} already exists (use --force)"
    except (OSError, record.RecordError) as exc:
        detail = getattr(exc, "strerror", None) or str(exc)
        outcome.status, outcome.message = "failed", f"cleaned, but its record could not be written: {detail}"
    else:
        outcome.payload["record"] = {
            "path": path,
            "signed": recording.signer is not None,
            "key_id": recording.signer.key_id if recording.signer else None,
            "sha256": record.sha256(document),
        }


def make_record_key_files(args) -> int:
    from . import record

    if not record.available():
        raise _Usage(record.INSTALL_HINT)
    private_path = Path(args.new_record_key)
    public_path = Path(str(private_path) + ".pub")
    clash = [str(p) for p in (private_path, public_path) if p.exists() or p.is_symlink()]
    if clash:
        raise _Usage("will not overwrite: " + ", ".join(clash))
    passphrase = _record_passphrase(args)
    if passphrase is None:
        typed = _tty_prompt("Passphrase to protect the new key (leave empty for none): ")
        if typed:
            if _tty_prompt("Type it again: ") != typed:
                raise _Usage("the two passphrases differ; no key was made")
            passphrase = typed.encode("utf-8")
    private_pem, public_pem, key_id = record.generate_key(passphrase)
    try:
        private_path.parent.mkdir(parents=True, exist_ok=True)
        write_new(private_path, private_pem, 0o600)
        write_new(public_path, public_pem)
    except FileExistsError as exc:
        raise _Usage(f"will not overwrite: {exc.filename}") from None
    except OSError as exc:
        raise _Usage(f"cannot write the key: {exc.strerror or exc}") from None
    _say(f"created a record signing key (Ed25519), id {record.short_id(key_id)}:")
    _say(f"  {private_path}   private key: keep it secret and backed up  (--record-key)")
    _say(f"  {public_path}   public key: give it to everyone who checks your records  (--record-pubkey)")
    if passphrase is None:
        _say("warning: the private key is not protected by a passphrase", file=sys.stderr)
    return EXIT_OK


def _check_record_options(args, parser) -> None:
    if args.record_passphrase is not None:
        parser.error(
            "a passphrase is never accepted on the command line (it would show in the process list and shell "
            "history): set IMGSTRIP_RECORD_PASSPHRASE or use --record-passphrase-file"
        )
    modes = [
        name
        for name, on in (
            ("--record", args.record),
            ("--verify-record", args.verify_record),
            ("--new-record-key", args.new_record_key),
        )
        if on
    ]
    if len(modes) > 1 and "--verify-record" in modes or args.new_record_key and args.record:
        parser.error(f"{' and '.join(modes)} cannot be combined")
    if args.verify_record and (args.check or args.c2pa or args.c2pa_verify):
        parser.error("--verify-record checks processing records; it cannot be combined with --check, --c2pa or --c2pa-verify")
    if args.record and (args.check or args.c2pa_verify):
        parser.error("--record writes a record of cleaning; it cannot be combined with --check or --c2pa-verify")
    if not args.record:
        used = [f"--{f.replace('_', '-')}" for f in ("record_key", "case", "operator") if getattr(args, f)]
        if args.record_passphrase_file and not args.new_record_key:
            used.append("--record-passphrase-file")
        if used:
            parser.error(f"{', '.join(used)} only {'works' if len(used) == 1 else 'work'} with --record")
    if not args.verify_record:
        used = [f"--{f.replace('_', '-')}" for f in ("record_pubkey", "record_original", "record_cleaned") if getattr(args, f)]
        if used:
            parser.error(f"{', '.join(used)} only {'works' if len(used) == 1 else 'work'} with --verify-record")
    if args.record_passphrase_file and args.record and not args.record_key:
        parser.error("--record-passphrase-file needs --record-key")
    if args.verify_record and (args.record_original or args.record_cleaned) and len(args.paths) != 1:
        parser.error("comparing files with a record needs exactly one record file")


_RECORD_WORDS = {
    "trusted": "ok",
    "signed": "UNCHECKED",
    "unsigned": "UNSIGNED",
    "invalid": "PROBLEM",
}


def verify_records(args, parser) -> int:
    from . import record

    trusted = None
    if args.record_pubkey:
        try:
            trusted = record.load_public(_read_file(args.record_pubkey, "public key"))
        except record.RecordError as exc:
            parser.error(str(exc))
    results: list[dict] = []
    errors = found = 0
    for path in args.paths:
        entry: dict = {"file": path}
        try:
            with open(path, "rb") as fh:
                document = fh.read(record.MAX_RECORD_BYTES + 1)
        except OSError as exc:
            errors += 1
            entry.update(status="failed", message=exc.strerror or str(exc))
            results.append(entry)
            continue
        verdict = record.verify(document, trusted)
        problems = list(verdict.problems)
        try:
            original = _read_file(args.record_original, "original") if args.record_original else None
            cleaned = _read_file(args.record_cleaned, "cleaned file") if args.record_cleaned else None
        except _Usage as exc:
            parser.error(str(exc))
        mismatches = record.check_files(verdict.body, original=original, cleaned=cleaned) if verdict.body else []
        ok = verdict.ok and not mismatches
        if not ok:
            found += 1
        entry.update(verdict.as_dict())
        entry["files_match"] = None if original is None and cleaned is None else not mismatches
        entry["problems"] = problems + mismatches
        entry["ok"] = ok
        results.append(entry)
    if args.json:
        json.dump({"records": results}, sys.stdout, indent=2, default=str)
        print()
    elif not args.quiet:
        for e in results:
            if e.get("status") == "failed":
                _say(f"FAILED   {e['file']}: {e['message']}", file=sys.stderr)
                continue
            word = _RECORD_WORDS[e["status"]] if e["ok"] or e["status"] in ("signed", "unsigned", "invalid") else "PROBLEM"
            kind = {
                "trusted": "signed with the key you trust",
                "signed": "signature intact, key not checked",
                "unsigned": "not signed",
                "invalid": "invalid",
            }[e["status"]]
            _say(f"{word:<8} {e['file']} ({kind}{': ' + record.short_id(e['key_id']) if e['key_id'] else ''})")
            if e.get("created"):
                who = ", ".join(f"{k} {e[k]}" for k in ("case", "operator") if e.get(k))
                _say(f"           recorded {e['created']}{' (' + who + ')' if who else ''}")
            if e.get("input") and e.get("output"):
                _say(f"           original  {e['input']['sha256']}  {e['input']['name']}")
                _say(f"           cleaned   {e['output']['sha256']}  {e['output']['name']}")
            for problem in e["problems"]:
                _say(f"           {'problem' if not e['ok'] else 'note'}: {problem}")
            if e.get("files_match") is True:
                _say("           the files you gave match the record")
    if errors:
        return EXIT_ERROR
    return EXIT_FOUND if found else EXIT_OK


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


_C2PA_SIGNING_FLAGS = ("c2pa_cert", "c2pa_key", "c2pa_passphrase_file", "c2pa_commit_source")


def _check_credential_options(args, parser) -> None:
    if args.c2pa_passphrase is not None:
        parser.error(
            "a passphrase is never accepted on the command line (it would show in the process list and shell "
            "history): set IMGSTRIP_C2PA_PASSPHRASE or use --c2pa-passphrase-file"
        )
    if args.c2pa and (args.check or args.c2pa_verify):
        parser.error("--c2pa signs files; it cannot be combined with --check or --c2pa-verify")
    if args.c2pa_verify and args.check:
        parser.error("--c2pa-verify and --check are separate modes")
    if not args.c2pa:
        used = [f"--{f.replace('_', '-')}" for f in _C2PA_SIGNING_FLAGS if getattr(args, f)]
        if args.c2pa_date != "day":
            used.append("--c2pa-date")
        if args.c2pa_detail != "minimal":
            used.append("--c2pa-detail")
        if args.c2pa_receipt and not args.c2pa_verify:
            used.append("--c2pa-receipt")
        if used:
            parser.error(f"{', '.join(used)} only {'works' if len(used) == 1 else 'work'} with --c2pa")
    if args.c2pa_original and not args.c2pa_verify:
        parser.error("--c2pa-original only applies with --c2pa-verify")
    if args.c2pa_trust_anchors and not (args.c2pa or args.c2pa_verify):
        parser.error("--c2pa-trust-anchors only applies with --c2pa or --c2pa-verify")
    if args.c2pa_verify:
        if args.c2pa_original and not args.c2pa_receipt:
            parser.error("--c2pa-original needs --c2pa-receipt: the receipt holds the secret that opens the commitment")
        if args.c2pa_receipt and not args.c2pa_original:
            parser.error("--c2pa-receipt with --c2pa-verify needs --c2pa-original")
        if args.c2pa_original and len(args.paths) != 1:
            parser.error("an audit compares one signed file with its original: give exactly one signed file")


def _accept_names(text: str) -> list[str]:
    """The format names in a --accept list (case does not matter; the usual short names are understood)."""
    names = [n.strip().upper() for n in text.split(",") if n.strip()]
    return ["JPEG" if n == "JPG" else "TIFF" if n == "TIF" else "HEIF" if n == "HEIC" else n for n in names]


def _init_worker(sandboxed: bool, require: bool, max_bytes: int, accept: str | None) -> None:
    """Settings of the main process that a worker started with spawn (macOS, Windows) would not inherit."""
    global _MAX_BYTES
    sandbox.set_default(sandboxed)
    sandbox.set_require(require)
    set_trial_threads(1)  # each worker already keeps a core busy
    _MAX_BYTES = max_bytes
    if accept is not None:
        names = _accept_names(accept)
        set_accepted(names)
        sandbox.set_accepted(names)
    sandbox.announce_degraded()


def _configure_input(args, parser) -> None:
    """The process-wide settings the command line makes: the sandbox, the input size limit and the accepted formats."""
    global _MAX_BYTES
    if args.no_sandbox and (args.require_sandbox or sandbox.required()):
        parser.error("--no-sandbox and --require-sandbox (or IMGSTRIP_REQUIRE_SANDBOX) contradict each other")
    if args.no_sandbox:
        sandbox.set_default(False)
    if args.require_sandbox:
        sandbox.set_require(True)
    if args.max_bytes:
        _MAX_BYTES = args.max_bytes
    if args.accept is not None:  # an empty list is an error, not "no restriction"
        names = _accept_names(args.accept)
        bad = [n for n in names if n not in OUTPUT_FORMATS]
        if bad or not names:
            parser.error(
                f"--accept: unknown format(s) {', '.join(bad) or '(none given)'}; choose from {', '.join(OUTPUT_FORMATS)}"
            )
        set_accepted(names)
        sandbox.set_accepted(names)
    sandbox.announce_degraded()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_input(args, parser)
    if args.self_test:
        from .selftest import run_self_test

        return run_self_test(verbose=args.verbose)
    if args.c2pa_test_identity:
        try:
            return make_test_identity_files(args)
        except _Usage as exc:
            parser.error(str(exc))
    _check_record_options(args, parser)
    if args.new_record_key:
        if args.paths:
            parser.error("--new-record-key takes no input files")
        try:
            return make_record_key_files(args)
        except _Usage as exc:
            parser.error(str(exc))
    if not args.paths:
        parser.error("no input files given")
    if args.verify_record:
        return verify_records(args, parser)
    _check_credential_options(args, parser)
    if args.backup_suffix and not args.in_place:
        parser.error("--backup-suffix only applies with --in-place")
    if args.backup_suffix and (os.sep in args.backup_suffix or (os.altsep and os.altsep in args.backup_suffix)):
        parser.error("--backup-suffix is a suffix for the file name, not a path")
    if args.in_place and args.output:
        parser.error("--in-place and --output are mutually exclusive")
    if args.in_place and (args.random_name or STDIO in args.paths):
        parser.error("--in-place cannot be combined with --random-name or stdin")
    if args.deep and args.c2pa_verify:
        parser.error("--deep applies to --check and to cleaning, not to --c2pa-verify")
    if args.quality is not None and not 1 <= args.quality <= 100:
        parser.error("--quality must be between 1 and 100")
    if args.alpha_tolerance is not None:
        if not args.scrub_alpha:
            parser.error("--alpha-tolerance only applies together with --scrub-alpha")
        if not stego.ALPHA_TOLERANCE_MIN <= args.alpha_tolerance <= stego.ALPHA_TOLERANCE_MAX:
            parser.error(f"--alpha-tolerance must be between {stego.ALPHA_TOLERANCE_MIN} and {stego.ALPHA_TOLERANCE_MAX}")
    if args.jobs is not None and args.jobs < 1:
        parser.error("--jobs must be at least 1")
    if any(sep and sep in args.suffix for sep in ("/", "\\", os.sep, os.altsep)):
        parser.error("--suffix is added to a file name, so it cannot contain a path separator")
    if args.paths.count(STDIO) > 1:
        parser.error("stdin can only be given once")

    problems: list[Outcome] = []
    tasks = discover(args.paths, args.recursive, args.suffix if not args.in_place else "", problems)
    single = len(tasks) == 1 and not any(Path(p).is_dir() for p in args.paths if p != STDIO)
    if args.output == STDIO and len(tasks) > 1:
        parser.error("--output - (stdout) needs exactly one input")
    writes_stdout = args.output == STDIO or (STDIO in args.paths and not args.output)
    if writes_stdout and not args.check and not args.dry_run and sys.stdout.isatty():
        parser.error("refusing to write binary image data to a terminal; redirect stdout or use --output")
    if (
        args.output
        and args.output != STDIO
        and not single
        and Path(args.output).exists()
        and not Path(args.output).is_dir()
    ):
        parser.error("--output must be a directory when processing several files")
    if (
        args.output
        and args.output != STDIO
        and not single
        and not Path(args.output).exists()
        and not args.output.endswith(os.sep)
        and format_from_name(args.output)
    ):
        # "-o all.jpg" with several inputs would otherwise create a directory called all.jpg and fill it.
        parser.error(
            f"--output {args.output} looks like a file name, but several files are being processed: "
            "give a directory (create it first if its name should end in an image extension)"
        )

    if names_output_file(args, single) and not args.check and not args.c2pa_verify:
        # "-o clean.png" must produce a PNG, not JPEG bytes under a .png name.
        named = format_from_name(args.output)
        wanted = {"jpg": "JPEG", "tif": "TIFF", "heic": "HEIF"}.get(args.format, (args.format or "").upper())
        if named and wanted and named != wanted:
            parser.error(f"--output {args.output} names a {named} file, but --format asks for {wanted}")
        if named and not wanted:
            args.format = named.lower()

    options = options_from_args(args)
    if tasks and _in_process(args, tasks):
        # Its decoder sandbox can start while the rest is set up (a signing or record key loaded, its passphrase
        # asked for); worker processes start their own.
        sandbox.prestart()
    reporter = Reporter(args)
    counts = {
        "cleaned": 0,
        "checked": 0,
        "clean": 0,
        "with findings": 0,
        "verified": 0,
        "unverified": 0,
        "skipped": 0,
        "failed": len(problems),
    }
    for outcome in problems:  # reported like any other failure, so --json lists them too
        reporter.emit(outcome)
    planned: set[str] = set()
    signing: Signing | None = None
    recording: Recording | None = None
    anchors = None
    try:
        if args.c2pa:
            signing = setup_signing(args)
            anchors = signing.config.anchors
            reporter.extra["credentials"] = {"identity": signing.assessment.as_dict()}
            if not args.json and not args.quiet:
                for n in signing.assessment.notices:
                    if n.severity == "warning" or (n.severity == "info" and args.verbose):
                        _say(f"{'warning' if n.severity == 'warning' else 'note'}: {n.message}", file=sys.stderr)
        elif args.c2pa_verify:
            anchors = load_anchors(args)
        if args.record:
            recording = setup_recording(args)
            reporter.extra["record"] = {
                "folder": args.record,
                "signed": recording.signer is not None,
                "key_id": recording.signer.key_id if recording.signer else None,
            }
            if recording.signer is None and not args.json and not args.quiet:
                _say(
                    "warning: no --record-key given, so the records are UNSIGNED: they document the work but cannot "
                    "show that they were left unedited",
                    file=sys.stderr,
                )
    except _Usage as exc:
        parser.error(str(exc))

    work = functools.partial(_work, options=options, args=args, single=single, anchors=anchors)

    def handle(outcome: Outcome) -> None:
        if signing is not None:
            seal_outcome(outcome, signing, args)
        receipt = outcome.payload.pop("_receipt", None)
        recorded = None
        if recording is not None and outcome.status == "cleaned":
            recorded = outcome.payload.get("_data")
            if not args.dry_run and _record_clash(outcome, recording):
                outcome.status, outcome.message = "failed", _CLASH
                outcome.payload.pop("_data", None)
        if not args.check and not args.c2pa_verify:
            _write_outcome(outcome, args, planned)
        if recording is not None and outcome.status == "cleaned" and recorded is not None and not args.dry_run:
            _write_record(outcome, recorded, recording, args, options)
        outcome.payload.pop("_record_input", None)
        if receipt and outcome.status == "cleaned" and not args.dry_run and signing is not None and signing.receipts:
            signing.receipts.add(receipt)
        reporter.emit(outcome)
        if outcome.status == "checked":
            counts["checked"] += 1
            counts["clean" if outcome.payload["clean"] else "with findings"] += 1
        else:
            counts[outcome.status] += 1

    per_job = (
        _peak_estimate(tasks, options.max_pixels, options.scrub_prnu)
        if args.jobs is None and len(tasks) >= AUTO_PARALLEL_MIN
        else None
    )
    jobs = _worker_count(args.jobs, len(tasks), per_job)
    parallel = jobs > 1 and STDIO not in args.paths
    if parallel:
        # Workers started with spawn (macOS, Windows) do not inherit --no-sandbox, so it is passed on.
        with concurrent.futures.ProcessPoolExecutor(
            max_workers=jobs, initializer=_init_worker, initargs=(sandbox.enabled(), sandbox.required(), _MAX_BYTES, args.accept)
        ) as pool:
            # A bounded window keeps finished results (each carries the cleaned bytes) from piling up
            # in memory behind one slow early file; outcomes are still reported in input order.
            pending: collections.deque = collections.deque()
            queue = iter(tasks)
            for task in itertools.islice(queue, jobs * 2):
                pending.append((task, pool.submit(work, task)))
            while pending:
                task, fut = pending.popleft()
                nxt = next(queue, None)
                if nxt is not None:
                    pending.append((nxt, pool.submit(work, nxt)))
                try:
                    handle(fut.result())
                except Exception as exc:  # a crashed worker must not stop the batch
                    handle(Outcome(task, "failed", message=f"internal error: {exc}"))
    else:
        for task in tasks:
            try:
                handle(work(task))
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                handle(Outcome(task, "failed", message=f"internal error: {type(exc).__name__}: {exc}"))

    if args.c2pa_verify:
        summary = {k: counts[k] for k in ("verified", "unverified", "skipped", "failed")}
    elif args.check:
        summary = {k: counts[k] for k in ("checked", "clean", "with findings", "skipped", "failed")}
    else:
        summary = {k: counts[k] for k in ("cleaned", "skipped", "failed")}
    reporter.summary(summary)
    if counts["failed"]:
        return EXIT_ERROR
    if (args.check and counts["with findings"]) or (args.c2pa_verify and counts["unverified"]):
        return EXIT_FOUND
    return EXIT_OK


def entry() -> None:
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        sys.exit(130)
    except BrokenPipeError:
        sys.exit(EXIT_ERROR)

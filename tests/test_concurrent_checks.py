"""Work that runs side by side gives what it gives one after another.

The checks of a finished output (core._all_pass, used for large pictures): every check runs, and the outcome, the
error and the decoder warnings are the ones the checks give one after another.  The --optimize trials (core._each):
the same file is written."""

from __future__ import annotations

import io
import threading
import time
import warnings

import numpy as np
import pytest
from PIL import Image

from imgstrip import cli, codecs, core, fixtures, sandbox
from imgstrip.core import Options, StripError, VerificationError, strip_image


def step(log: list, name: str, delay: float = 0.0, error: Exception | None = None):
    def run():
        time.sleep(delay)
        warnings.warn(f"from {name}", stacklevel=2)
        log.append((name, threading.get_ident()))
        if error is not None:
            raise error

    return run


def test_every_check_runs_and_the_first_to_fail_in_order_is_the_error():
    log: list = []
    collected: list[str] = []
    with core._pillow_guard(collected):
        with pytest.raises(VerificationError, match="second"):
            core._all_pass(
                [
                    step(log, "a", delay=0.05),  # finishes last, but comes first
                    step(log, "b", error=VerificationError("second")),
                    step(log, "c", error=VerificationError("third")),
                ],
                True,
                here=1,
            )
    assert sorted(name for name, _ in log) == ["a", "b", "c"]
    assert dict(log)["b"] == threading.get_ident()  # ``here`` runs in the calling thread
    assert dict(log)["a"] != threading.get_ident()
    # As one after another: a's warning, then b's; c would never have run, so its warning is not reported.
    assert collected == ["from a", "from b"]


def test_warnings_keep_the_order_of_the_checks():
    log: list = []
    collected: list[str] = []
    with core._pillow_guard(collected):
        core._all_pass([step(log, "a", delay=0.05), step(log, "b", delay=0.02), step(log, "c")], True)
    assert collected == ["from a", "from b", "from c"]


def test_an_error_other_than_a_verification_error_comes_through_as_it_was():
    def out_of_memory():
        raise MemoryError

    with pytest.raises(MemoryError):
        core._all_pass([lambda: None, out_of_memory], True)


def test_one_after_another_when_not_concurrent():
    log: list = []
    collected: list[str] = []
    with core._pillow_guard(collected), pytest.raises(VerificationError, match="first"):
        core._all_pass([step(log, "a", error=VerificationError("first")), step(log, "b")], False)
    assert [name for name, _ in log] == ["a"]
    assert collected == ["from a"]


MODES = {
    "default": Options(),
    "png": Options(format="PNG"),
    "tiff": Options(format="TIFF"),
    "gif": Options(format="GIF"),
}


def outcome(data: bytes, options: Options):
    try:
        r = strip_image(data, options)
    except StripError as exc:
        return type(exc).__name__, str(exc)
    return r.data, r.warnings, r.actions, r.verified_by, r.pixels_exact


@pytest.mark.parametrize("mode", list(MODES))
def test_side_by_side_gives_what_one_after_another_gives(monkeypatch, mode):
    names = [n for n in fixtures.all_fixtures() if not n.endswith((".heic", ".avif"))]
    data = fixtures.all_fixtures()
    monkeypatch.setattr(core, "CONCURRENT_PIXELS", 1 << 62)
    expected = {n: outcome(data[n], MODES[mode]) for n in names}
    monkeypatch.setattr(core, "CONCURRENT_PIXELS", 0)
    for n in names:
        assert outcome(data[n], MODES[mode]) == expected[n], n


def _png(arr: np.ndarray, mode: str | None = None) -> bytes:
    buf = io.BytesIO()
    Image.fromarray(arr, mode).save(buf, "PNG")
    return buf.getvalue()


def optimize_inputs() -> dict[str, bytes]:
    photo = fixtures.photo(90, 70)
    data = {n: d for n, d in fixtures.all_fixtures().items() if not n.endswith((".heic", ".avif"))}
    data["gray.png"] = _png(photo[..., 0])
    data["gray-alpha.png"] = _png(np.dstack([photo[..., 0], photo[..., 1]]), "LA")
    data["gray-16.png"] = codecs.encode_png(photo[..., 0].astype(np.uint16) * 257 + 1, 16, 0)
    data["rgba-16.png"] = codecs.encode_png(np.dstack([photo, photo[..., :1]]).astype(np.uint16) * 251, 16, 6)
    return data


@pytest.mark.parametrize("fmt", [None, "PNG"])
def test_optimize_trials_side_by_side_write_what_one_after_another_writes(monkeypatch, fmt):
    options = Options(optimize=True, format=fmt)
    for name, data in optimize_inputs().items():
        monkeypatch.setattr(core, "_trial_threads", 1)
        one = outcome(data, options)
        monkeypatch.setattr(core, "_trial_threads", 4)
        assert outcome(data, options) == one, name


def test_trials_keep_their_order_and_the_first_error_in_it():
    threads: set[int] = set()

    def work(n: int) -> int:
        threads.add(threading.get_ident())
        time.sleep(0.02 * (4 - n))  # the first finishes last
        if n in (2, 3):
            raise ValueError(n)
        return n * n

    with pytest.raises(ValueError, match="2"):
        core._each(work, (0, 1, 2, 3))
    assert threading.get_ident() not in threads
    assert core._each(lambda n: n * n, (3, 2, 1)) == [9, 4, 1]


def test_batch_workers_try_the_trials_one_after_another(monkeypatch):
    for name in ("_DEFAULT", "_REQUIRE", "_ANNOUNCE"):  # what the worker set-up changes for its process
        monkeypatch.setattr(sandbox, name, getattr(sandbox, name))
    monkeypatch.setattr(cli, "_MAX_BYTES", cli._MAX_BYTES)
    monkeypatch.setattr(core, "_trial_threads", 4)
    cli._init_worker(sandbox.enabled(), sandbox.required(), cli._MAX_BYTES, None)
    assert core._trial_threads == 1

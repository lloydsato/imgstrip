"""Smaller items of the security audit: where the independent readers are found, what a record shows as its date, and
how the web app's hash list escapes file names for spreadsheets."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from imgstrip import oracles, record

APP_JS = Path(__file__).resolve().parents[1] / "src" / "imgstrip" / "web" / "static" / "app.js"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell script")
def test_a_program_found_through_a_relative_path_entry_is_not_used(tmp_path, monkeypatch):
    (tmp_path / "bin").mkdir()
    prog = tmp_path / "bin" / "magick"
    prog.write_text("#!/bin/sh\necho hi\n")
    prog.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "bin")
    assert oracles.which("magick") is None
    # An absolute entry still works, after a relative one.
    elsewhere = tmp_path / "tools"
    elsewhere.mkdir()
    shutil.copy2(prog, elsewhere / "magick")
    monkeypatch.setenv("PATH", f"bin{os.pathsep}{os.pathsep}{elsewhere}")
    assert oracles.which("magick") == str(elsewhere / "magick")


def test_record_date_is_shown_without_invisible_characters():
    shown = record.Verdict(record.UNSIGNED, body={"created": "2026-01-02‮Z50:40:30"}).as_dict()["created"]
    assert shown == "2026-01-02�Z50:40:30"
    assert record.Verdict(record.UNSIGNED, body={"created": {"not": "text"}}).as_dict()["created"] is None
    assert record.Verdict(record.UNSIGNED, body={"created": "2026-01-02T03:04:05Z"}).as_dict()["created"] == (
        "2026-01-02T03:04:05Z"
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_hash_list_cells_cannot_start_a_formula_in_any_locale():
    source = APP_JS.read_text(encoding="utf-8")
    fn = re.search(r"\n  function csvCell\(value\) \{\n.*?\n  \}\n", source, re.S).group(0)
    cases = [
        "plain.png",
        "=1+1.png",
        "  =HYPERLINK(1).png",
        "\x01=cmd.png",
        "x;=HYPERLINK(CHAR(104)&C2);.png",
        'a,"b".png',
        "\tTAB.png",
    ]
    script = fn + f"\nprocess.stdout.write(JSON.stringify({json.dumps(cases)}.map(csvCell)));\n"
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out[0] == "plain.png"
    assert out[1] == "'=1+1.png"
    assert out[2] == "'  =HYPERLINK(1).png"
    assert out[3] == "'\x01=cmd.png"
    assert out[4] == '"x;=HYPERLINK(CHAR(104)&C2);.png"', "a semicolon is quoted, so no spreadsheet splits on it"
    assert out[5] == '"a,""b"".png"'
    assert out[6] == "'\tTAB.png"

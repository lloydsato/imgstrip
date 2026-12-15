"""-r batches: a name that the walk found and that is swapped afterwards (for a link, a pipe, or a folder elsewhere)
is refused, never followed, for reading and for writing."""

import os
import sys
import threading

import pytest

from imgstrip import cli

pytestmark = pytest.mark.skipif(not cli._PINNED, reason="needs O_NOFOLLOW, O_DIRECTORY and dir_fd")


@pytest.fixture
def tree(tmp_path, fx):
    """tree/a.jpg and tree/sub/b.jpg, and a folder outside the tree with an image of the operator's."""
    root = tmp_path / "tree"
    (root / "sub").mkdir(parents=True)
    (root / "a.jpg").write_bytes(fx["jpeg_everything.jpg"])
    (root / "sub" / "b.jpg").write_bytes(fx["jpeg_everything.jpg"])
    outside = tmp_path / "private"
    outside.mkdir()
    (outside / "a.jpg").write_bytes(fx["png_everything.png"])  # an image of a different kind: easy to tell apart
    (outside / "b.jpg").write_bytes(fx["png_everything.png"])
    return root, outside


def swap_after_discover(monkeypatch, swap):
    real = cli.discover

    def discover(*args, **kwargs):
        tasks = real(*args, **kwargs)
        swap()
        return tasks

    monkeypatch.setattr(cli, "discover", discover)


def swap_during_clean(monkeypatch, swap):
    real = cli.strip_image
    done = []

    def strip_image(*args, **kwargs):
        result = real(*args, **kwargs)
        if not done:
            done.append(1)
            swap()
        return result

    monkeypatch.setattr(cli, "strip_image", strip_image)


def files(path):
    return sorted(p.name for p in path.iterdir())


def test_file_swapped_for_a_link_after_the_walk_is_not_read(tree, monkeypatch, capsys):
    root, outside = tree

    def swap():
        (root / "a.jpg").unlink()
        (root / "a.jpg").symlink_to(outside / "a.jpg")

    swap_after_discover(monkeypatch, swap)
    assert cli.main(["-r", "-j", "1", str(root)]) == 1
    assert "changed since the folder was searched" in capsys.readouterr().err
    assert not (root / "a.clean.png").exists() and not (root / "a.clean.jpg").exists()
    assert (root / "sub" / "b.clean.jpg").exists()  # the rest of the batch is unaffected


def test_folder_swapped_for_a_link_after_the_walk_is_not_read(tree, monkeypatch, capsys):
    root, outside = tree

    def swap():
        (root / "sub").rename(root / "sub.old")
        (root / "sub").symlink_to(outside, target_is_directory=True)

    swap_after_discover(monkeypatch, swap)
    assert cli.main(["-r", "-j", "1", str(root)]) == 1
    assert "changed since the folder was searched" in capsys.readouterr().err
    assert files(outside) == ["a.jpg", "b.jpg"]


def test_folder_swapped_for_a_link_while_cleaning_gets_no_output(tree, monkeypatch, capsys, tmp_path):
    root, _ = tree
    (root / "a.jpg").unlink()  # only sub/b.jpg: the swap happens while it is being cleaned
    target = tmp_path / "operator-folder"
    target.mkdir()

    def swap():
        (root / "sub").rename(root / "sub.old")
        (root / "sub").symlink_to(target, target_is_directory=True)

    swap_during_clean(monkeypatch, swap)
    assert cli.main(["-r", "-j", "1", str(root)]) == 1
    assert "changed since the folder was searched" in capsys.readouterr().err
    assert files(target) == []
    assert files(root / "sub.old") == ["b.jpg"]


def test_in_place_does_not_replace_a_link_target_swapped_in_while_cleaning(tree, monkeypatch, capsys, fx):
    root, outside = tree
    (root / "sub" / "b.jpg").unlink()

    def swap():
        (root / "a.jpg").unlink()
        (root / "a.jpg").symlink_to(outside / "a.jpg")

    swap_during_clean(monkeypatch, swap)
    assert cli.main(["-r", "-i", "-j", "1", str(root)]) == 1
    assert "changed since the folder was searched" in capsys.readouterr().err
    assert (outside / "a.jpg").read_bytes() == fx["png_everything.png"]


def test_unchanged_walk_still_cleans_in_place_and_beside(tree, fx):
    root, _ = tree
    assert cli.main(["-r", "-j", "1", str(root)]) == 0
    assert (root / "a.clean.jpg").exists() and (root / "sub" / "b.clean.jpg").exists()
    assert cli.main(["-r", "-i", "-j", "1", "--backup-suffix", ".orig", str(root)]) == 0
    assert (root / "a.jpg.orig").read_bytes() == fx["jpeg_everything.jpg"]
    assert (root / "a.jpg").read_bytes() != fx["jpeg_everything.jpg"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes")
def test_memory_estimate_does_not_wait_on_a_pipe_swapped_in(tree, fx):
    root, _ = tree
    for i in range(4):
        (root / f"c{i}.jpg").write_bytes(fx["jpeg_everything.jpg"] * (i + 1))
    tasks = cli.discover([str(root)], True, ".clean", [])
    (root / "c3.jpg").unlink()
    os.mkfifo(root / "c3.jpg")
    result = []
    worker = threading.Thread(target=lambda: result.append(cli._peak_estimate(tasks, 10_000_000)), daemon=True)
    worker.start()
    worker.join(30)
    assert not worker.is_alive(), "the estimate waited on a named pipe"
    assert result and result[0] is not None


@pytest.mark.skipif(sys.platform != "linux", reason="Linux pins the folder through /proc")
def test_a_link_given_by_the_user_is_still_followed_by_in_place(tmp_path, fx):
    """Unchanged documented behaviour: -i resolves a link that the user names (REFERENCE.md)."""
    real = tmp_path / "real.jpg"
    real.write_bytes(fx["jpeg_everything.jpg"])
    link = tmp_path / "link.jpg"
    link.symlink_to(real)
    assert cli.main(["-i", str(link)]) == 0
    assert link.is_symlink() and real.read_bytes() != fx["jpeg_everything.jpg"]

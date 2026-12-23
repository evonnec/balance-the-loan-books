"""``assignments.csv`` and ``yields.csv`` are staged in full before either one is replaced."""

import csv
import errno
import os
import secrets
import stat
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from balance_the_loan_books import io, pipeline
from balance_the_loan_books.allocator import Allocator
from balance_the_loan_books.cli import main
from balance_the_loan_books.io import iter_loans
from balance_the_loan_books.models import Loan
from helpers import write_dataset

OUTPUTS = ("assignments.csv", "yields.csv")
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes and symlinks")

Inject = Callable[[pytest.MonkeyPatch, BaseException], None]


def _snapshot(directory: Path) -> dict[str, bytes]:
    """Every file in ``directory``, hidden temp files included."""
    return {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}


def _input(root: Path, loans: int) -> Path:
    return write_dataset(root, loans=[("0.15", 100, i, "0.01", "MO") for i in range(1, loans + 1)])


def _run(input_dir: Path, output_dir: Path) -> int:
    return main(["--input-dir", str(input_dir), "--output-dir", str(output_dir)])


def _previous_and_next(tmp_path: Path) -> tuple[Path, Path, dict[str, bytes], dict[str, bytes]]:
    """Return (next input, output dir holding a previous run, its files, the next run's files)."""
    output_dir = tmp_path / "out"
    pipeline.run(_input(tmp_path / "old", 3), output_dir)
    new_input = _input(tmp_path / "new", 5)
    pipeline.run(new_input, tmp_path / "expected")
    before, after = _snapshot(output_dir), _snapshot(tmp_path / "expected")
    assert all(before[name] != after[name] for name in OUTPUTS)
    return new_input, output_dir, before, after


# --- injected failures ------------------------------------------------------------------------


def _computing_yields(monkeypatch: pytest.MonkeyPatch, error: BaseException) -> None:
    monkeypatch.setattr(Allocator, "yields", mock.Mock(side_effect=error))


def _writing_yields(monkeypatch: pytest.MonkeyPatch, error: BaseException) -> None:
    real_writer = csv.writer

    class Failing:
        def __init__(self, inner: Any) -> None:
            self.writerow = inner.writerow

        def writerows(self, rows: Any) -> object:
            raise error

    monkeypatch.setattr(csv, "writer", lambda *a, **k: Failing(real_writer(*a, **k)))


def _nth_call(
    owner: object, name: str, number: int, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    real = getattr(owner, name)
    calls = 0

    def fake(*args: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == number:
            raise error
        return real(*args)

    monkeypatch.setattr(owner, name, fake)


def _fsync(number: int) -> Inject:
    return lambda monkeypatch, error: _nth_call(os, "fsync", number, monkeypatch, error)


def _rename(number: int) -> Inject:
    return lambda monkeypatch, error: _nth_call(Path, "replace", number, monkeypatch, error)


BEFORE_FIRST_RENAME = [
    pytest.param(_computing_yields, id="computing-yields"),
    pytest.param(_writing_yields, id="writing-yields"),
    pytest.param(_fsync(1), id="fsync-assignments"),
    pytest.param(_fsync(2), id="fsync-yields"),
    pytest.param(_rename(1), id="first-rename"),
]


@pytest.mark.parametrize("inject", BEFORE_FIRST_RENAME)
def test_failure_before_the_first_rename_keeps_both_previous_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    inject: Inject,
) -> None:
    new_input, output_dir, before, _ = _previous_and_next(tmp_path)
    inject(monkeypatch, OSError(errno.EIO, "injected"))
    assert _run(new_input, output_dir) == 1
    assert "injected" in capsys.readouterr().err
    assert _snapshot(output_dir) == before


@pytest.mark.parametrize("inject", BEFORE_FIRST_RENAME)
def test_failure_on_a_first_run_leaves_no_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inject: Inject
) -> None:
    inject(monkeypatch, OSError(errno.EIO, "injected"))
    assert _run(_input(tmp_path / "ds", 3), tmp_path / "out") == 1
    assert list((tmp_path / "out").iterdir()) == []


def test_failure_at_the_second_rename_leaves_new_assignments_and_old_yields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    new_input, output_dir, before, after = _previous_and_next(tmp_path)
    _rename(2)(monkeypatch, OSError(errno.EIO, "injected"))
    assert _run(new_input, output_dir) == 1
    assert "injected" in capsys.readouterr().err
    assert _snapshot(output_dir) == {
        "assignments.csv": after["assignments.csv"],
        "yields.csv": before["yields.csv"],
    }


@pytest.mark.parametrize(
    "inject",
    [*BEFORE_FIRST_RENAME, pytest.param(_rename(2), id="second-rename")],
)
def test_keyboard_interrupt_leaves_no_temp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inject: Inject
) -> None:
    new_input, output_dir, _, _ = _previous_and_next(tmp_path)
    inject(monkeypatch, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        _run(new_input, output_dir)
    assert sorted(_snapshot(output_dir)) == list(OUTPUTS)


def test_keyboard_interrupt_mid_stream_keeps_both_previous_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new_input, output_dir, before, _ = _previous_and_next(tmp_path)
    real = iter_loans

    def interrupted(path: Path) -> Iterator[Loan]:
        yield next(real(path))
        raise KeyboardInterrupt

    monkeypatch.setattr(pipeline, "iter_loans", interrupted)
    with pytest.raises(KeyboardInterrupt):
        _run(new_input, output_dir)
    assert _snapshot(output_dir) == before


# --- a directory where an output should be ----------------------------------------------------


@pytest.mark.parametrize("blocked", OUTPUTS)
def test_directory_in_the_way_of_one_output_keeps_the_other(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], blocked: str
) -> None:
    new_input, output_dir, before, _ = _previous_and_next(tmp_path)
    (output_dir / blocked).unlink()
    (output_dir / blocked).mkdir()
    del before[blocked]
    assert _run(new_input, output_dir) == 1
    assert blocked in capsys.readouterr().err
    assert _snapshot(output_dir) == before
    assert sorted(p.name for p in output_dir.iterdir()) == list(OUTPUTS)


@posix_only
def test_a_link_to_a_directory_is_replaced_like_any_other_link(tmp_path: Path) -> None:
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    (output_dir / "yields.csv").symlink_to(tmp_path, target_is_directory=True)
    assert _run(_input(tmp_path / "ds", 3), output_dir) == 0
    assert not (output_dir / "yields.csv").is_symlink()
    assert (output_dir / "yields.csv").is_file()


# --- staging ----------------------------------------------------------------------------------


def test_both_files_are_synced_and_closed_before_the_first_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    descriptors: list[int] = []
    synced_sizes: list[int] = []
    real_fsync, real_replace = os.fsync, Path.replace

    def fsync(fd: int) -> None:
        events.append("fsync")
        descriptors.append(fd)
        synced_sizes.append(os.fstat(fd).st_size)
        real_fsync(fd)

    def replace(self: Path, target: Path) -> Path:
        for fd in descriptors:
            with pytest.raises(OSError):
                os.fstat(fd)
        events.append(f"rename {target.name}")
        return real_replace(self, target)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(Path, "replace", replace)
    assert _run(_input(tmp_path / "ds", 3), tmp_path / "out") == 0
    assert events == ["fsync", "fsync", "rename assignments.csv", "rename yields.csv"]
    # Everything had left Python's buffer before the sync, so there was something to sync.
    final_sizes = [
        (tmp_path / "out" / name).stat().st_size for name in ("assignments.csv", "yields.csv")
    ]
    assert synced_sizes == final_sizes


def test_temp_files_left_by_a_killed_run_are_neither_used_nor_removed(tmp_path: Path) -> None:
    new_input, output_dir, _, after = _previous_and_next(tmp_path)
    leftovers = {f".{name}.0123456789abcdef.tmp": b"partial" for name in OUTPUTS}
    for name, content in leftovers.items():
        (output_dir / name).write_bytes(content)
    assert _run(new_input, output_dir) == 0
    assert _snapshot(output_dir) == after | leftovers


def test_a_temp_name_collision_is_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    taken = tmp_path / ".yields.csv.taken.tmp"
    taken.write_bytes(b"someone else's")
    names = iter(["taken", "free"])
    monkeypatch.setattr(secrets, "token_hex", lambda _: next(names))
    io.write_yields(tmp_path / "yields.csv", [(1, 2)])
    assert _snapshot(tmp_path) == {
        taken.name: b"someone else's",
        "yields.csv": b"facility_id,expected_yield\n1,2\n",
    }


def test_endless_collisions_give_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".yields.csv.taken.tmp").touch()
    monkeypatch.setattr(secrets, "token_hex", lambda _: "taken")
    with pytest.raises(FileExistsError, match="unique temp file"):
        io.write_yields(tmp_path / "yields.csv", [])


def test_a_failing_cleanup_does_not_hide_the_original_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _computing_yields(monkeypatch, OSError(errno.EIO, "original"))
    with (
        mock.patch.object(Path, "unlink", side_effect=PermissionError("cleanup")) as unlink,
        pytest.raises(OSError, match="original"),
    ):
        pipeline.run(_input(tmp_path / "ds", 3), tmp_path / "out")
    assert unlink.call_count == 2


# --- modes ------------------------------------------------------------------------------------


@posix_only
def test_modes_follow_the_umask_without_changing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Temp files and results get ``0o666 & ~umask``, whatever the replaced file had."""
    new_input, output_dir, _, _ = _previous_and_next(tmp_path)
    for name in OUTPUTS:
        (output_dir / name).chmod(0o600)
    staged: list[int] = []
    real_fsync = os.fsync

    def fsync(fd: int) -> None:
        staged.append(stat.S_IMODE(os.fstat(fd).st_mode))
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    previous = os.umask(0o027)
    try:
        with mock.patch("os.umask", side_effect=AssertionError("umask is process-wide")):
            assert _run(new_input, output_dir) == 0
    finally:
        os.umask(previous)
    assert staged == [0o640, 0o640]
    assert [stat.S_IMODE((output_dir / name).stat().st_mode) for name in OUTPUTS] == staged

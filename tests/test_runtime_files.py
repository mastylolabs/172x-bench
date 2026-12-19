"""Descriptor observer/CAS boundary checks with synthetic local fixture bytes only."""

import hashlib
import os
import unicodedata
from pathlib import Path

import pytest

from bench.cases import snapshot_from_files
from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.runtime.capture import CaptureJournal
from bench.runtime.guest_files import inventory, write_file
from bench.runtime.snapshots import decode_snapshot


def test_inventory_matches_core_snapshot_and_cas_write_is_atomic(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "source.py").write_text("def add(a,b): return a-b\n")
    original = hashlib.sha256((work / "source.py").read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="CAS_MISMATCH"):
        write_file("source.py", "changed", "0" * 64, str(work))
    assert (work / "source.py").read_text() == "def add(a,b): return a-b\n"
    write_file("source.py", "def add(a,b): return a+b\n", original, str(work))
    observed = inventory(str(work))
    journal = CaptureJournal(tmp_path / "capture")
    snapshot = decode_snapshot(canonical_bytes(observed), journal)
    assert (
        snapshot.digest
        == snapshot_from_files({"source.py": (work / "source.py").read_text()}).digest
    )
    assert all(entry.artifact_id for entry in snapshot.files)
    assert not any(item.name.startswith(".bench-cas-") for item in work.iterdir())


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo"])
def test_observer_rejects_links_and_special_entries(tmp_path: Path, kind: str) -> None:
    (tmp_path / "source").write_bytes(b"synthetic")
    if kind == "symlink":
        (tmp_path / "bad").symlink_to(tmp_path / "source")
    elif kind == "hardlink":
        os.link(tmp_path / "source", tmp_path / "bad")
    else:
        os.mkfifo(tmp_path / "bad")
    with pytest.raises(ValueError, match="UNSUPPORTED_ENTRY"):
        inventory(str(tmp_path))


def test_observer_refuses_count_size_and_case_collisions(tmp_path: Path) -> None:
    for index in range(129):
        (tmp_path / str(index)).write_bytes(b"")
    with pytest.raises(ValueError, match="FILE_COUNT_BOUND"):
        inventory(str(tmp_path))
    for child in tmp_path.iterdir():
        child.unlink()
    (tmp_path / "oversize").write_bytes(b"x" * 1048577)
    with pytest.raises(ValueError, match="ENTRY_BOUND_OR_CHANGED"):
        inventory(str(tmp_path))
    (tmp_path / "oversize").unlink()
    (tmp_path / "A").write_bytes(b"")
    # macOS filesystems may coalesce ASCII case aliases; use Unicode normalization aliases.
    if (tmp_path / "a").exists():
        return
    (tmp_path / "a").write_bytes(b"")
    with pytest.raises(ValueError, match="PATH_COLLISION"):
        inventory(str(tmp_path))


@pytest.mark.parametrize("path", ["../outside", "/absolute", "a//b", ".git/config", "a\\b", "a:b"])
def test_cas_writer_rejects_noncanonical_paths(tmp_path: Path, path: str) -> None:
    with pytest.raises(ValueError):
        write_file(path, "synthetic", None, str(tmp_path))


def test_snapshot_records_and_refuses_unicode_semantic_discrepancy(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    observed = inventory(str(work))
    observed["unicode"] = "0.0.synthetic-different"
    assert observed["unicode"] != unicodedata.unidata_version
    journal = CaptureJournal(tmp_path / "capture")
    with pytest.raises(BenchError, match="SNAPSHOT_UNICODE_DISCREPANCY"):
        decode_snapshot(canonical_bytes(observed), journal)
    assert any(b'"same_unicode":false' in item.data for item in journal.payloads)

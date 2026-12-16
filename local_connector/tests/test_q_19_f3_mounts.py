"""Exercise descriptor boundaries without creating privileged mounts."""

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from local_connector.index import IndexStore
from local_connector.paths import PathSafetyError, SelectedRoot, iter_files, open_selected_file, resolve_relative
from local_connector.search import RootRegistration, verify_root_and_file_access


def _change_filesystem(monkeypatch, target: Path, *, unavailable=False):
    """Only the OS filesystem identity changes. All opens and device/inode values stay real."""
    original = os.fstatvfs
    inode = target.stat().st_ino

    def probe(fd):
        info = original(fd)
        if os.fstat(fd).st_ino != inode:
            return info
        if unavailable:
            raise OSError("filesystem identity unavailable")
        return SimpleNamespace(f_fsid=info.f_fsid + 1)

    monkeypatch.setattr(os, "fstatvfs", probe)


@pytest.mark.parametrize("entry", ["nested", "nested/note.txt"])
@pytest.mark.parametrize("operation", ["walk", "open", "acl"])
def test_regression_nested_mount(tmp_path, monkeypatch, entry, operation):
    (tmp_path / "nested").mkdir()
    name = "nested/note.txt"
    (tmp_path / name).write_text("local")
    root = SelectedRoot(tmp_path)
    _change_filesystem(monkeypatch, tmp_path / entry)
    if operation == "acl":
        assert verify_root_and_file_access(RootRegistration("corp", root), name) is None
    elif operation == "walk":
        with pytest.raises(PathSafetyError):
            list(iter_files(root))
    else:
        with pytest.raises(PathSafetyError):
            resolve_relative(root, name)


def test_regression_change_during_read_and_release(tmp_path, monkeypatch):
    folder = tmp_path / "nested"
    folder.mkdir()
    (folder / "note.txt").write_text("local")
    selected = SelectedRoot(tmp_path)
    name = "nested/note.txt"
    with monkeypatch.context() as change:
        with pytest.raises(PathSafetyError):
            with open_selected_file(selected, name) as stream:
                assert stream.read() == b"local"
                _change_filesystem(change, folder)

    def access(_path, _info):
        _change_filesystem(monkeypatch, folder)
        return True

    assert verify_root_and_file_access(RootRegistration("corp", selected), name, os_access_check=access) is None


def test_regression_changed_mount_not_restored(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    db = tmp_path / "cache" / "index.db"
    store = IndexStore(db)
    try:
        store.approve_root(SelectedRoot(root))
    finally:
        store.close()
    _change_filesystem(monkeypatch, root)
    store = IndexStore(db)
    try:
        with pytest.raises(PathSafetyError):
            store.restore_root(root)
    finally:
        store.close()


def test_regression_unavailable_mount_fails_closed(tmp_path, monkeypatch):
    _change_filesystem(monkeypatch, tmp_path, unavailable=True)
    with pytest.raises(PathSafetyError):
        SelectedRoot(tmp_path)


def test_old_approval_requires_reselection(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    store = IndexStore(tmp_path / "cache" / "index.db")
    try:
        store.approve_root(SelectedRoot(root))
        with store.connection:
            store.connection.execute("UPDATE approved_roots SET mount_id = NULL")
        with pytest.raises(PathSafetyError):
            store.restore_root(root)
        store.set_approved_roots([SelectedRoot(root)])
        assert store.restore_root(root) == SelectedRoot(root)
    finally:
        store.close()


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux procfs")
def test_linux_proc_mount():
    root = SelectedRoot(Path("/"))
    assert root.mount_id.startswith("linux:")
    with pytest.raises(PathSafetyError, match="mount boundary"):
        resolve_relative(root, "proc/version")

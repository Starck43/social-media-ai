"""The operator preflight refuses old-key files without touching them."""

from pathlib import Path

import pytest

from scripts.ops.rotate_credentials_key import RotationError, _storage_roots, main, require_empty_attachment_storage

__source_only__ = True


def test_empty_storage_allows_preflight_and_preserves_lock(tmp_path):
    root = tmp_path / "spool"
    (root / "t_1" / "item").mkdir(parents=True)
    lock = root / ".spool.lock"
    lock.touch()
    require_empty_attachment_storage((root, tmp_path / "absent"))
    assert lock.is_file() and lock.stat().st_size == 0
    assert not (tmp_path / "absent").exists()


@pytest.mark.parametrize(
    "relative_path",
    [
        "t_1/item/p0",
        "t_1/item/p0.meta",
        "task_notes/1/note/orphan.enc",
        "image-drafts/spool/t_1/draft/p0",
        "image-drafts/meta/t_1/u_2/draft.json",
    ],
)
def test_retained_or_orphan_payload_blocks_preflight_without_changes(tmp_path, relative_path):
    root = tmp_path / "storage"
    target = root / relative_path
    target.parent.mkdir(parents=True)
    target.write_bytes(b"synthetic-retained")
    with pytest.raises(RotationError, match="Retained attachment storage"):
        require_empty_attachment_storage((root,))
    assert target.read_bytes() == b"synthetic-retained"


def test_symlink_and_non_directory_roots_refuse(tmp_path):
    actual = tmp_path / "actual"
    actual.mkdir()
    link = tmp_path / "link"
    link.symlink_to(actual, target_is_directory=True)
    with pytest.raises(RotationError, match="ambiguous"):
        require_empty_attachment_storage((link,))
    with pytest.raises(RotationError, match="ambiguous"):
        require_empty_attachment_storage((link / "child",))
    nested = actual / "nested"
    nested.symlink_to(tmp_path / "absent", target_is_directory=True)
    with pytest.raises(RotationError, match="Retained attachment storage"):
        require_empty_attachment_storage((actual,))
    assert nested.is_symlink()


def test_unreadable_tree_fails_closed(tmp_path, monkeypatch):
    root = tmp_path / "unreadable"
    root.mkdir()
    original = Path.iterdir

    def deny(path):
        if path == root:
            raise PermissionError("synthetic denial")
        return original(path)

    monkeypatch.setattr(Path, "iterdir", deny)
    with pytest.raises(RotationError, match="could not be verified"):
        require_empty_attachment_storage((root,))


def test_effective_storage_roots_for_configured_and_default(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert _storage_roots(tmp_path / "configured") == (tmp_path / "configured",)
    assert set(_storage_roots(None)) == {
        tmp_path / "social-media-ai-attachments",
        tmp_path / "data" / "task_note_attachments",
        tmp_path / "social-media-ai-image-drafts",
    }


@pytest.mark.parametrize("extra", [[], ["--apply", "--backup-confirmed"]])
def test_operator_requires_actual_storage_confirmation_before_database_access(capsys, extra):
    with pytest.raises(SystemExit) as exc:
        main(["--target-approved", "--writers-stopped", *extra])
    assert exc.value.code == 2
    assert "--attachment-storage-confirmed is required" in capsys.readouterr().err


def test_missing_temp_directory_preflight_is_sanitized(monkeypatch):
    def unavailable():
        raise OSError("private path should not escape")

    monkeypatch.setattr("tempfile.gettempdir", unavailable)
    with pytest.raises(RotationError, match="roots could not be resolved") as exc:
        _storage_roots(None)
    assert "private path" not in str(exc.value)

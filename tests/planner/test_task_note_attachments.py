"""Unit tests for encrypted task note attachments and 5 MB total limit."""

from uuid import uuid4

import pytest

from app.services.workspace import task_note_attachments as att

__source_only__ = True


def test_prepare_note_files_enforces_5mb_total_and_extension_safety():
    files = att.prepare_note_files(
        [
            ("report.pdf", "application/pdf", b"%PDF-1.4\n" + b"a" * 1024),
            ("nested/path/notes.txt", "text/plain", b"hello"),
        ]
    )
    assert [f.filename for f in files] == ["report.pdf", "notes.txt"]
    assert files[0].content_type == "application/pdf"
    assert files[1].size_bytes == 5

    # Total > 5 MB rejected across multiple files.
    with pytest.raises(att.NoteAttachmentError) as exc:
        att.prepare_note_files(
            [
                ("a.pdf", "application/pdf", b"a" * (3 * 1024 * 1024)),
                ("b.pdf", "application/pdf", b"b" * (2 * 1024 * 1024 + 1)),
            ]
        )
    assert exc.value.code == "files_too_large"

    # Existing + new > 5 MB rejected during edit.
    with pytest.raises(att.NoteAttachmentError) as exc:
        att.prepare_note_files(
            [("extra.txt", "text/plain", b"c" * 200)],
            existing_count=1,
            existing_total_bytes=att.MAX_NOTE_ATTACHMENTS_TOTAL_BYTES - 100,
        )
    assert exc.value.code == "files_too_large"

    # Executable / script / SVG rejected.
    for bad in ("run.exe", "script.sh", "page.html", "pic.svg"):
        with pytest.raises(att.NoteAttachmentError) as exc:
            att.prepare_note_files([(bad, "application/octet-stream", b"data")])
        assert exc.value.code == "file_type_rejected"

    # Empty file rejected.
    with pytest.raises(att.NoteAttachmentError) as exc:
        att.prepare_note_files([("empty.txt", "text/plain", b"")])
    assert exc.value.code == "file_empty"


def test_encrypted_blob_roundtrip_and_tamper_detection(tmp_path, monkeypatch):
    monkeypatch.setattr(att, "_root_dir", lambda: tmp_path / "task_notes")
    note_id = uuid4()
    att_id = uuid4()
    payload = b"confidential task note attachment bytes"
    prepared = att.prepare_note_files([("doc.txt", "text/plain", payload)])[0]

    att.save_blob(42, note_id, att_id, payload)
    stored = tmp_path / "task_notes" / "42" / str(note_id) / f"{att_id}.enc"
    assert stored.is_file()
    assert payload not in stored.read_bytes()

    assert (
        att.read_blob(42, note_id, att_id, expected_sha256=prepared.sha256, expected_size=prepared.size_bytes)
        == payload
    )

    with pytest.raises(att.NoteAttachmentError):
        att.read_blob(42, note_id, att_id, expected_sha256="0" * 64, expected_size=prepared.size_bytes)

    att.delete_note_blobs(42, note_id)
    assert not stored.exists()

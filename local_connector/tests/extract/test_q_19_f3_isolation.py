"""Real parser processes, synthetic input files and an external OCR double."""

import json
import os
import sys
import time

import pytest
from helpers import Harness, make_pdf, make_png

from local_connector.extract import DocumentLimits


def _ocr_probe(tmp_path, action):
    executable = tmp_path / "ocr"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import os, sys, time\n"
        "from pathlib import Path\n"
        "if '--list-langs' in sys.argv:\n"
        "    print('rus\\neng')\n"
        "    sys.exit(0)\n"
        "Path(__file__).with_suffix('.pid').write_text(f'{os.getppid()} {os.getpid()}')\n"
        f"{action}\n"
        "print('OCRPROBE')\n"
    )
    executable.chmod(0o700)
    return executable


def test_regression_parser_owns_ocr(tmp_path):
    binary = _ocr_probe(tmp_path, "pass")
    harness = Harness(tmp_path, limits=DocumentLimits(ocr_binary=str(binary)))
    try:
        harness.write("scan.png", make_png())
        assert harness.index("scan.png")
        assert harness.store.search("OCRPROBE")
        parser_pid, _ = map(int, binary.with_suffix(".pid").read_text().split())
        assert parser_pid != os.getpid()
    finally:
        harness.close()


def test_regression_timeout_reaps_ocr_and_same_file_recovers(tmp_path):
    binary = _ocr_probe(tmp_path, "time.sleep(5)")
    limits = DocumentLimits(max_document_seconds=2, ocr_binary=str(binary))
    harness = Harness(tmp_path, limits=limits)
    try:
        harness.write("scan.png", make_png())
        started = time.monotonic()
        assert harness.index("scan.png")
        assert time.monotonic() - started < 4.5
        assert harness.store.get_file("scan.png").notes == ("limit.time",)
        assert not harness.store.search("OCRPROBE")
        assert not list((tmp_path / "cache").glob("parser-*"))
        for pid in map(int, binary.with_suffix(".pid").read_text().split()):
            until = time.monotonic() + 3
            while time.monotonic() < until:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                pytest.fail("parser group member survived timeout")
        _ocr_probe(tmp_path, "pass")
        assert harness.index("scan.png")
        assert harness.store.search("OCRPROBE")
    finally:
        harness.close()


def test_memory_gate_before_parse(tmp_path):
    limits = DocumentLimits(max_document_memory_bytes=1024)
    harness = Harness(tmp_path, limits=limits)
    try:
        harness.write("sample.pdf", make_pdf(pages=("privatecontent",)))
        assert harness.index("sample.pdf")
        assert harness.store.get_file("sample.pdf").notes == ("limit.memory",)
        assert not harness.store.search("privatecontent")
        harness.write("next.txt", "stillusable")
        assert harness.index("next.txt")
        assert harness.store.search("stillusable")
    finally:
        harness.close()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS resident memory monitor")
def test_darwin_memory_growth_kills_group(tmp_path):
    binary = _ocr_probe(tmp_path, "block = bytearray(96 * 1024 * 1024); time.sleep(2)")
    limits = DocumentLimits(max_document_memory_bytes=80 * 1024 * 1024, ocr_binary=str(binary))
    harness = Harness(tmp_path, limits=limits)
    try:
        harness.write("scan.png", make_png())
        assert harness.index("scan.png")
        assert binary.with_suffix(".pid").is_file()
        assert harness.store.get_file("scan.png").notes == ("limit.memory",)
        assert not harness.store.search("OCRPROBE")
        assert not list((tmp_path / "cache").glob("parser-*"))
    finally:
        harness.close()


@pytest.mark.parametrize("bad", [{"text": "excess"}, {"text": "a", "page_anchor": []}, {"text": "\ud800"}])
def test_untrusted_parser_result(bad):
    from local_connector.extract.worker import _decode

    raw = json.dumps(dict(chunks=[bad], author=None, created=None, modified=None, notes=[])).encode()
    with pytest.raises(ValueError):
        _decode(raw, DocumentLimits(max_document_characters=3))

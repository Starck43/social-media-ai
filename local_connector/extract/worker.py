"""One disposable parser process per binary document. No pickled worker results."""

from __future__ import annotations

import json
import os
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

from . import _TEXT_SUFFIXES, DocumentLimits, ExtractionChunk, ExtractionResult, OcrRunner
from . import extract_file as parse_document
from .models import MAX_NAMED_VALUE, MAX_NOTE_CODES
from .text import extract_plain_text

_MAX_REPLY = 16 * 1024 * 1024
_MAX_CHUNKS = 100_000
_MEMORY_EXIT = 71


def _worker_ocr(command, **kwargs):
    # Keep language probes, OCR and their descendants in the supervised group.
    kwargs["start_new_session"] = False
    return subprocess.run(command, **kwargs)


def worker_main() -> int:
    """Apply limits before reading content or importing any format backend."""
    import resource

    header = json.loads(sys.stdin.buffer.readline(65536))
    limits = DocumentLimits(**header["limits"])
    memory = limits.max_document_memory_bytes
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if sys.platform == "linux":
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    elif sys.platform != "darwin":
        return 1
    unit = 1 if sys.platform == "darwin" else 1024
    if resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * unit > memory:
        return _MEMORY_EXIT
    data = sys.stdin.buffer.read(limits.max_document_bytes + 1)
    if len(data) > limits.max_document_bytes:
        return 1
    runner = OcrRunner(
        limits.with_ocr_budget(), workdir=Path.cwd(), max_image_bytes=limits.max_document_bytes, spawn=_worker_ocr
    )
    result = parse_document(data, "input" + header["suffix"], limits, runner)
    reply = json.dumps(asdict(result), ensure_ascii=False).encode()
    if len(reply) > _MAX_REPLY:
        return 1
    if resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * unit > memory:
        return _MEMORY_EXIT
    sys.stdout.buffer.write(reply)
    return 0


def _darwin_memory(group: int) -> int:
    """macOS aliases RLIMIT_AS to RSS. Supervise resident bytes externally via libproc."""
    import ctypes

    lib = ctypes.CDLL("/usr/lib/libproc.dylib")
    pids = (ctypes.c_int * 64)()
    count = lib.proc_listpgrppids(group, pids, ctypes.sizeof(pids))
    if count < 0 or count >= len(pids):
        raise OSError("cannot enumerate parser group")
    if group not in pids[:count]:
        raise OSError("parser missing from group")
    total = 0
    for pid in pids[:count]:
        # Darwin sys/proc_info.h: PROC_PIDTASKINFO=4, second uint64 is pti_resident_size.
        task = (ctypes.c_uint64 * 12)()
        size = lib.proc_pidinfo(pid, 4, 0, task, ctypes.sizeof(task))
        if size != ctypes.sizeof(task):
            if pid == group:
                raise OSError("cannot measure parser")
            continue  # transient child already exited
        total += task[1]
    return total


def _exchange(process: subprocess.Popen, request: bytes, deadline: float, memory: int) -> bytes:
    """Pump both pipes within a single deadline, bounding output before decoding."""
    reply = bytearray()
    source = memoryview(request)
    os.set_blocking(process.stdin.fileno(), False)
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdin, selectors.EVENT_WRITE)
        selector.register(process.stdout, selectors.EVENT_READ)
        while selector.get_map() or process.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            if sys.platform == "darwin" and process.poll() is None:
                try:
                    if _darwin_memory(process.pid) > memory:
                        raise MemoryError
                except OSError:
                    if process.poll() is None:
                        raise
            for key, _ in selector.select(min(remaining, 0.025)):
                if key.fileobj is process.stdin:
                    try:
                        source = source[os.write(key.fd, source[:65536]) :]
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        source = source[:0]
                    if not source:
                        selector.unregister(key.fd)
                        process.stdin.close()
                else:
                    block = os.read(key.fd, 65536)
                    if not block:
                        selector.unregister(key.fd)
                    if len(reply) + len(block) > _MAX_REPLY:
                        raise ValueError("oversized worker reply")
                    reply.extend(block)
    if process.returncode == _MEMORY_EXIT:
        raise MemoryError
    if process.returncode != 0:
        raise ValueError("parser failed")
    return bytes(reply)


def _decode(raw: bytes, limits: DocumentLimits) -> ExtractionResult:
    def text(value, maximum):
        if type(value) is not str or len(value) > maximum or "\x00" in value:
            raise ValueError("invalid parser text")
        value.encode("utf-8")
        return value

    record = json.loads(raw.decode("utf-8"))
    chunks = record["chunks"]
    notes = record["notes"]
    if type(chunks) is not list or len(chunks) > _MAX_CHUNKS or type(notes) is not list or len(notes) > MAX_NOTE_CODES:
        raise ValueError("invalid parser result")
    for note in notes:
        if not re.fullmatch(r"[a-z0-9_.]+", text(note, 128)):
            raise ValueError("invalid parser note")
    for key in ("created", "modified"):
        date = record[key]
        if date is not None and (type(date) is not int or not -(2**63) <= date < 2**63):
            raise ValueError("invalid document timestamp")
    if record["author"] is not None:
        text(record["author"], MAX_NAMED_VALUE)
    remaining = limits.max_document_characters
    checked = []
    for row in chunks:
        item = ExtractionChunk(**row)
        remaining -= len(text(item.text, remaining))
        for anchor in (item.page_anchor, item.sheet_anchor):
            if anchor is not None:
                text(anchor, 256)
        checked.append(item)
    return ExtractionResult(tuple(checked), record["author"], record["created"], record["modified"], tuple(notes))


def extract_file(
    data: bytes, name: str, limits: DocumentLimits, *, chunk_size: int, cache: Path, deadline: float
) -> ExtractionResult:
    """Only bounded plain-text decoding stays in the index process."""
    suffix = Path(name).suffix.lower()
    if suffix in _TEXT_SUFFIXES:
        return extract_plain_text(data, chunk_size=chunk_size)
    if sys.platform not in ("linux", "darwin"):
        return ExtractionResult((), notes=("extraction.unavailable",))
    if getattr(sys, "frozen", False):
        command = [sys.executable, "--document-worker"]
    else:
        # Isolated mode ignores user site, cwd and PYTHONPATH. Import only the installed/source package.
        script = (
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from local_connector.extract.worker import worker_main; sys.exit(worker_main())"
        )
        command = [sys.executable, "-I", "-B", "-c", script, str(Path(__file__).resolve().parents[2])]
    request = json.dumps({"suffix": suffix, "limits": asdict(limits)}).encode() + b"\n" + data
    try:
        with tempfile.TemporaryDirectory(dir=cache, prefix="parser-") as scratch:
            env = {
                key: value
                for key, value in os.environ.items()
                if key in {"PATH", "LANG", "LC_ALL", "TESSDATA_PREFIX"} or key.startswith("_PYI_")
            }
            env.update(TMPDIR=scratch, OPENBLAS_NUM_THREADS="1")
            with subprocess.Popen(
                command,
                cwd=scratch,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                bufsize=0,
            ) as process:
                try:
                    raw = _exchange(process, request, deadline, limits.max_document_memory_bytes)
                finally:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        result = _decode(raw, limits)
        if time.monotonic() > deadline:
            raise TimeoutError
        return result
    except TimeoutError:
        return ExtractionResult((), notes=("limit.time",))
    except MemoryError:
        return ExtractionResult((), notes=("limit.memory",))
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return ExtractionResult((), notes=("extraction.worker_failed",))

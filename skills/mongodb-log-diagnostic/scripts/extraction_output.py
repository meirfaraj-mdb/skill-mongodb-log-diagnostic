#!/usr/bin/env python3
"""Write and read the extraction files, gzip-compressed by default (parser 1.13).

The extractor writes ``extractionOccurence.json.gz`` and ``extractionshort.json.gz`` (``handoff.md`` stays
plain text). ``--no-compress`` or ``MONGODB_LOG_DIAG_EXTRACT_COMPRESS=false`` writes the plain ``.json``
files as before. Readers accept both: :func:`read_text` decompresses by content (gzip magic), whatever the
file name, so older plain extractions keep working.

The gzip stream is deterministic (no file name, mtime 0): the same input gives byte-identical output.
"""

from __future__ import annotations

import gzip
import os
from pathlib import Path

JSON_FILES = ("extractionOccurence.json", "extractionshort.json")
SUFFIX = ".gz"
LEVEL = 6
_OFF = {"0", "false", "no", "off"}


def compression_enabled(no_compress: bool = False) -> bool:
    if no_compress:
        return False
    return os.environ.get("MONGODB_LOG_DIAG_EXTRACT_COMPRESS", "1").strip().lower() not in _OFF


def output_paths(output: Path, compress: bool = True) -> tuple[Path, Path]:
    """``(occurrence path, short path)`` for this run."""
    suffix = SUFFIX if compress else ""
    return tuple(Path(output) / (name + suffix) for name in JSON_FILES)  # type: ignore[return-value]


def write_text(path: Path, text: str) -> Path:
    """Write ``text`` (gzip when ``path`` ends with ``.gz``) and remove the other variant of the same file,
    so a re-run in the same directory never leaves a stale plain/compressed copy next to the new one."""
    path = Path(path)
    data = text.encode("utf-8")
    if path.name.endswith(SUFFIX):
        with open(path, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0,
                                                   compresslevel=LEVEL) as gz:
            gz.write(data)
        other = path.with_name(path.name[:-len(SUFFIX)])
    else:
        path.write_bytes(data)
        other = path.with_name(path.name + SUFFIX)
    if other.exists():
        other.unlink()
    return path


def find(output: Path, name: str) -> Path | None:
    """The extraction file ``name`` in ``output``: the ``.gz`` copy when present, else the plain file."""
    for candidate in (Path(output) / (name + SUFFIX), Path(output) / name):
        if candidate.is_file():
            return candidate
    return None


def read_bytes(path: Path) -> bytes:
    data = Path(path).read_bytes()
    return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data


def read_text(path: Path) -> str:
    """Text of a compressed or plain extraction file."""
    return read_bytes(path).decode("utf-8")

"""Read-only сканер архива: все события в каждом месяце + инкрементальный SHA-256 индекс."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .dates import is_media_file
from .db import StateDB
from .paths import long_path

log = logging.getLogger(__name__)

_EVENT_FOLDER_RE = re.compile(r"^(?P<y>\d{4})-(?P<m>0[1-9]|1[0-2])(?:\s+(?P<name>.+))?$")
_NNN_RE = re.compile(r"^(?P<nnn>\d+)\s+")
_FILE_DATE_RE = re.compile(r"(?P<dt>\d{4}-\d{2}-\d{2})")
_HEAD_TAIL_BYTES = 65536


def head_tail_hash(path: Path, chunk: int = _HEAD_TAIL_BYTES) -> str | None:
    try:
        lp = long_path(path)
        size = Path(lp).stat().st_size
        h = hashlib.blake2b(digest_size=16)
        with open(lp, "rb") as f:  # noqa: PTH123
            h.update(f.read(chunk))
            if size > chunk * 2:
                f.seek(-chunk, 2)
                h.update(f.read(chunk))
            elif size > chunk:
                f.seek(chunk)
                h.update(f.read())
        return h.hexdigest()
    except OSError as e:
        log.debug("head_tail_hash error %s: %s", path, e)
        return None


def sha256_hash(path: Path) -> str | None:
    try:
        lp = long_path(path)
        h = hashlib.sha256()
        with open(lp, "rb") as f:  # noqa: PTH123
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        return h.hexdigest()
    except OSError as e:
        log.debug("sha256_hash error %s: %s", path, e)
        return None


@dataclass
class EventFolder:
    folder: Path
    rel_path: str
    year: int
    month: int
    name: str
    max_nnn: int = 0
    nnn_width: int = 3
    file_count: int = 0
    min_date: str | None = None
    max_date: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "folder": str(self.folder),
            "rel_path": self.rel_path,
            "year": self.year,
            "month": self.month,
            "name": self.name,
            "max_nnn": self.max_nnn,
            "nnn_width": self.nnn_width,
            "file_count": self.file_count,
            "min_date": self.min_date,
            "max_date": self.max_date,
        }


@dataclass
class ArchiveIndex:
    events_by_month: dict[tuple[int, int], list[EventFolder]] = field(default_factory=dict)
    size_set: set[int] = field(default_factory=set)
    sha256_set: set[str] = field(default_factory=set)
    file_count: int = 0


def max_nnn_in_names(names: list[str]) -> tuple[int, int]:
    max_n = 0
    width = 3
    for name in names:
        m = _NNN_RE.match(name)
        if not m:
            continue
        raw = m["nnn"]
        n = int(raw)
        if n > max_n:
            max_n = n
        width = max(width, len(raw))
    return max_n, width


def scan_archive_folders(archive_root: Path) -> dict[tuple[int, int], list[EventFolder]]:
    """Находит ВСЕ папки событий YYYY-MM [Название] (не перезаписывая несколько событий в месяц)."""
    result: dict[tuple[int, int], list[EventFolder]] = {}
    if not archive_root.is_dir():
        return result

    for dirpath, dirnames, filenames in os.walk(long_path(archive_root)):
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and d not in ("@eaDir", "#recycle")
        )
        folder = Path(dirpath)
        m = _EVENT_FOLDER_RE.match(folder.name)
        if not m:
            continue
        year = int(m["y"])
        month = int(m["m"])
        name = (m["name"] or "").strip()
        try:
            rel = str(folder.relative_to(archive_root))
        except ValueError:
            rel = folder.name

        media_names = [f for f in filenames if is_media_file(Path(f))]
        max_n, width = max_nnn_in_names(media_names)
        dates = sorted(
            dm["dt"] for f in media_names if (dm := _FILE_DATE_RE.search(f)) is not None
        )
        info = EventFolder(
            folder=folder,
            rel_path=rel,
            year=year,
            month=month,
            name=name,
            max_nnn=max_n,
            nnn_width=width,
            file_count=len(media_names),
            min_date=dates[0] if dates else None,
            max_date=dates[-1] if dates else None,
        )
        result.setdefault((year, month), []).append(info)

    for key in result:
        result[key].sort(key=lambda e: (e.min_date or "", e.folder.name))
    return result


def scan_archive(
    archive_root: Path,
    db: StateDB,
    *,
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> ArchiveIndex:
    """Инкрементально индексирует архив (только чтение) и возвращает папки + SHA-256."""
    events_by_month = scan_archive_folders(archive_root)
    idx = ArchiveIndex(events_by_month=events_by_month)
    if not archive_root.is_dir():
        return idx

    found: list[tuple[Path, int, int]] = []
    for dirpath, dirnames, filenames in os.walk(long_path(archive_root)):
        if cancel_event and cancel_event.is_set():
            return idx
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and d not in ("@eaDir", "#recycle")
        )
        for name in filenames:
            p = Path(dirpath) / name
            if not is_media_file(p):
                continue
            try:
                st = Path(long_path(p)).stat()
            except OSError:
                continue
            found.append((p, int(st.st_size), int(st.st_mtime_ns)))

    idx.file_count = len(found)
    valid_paths: set[str] = set()
    to_upsert: list[dict[str, object]] = []
    total = len(found)

    for i, (p, sz, mtime_ns) in enumerate(found, 1):
        if cancel_event and cancel_event.is_set():
            break
        ps = str(p)
        valid_paths.add(ps)
        if sz == 0:
            continue
        idx.size_set.add(sz)
        cached = db.get_archive_cache(ps, sz, mtime_ns)
        if cached and cached.get("sha256"):
            idx.sha256_set.add(str(cached["sha256"]))
        else:
            ht = head_tail_hash(p)
            sha = sha256_hash(p)
            if sha:
                idx.sha256_set.add(sha)
            to_upsert.append(
                {
                    "path": ps,
                    "size": sz,
                    "mtime_ns": mtime_ns,
                    "head_tail": ht,
                    "sha256": sha,
                }
            )
            if len(to_upsert) >= 200:
                db.upsert_archive_cache_batch(to_upsert)
                to_upsert.clear()
        if progress_cb and (i == total or i % 25 == 0):
            progress_cb(i, total, p.name)

    if to_upsert:
        db.upsert_archive_cache_batch(to_upsert)
    if not (cancel_event and cancel_event.is_set()):
        db.prune_archive_cache(valid_paths)
    return idx

"""5-этапный отменяемый конвейер анализа, группировки серий и автоотбора."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import imagehash

from ..config import AppConfig, CullPreset
from .archive import head_tail_hash, scan_archive, sha256_hash
from .dates import (
    DISPLAY_IMAGE_EXTS,
    RAW_EXTS,
    is_media_file,
    is_messenger_name,
    is_screenshot_name,
    is_video_file,
    read_media_metadata,
)
from .db import StateDB
from .paths import long_path
from .quality import FaceAnalyzer, analyze_photo, color_hist_similarity
from .video_concat import extract_video_signatures, probe_video_details, suggest_concat_groups

log = logging.getLogger(__name__)

ProgressCB = Callable[[int, int, str, int, int, str], None]
META_CACHE_VERSION = 2

_IGNORE_DIRS = frozenset(
    {
        "@eaDir",
        "#recycle",
        "$RECYCLE.BIN",
        "System Volume Information",
        ".media_organizer",
        "_Корзина",
        "_quarantine",
    }
)
_HEIC_EXTS = frozenset({".heic", ".heif"})
_JPEG_EXTS = frozenset({".jpg", ".jpeg"})
_MOTION_EXTS = frozenset({".mov", ".mp4"})
_DESKTOP_SCREEN_DIMS = frozenset(
    {
        (1280, 720),
        (1366, 768),
        (1440, 900),
        (1536, 864),
        (1600, 900),
        (1920, 1080),
        (2560, 1440),
        (2560, 1600),
        (3840, 2160),
    }
)
_MOBILE_SCREEN_DIMS = frozenset(
    {
        (750, 1334),
        (828, 1792),
        (1080, 1920),
        (1080, 2160),
        (1080, 2280),
        (1080, 2340),
        (1080, 2400),
        (1125, 2436),
        (1170, 2532),
        (1179, 2556),
        (1242, 2208),
        (1242, 2688),
        (1284, 2778),
        (1290, 2796),
        (1440, 2560),
        (1440, 3040),
        (1440, 3200),
    }
)
_FORMAT_PRIORITY = {
    ".jpg": 10,
    ".jpeg": 10,
    ".heic": 9,
    ".heif": 9,
    ".tif": 8,
    ".tiff": 8,
    ".png": 6,
    ".webp": 4,
    ".bmp": 2,
}


class ScanCancelledError(Exception):
    """Остановка сканирования пользователем."""


@dataclass
class _Entry:
    path: Path
    source_root: Path
    size: int
    mtime_ns: int
    mtime: float
    is_video: bool
    cache: dict[str, Any]
    paired_with: str | None = None
    is_companion: bool = False


class _UnionFind:
    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def _parse_iso(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        return datetime.fromisoformat(val)
    except ValueError:
        return None


def _is_reliable_date(source: str | None) -> bool:
    return bool(source and source != "mtime")


def _score_entry(e: _Entry) -> float:
    c = e.cache
    score = 0.0
    w = c.get("width") or 0
    h = c.get("height") or 0
    if w > 0 and h > 0:
        mp = (w * h) / 1_000_000.0
        score += math.log10(mp * 10.0 + 1.0) * 1.0

    ds = c.get("date_source") or ""
    if ds.startswith("exif:") or ds == "video:creation_time":
        score += 0.5

    if e.paired_with:
        score += 0.5

    if not is_messenger_name(e.path.name):
        score += 0.6

    ext = e.path.suffix.lower()
    score += (_FORMAT_PRIORITY.get(ext, 3) / 10.0) * 0.4

    if c.get("size"):
        score += math.log10(float(c["size"]) / 100_000.0 + 1.0) * 0.15

    sharp = c.get("sharpness")
    if sharp is not None:
        score += min(1.0, float(sharp) / 500.0) * 0.5

    blur = c.get("blur_kind")
    if blur == "motion":
        score -= 0.8
    elif blur == "defocus":
        score -= 0.5

    exp = c.get("exposure")
    if exp is not None and abs(float(exp)) > 0.8:
        score -= 0.6

    noise = c.get("noise")
    if noise is not None and float(noise) > 0.8:
        score -= 0.3

    fc = c.get("face_count") or 0
    if fc > 0:
        area = float(c.get("face_area_ratio") or 0.0)
        scale = min(1.0, max(0.5, area * 8.0)) if area > 0 else 0.7
        if c.get("eyes_closed"):
            score -= 1.2 * scale
        else:
            score += 0.3 * scale
        if c.get("smile"):
            score += 0.25 * scale
        if fc >= 2:
            score += 0.4
        f_sharp = c.get("face_sharpness")
        if f_sharp is not None:
            score += min(1.0, float(f_sharp) / 400.0) * 2.0 * scale

    return score


def _winner_tiebreak(e: _Entry) -> tuple[float, float, str]:
    return (-_score_entry(e), e.mtime, str(e.path).lower())


def _is_screenshot(e: _Entry) -> bool:
    if is_screenshot_name(e.path.name):
        return True
    if e.is_video:
        return False
    c = e.cache
    # Только PNG/WebP без метаданных камеры — никогда не помечаем обычные JPEG 1080x1920!
    if e.path.suffix.lower() not in {".png", ".webp"}:
        return False
    if c.get("camera_make") or c.get("camera_model"):
        return False
    w, h = c.get("width"), c.get("height")
    if not w or not h:
        return False
    dims = (int(w), int(h))
    dims_rot = (int(h), int(w))
    return (
        dims in _DESKTOP_SCREEN_DIMS
        or dims_rot in _DESKTOP_SCREEN_DIMS
        or dims in _MOBILE_SCREEN_DIMS
        or dims_rot in _MOBILE_SCREEN_DIMS
    )


def _detect_issues(e: _Entry, preset: CullPreset) -> list[tuple[str, str]]:
    """Возвращает список (issue_code, label_ru) для одиночного кадра."""
    c = e.cache
    issues: list[tuple[str, str]] = []

    if _is_screenshot(e):
        issues.append(("screenshot", "Скриншот"))

    if e.is_video:
        dur = c.get("duration_sec")
        if dur is not None and 0 < float(dur) < 1.5:
            issues.append(("short_video", f"Короткое видео ({float(dur):.1f} с)"))
        return issues

    dark_frac = float(c.get("dark_frac") or 0.0)
    bright_frac = float(c.get("bright_frac") or 0.0)
    exp = float(c.get("exposure") or 0.0)
    if dark_frac > 0.85:
        issues.append(("dark_or_overexposed", "Слишком тёмный кадр"))
    elif bright_frac > 0.85:
        issues.append(("dark_or_overexposed", "Сильный пересвет"))
    elif abs(exp) > 0.85:
        issues.append(("dark_or_overexposed", "Сильная ошибка экспозиции"))

    fc = int(c.get("face_count") or 0)
    f_sharp = float(c.get("face_sharpness") or 0.0)
    f_area = float(c.get("face_area_ratio") or 0.0)
    sharp = c.get("sharpness")
    blur_kind = c.get("blur_kind") or "none"

    # Защита портретов с боке: если лицо резкое (>=150), размытый фон НЕ считается браком!
    sharp_face_bokeh = fc > 0 and f_sharp >= 150.0
    if (
        not sharp_face_bokeh
        and sharp is not None
        and (blur_kind == "motion" or float(sharp) < preset.blur_sharpness_min)
    ):
        issues.append(("blurry", "Смаз / нерезкий кадр"))

    if fc > 0 and c.get("eyes_closed") and f_area >= 0.02:
        issues.append(("eyes_closed", "Закрыты глаза"))

    return issues


def _comparative_loser_reason(loser: _Entry, winner: _Entry) -> str:
    lc, wc = loser.cache, winner.cache
    reasons: list[str] = []
    if lc.get("eyes_closed") and not wc.get("eyes_closed"):
        reasons.append("закрыты глаза")
    lf, wf = lc.get("face_sharpness"), wc.get("face_sharpness")
    if lf is not None and wf is not None and float(wf) > float(lf) * 1.15:
        reasons.append("лицо менее резкое")
    if lc.get("blur_kind") == "motion" and wc.get("blur_kind") != "motion":
        reasons.append("смазанный кадр")
    if is_messenger_name(loser.path.name) and not is_messenger_name(winner.path.name):
        reasons.append("копия из мессенджера")
    l_px = (lc.get("width") or 0) * (lc.get("height") or 0)
    w_px = (wc.get("width") or 0) * (wc.get("height") or 0)
    if w_px > l_px * 1.15:
        reasons.append("меньше разрешение")
    if not reasons:
        reasons.append("похожий кадр ниже качеством")
    return ", ".join(reasons).capitalize()


def _aspect_close(a: _Entry, b: _Entry, tol: float = 0.05) -> bool:
    aw, ah = a.cache.get("width"), a.cache.get("height")
    bw, bh = b.cache.get("width"), b.cache.get("height")
    if not aw or not ah or not bw or not bh:
        return True
    ra = float(aw) / float(ah)
    rb = float(bw) / float(bh)
    return abs(ra - rb) / max(ra, rb) <= tol


def _make_item_dict(
    e: _Entry,
    *,
    bucket: str,
    default_action: str,
    reason: str,
    group_id: str | None = None,
    issues: list[str] | None = None,
) -> dict[str, Any]:
    c = e.cache
    date_iso = c.get("date_iso")
    date_epoch: float | None = None
    if date_iso:
        dt_p = _parse_iso(date_iso)
        if dt_p is not None:
            date_epoch = dt_p.timestamp()
    return {
        "path": str(e.path),
        "source_root": str(e.source_root),
        "is_video": e.is_video,
        "size": e.size,
        "width": c.get("width"),
        "height": c.get("height"),
        "duration_sec": c.get("duration_sec"),
        "date_iso": date_iso,
        "date_source": c.get("date_source"),
        "tz_offset": c.get("tz_offset") or None,
        "date_epoch": date_epoch,
        "bucket": bucket,
        "group_id": group_id,
        "default_action": default_action,
        "user_action": None,
        "user_date_override": None,
        "reason": reason,
        "issues": issues or [],
        "quality_score": round(_score_entry(e), 4),
        "sharpness": c.get("sharpness"),
        "blur_kind": c.get("blur_kind"),
        "exposure": c.get("exposure"),
        "face_count": c.get("face_count"),
        "eyes_closed": c.get("eyes_closed"),
        "smile": c.get("smile"),
        "face_sharpness": c.get("face_sharpness"),
        "face_bbox": c.get("face_bbox"),
        "paired_with": e.paired_with,
    }


def _link_pairs(entries: list[_Entry]) -> None:
    """Связывает парные файлы (RAW+JPEG, Live Photo HEIC+MOV, HEIC+JPEG, тройки JPG+RAW+MOV) в одной папке."""
    by_key: dict[tuple[str, str], list[_Entry]] = defaultdict(list)
    for e in entries:
        by_key[(str(e.path.parent).lower(), e.path.stem.lower())].append(e)
    for group in by_key.values():
        if len(group) < 2:
            continue
        exts = {e.path.suffix.lower() for e in group}
        primary: _Entry | None = None
        if exts & _JPEG_EXTS and (exts & RAW_EXTS or exts & _HEIC_EXTS):
            primary = next(e for e in group if e.path.suffix.lower() in _JPEG_EXTS)
        elif exts & _HEIC_EXTS and (exts & _MOTION_EXTS or exts & RAW_EXTS):
            primary = next(e for e in group if e.path.suffix.lower() in _HEIC_EXTS)
        if primary is None:
            continue
        companions = [
            e
            for e in group
            if e is not primary
            and e.path.suffix.lower() in (RAW_EXTS | _HEIC_EXTS | _MOTION_EXTS)
        ]
        if companions:
            comp_paths = [str(c.path) for c in companions]
            primary.paired_with = (
                comp_paths[0] if len(comp_paths) == 1 else json.dumps(comp_paths, ensure_ascii=False)
            )
            for comp in companions:
                comp.paired_with = str(primary.path)
                comp.is_companion = True


def run_scan_pipeline(
    cfg: AppConfig,
    db: StateDB,
    *,
    cancel_event: threading.Event | None = None,
    progress_cb: ProgressCB | None = None,
    enable_faces: bool = True,
) -> dict[str, Any]:
    """Запускает полный 5-этапный разбор и сохраняет сессию в StateDB."""
    cancel = cancel_event or threading.Event()
    tz = ZoneInfo(cfg.timezone)
    preset = cfg.preset
    total_stages = 5

    def emit(stage: int, name: str, done: int, total: int, current: str = "") -> None:
        if progress_cb:
            progress_cb(stage, total_stages, name, done, total, current)

    def check_cancel() -> None:
        if cancel.is_set():
            raise ScanCancelledError("Сканирование отменено пользователем")

    # === Этап 1: Сканирование входящих и архива ===
    emit(1, "Сканирование входящих и архива", 0, 1, "")
    now_ts = time.time()
    cutoff_ts = now_ts - cfg.skip_recent_seconds
    raw_files: list[tuple[Path, Path, int, int, float]] = []
    seen_paths: set[str] = set()

    archive_rp = cfg.archive_root.resolve()
    trash_rp = cfg.trash_root.resolve()

    for root in cfg.sources:
        if not root.is_dir():
            log.warning("Источник не найден: %s", root)
            continue
        for dirpath, dirnames, filenames in os.walk(long_path(root)):
            check_cancel()
            cur_rp = Path(dirpath).resolve()
            if cur_rp in (archive_rp, trash_rp) or archive_rp in cur_rp.parents or trash_rp in cur_rp.parents:
                dirnames[:] = []
                continue
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                if d.startswith(".") or d in _IGNORE_DIRS:
                    continue
                d_rp = (Path(dirpath) / d).resolve()
                if d_rp in (archive_rp, trash_rp):
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs
            for name in sorted(filenames):
                p = Path(dirpath) / name
                if not is_media_file(p):
                    continue
                ps = str(p)
                if ps in seen_paths:
                    continue
                try:
                    st = Path(long_path(p)).stat()
                except OSError:
                    continue
                if st.st_mtime > cutoff_ts and cfg.skip_recent_seconds > 0:
                    continue
                seen_paths.add(ps)
                raw_files.append((p, root, int(st.st_size), int(st.st_mtime_ns), float(st.st_mtime)))
                if len(raw_files) % 25 == 0:
                    emit(1, "Поиск медиа во входящих", len(raw_files), len(raw_files), p.name)

    archive_idx = scan_archive(
        cfg.archive_root,
        db,
        cancel_event=cancel,
        progress_cb=lambda d, t, cur: emit(1, "Индексация архива (read-only)", d, t, cur),
    )
    check_cancel()
    emit(1, "Сканирование завершено", len(raw_files), max(1, len(raw_files)), "")

    # === Этап 2: Метаданные и хеши (с полным кешированием!) ===
    entries: list[_Entry] = []
    need_meta: list[_Entry] = []
    size_counts: dict[int, int] = defaultdict(int)
    for _, _, sz, _, _ in raw_files:
        if sz > 0:
            size_counts[sz] += 1

    def _needs_meta_refresh(cache_row: dict[str, Any]) -> bool:
        if int(cache_row.get("meta_ver") or 0) != META_CACHE_VERSION:
            return True
        if cache_row.get("date_iso") is None:
            return True
        has_own_tz = bool(cache_row.get("tz_offset"))
        return (not has_own_tz) and (cache_row.get("cached_home_tz") != cfg.timezone)

    for p, root, sz, mtime_ns, mtime in raw_files:
        cached = db.get_file_cache(str(p), sz, mtime_ns)
        if cached is not None:
            e = _Entry(p, root, sz, mtime_ns, mtime, is_video_file(p), dict(cached))
            if sz > 0 and _needs_meta_refresh(cached):
                need_meta.append(e)
        else:
            e = _Entry(
                p,
                root,
                sz,
                mtime_ns,
                mtime,
                is_video_file(p),
                {
                    "path": str(p),
                    "size": sz,
                    "mtime_ns": mtime_ns,
                    "is_video": is_video_file(p),
                    "is_broken": sz == 0,
                    "meta_ver": 0,
                },
            )
            need_meta.append(e)
        entries.append(e)

    total_meta = len(entries)
    if need_meta:
        done_meta = total_meta - len(need_meta)
        emit(2, "Чтение метаданных и хешей", done_meta, max(1, total_meta), "")
        batch: list[dict[str, Any]] = []

        def _work_meta(ent: _Entry) -> dict[str, Any]:
            c = ent.cache
            if ent.size > 0:
                if _needs_meta_refresh(c):
                    meta = read_media_metadata(
                        ent.path, ent.source_root, ent.mtime, is_video=ent.is_video, tz=tz
                    )
                    if meta.date is not None:
                        c["date_iso"] = meta.date.isoformat()
                        c["date_source"] = meta.date_source
                    else:
                        c["date_iso"] = None
                        c["date_source"] = None
                    c["tz_offset"] = meta.tz_offset or None
                    c["meta_ver"] = META_CACHE_VERSION
                    c["cached_home_tz"] = cfg.timezone
                    if meta.width:
                        c["width"] = meta.width
                    if meta.height:
                        c["height"] = meta.height
                    if meta.duration_sec is not None:
                        c["duration_sec"] = meta.duration_sec
                    if meta.camera_make:
                        c["camera_make"] = meta.camera_make
                    if meta.camera_model:
                        c["camera_model"] = meta.camera_model
                if c.get("head_tail") is None:
                    c["head_tail"] = head_tail_hash(ent.path)
            return c

        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = {pool.submit(_work_meta, ent): ent for ent in need_meta}
            for fut in as_completed(futs):
                check_cancel()
                ent = futs[fut]
                try:
                    fut.result()
                except Exception as exc:
                    log.debug("meta error %s: %s", ent.path, exc)
                batch.append(ent.cache)
                done_meta += 1
                if len(batch) >= 100:
                    db.upsert_file_cache_batch(batch)
                    batch.clear()
                emit(2, "Чтение метаданных и хешей", done_meta, max(1, total_meta), ent.path.name)
        if batch:
            db.upsert_file_cache_batch(batch)

    # Полный SHA-256 считаем только когда размер совпал с другим входящим файлом или с архивом!
    need_sha = [
        e
        for e in entries
        if e.size > 0
        and not e.cache.get("sha256")
        and (size_counts[e.size] >= 2 or e.size in archive_idx.size_set)
    ]
    if need_sha:
        sha_batch: list[dict[str, Any]] = []
        done_sha = 0
        total_sha = len(need_sha)
        with ThreadPoolExecutor(max_workers=4) as pool:
            sha_futs = {pool.submit(sha256_hash, e.path): e for e in need_sha}
            for sha_fut in as_completed(sha_futs):
                check_cancel()
                ent = sha_futs[sha_fut]
                try:
                    ent.cache["sha256"] = sha_fut.result()
                except Exception as exc:
                    log.debug("sha256 error %s: %s", ent.path, exc)
                sha_batch.append(ent.cache)
                done_sha += 1
                if len(sha_batch) >= 50:
                    db.upsert_file_cache_batch(sha_batch)
                    sha_batch.clear()
                emit(2, "Проверка точных дублей (SHA-256)", done_sha, total_sha, ent.path.name)
        if sha_batch:
            db.upsert_file_cache_batch(sha_batch)

    # === Этап 3: Единый проход оценки качества + pHash + лица (все фото!) ===
    face_analyzer = FaceAnalyzer() if enable_faces else None
    need_vision = [
        e
        for e in entries
        if not e.is_video
        and e.size > 0
        and e.path.suffix.lower() in DISPLAY_IMAGE_EXTS
        and (
            (e.cache.get("sharpness") is None and not e.cache.get("is_broken"))
            or (e.cache.get("color_sig") is None and not e.cache.get("is_broken"))
            or (enable_faces and e.cache.get("face_count") is None and not e.cache.get("is_broken"))
        )
    ]
    if need_vision:
        done_v = 0
        total_v = len(need_vision)
        v_batch: list[dict[str, Any]] = []
        emit(3, "Анализ резкости, дублей и лиц", 0, total_v, "")
        with ThreadPoolExecutor(max_workers=4) as pool:
            v_futs = {pool.submit(analyze_photo, e.path, face_analyzer): e for e in need_vision}
            for v_fut in as_completed(v_futs):
                check_cancel()
                ent = v_futs[v_fut]
                try:
                    pq = v_fut.result()
                    c = ent.cache
                    c["is_broken"] = pq.is_broken
                    if pq.width:
                        c["width"] = pq.width
                    if pq.height:
                        c["height"] = pq.height
                    if pq.phash:
                        c["phash"] = pq.phash
                    if pq.color_sig:
                        c["color_sig"] = pq.color_sig
                    if pq.sharpness is not None:
                        c["sharpness"] = pq.sharpness
                    c["blur_kind"] = pq.blur_kind
                    c["exposure"] = pq.exposure
                    c["dark_frac"] = pq.dark_frac
                    c["bright_frac"] = pq.bright_frac
                    c["noise"] = pq.noise
                    c["contrast"] = pq.contrast
                    if pq.face_count is not None:
                        c["face_count"] = pq.face_count
                        c["eyes_closed"] = pq.eyes_closed
                        c["smile"] = pq.smile
                        c["face_sharpness"] = pq.face_sharpness
                        c["face_area_ratio"] = pq.face_area_ratio
                        c["face_bbox"] = pq.face_bbox_json
                except Exception as exc:
                    log.debug("vision error %s: %s", ent.path, exc)
                v_batch.append(ent.cache)
                done_v += 1
                if len(v_batch) >= 50:
                    db.upsert_file_cache_batch(v_batch)
                    v_batch.clear()
                emit(3, "Анализ резкости, дублей и лиц", done_v, total_v, ent.path.name)
        if v_batch:
            db.upsert_file_cache_batch(v_batch)
    else:
        emit(3, "Анализ резкости и лиц (из кеша)", 1, 1, "")
    if face_analyzer is not None:
        face_analyzer.close()

    # === Этап 3b: Сигнатуры и параметры видео для склейки по темам (1 час) ===
    need_vsig = [
        e
        for e in entries
        if e.is_video
        and e.size > 0
        and not e.cache.get("is_broken")
        and (
            e.cache.get("video_orientation") in (None, "unknown")
            or e.cache.get("video_rotation") is None
            or e.cache.get("video_first_sig") is None
        )
    ]
    if need_vsig:
        done_vs = 0
        total_vs = len(need_vsig)
        vs_batch: list[dict[str, Any]] = []
        emit(3, "Анализ тем видео (кадры и параметры)", 0, total_vs, "")

        def _work_vsig(ent: _Entry) -> dict[str, Any]:
            c = ent.cache
            if (
                c.get("video_orientation") in (None, "unknown")
                or c.get("video_codec") is None
                or c.get("video_rotation") is None
            ):
                det = probe_video_details(ent.path)
                if det.video_codec:
                    c["video_codec"] = det.video_codec
                if det.audio_codec:
                    c["audio_codec"] = det.audio_codec
                if det.fps is not None:
                    c["video_fps"] = det.fps
                if det.width:
                    c["width"] = det.width
                if det.height:
                    c["height"] = det.height
                if det.duration_sec is not None:
                    c["duration_sec"] = det.duration_sec
                c["video_orientation"] = det.orientation
                c["video_rotation"] = det.rotation_deg
            if c.get("video_first_sig") is None:
                first_sig, last_sig = extract_video_signatures(ent.path, c.get("duration_sec"))
                if first_sig:
                    c["video_first_sig"] = first_sig
                if last_sig:
                    c["video_last_sig"] = last_sig
            return c

        with ThreadPoolExecutor(max_workers=3) as pool:
            vs_futs = {pool.submit(_work_vsig, e): e for e in need_vsig}
            for vs_fut in as_completed(vs_futs):
                check_cancel()
                ent = vs_futs[vs_fut]
                try:
                    vs_fut.result()
                except Exception as exc:
                    log.debug("video sig error %s: %s", ent.path, exc)
                vs_batch.append(ent.cache)
                done_vs += 1
                if len(vs_batch) >= 30:
                    db.upsert_file_cache_batch(vs_batch)
                    vs_batch.clear()
                emit(3, "Анализ тем видео (кадры и параметры)", done_vs, total_vs, ent.path.name)
        if vs_batch:
            db.upsert_file_cache_batch(vs_batch)

    # === Этап 4: Поиск дублей, серий и брака ===
    check_cancel()
    emit(4, "Поиск дублей, серий и неудачных кадров", 1, 5, "Битые и архивные дубли")
    _link_pairs(entries)

    session_items: list[dict[str, Any]] = []
    handled: set[str] = set()

    # 4a. Битые файлы
    for e in entries:
        if e.is_companion:
            continue
        if e.size == 0 or e.cache.get("is_broken"):
            session_items.append(
                _make_item_dict(
                    e,
                    bucket="auto_trash",
                    default_action="trash",
                    reason="Битый или пустой файл",
                    issues=["broken"],
                )
            )
            handled.add(str(e.path))

    # 4b. Дубли, уже лежащие в архиве
    for e in entries:
        if e.is_companion or str(e.path) in handled:
            continue
        sha = e.cache.get("sha256")
        if sha and sha in archive_idx.sha256_set:
            session_items.append(
                _make_item_dict(
                    e,
                    bucket="auto_trash",
                    default_action="trash",
                    reason="Уже есть в архиве",
                    issues=["archive_dup"],
                )
            )
            handled.add(str(e.path))

    # 4c. Точные дубли внутри входящих
    by_sha: dict[str, list[_Entry]] = defaultdict(list)
    for e in entries:
        if e.is_companion or str(e.path) in handled:
            continue
        sha = e.cache.get("sha256")
        if sha:
            by_sha[str(sha)].append(e)
    for _sha, group in by_sha.items():
        if len(group) < 2:
            continue
        group.sort(key=_winner_tiebreak)
        winner = group[0]
        # Winner остаётся участвовать в сериях/проверке брака!
        for loser in group[1:]:
            session_items.append(
                _make_item_dict(
                    loser,
                    bucket="auto_trash",
                    default_action="trash",
                    reason=f"Точный дубль ({winner.path.name})",
                    issues=["exact_dup"],
                )
            )
            handled.add(str(loser.path))

    # 4d. Визуальные дубли и Burst-серии (Union-Find)
    emit(4, "Поиск визуальных дублей и серий", 3, 5, "")

    def _is_flat_for_phash(ent: _Entry) -> bool:
        c = ent.cache
        dark_f = float(c.get("dark_frac") or 0.0)
        bright_f = float(c.get("bright_frac") or 0.0)
        contrast = c.get("contrast")
        if dark_f > 0.85 or bright_f > 0.85:
            return True
        return contrast is not None and float(contrast) < 0.04

    photo_cands = [
        e
        for e in entries
        if not e.is_companion
        and not e.is_video
        and str(e.path) not in handled
        and e.cache.get("phash")
        and e.path.suffix.lower() in DISPLAY_IMAGE_EXTS
        and not _is_flat_for_phash(e)
    ]
    dated_phash: list[tuple[float, _Entry]] = []
    undated_phash: list[_Entry] = []
    for e in photo_cands:
        dt = _parse_iso(e.cache.get("date_iso"))
        if dt and _is_reliable_date(e.cache.get("date_source")):
            dated_phash.append((dt.timestamp(), e))
        else:
            undated_phash.append(e)
    dated_phash.sort(key=lambda pair: (pair[0], str(pair[1].path).lower()))

    def _is_pair_close(
        ea: _Entry,
        eb: _Entry,
        hi: Any,
        hj: Any,
        dti: datetime | None,
        dtj: datetime | None,
        *,
        allow_time: bool,
    ) -> bool:
        dist = hi - hj
        max_allowed = max(
            preset.phash_dup_threshold,
            preset.series_phash_threshold,
            preset.short_burst_phash_max,
        )
        if dist > max_allowed:
            return False
        close_burst = False
        gap_sec: float | None = None
        if allow_time and dti is not None and dtj is not None:
            gap_sec = abs((dti - dtj).total_seconds())
            close_burst = (
                gap_sec <= preset.series_time_window_sec
                and dist <= preset.series_phash_threshold
            )
        if close_burst:
            return True
        # Короткая живая серия (одна камера, <= 10 сек): движение/сдвиг кадра может дать
        # высокий pHash (до ~30 бит), поэтому подтверждаем сходством цветовой HSV-палитры.
        if (
            allow_time
            and gap_sec is not None
            and gap_sec <= preset.short_burst_window_sec
            and dist <= preset.short_burst_phash_max
            and _aspect_close(ea, eb, 0.05)
        ):
            cam_a = str(ea.cache.get("camera_model") or "").strip().lower()
            cam_b = str(eb.cache.get("camera_model") or "").strip().lower()
            if not (cam_a and cam_b and cam_a != cam_b):
                csim = color_hist_similarity(ea.cache.get("color_sig"), eb.cache.get("color_sig"))
                if csim is not None and csim >= preset.short_burst_color_min:
                    return True
        # Для кадров с разными надёжными EXIF-временами (разница > 2 мин) и не из мессенджера
        # используем более строгий порог дублей, чтобы не сливать разные сюжеты дня.
        dsi = str(ea.cache.get("date_source") or "")
        dsj = str(eb.cache.get("date_source") or "")
        both_exif = dsi.startswith("exif:") and dsj.startswith("exif:")
        either_msg = is_messenger_name(ea.path.name) or is_messenger_name(eb.path.name)
        dup_thr = preset.phash_dup_threshold
        if both_exif and not either_msg and gap_sec is not None and gap_sec > 120.0:
            dup_thr = min(dup_thr, 4)
        return dist <= dup_thr and _aspect_close(ea, eb, 0.05)

    def _group_dated_sliding(items_sorted: list[tuple[float, _Entry]]) -> list[list[_Entry]]:
        n = len(items_sorted)
        if n < 2:
            return []
        cands = [p[1] for p in items_sorted]
        epochs = [p[0] for p in items_sorted]
        uf = _UnionFind(n)
        parsed_hashes: list[Any] = []
        parsed_dts: list[datetime | None] = []
        for e in cands:
            try:
                parsed_hashes.append(imagehash.hex_to_hash(e.cache["phash"]))
            except Exception:
                parsed_hashes.append(None)
            parsed_dts.append(_parse_iso(e.cache.get("date_iso")))

        # Скользящее окно по времени (24 часа) — не рвёт серии на границе 23:59 -> 00:00!
        max_dup_span = 86400.0
        for i in range(n):
            hi = parsed_hashes[i]
            if hi is None:
                continue
            dti = parsed_dts[i]
            ti = epochs[i]
            for j in range(i + 1, n):
                if epochs[j] - ti > max_dup_span:
                    break
                hj = parsed_hashes[j]
                if hj is None:
                    continue
                if _is_pair_close(cands[i], cands[j], hi, hj, dti, parsed_dts[j], allow_time=True):
                    uf.union(i, j)
        comps: dict[int, list[_Entry]] = defaultdict(list)
        for i in range(n):
            comps[uf.find(i)].append(cands[i])
        return [g for g in comps.values() if len(g) >= 2]

    def _group_undated_bucketed(cands: list[_Entry]) -> list[list[_Entry]]:
        n = len(cands)
        if n < 2:
            return []
        uf = _UnionFind(n)
        parsed_hashes: list[Any] = []
        hex_strs: list[str] = []
        for e in cands:
            hs = str(e.cache.get("phash") or "")
            hex_strs.append(hs)
            try:
                parsed_hashes.append(imagehash.hex_to_hash(hs))
            except Exception:
                parsed_hashes.append(None)

        if n <= 200:
            for i in range(n):
                hi = parsed_hashes[i]
                if hi is None:
                    continue
                for j in range(i + 1, n):
                    hj = parsed_hashes[j]
                    if hj is None:
                        continue
                    if _is_pair_close(cands[i], cands[j], hi, hj, None, None, allow_time=False):
                        uf.union(i, j)
        else:
            # Префикс-бакеты (4x16-битных блока) как быстрый индекс кандидатов
            buckets: dict[tuple[int, str], list[int]] = defaultdict(list)
            seen_pairs: set[tuple[int, int]] = set()
            for i, hs in enumerate(hex_strs):
                if parsed_hashes[i] is None or len(hs) < 16:
                    continue
                for part in range(4):
                    chunk = hs[part * 4 : (part + 1) * 4]
                    key = (part, chunk)
                    for prev_i in buckets.get(key, ()):
                        pair = (prev_i, i)
                        if pair in seen_pairs:
                            continue
                        seen_pairs.add(pair)
                        if _is_pair_close(
                            cands[prev_i],
                            cands[i],
                            parsed_hashes[prev_i],
                            parsed_hashes[i],
                            None,
                            None,
                            allow_time=False,
                        ):
                            uf.union(prev_i, i)
                    buckets[key].append(i)
            emit(4, "Поиск визуальных дублей (без даты)", 3, 5, f"{n} фото")

        comps: dict[int, list[_Entry]] = defaultdict(list)
        for i in range(n):
            comps[uf.find(i)].append(cands[i])
        return [g for g in comps.values() if len(g) >= 2]

    series_groups: list[list[_Entry]] = []
    series_groups.extend(_group_dated_sliding(dated_phash))
    series_groups.extend(_group_undated_bucketed(undated_phash))

    for group in series_groups:
        group.sort(key=_winner_tiebreak)
        winner = group[0]
        gid_src = "|".join(sorted(str(x.path) for x in group))
        gid = hashlib.sha1(gid_src.encode()).hexdigest()[:12]

        # В агрессивном режиме явные дубли/брак в серии уходят сразу в auto_trash
        loser_records: list[tuple[_Entry, str, list[str], bool]] = []
        for loser in group[1:]:
            loser_reason = _comparative_loser_reason(loser, winner)
            loser_issues = [code for code, _ in _detect_issues(loser, preset)]
            unambiguous = preset.auto_trash_series_losers and (
                "blurry" in loser_issues
                or "eyes_closed" in loser_issues
                or is_messenger_name(loser.path.name)
            )
            loser_records.append((loser, loser_reason, loser_issues, unambiguous))

        # Если в aggressive ВСЕ проигравшие ушли в auto_trash, не оставляем одиночного winner в bucket='series'
        all_losers_auto = all(rec[3] for rec in loser_records)
        winner_issues_pairs = _detect_issues(winner, preset)
        winner_issues = [code for code, _ in winner_issues_pairs]
        if all_losers_auto:
            if winner_issues:
                w_labels = ", ".join(lbl for _, lbl in winner_issues_pairs)
                session_items.append(
                    _make_item_dict(
                        winner,
                        bucket="bad",
                        default_action="trash",
                        reason=w_labels,
                        issues=winner_issues,
                    )
                )
            elif not _is_reliable_date(winner.cache.get("date_source")):
                session_items.append(
                    _make_item_dict(
                        winner,
                        bucket="no_date",
                        default_action="keep",
                        reason="Нет надёжной даты съёмки",
                        issues=["no_date"],
                    )
                )
            else:
                session_items.append(
                    _make_item_dict(
                        winner,
                        bucket="keep",
                        default_action="keep",
                        reason="Лучший в серии (остальные в автоудалении)",
                        issues=[],
                    )
                )
        else:
            session_items.append(
                _make_item_dict(
                    winner,
                    bucket="series",
                    default_action="keep",
                    reason="Лучший в серии",
                    group_id=gid,
                    issues=winner_issues,
                )
            )
        handled.add(str(winner.path))

        for loser, loser_reason, loser_issues, unambiguous in loser_records:
            bucket = "auto_trash" if unambiguous else "series"
            session_items.append(
                _make_item_dict(
                    loser,
                    bucket=bucket,
                    default_action="trash",
                    reason=loser_reason,
                    group_id=None if all_losers_auto else gid,
                    issues=loser_issues,
                )
            )
            handled.add(str(loser.path))

    # 4e. Одиночный брак / скриншоты / короткие видео
    emit(4, "Поиск смазанных, тёмных кадров и скриншотов", 4, 5, "")
    remaining = [e for e in entries if not e.is_companion and str(e.path) not in handled]
    for e in remaining:
        issues_pairs = _detect_issues(e, preset)
        if issues_pairs:
            codes = [c for c, _ in issues_pairs]
            labels = ", ".join(lbl for _, lbl in issues_pairs)
            session_items.append(
                _make_item_dict(
                    e,
                    bucket="bad",
                    default_action="trash",
                    reason=labels,
                    issues=codes,
                )
            )
            handled.add(str(e.path))

    # 4f. Без надёжной даты и чистые фото/видео в архив
    for e in entries:
        if e.is_companion or str(e.path) in handled:
            continue
        ds = e.cache.get("date_source")
        if not _is_reliable_date(ds):
            session_items.append(
                _make_item_dict(
                    e,
                    bucket="no_date",
                    default_action="keep",
                    reason="Нет надёжной даты съёмки",
                    issues=["no_date"],
                )
            )
        else:
            session_items.append(
                _make_item_dict(
                    e,
                    bucket="keep",
                    default_action="keep",
                    reason="Готово к переносу в архив",
                    issues=[],
                )
            )
        handled.add(str(e.path))

    # Companion-файлы (RAW / Live Photo motion) следуют за своим primary при Apply;
    # в session_items их не дублируем отдельными карточками, чтобы не путать пользователя.
    emit(4, "Группировка завершена", 1, 1, "")

    # === Этап 5: Сохранение сессии и подбор групп склейки видео ===
    emit(5, "Подбор групп склейки видео (1 час, одна тема)", 0, 1, "")
    session_id = (
        datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]
    )
    created_at = datetime.now(timezone.utc).isoformat()
    db.save_session(session_id, created_at, {}, session_items, status="ready")

    saved_items, _ = db.list_session_items(session_id)
    keep_videos: list[dict[str, Any]] = []
    cache_by_path = {str(e.path): e.cache for e in entries}
    for it in saved_items:
        if it["is_video"] and it["effective_action"] == "keep":
            fc = cache_by_path.get(it["path"]) or {}
            merged = dict(it)
            merged["video_orientation"] = fc.get("video_orientation")
            merged["video_first_sig"] = fc.get("video_first_sig")
            merged["video_last_sig"] = fc.get("video_last_sig")
            keep_videos.append(merged)
    suggested_concat = suggest_concat_groups(keep_videos)
    if suggested_concat:
        db.save_concat_groups(session_id, suggested_concat)

    summary = db.compute_session_summary(session_id)
    emit(5, "Готово", 1, 1, "")
    return {"session_id": session_id, "created_at": created_at, "summary": summary}

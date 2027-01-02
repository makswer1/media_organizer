"""Безопасное применение плана (пары, коллизии, cross-device), Undo и очистка корзины."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import shutil
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..config import AppConfig
from .archive import EventFolder, scan_archive_folders
from .dates import is_media_file
from .db import StateDB
from .paths import (
    build_month_rel_folder,
    format_archive_filename,
    is_path_within,
    long_path,
    plural_ru,
    sanitize_component,
)
from .video_concat import concat_videos

log = logging.getLogger(__name__)

ExecProgressCB = Callable[[int, int, str], None]
SubProgressCB = Callable[[float | None, str], None]
_COPY_CHUNK = 4 * 1024 * 1024  # 4 МБ


@dataclass
class PlannedOp:
    op_id: str
    op_type: str  # "move" | "trash"
    src: Path
    dst: Path
    size: int


@dataclass
class PlannedConcat:
    group_id: str
    clips: list[tuple[Path, Path, int]]  # (src, source_root, size)
    first_dt: datetime
    dst: Path
    trash_dsts: list[Path]
    duration_sec: float


def _op_id(op_type: str, src: Path, dst: Path) -> str:
    return hashlib.sha1(f"{op_type}|{src}|{dst}".encode()).hexdigest()[:16]


def _resolve_collision(dst: Path, reserved: set[str]) -> Path:
    key = str(dst).lower()
    if key not in reserved and not Path(long_path(dst)).exists():
        reserved.add(key)
        return dst
    stem = dst.stem
    suffix = dst.suffix
    parent = dst.parent
    for i in range(1, 10000):
        cand = parent / f"{stem}_{i}{suffix}"
        ckey = str(cand).lower()
        if ckey not in reserved and not Path(long_path(cand)).exists():
            reserved.add(ckey)
            return cand
    raise RuntimeError(f"Не удалось подобрать свободное имя для {dst}")


def _effective_dt(item: dict[str, Any], tz: ZoneInfo) -> datetime:
    override = item.get("user_date_override")
    orig_iso = item.get("date_iso")
    orig_dt: datetime | None = None
    if orig_iso:
        try:
            orig_dt = datetime.fromisoformat(orig_iso)
            if orig_dt.tzinfo is None:
                orig_dt = orig_dt.replace(tzinfo=tz)
            # Сохраняем оригинальный часовой пояс съёмки из EXIF/QuickTime (не переводим в домашний tz)
        except ValueError:
            orig_dt = None

    if override:
        try:
            ov = datetime.strptime(override, "%Y-%m-%d")
            h = orig_dt.hour if orig_dt and item.get("date_source") != "mtime" else 12
            m = orig_dt.minute if orig_dt and item.get("date_source") != "mtime" else 0
            tz_use = orig_dt.tzinfo if orig_dt and orig_dt.tzinfo is not None else tz
            return datetime(ov.year, ov.month, ov.day, h, m, tzinfo=tz_use)
        except ValueError:
            pass

    if orig_dt is not None:
        return orig_dt

    try:
        return datetime.fromtimestamp(Path(item["path"]).stat().st_mtime, tz=timezone.utc).astimezone(tz)
    except OSError:
        return datetime.now(tz)


def _companion_suffix(primary: Path, companion: Path) -> str:
    p_ext = primary.suffix.lower()
    c_ext = companion.suffix.lower()
    if p_ext in {".heic", ".heif"} and c_ext in {".mov", ".mp4"}:
        return "_motion"
    return ""


def _parse_paired_paths(raw: Any) -> list[Path]:
    """Разбирает paired_with: поддерживает JSON-список путей и одиночную строку."""
    if not raw:
        return []
    s = str(raw).strip()
    if not s:
        return []
    if s.startswith("["):
        try:
            arr = json.loads(s)
            if isinstance(arr, list):
                return [Path(str(x)) for x in arr if x]
        except json.JSONDecodeError:
            pass
    return [Path(s)]


def _safe_move(
    src: Path,
    dst: Path,
    *,
    sub_cb: SubProgressCB | None = None,
    cancel_event: threading.Event | None = None,
) -> None:
    """Атомарное перемещение; при EXDEV/разных дисках — copy в .mo2part + fsync + SHA-256 + replace + unlink."""
    src_lp = long_path(src)
    dst_lp = long_path(dst)
    part_path = dst.with_name(f".{dst.name}.mo2part")
    part_lp = long_path(part_path)
    Path(long_path(dst.parent)).mkdir(parents=True, exist_ok=True)
    try:
        Path(src_lp).replace(dst_lp)
        return
    except OSError as exc:
        if exc.errno not in (errno.EXDEV, 17, 18) and "different disk" not in str(exc).lower():
            raise
    # Cross-device fallback: write strictly to .mo2part, fsync, verify SHA-256, atomically replace.
    total_size = max(1, Path(src_lp).stat().st_size)
    mb_total = total_size / (1024 * 1024)
    h_src = hashlib.sha256()
    copied = 0
    t0 = time.monotonic()
    last_emit = 0.0

    try:
        with Path(src_lp).open("rb") as f_in, Path(part_lp).open("wb") as f_out:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("Операция отменена пользователем")
                chunk = f_in.read(_COPY_CHUNK)
                if not chunk:
                    break
                f_out.write(chunk)
                h_src.update(chunk)
                copied += len(chunk)
                now = time.monotonic()
                if sub_cb and (copied >= total_size or now - last_emit >= 0.25):
                    last_emit = now
                    elapsed = max(0.05, now - t0)
                    speed = (copied / (1024 * 1024)) / elapsed
                    pct = min(100.0, (copied / total_size) * 100.0)
                    sub_cb(
                        pct,
                        f"Копирование {copied / (1024 * 1024):.0f} / {mb_total:.0f} МБ ({speed:.1f} МБ/с)",
                    )
            f_out.flush()
            os.fsync(f_out.fileno())

        with contextlib.suppress(OSError):
            shutil.copystat(src_lp, part_lp)

        h_dst = hashlib.sha256()
        verified = 0
        last_emit = 0.0
        with Path(part_lp).open("rb") as f_ver:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("Операция отменена пользователем")
                chunk = f_ver.read(_COPY_CHUNK)
                if not chunk:
                    break
                h_dst.update(chunk)
                verified += len(chunk)
                now = time.monotonic()
                if sub_cb and (verified >= total_size or now - last_emit >= 0.25):
                    last_emit = now
                    pct = min(100.0, (verified / total_size) * 100.0)
                    sub_cb(pct, f"Проверка SHA-256 {verified / (1024 * 1024):.0f} / {mb_total:.0f} МБ")

        if h_src.hexdigest() != h_dst.hexdigest():
            raise RuntimeError(f"Ошибка проверки SHA-256 при переносе {src} -> {dst}")

        Path(part_lp).replace(dst_lp)
    except BaseException:
        with contextlib.suppress(OSError):
            Path(part_lp).unlink()
        raise
    Path(src_lp).unlink()


def _combine_event_and_suffix(event_name: str | None, extra: str) -> str | None:
    base = (event_name or "").strip()
    ext = extra.strip()
    if not ext:
        return base or None
    if not base:
        return ext
    if ext[0] in "([-—–,./":
        return f"{base} {ext}"
    return f"{base}, {ext}"


def _match_file_suffix(rules: list[dict[str, Any]], *, nnn: int, dt: datetime) -> str:
    """Возвращает объединённый суффикс для файла по правилам диапазонов NNN или дат."""
    if not rules:
        return ""
    d_str = dt.strftime("%Y-%m-%d")
    matched: list[str] = []
    seen: set[str] = set()
    for r in rules:
        if not isinstance(r, dict) or not r.get("enabled", True):
            continue
        txt = str(r.get("text") or "").strip()
        if not txt or txt in seen:
            continue
        mode = str(r.get("mode") or "nnn")
        hit = False
        if mode == "nnn":
            raw_from = r.get("from_nnn")
            raw_to = r.get("to_nnn")
            from_n = int(raw_from) if raw_from not in (None, "") else 1
            to_n = int(raw_to) if raw_to not in (None, "") else None
            hit = nnn >= from_n and (to_n is None or nnn <= to_n)
        elif mode == "date":
            from_d = str(r.get("from_date") or "").strip()
            to_d = str(r.get("to_date") or "").strip()
            hit = (not from_d or d_str >= from_d) and (not to_d or d_str <= to_d)
        if hit:
            matched.append(txt)
            seen.add(txt)
    return ", ".join(matched)


def concat_review(groups: list[dict[str, Any]], tz: ZoneInfo) -> tuple[str, list[str]]:
    """Подтверждение привязано к составу, датам и порядку клипов разных дней."""
    warnings = []
    selection = []
    for number, group in enumerate(groups, 1):
        if not group["approved"]:
            continue
        clips = [
            (c["item_id"], _effective_dt(c, tz).strftime("%d.%m.%Y"))
            for c in group["clips"] if c["included"]
        ]
        days = Counter(day for _, day in clips)
        if len(days) > 1:
            selection.append((group["group_id"], clips))
            counts = ", ".join(f"{day} × {count}" for day, count in days.items())
            unit = plural_ru(len(clips), ("клип", "клипа", "клипов"))
            warnings.append(f"Группа #{number} ({len(clips)} {unit}) — {counts}")
    token = hashlib.sha256(json.dumps(selection).encode()).hexdigest() if selection else ""
    return token, warnings


def build_apply_plan(
    session_id: str,
    cfg: AppConfig,
    db: StateDB,
    run_id: str,
    *,
    confirmed_concat: str | None = None,
) -> tuple[list[PlannedOp], list[PlannedConcat], Path]:
    """Строит детерминированный план перемещений, парных файлов и склеек видео."""
    tz = ZoneInfo(cfg.timezone)
    items, _ = db.list_session_items(session_id)
    month_targets = db.get_month_targets(session_id)
    events_by_month = scan_archive_folders(cfg.archive_root)
    concat_groups = db.list_concat_groups(session_id)
    if confirmed_concat is not None:
        token, warnings = concat_review(concat_groups, tz)
        if token and token != confirmed_concat:
            raise ValueError("Проверьте склейки за разные дни. " + ". ".join(warnings))

    trash_dir = cfg.trash_root / run_id
    reserved: set[str] = set()
    ops: list[PlannedOp] = []
    concats: list[PlannedConcat] = []

    approved_groups: list[dict[str, Any]] = []
    concat_item_ids: set[int] = set()
    for g in concat_groups:
        inc = [c for c in g["clips"] if c["included"]]
        if g["approved"] and len(inc) >= 2:
            approved_groups.append({**g, "inc_clips": inc})
            for c in inc:
                concat_item_ids.add(int(c["item_id"]))

    # Индексируем существующие папки по абсолютному пути
    folder_by_path: dict[str, EventFolder] = {}
    for elist in events_by_month.values():
        for ef in elist:
            folder_by_path[str(ef.folder).lower()] = ef

    # Счётчики NNN по целевой папке
    next_nnn_map: dict[str, tuple[int, int]] = {}

    def alloc_nnn(target_dir: Path, known: EventFolder | None) -> tuple[int, int]:
        key = str(target_dir).lower()
        if key not in next_nnn_map:
            if known is not None:
                next_nnn_map[key] = (known.max_nnn, known.nnn_width)
            else:
                next_nnn_map[key] = (0, 3)
        cur, width = next_nnn_map[key]
        nxt = cur + 1
        if nxt >= 10**width:
            width += 1
        next_nnn_map[key] = (nxt, width)
        return nxt, width

    def resolve_target(dt: datetime) -> tuple[Path, EventFolder | None, str | None]:
        month_key = f"{dt.year:04d}-{dt.month:02d}"
        mt = month_targets.get(month_key) or {}
        chosen_folder_str = mt.get("target_folder")
        chosen_event_name = mt.get("event_name")

        if chosen_folder_str:
            chosen_path = Path(chosen_folder_str)
            if is_path_within(chosen_path, [cfg.archive_root]):
                known = folder_by_path.get(str(chosen_path).lower())
                ev = known.name if known is not None else (chosen_event_name or None)
                return chosen_path, known, ev
            log.warning("target_folder вне archive_root проигнорирован: %s", chosen_folder_str)
        existing_list = events_by_month.get((dt.year, dt.month), [])
        if chosen_event_name:
            rel = build_month_rel_folder(dt.year, dt.month, chosen_event_name)
            td = cfg.archive_root / rel
            return td, folder_by_path.get(str(td).lower()), chosen_event_name
        if len(existing_list) == 1 and not existing_list[0].name:
            ef = existing_list[0]
            return ef.folder, ef, None
        rel = build_month_rel_folder(dt.year, dt.month, None)
        td = cfg.archive_root / rel
        return td, folder_by_path.get(str(td).lower()), None

    timeline: list[tuple[datetime, str, str, dict[str, Any]]] = []
    trash_items: list[dict[str, Any]] = []

    for it in items:
        if int(it["item_id"]) in concat_item_ids:
            continue
        eff = it["effective_action"]
        if eff == "keep":
            timeline.append((_effective_dt(it, tz), Path(it["path"]).name.lower(), "item", it))
        elif eff == "trash":
            trash_items.append(it)

    for g in approved_groups:
        first_clip = g["inc_clips"][0]
        first_dt = _effective_dt(first_clip, tz)
        timeline.append((first_dt, Path(first_clip["path"]).name.lower(), "concat", g))

    timeline.sort(key=lambda t: (t[0], t[1]))

    for dt, _sort_name, kind, payload in timeline:
        target_dir, known_ef, event_name = resolve_target(dt)
        nnn, width = alloc_nnn(target_dir, known_ef)
        month_key = f"{dt.year:04d}-{dt.month:02d}"
        rules = (month_targets.get(month_key) or {}).get("file_suffix_rules") or []
        range_sfx = _match_file_suffix(rules, nnn=nnn, dt=dt)
        file_event_name = _combine_event_and_suffix(event_name, range_sfx)

        if kind == "concat":
            inc_clips = payload["inc_clips"]
            g_title = (payload.get("title") or "").strip()
            safe_title = sanitize_component(g_title) if g_title else ""
            suffix = (
                f" {safe_title}"
                if safe_title
                and (not file_event_name or safe_title.casefold() != file_event_name.casefold())
                else ""
            )
            fname = format_archive_filename(
                dt,
                nnn=nnn,
                width=width,
                ext=".mp4",
                event_name=file_event_name,
                suffix=suffix,
            )
            dst = _resolve_collision(target_dir / fname, reserved)
            clip_entries: list[tuple[Path, Path, int]] = []
            trash_dsts: list[Path] = []
            for c in inc_clips:
                c_src = Path(c["path"])
                c_root = Path(c["source_root"])
                try:
                    c_rel = c_src.relative_to(c_root)
                except ValueError:
                    c_rel = Path(c_src.name)
                qdst = _resolve_collision(trash_dir / c_rel, reserved)
                clip_entries.append((c_src, c_root, int(c["size"] or 0)))
                trash_dsts.append(qdst)
            concats.append(
                PlannedConcat(
                    group_id=str(payload["group_id"]),
                    clips=clip_entries,
                    first_dt=dt,
                    dst=dst,
                    trash_dsts=trash_dsts,
                    duration_sec=sum(float(c.get("duration_sec") or 0) for c in inc_clips),
                )
            )
            continue

        it = payload
        src = Path(it["path"])
        fname = format_archive_filename(
            dt, nnn=nnn, width=width, ext=src.suffix.lower(), event_name=file_event_name
        )
        dst = _resolve_collision(target_dir / fname, reserved)
        ops.append(PlannedOp(_op_id("move", src, dst), "move", src, dst, int(it["size"] or 0)))

        # Парные файлы (RAW / Live Photo) получают ТОТ ЖЕ NNN и едут в ту же папку!
        for comp in _parse_paired_paths(it.get("paired_with")):
            if comp.is_file():
                sfx = _companion_suffix(src, comp)
                comp_name = format_archive_filename(
                    dt,
                    nnn=nnn,
                    width=width,
                    ext=comp.suffix.lower(),
                    event_name=file_event_name,
                    suffix=sfx,
                )
                comp_dst = _resolve_collision(target_dir / comp_name, reserved)
                try:
                    comp_sz = comp.stat().st_size
                except OSError:
                    comp_sz = 0
                ops.append(
                    PlannedOp(_op_id("move", comp, comp_dst), "move", comp, comp_dst, comp_sz)
                )

    for it in trash_items:
        src = Path(it["path"])
        src_root = Path(it["source_root"])
        try:
            rel = src.relative_to(src_root)
        except ValueError:
            rel = Path(src.name)
        dst = _resolve_collision(trash_dir / rel, reserved)
        ops.append(PlannedOp(_op_id("trash", src, dst), "trash", src, dst, int(it["size"] or 0)))

        for comp in _parse_paired_paths(it.get("paired_with")):
            if comp.is_file():
                try:
                    comp_rel = comp.relative_to(src_root)
                except ValueError:
                    comp_rel = Path(comp.name)
                comp_dst = _resolve_collision(trash_dir / comp_rel, reserved)
                try:
                    comp_sz = comp.stat().st_size
                except OSError:
                    comp_sz = 0
                ops.append(
                    PlannedOp(_op_id("trash", comp, comp_dst), "trash", comp, comp_dst, comp_sz)
                )

    return ops, concats, trash_dir


def apply_session(
    session_id: str,
    cfg: AppConfig,
    db: StateDB,
    *,
    confirmed_concat: str = "",
    plan_cb: Callable[[int, list[float]], None] | None = None,
    cancel_event: threading.Event | None = None,
    progress_cb: ExecProgressCB | None = None,
    sub_cb: SubProgressCB | None = None,
    log_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Выполняет перенос в архив, склейку утверждённых видео и перенос в _Корзина/<run_id>/."""
    run_id = (
        datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        + "_"
        + session_id[-4:]
        + "_"
        + uuid.uuid4().hex[:4]
    )
    if sub_cb:
        sub_cb(None, "Подготовка плана операций...")
    ops, concats, trash_dir = build_apply_plan(
        session_id, cfg, db, run_id, confirmed_concat=confirmed_concat
    )
    created_at = datetime.now(timezone.utc).isoformat()
    db.create_run(run_id, session_id, created_at, str(trash_dir))

    moved_count = 0
    merged_groups = 0
    trashed_count = 0
    trashed_bytes = 0
    failed_count = 0
    manifest_ops: list[dict[str, str]] = []
    total = len(ops) + len(concats)
    if plan_cb:
        plan_cb(len(ops), [pc.duration_sec for pc in concats])

    for idx, op in enumerate(ops, 1):
        if cancel_event and cancel_event.is_set():
            break
        if progress_cb:
            progress_cb(idx - 1, total, op.src.name)
        if sub_cb:
            sub_cb(None, "")
        try:
            if not Path(long_path(op.src)).exists():
                db.record_run_op(
                    run_id, op.op_id, op.op_type, str(op.src), str(op.dst), "failed", "Файл не найден"
                )
                failed_count += 1
                continue
            _safe_move(op.src, op.dst, sub_cb=sub_cb, cancel_event=cancel_event)
            db.record_run_op(run_id, op.op_id, op.op_type, str(op.src), str(op.dst), "done")
            manifest_ops.append({"type": op.op_type, "src": str(op.src), "dst": str(op.dst)})
            if op.op_type == "move":
                moved_count += 1
            else:
                trashed_count += 1
                trashed_bytes += op.size
        except Exception as exc:
            log.error("apply error %s -> %s: %s", op.src, op.dst, exc)
            db.record_run_op(
                run_id, op.op_id, op.op_type, str(op.src), str(op.dst), "failed", str(exc)
            )
            failed_count += 1

    # Выполняем склейку утверждённых групп видео
    for c_num, pc in enumerate(concats, 1):
        c_idx = len(ops) + c_num
        if cancel_event and cancel_event.is_set():
            break
        if progress_cb:
            progress_cb(c_idx - 1, total, f"Склейка видео ({c_num}/{len(concats)}): {pc.dst.name}")
        if log_cb:
            log_cb(f"Склейка видео ({c_num}/{len(concats)}): {len(pc.clips)} клипов -> {pc.dst.name}")
        clip_paths = [c[0] for c in pc.clips]
        if any(not Path(long_path(p)).exists() for p in clip_paths):
            log.error("concat skip %s: не все исходники найдены", pc.group_id)
            failed_count += 1
            continue
        ok = concat_videos(
            clip_paths,
            pc.dst,
            pc.first_dt,
            cancel_event=cancel_event,
            progress_cb=sub_cb,
        )
        if not ok:
            op_m = _op_id("concat_merged", clip_paths[0], pc.dst)
            db.record_run_op(
                run_id, op_m, "concat_merged", str(clip_paths[0]), str(pc.dst), "failed", "ffmpeg failed"
            )
            failed_count += 1
            if log_cb:
                log_cb(f"Ошибка склейки: {pc.dst.name}")
            continue
        op_m = _op_id("concat_merged", clip_paths[0], pc.dst)
        db.record_run_op(run_id, op_m, "concat_merged", str(clip_paths[0]), str(pc.dst), "done")
        manifest_ops.append({"type": "concat_merged", "src": str(clip_paths[0]), "dst": str(pc.dst)})
        moved_count += 1
        merged_groups += 1
        if log_cb:
            log_cb(f"Склейка готова: {pc.dst.name}")
        # Для уже склеенной группы переносим ВСЕ её исходники в корзину без прерывания по cancel_event,
        # чтобы не оставлять полуразобранное состояние.
        for (c_src, _c_root, c_sz), qdst in zip(pc.clips, pc.trash_dsts, strict=True):
            op_t = _op_id("trash", c_src, qdst)
            try:
                _safe_move(c_src, qdst, sub_cb=None, cancel_event=None)
                db.record_run_op(run_id, op_t, "trash", str(c_src), str(qdst), "done")
                manifest_ops.append({"type": "trash", "src": str(c_src), "dst": str(qdst)})
                trashed_count += 1
                trashed_bytes += c_sz
            except Exception as exc:
                log.error("concat trash error %s -> %s: %s", c_src, qdst, exc)
                db.record_run_op(run_id, op_t, "trash", str(c_src), str(qdst), "failed", str(exc))
                failed_count += 1

    if sub_cb:
        sub_cb(None, "")

    if trashed_count > 0:
        try:
            trash_dir.mkdir(parents=True, exist_ok=True)
            (trash_dir / "manifest.json").write_text(
                json.dumps(
                    {"run_id": run_id, "session_id": session_id, "ops": manifest_ops},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except OSError as exc:
            log.warning("Не удалось записать manifest.json: %s", exc)

    was_cancelled = bool(cancel_event and cancel_event.is_set())
    if was_cancelled:
        status = "cancelled"
    elif failed_count > 0:
        status = "partial"
    else:
        status = "applied"
    db.finish_run(run_id, status, moved_count, trashed_count, trashed_bytes)
    if progress_cb and status != "cancelled":
        progress_cb(total, total, "Завершено")
    if status == "applied":
        db.update_session_status(session_id, "applied")
    return {
        "run_id": run_id,
        "status": status,
        "moved": moved_count,
        "merged_groups": merged_groups,
        "trashed": trashed_count,
        "trashed_bytes": trashed_bytes,
        "failed": failed_count,
        "trash_dir": str(trash_dir),
    }


def _cleanup_empty_dirs_up(start_dir: Path, root: Path) -> None:
    """Аккуратно удаляет пустые папки вверх до root (не трогая сам root)."""
    try:
        root_rp = root.resolve()
        cur = start_dir.resolve()
    except OSError:
        return
    while cur != root_rp and root_rp in cur.parents:
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def _cleanup_empty_trash_dir(trash_dir: Path) -> None:
    """После полного Undo удаляет manifest.json и пустые подпапки корзины, если медиафайлов не осталось."""
    if not trash_dir.is_dir():
        return
    has_media = False
    for dirpath, _, filenames in os.walk(long_path(trash_dir)):
        for name in filenames:
            if name.lower() == "manifest.json":
                continue
            if is_media_file(Path(name)) or (Path(dirpath) / name).stat().st_size > 0:
                has_media = True
                break
        if has_media:
            break
    if has_media:
        return
    manifest = trash_dir / "manifest.json"
    with contextlib.suppress(OSError):
        manifest.unlink(missing_ok=True)
    for dirpath, _, _ in os.walk(long_path(trash_dir), topdown=False):
        with contextlib.suppress(OSError):
            Path(dirpath).rmdir()


def undo_run(
    run_id: str,
    db: StateDB,
    *,
    archive_root: Path | None = None,
    cancel_event: threading.Event | None = None,
    progress_cb: ExecProgressCB | None = None,
    sub_cb: SubProgressCB | None = None,
) -> dict[str, int]:
    """Откатывает все успешно выполненные операции run_id (включая склейки и cross-device)."""
    run = db.get_run(run_id)
    if run is None:
        raise ValueError(f"Запуск {run_id} не найден")
    ops = db.list_run_ops(run_id, status="done")
    reverted = 0
    skipped = 0
    failed = 0
    total = len(ops)
    archive_parents_to_clean: set[Path] = set()

    for idx, op in enumerate(ops, 1):
        if cancel_event and cancel_event.is_set():
            break
        src = Path(op["src"])
        dst = Path(op["dst"])
        if progress_cb:
            progress_cb(idx, total, dst.name)
        if sub_cb:
            sub_cb(None, "")
        if op["op_type"] == "concat_merged":
            try:
                dst_lp = Path(long_path(dst))
                if dst_lp.exists():
                    dst_lp.unlink()
                    reverted += 1
                    archive_parents_to_clean.add(dst.parent)
                else:
                    skipped += 1
                db.update_run_op_status(run_id, op["op_id"], "undone")
            except Exception as exc:
                log.error("undo concat error %s: %s", dst, exc)
                failed += 1
            continue
        try:
            if not Path(long_path(dst)).exists():
                skipped += 1
                continue
            if Path(long_path(src)).exists():
                skipped += 1
                continue
            _safe_move(dst, src, sub_cb=sub_cb, cancel_event=cancel_event)
            db.update_run_op_status(run_id, op["op_id"], "undone")
            reverted += 1
            if op["op_type"] == "move":
                archive_parents_to_clean.add(dst.parent)
        except Exception as exc:
            log.error("undo error %s -> %s: %s", dst, src, exc)
            failed += 1

    if sub_cb:
        sub_cb(None, "")
    if failed == 0 and not (cancel_event and cancel_event.is_set()):
        db.update_run_status(run_id, "undone")
        # Возвращаем сессию в статус ready, если у неё не осталось других активных applied-запусков
        sid = str(run["session_id"])
        other_applied = any(
            r["session_id"] == sid and r["run_id"] != run_id and r["status"] == "applied"
            for r in db.list_runs()
        )
        if not other_applied:
            db.update_session_status(sid, "ready")
        if run.get("trash_dir"):
            _cleanup_empty_trash_dir(Path(str(run["trash_dir"])))
        if archive_root is not None:
            for p_dir in archive_parents_to_clean:
                _cleanup_empty_dirs_up(p_dir, archive_root)
    return {"reverted": reverted, "skipped": skipped, "failed": failed}


def dir_size_bytes(path: Path) -> int:
    if not path.is_dir():
        return 0
    total = 0
    for dirpath, _, filenames in os.walk(long_path(path)):
        for name in filenames:
            with contextlib.suppress(OSError):
                total += (Path(dirpath) / name).stat().st_size
    return total


def empty_trash(run_id: str, cfg: AppConfig, db: StateDB) -> dict[str, Any]:
    """Безопасно удаляет ТОЛЬКО папку _Корзина/<run_id> строго внутри trash_root."""
    run = db.get_run(run_id)
    if run is None:
        raise ValueError(f"Запуск {run_id} не найден")
    trash_dir = Path(run["trash_dir"]).resolve()
    trash_root = cfg.trash_root.resolve()
    if trash_dir == trash_root or not is_path_within(trash_dir, [trash_root]):
        raise PermissionError("Отказ: папка корзины вне настроенного trash_root")
    freed = dir_size_bytes(trash_dir)
    if trash_dir.exists():
        shutil.rmtree(long_path(trash_dir))
    db.update_run_status(run_id, "purged")
    return {"run_id": run_id, "freed_bytes": freed, "status": "purged"}

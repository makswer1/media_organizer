"""FastAPI приложение Media Organizer v2: REST API, фоновые задачи, кеш превью и кропов лиц."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import mimetypes
import os
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from ..config import CULL_PRESETS, AppConfig, list_available_timezones, load_config, save_config
from ..core.archive import EventFolder, scan_archive_folders
from ..core.dates import compute_tz_info, is_video_file
from ..core.db import StateDB
from ..core.executor import (
    apply_session,
    build_apply_plan,
    concat_review,
    dir_size_bytes,
    empty_trash,
    undo_run,
)
from ..core.image_io import make_face_crop_bytes, make_preview_image_bytes, make_thumbnail_bytes
from ..core.paths import build_month_rel_folder, is_path_within, plural_ru, sanitize_component
from ..core.pipeline import ScanCancelledError, run_scan_pipeline
from ..core.quality import diagnostic_status

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _extract_hostname(raw_host: str) -> str:
    s = raw_host.strip().lower()
    if s.startswith("["):
        end = s.find("]")
        return s[1:end] if end > 0 else s
    if ":" in s:
        return s.rsplit(":", 1)[0]
    return s


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


@dataclass
class _TaskState:
    lock: threading.Lock = field(default_factory=threading.Lock)
    running: bool = False
    kind: str = ""
    status: str = "idle"  # idle | running | done | cancelled | failed
    stage_idx: int = 0
    stage_total: int = 0
    stage_name: str = ""
    done: int = 0
    total: int = 0
    current: str = ""
    sub_pct: float | None = None
    sub_detail: str = ""
    started_at: float = 0.0
    last_update_at: float = 0.0
    finished_at: float = 0.0
    phase_start: float = 0.0
    move_total: int = 0
    video_lengths: list[float] = field(default_factory=list)
    error: str = ""
    result: dict[str, Any] | None = None
    logs: list[str] = field(default_factory=list)
    cancel_event: threading.Event = field(default_factory=threading.Event)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            now = time.monotonic()
            elapsed_sec = (
                int(max(0.0, now - self.started_at))
                if self.running and self.started_at > 0
                else (
                    int(max(0.0, self.finished_at - self.started_at))
                    if self.finished_at > 0 and self.started_at > 0
                    else 0
                )
            )
            idle_sec = (
                int(max(0.0, now - self.last_update_at))
                if self.running and self.last_update_at > 0
                else 0
            )
            eta_sec: int | None = None
            phase_pct = None
            if self.kind == "apply" and self.running and self.total:
                # Перенос и кодирование имеют несопоставимую скорость.
                weights = self.video_lengths
                if self.done < self.move_total:
                    fraction = self.done / self.move_total
                elif weights:
                    index = self.done - self.move_total
                    processed = sum(weights[:index])
                    if index < len(weights):
                        processed += weights[index] * (self.sub_pct or 0) / 100
                    fraction = processed / sum(weights)
                else:
                    fraction = 1.0
                phase_pct = min(99.9, round(fraction * 100, 1))
                phase_time = now - self.phase_start
                if phase_time >= 5 and 0 < fraction < 1:
                    eta_sec = max(1, round(phase_time * (1 - fraction) / fraction))
            elif self.running and self.total > 0 and self.done > 0:
                elapsed = max(0.1, now - self.started_at)
                rate = self.done / elapsed
                if rate > 0:
                    eta_sec = max(0, int((self.total - self.done) / rate))
            return {
                "running": self.running,
                "kind": self.kind,
                "status": self.status,
                "stage_idx": self.stage_idx,
                "stage_total": self.stage_total,
                "stage_name": self.stage_name,
                "done": self.done,
                "total": self.total,
                "current": self.current,
                "sub_pct": self.sub_pct,
                "sub_detail": self.sub_detail,
                "elapsed_sec": elapsed_sec,
                "idle_sec": idle_sec,
                "eta_sec": eta_sec,
                "phase_pct": phase_pct,
                "move_total": self.move_total,
                "video_total": len(self.video_lengths),
                "error": self.error,
                "result": self.result,
                "logs": self.logs[-80:],
            }

    def start(self, kind: str) -> None:
        with self.lock:
            now = time.monotonic()
            self.running = True
            self.kind = kind
            self.status = "running"
            self.stage_idx = 0
            self.stage_total = 1
            self.stage_name = "Подготовка..."
            self.done = 0
            self.total = 0
            self.current = ""
            self.sub_pct = None
            self.sub_detail = ""
            self.started_at = now
            self.move_total = 0
            self.video_lengths = []
            self.phase_start = now
            self.last_update_at = now
            self.finished_at = 0.0
            self.error = ""
            self.result = None
            self.logs = [f"[{datetime.now().strftime('%H:%M:%S')}] Запуск: {kind}"]
            self.cancel_event = threading.Event()

    def set_apply_plan(self, moves: int, lengths: list[float]) -> None:
        with self.lock:
            self.move_total = moves
            self.video_lengths = [max(1.0, length) for length in lengths]

    def apply_progress(self, done: int, total: int, current: str) -> None:
        video = bool(self.video_lengths) and done >= self.move_total
        stages = 2 if self.move_total and self.video_lengths else 1
        self.update_progress(
            stages if video else 1, stages, "Склейка видео" if video else "Перемещение файлов",
            done, total, current,
        )

    def update_progress(
        self, stage_idx: int, stage_total: int, stage_name: str, done: int, total: int, current: str
    ) -> None:
        with self.lock:
            if stage_name != self.stage_name and stage_name:
                self.phase_start = time.monotonic()
                self.logs.append(
                    f"[{datetime.now().strftime('%H:%M:%S')}] [{stage_idx}/{stage_total}] {stage_name}"
                )
            if self.kind == "apply":
                self.sub_pct = None
                self.sub_detail = ""
            self.stage_idx = stage_idx
            self.stage_total = stage_total
            self.stage_name = stage_name
            self.done = done
            self.total = total
            self.current = current
            self.last_update_at = time.monotonic()

    def update_sub(self, pct: float | None, detail: str) -> None:
        with self.lock:
            self.sub_pct = round(pct, 1) if pct is not None else None
            self.sub_detail = detail
            self.last_update_at = time.monotonic()

    def append_log(self, msg: str) -> None:
        with self.lock:
            self.logs.append(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")
            self.last_update_at = time.monotonic()

    def finish(
        self, status: str, *, result: dict[str, Any] | None = None, error: str = ""
    ) -> None:
        with self.lock:
            self.running = False
            self.status = status
            self.sub_pct = None
            self.sub_detail = ""
            self.finished_at = time.monotonic()
            self.result = result
            self.error = error
            msg = f"Завершено ({status})" if not error else f"Ошибка: {error}"
            self.logs.append(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")


_IGNORED_FOLDER_NAMES = frozenset(
    {
        "dcim",
        "camera",
        "photo",
        "photos",
        "video",
        "videos",
        "img",
        "images",
        "ftp",
        "inbox",
        "new",
        "media",
        "export",
        "downloads",
        "100apple",
        "100andro",
    }
)

_MONTHS_NOMINATIVE_RU = (
    "",
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
)

_MONTHS_GENITIVE_RU = (
    "",
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)


def _is_meaningful_folder_name(name: str) -> bool:
    s = name.strip()
    if len(s) < 2:
        return False
    low = s.lower()
    if low in _IGNORED_FOLDER_NAMES:
        return False
    if s.isdigit():
        return False
    return not (
        len(s) >= 7
        and s[:4].isdigit()
        and s[4] == "-"
        and s[5:7].isdigit()
        and s[7:].strip() == ""
    )


def _normalize_suffix_rules(raw: Any) -> list[dict[str, Any]]:
    """Валидирует и нормализует список правил суффиксов файлов по № или дате."""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        mode = "date" if str(entry.get("mode") or "nnn") == "date" else "nnn"
        raw_from_n = entry.get("from_nnn")
        raw_to_n = entry.get("to_nnn")
        from_nnn: int | None = None
        to_nnn: int | None = None
        if raw_from_n not in (None, ""):
            with contextlib.suppress(TypeError, ValueError):
                from_nnn = max(1, int(raw_from_n))
        if raw_to_n not in (None, ""):
            with contextlib.suppress(TypeError, ValueError):
                to_nnn = max(1, int(raw_to_n))
        from_date = str(entry.get("from_date") or "").strip()[:10]
        to_date = str(entry.get("to_date") or "").strip()[:10]
        text = str(entry.get("text") or "").strip()
        enabled = bool(entry.get("enabled", True))
        out.append(
            {
                "enabled": enabled,
                "mode": mode,
                "from_nnn": from_nnn,
                "to_nnn": to_nnn,
                "from_date": from_date,
                "to_date": to_date,
                "text": text,
            }
        )
    return out


_KIDS_BIRTHDAYS: tuple[tuple[str, date], ...] = (
    ("Жене", date(2012, 8, 3)),
    ("Еве", date(2018, 12, 27)),
)


def _compute_kids_age_suggestion(
    mk: str,
    mitems: list[dict[str, Any]],
    tz: ZoneInfo,
) -> str:
    """Формирует название возраста детей ('Жене 13 лет, Еве 6 лет') по дате съёмки."""
    shot_dates: list[date] = []
    for it in mitems:
        ov = it.get("user_date_override")
        if ov and len(str(ov)) >= 10:
            with contextlib.suppress(ValueError):
                shot_dates.append(date.fromisoformat(str(ov)[:10]))
                continue
        di = it.get("date_iso")
        if di:
            with contextlib.suppress(ValueError):
                dt = datetime.fromisoformat(str(di))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=tz)
                shot_dates.append(dt.date())
    ref_date: date | None = None
    if shot_dates:
        shot_dates.sort()
        ref_date = shot_dates[len(shot_dates) // 2]
    elif "-" in mk and len(mk) == 7:
        with contextlib.suppress(ValueError):
            y, mo = int(mk[:4]), int(mk[5:7])
            if 1 <= mo <= 12:
                ref_date = date(y, mo, 15)
    if ref_date is None:
        return ""

    parts: list[str] = []
    for name, bday in _KIDS_BIRTHDAYS:
        if ref_date < bday:
            continue
        years = ref_date.year - bday.year - ((ref_date.month, ref_date.day) < (bday.month, bday.day))
        if years >= 1:
            parts.append(f"{name} {years} {plural_ru(years, ('год', 'года', 'лет'))}")
        else:
            months = (
                (ref_date.year - bday.year) * 12
                + (ref_date.month - bday.month)
                - (1 if ref_date.day < bday.day else 0)
            )
            months = max(0, months)
            parts.append(f"{name} {months} {plural_ru(months, ('месяц', 'месяца', 'месяцев'))}")
    return ", ".join(parts)


def _suggest_month_name(
    mk: str,
    mitems: list[dict[str, Any]],
    existing_folders: list[dict[str, Any]],
    approved_concats: list[dict[str, Any]],
    tz: ZoneInfo,
) -> tuple[str, str]:
    """Подбирает понятное предложенное название для папки месяца и источник подсказки."""
    folder_counts: Counter[str] = Counter()
    for it in mitems:
        src_root_str = it.get("source_root")
        path_str = it.get("path")
        if not src_root_str or not path_str:
            continue
        try:
            rel_parts = Path(str(path_str)).relative_to(Path(str(src_root_str))).parts[:-1]
        except ValueError:
            continue
        for part in reversed(rel_parts):
            if _is_meaningful_folder_name(part):
                folder_counts[part.strip()] += 1
                break
    if folder_counts:
        top_name = folder_counts.most_common(1)[0][0]
        return sanitize_component(top_name), "из папки источника"

    for g in approved_concats:
        title = str(g.get("title") or "").strip()
        if not title:
            continue
        inc = g.get("inc_clips") or []
        if not inc:
            continue
        first_di = inc[0].get("date_iso")
        g_mk = "unknown"
        if first_di:
            try:
                dt = datetime.fromisoformat(str(first_di))
                g_mk = f"{dt.year:04d}-{dt.month:02d}"
            except ValueError:
                pass
        if g_mk == mk:
            return sanitize_component(title), "из названия склейки"

    for ef in existing_folders:
        ef_name = str(ef.get("name") or "").strip()
        if ef_name:
            return sanitize_component(ef_name), "из архива"

    if "-" in mk and len(mk) == 7:
        try:
            y, mo = int(mk[:4]), int(mk[5:7])
            if 1 <= mo <= 12:
                days: set[int] = set()
                for it in mitems:
                    ov = it.get("user_date_override")
                    if ov and len(str(ov)) >= 10 and str(ov)[:7] == mk:
                        with contextlib.suppress(ValueError):
                            days.add(int(str(ov)[8:10]))
                    elif it.get("date_iso"):
                        with contextlib.suppress(ValueError):
                            dt = datetime.fromisoformat(str(it["date_iso"]))
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=tz)
                            if dt.year == y and dt.month == mo:
                                days.add(dt.day)
                if len(days) == 1:
                    d = next(iter(days))
                    return f"{d} {_MONTHS_GENITIVE_RU[mo]}", "по дате съёмки"
                if 2 <= len(days) <= 5:
                    dmin, dmax = min(days), max(days)
                    if dmax - dmin <= 6:
                        return f"{dmin}-{dmax} {_MONTHS_GENITIVE_RU[mo]}", "по дате съёмки"
                return f"{_MONTHS_NOMINATIVE_RU[mo]} {y}", "по дате съёмки"
        except ValueError:
            pass

    return "Без даты", "по дате съёмки"


def _attach_tz(item: dict[str, Any], tz: ZoneInfo) -> dict[str, Any]:
    explicit_tz = (item.get("tz_offset") or "") if "tz_offset" in item else None
    return {**item, **compute_tz_info(item.get("date_iso"), tz, explicit_tz_offset=explicit_tz)}


def _compute_neighbor_date_hints(items: list[dict[str, Any]], all_items: list[dict[str, Any]]) -> None:
    """Подсказывает ближайшую надёжную дату из той же папки источника для файлов без даты."""
    dated_by_dir: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for it in all_items:
        ds = it.get("date_source") or ""
        di = it.get("date_iso")
        if di and ds and ds != "mtime":
            parent = str(Path(it["path"]).parent).lower()
            dated_by_dir[parent].append((di[:10], Path(it["path"]).name.lower()))
    for parent in dated_by_dir:
        dated_by_dir[parent].sort(key=lambda t: t[1])

    for it in items:
        parent = str(Path(it["path"]).parent).lower()
        neighbors = dated_by_dir.get(parent)
        if not neighbors:
            it["suggested_date"] = None
            continue
        target_name = Path(it["path"]).name.lower()
        # Предпочитаем лексикографически ближайшего предыдущего соседа (последовательная нумерация камеры)
        before = [t for t in neighbors if t[1] <= target_name]
        best = before[-1] if before else neighbors[0]
        it["suggested_date"] = best[0]


def _parse_bbox(raw: str | None) -> tuple[float, float, float, float] | None:
    if not raw:
        return None
    parts = raw.split(",")
    if len(parts) != 4:
        return None
    try:
        vals = [float(x) for x in parts]
    except ValueError:
        return None
    return (vals[0], vals[1], vals[2], vals[3])


def create_app(config_path: Path, *, enable_faces: bool = True) -> FastAPI:
    cfg_path = config_path.resolve()
    app = FastAPI(title="Media Organizer v2")
    task_state = _TaskState()
    db_holder: dict[str, StateDB] = {}
    db_lock = threading.Lock()
    cache_lock = threading.Lock()
    state_ver_holder = {"ver": 0}
    archive_folders_cache: dict[str, Any] = {"root": "", "ts": 0.0, "data": {}}
    preview_cache: dict[str, Any] = {"key": None, "rows": [], "months": [], "counts": {}}

    def _bump_state_ver(*, drop_archive: bool = False) -> None:
        with cache_lock:
            state_ver_holder["ver"] += 1
            preview_cache["key"] = None
            if drop_archive:
                archive_folders_cache["ts"] = 0.0

    def _get_archive_folders_cached(archive_root: Path) -> dict[tuple[int, int], list[EventFolder]]:
        root_key = str(archive_root)
        now = time.monotonic()
        with cache_lock:
            if (
                archive_folders_cache["root"] == root_key
                and now - float(archive_folders_cache["ts"]) < 10.0
            ):
                cached_map: dict[tuple[int, int], list[EventFolder]] = archive_folders_cache["data"]
                return cached_map
        fresh = scan_archive_folders(archive_root)
        with cache_lock:
            archive_folders_cache["root"] = root_key
            archive_folders_cache["ts"] = time.monotonic()
            archive_folders_cache["data"] = fresh
        return fresh

    @app.middleware("http")
    async def _local_security_middleware(request: Request, call_next: Any) -> Response:
        host_hdr = request.headers.get("host", "")
        if host_hdr and _extract_hostname(host_hdr) not in _LOCAL_HOSTS:
            return JSONResponse({"detail": "Недопустимый заголовок Host"}, status_code=403)
        if request.method in ("POST", "PATCH", "DELETE"):
            origin = request.headers.get("origin")
            sec_fetch = request.headers.get("sec-fetch-site")
            if origin:
                parsed_origin = urlparse(origin)
                origin_host = (parsed_origin.hostname or "").lower()
                if origin_host not in _LOCAL_HOSTS:
                    return JSONResponse({"detail": "Запрос с внешнего Origin запрещён"}, status_code=403)
            if sec_fetch and sec_fetch not in ("same-origin", "none"):
                return JSONResponse({"detail": "Межсайтовый запрос запрещён"}, status_code=403)
            if (origin or sec_fetch) and request.headers.get("x-mo2-client") != "1":
                return JSONResponse({"detail": "Отсутствует заголовок X-MO2-Client"}, status_code=403)
        resp: Response = await call_next(request)
        return resp

    def _cfg() -> AppConfig:
        return load_config(cfg_path)

    def _db() -> StateDB:
        cfg = _cfg()
        target = str(cfg.db_path().resolve())
        with db_lock:
            existing = db_holder.get("db")
            if existing is not None and str(existing.path.resolve()) == target:
                return existing
            if existing is not None:
                existing.close()
            new_db = StateDB(cfg.db_path())
            db_holder["db"] = new_db
            return new_db

    def _allowed_roots(cfg: AppConfig) -> list[Path]:
        return [*cfg.sources, cfg.archive_root, cfg.trash_root]

    def _check_media_path(raw: str) -> tuple[Path, AppConfig]:
        cfg = _cfg()
        p = Path(raw)
        if not is_path_within(p, _allowed_roots(cfg)):
            raise HTTPException(403, "Доступ к файлу вне рабочих папок запрещён")
        rp = p.resolve()
        if not rp.is_file():
            raise HTTPException(404, "Файл не найден")
        return rp, cfg

    def _ensure_idle() -> None:
        with task_state.lock:
            if task_state.running:
                raise HTTPException(409, f"Уже выполняется задача: {task_state.kind}")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # --- config ---

    @app.get("/api/config")
    def api_get_config() -> JSONResponse:
        cfg = _cfg()
        diag = diagnostic_status()
        diag_paths = {
            "sources_status": [{"path": str(s), "exists": s.is_dir()} for s in cfg.sources],
            "archive_exists": cfg.archive_root.is_dir(),
        }
        return JSONResponse(
            {
                "config": cfg.model_dump(mode="json", exclude_none=True),
                "presets": {
                    k: {"name": v.name, "label_ru": v.label_ru} for k, v in CULL_PRESETS.items()
                },
                "timezones": list_available_timezones(),
                "diagnostics": {**diag, **diag_paths},
                "config_path": str(cfg_path),
                "data_dir": str(cfg.resolved_data_dir()),
            }
        )

    @app.post("/api/config")
    async def api_save_config(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(400, f"Некорректный JSON: {exc}") from exc
        if not isinstance(body, dict):
            raise HTTPException(400, "Ожидается JSON-объект")
        if isinstance(body.get("sources"), str):
            body["sources"] = [s.strip() for s in body["sources"].splitlines() if s.strip()]
        try:
            cfg = AppConfig.model_validate(body)
        except ValidationError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        save_config(cfg_path, cfg)
        _bump_state_ver(drop_archive=True)
        return JSONResponse({"ok": True, "config": cfg.model_dump(mode="json", exclude_none=True)})

    # --- tasks ---

    @app.get("/api/task")
    def api_task_status() -> JSONResponse:
        return JSONResponse(task_state.snapshot())

    @app.post("/api/task/cancel")
    def api_task_cancel() -> JSONResponse:
        with task_state.lock:
            if not task_state.running:
                return JSONResponse({"ok": True, "message": "Активной задачи нет"})
            task_state.cancel_event.set()
            task_state.logs.append(
                f"[{datetime.now().strftime('%H:%M:%S')}] Запрошена отмена..."
            )
        return JSONResponse({"ok": True})

    @app.post("/api/scan")
    def api_start_scan() -> JSONResponse:
        _ensure_idle()
        cfg = _cfg()
        db = _db()
        task_state.start("scan")
        cancel_ev = task_state.cancel_event

        def worker() -> None:
            try:
                res = run_scan_pipeline(
                    cfg,
                    db,
                    cancel_event=cancel_ev,
                    progress_cb=task_state.update_progress,
                    enable_faces=enable_faces,
                )
                _bump_state_ver(drop_archive=True)
                task_state.finish("done", result=res)
            except ScanCancelledError:
                task_state.finish("cancelled")
            except Exception as exc:
                log.exception("scan failed")
                task_state.finish("failed", error=str(exc))

        threading.Thread(target=worker, daemon=True).start()
        return JSONResponse({"ok": True, "status": "started"})

    # --- sessions & review ---

    @app.get("/api/session/latest")
    def api_latest_session() -> JSONResponse:
        sess = _db().get_latest_session()
        if sess is None:
            return JSONResponse({"session": None})
        return JSONResponse({"session": sess})

    @app.get("/api/session/{sid}/series")
    def api_session_series(
        sid: str,
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
    ) -> JSONResponse:
        db = _db()
        if db.get_session(sid) is None:
            raise HTTPException(404, "Сессия не найдена")
        groups, total = db.list_series_groups(sid, offset=offset, limit=limit)
        tz = ZoneInfo(_cfg().timezone)
        for g in groups:
            g["files"] = [_attach_tz(f, tz) for f in g["files"]]
        return JSONResponse({"groups": groups, "total": total, "offset": offset, "limit": limit})

    @app.get("/api/session/{sid}/items")
    def api_session_items(
        sid: str,
        bucket: str = Query("bad"),
        issue: str | None = Query(None),
        offset: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=500),
    ) -> JSONResponse:
        db = _db()
        if db.get_session(sid) is None:
            raise HTTPException(404, "Сессия не найдена")
        items, total = db.list_session_items(
            sid, bucket=bucket, issue=issue or None, offset=offset, limit=limit
        )
        if bucket == "no_date" and items:
            all_items, _ = db.list_session_items(sid)
            _compute_neighbor_date_hints(items, all_items)
        tz = ZoneInfo(_cfg().timezone)
        items = [_attach_tz(it, tz) for it in items]
        return JSONResponse({"items": items, "total": total, "offset": offset, "limit": limit})

    @app.post("/api/session/{sid}/decisions")
    async def api_save_decisions(sid: str, request: Request) -> JSONResponse:
        db = _db()
        if db.get_session(sid) is None:
            raise HTTPException(404, "Сессия не найдена")
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(400, f"Некорректный JSON: {exc}") from exc
        decisions = body.get("decisions") if isinstance(body, dict) else body
        if not isinstance(decisions, list):
            raise HTTPException(400, "Ожидается список decisions")
        updated = db.update_decisions(sid, decisions)
        _bump_state_ver()
        summary = db.compute_session_summary(sid)
        return JSONResponse({"ok": True, "updated": updated, "summary": summary})

    @app.post("/api/session/{sid}/series/accept-all")
    def api_accept_all_series(sid: str) -> JSONResponse:
        db = _db()
        if db.get_session(sid) is None:
            raise HTTPException(404, "Сессия не найдена")
        updated = db.accept_all_series(sid)
        _bump_state_ver()
        summary = db.compute_session_summary(sid)
        return JSONResponse({"ok": True, "updated": updated, "summary": summary})

    # --- video concat ---

    @app.get("/api/session/{sid}/concat")
    def api_get_concat(sid: str, include_all: bool = Query(False)) -> JSONResponse:
        db = _db()
        if db.get_session(sid) is None:
            raise HTTPException(404, "Сессия не найдена")
        tz = ZoneInfo(_cfg().timezone)
        groups = db.list_concat_groups(sid)
        for g in groups:
            g["clips"] = [_attach_tz(c, tz) for c in g["clips"]]
        assigned_ids: set[int] = {int(c["item_id"]) for g in groups for c in g["clips"]}
        unassigned_videos = [
            _attach_tz(v, tz)
            for v in db.list_unassigned_videos(sid, assigned_ids, include_trashed=include_all)
        ]
        summary = db.compute_session_summary(sid)
        return JSONResponse(
            {"groups": groups, "unassigned_videos": unassigned_videos, "summary": summary}
        )

    @app.post("/api/session/{sid}/concat/groups")
    async def api_create_concat_group(sid: str, request: Request) -> JSONResponse:
        db = _db()
        if db.get_session(sid) is None:
            raise HTTPException(404, "Сессия не найдена")
        body = await request.json()
        item_ids = body.get("item_ids")
        if not isinstance(item_ids, list) or len(item_ids) < 1:
            raise HTTPException(400, "Нужно выбрать минимум 1 видео")
        try:
            group = db.create_manual_concat_group(
                sid, [int(x) for x in item_ids], str(body.get("title") or "")
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        _bump_state_ver()
        return JSONResponse({"ok": True, "group": group, "summary": db.compute_session_summary(sid)})

    @app.patch("/api/session/{sid}/concat/groups/{gid}")
    async def api_update_concat_group(sid: str, gid: str, request: Request) -> JSONResponse:
        db = _db()
        if db.get_session(sid) is None:
            raise HTTPException(404, "Сессия не найдена")
        body = await request.json()
        try:
            group = db.update_concat_group(
                sid,
                gid,
                approved=body.get("approved"),
                title=body.get("title"),
                clips=body.get("clips"),
                add_item_ids=body.get("add_item_ids"),
            )
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        _bump_state_ver()
        return JSONResponse({"ok": True, "group": group, "summary": db.compute_session_summary(sid)})

    @app.delete("/api/session/{sid}/concat/groups/{gid}")
    def api_delete_concat_group(sid: str, gid: str) -> JSONResponse:
        db = _db()
        if db.get_session(sid) is None:
            raise HTTPException(404, "Сессия не найдена")
        db.delete_concat_group(sid, gid)
        _bump_state_ver()
        return JSONResponse({"ok": True, "summary": db.compute_session_summary(sid)})

    @app.post("/api/session/{sid}/concat/groups/{gid}/trash")
    def api_trash_concat_group(sid: str, gid: str) -> JSONResponse:
        db = _db()
        if db.get_session(sid) is None:
            raise HTTPException(404, "Сессия не найдена")
        try:
            trashed = db.trash_concat_group(sid, gid)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        _bump_state_ver()
        return JSONResponse(
            {"ok": True, "trashed": trashed, "summary": db.compute_session_summary(sid)}
        )

    @app.post("/api/session/{sid}/concat/groups/{gid}/clips/{item_id}/trash")
    def api_trash_concat_clip(sid: str, gid: str, item_id: int) -> JSONResponse:
        db = _db()
        if db.get_session(sid) is None:
            raise HTTPException(404, "Сессия не найдена")
        try:
            group_deleted = db.trash_concat_clip(sid, gid, item_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        _bump_state_ver()
        return JSONResponse(
            {
                "ok": True,
                "group_deleted": group_deleted,
                "summary": db.compute_session_summary(sid),
            }
        )

    @app.delete("/api/session/{sid}/concat/groups/{gid}/clips/{item_id}")
    def api_detach_concat_clip(sid: str, gid: str, item_id: int) -> JSONResponse:
        db = _db()
        if db.get_session(sid) is None:
            raise HTTPException(404, "Сессия не найдена")
        try:
            group_deleted = db.remove_concat_clip(sid, gid, item_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        _bump_state_ver()
        return JSONResponse(
            {
                "ok": True,
                "group_deleted": group_deleted,
                "summary": db.compute_session_summary(sid),
            }
        )

    @app.post("/api/session/{sid}/concat/approve-all")
    def api_approve_all_concat(sid: str) -> JSONResponse:
        db = _db()
        if db.get_session(sid) is None:
            raise HTTPException(404, "Сессия не найдена")
        updated = db.approve_all_concat_groups(sid)
        _bump_state_ver()
        return JSONResponse({"ok": True, "updated": updated, "summary": db.compute_session_summary(sid)})

    # --- folders & apply ---

    @app.get("/api/session/{sid}/folders")
    def api_session_folders(sid: str) -> JSONResponse:
        cfg = _cfg()
        db = _db()
        if db.get_session(sid) is None:
            raise HTTPException(404, "Сессия не найдена")
        tz = ZoneInfo(cfg.timezone)
        items, _ = db.list_session_items(sid)
        targets = db.get_month_targets(sid)
        events_by_month = _get_archive_folders_cached(cfg.archive_root)
        concat_groups = db.list_concat_groups(sid)

        approved_concats: list[dict[str, Any]] = []
        concat_item_ids: set[int] = set()
        for g in concat_groups:
            inc = [c for c in g["clips"] if c["included"]]
            if g["approved"] and len(inc) >= 2:
                approved_concats.append({**g, "inc_clips": inc})
                for c in inc:
                    concat_item_ids.add(int(c["item_id"]))

        buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        undated_keep = 0
        for it in items:
            if it["effective_action"] != "keep" or int(it["item_id"]) in concat_item_ids:
                continue
            ov = it.get("user_date_override")
            if ov:
                mk = ov[:7]
            elif it.get("date_iso"):
                try:
                    dt = datetime.fromisoformat(it["date_iso"])
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=tz)
                    mk = f"{dt.year:04d}-{dt.month:02d}"
                except ValueError:
                    mk = "unknown"
            else:
                mk = "unknown"
            if mk == "unknown" or (it.get("bucket") == "no_date" and not ov):
                undated_keep += 1
            buckets[mk].append(it)

        for g in approved_concats:
            first = g["inc_clips"][0]
            if first.get("date_iso"):
                try:
                    dt = datetime.fromisoformat(first["date_iso"])
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=tz)
                    mk = f"{dt.year:04d}-{dt.month:02d}"
                except ValueError:
                    mk = "unknown"
            else:
                mk = "unknown"
            buckets[mk].append(first)

        months: list[dict[str, Any]] = []
        tz_diff_total = 0
        for mk in sorted(buckets.keys()):
            mitems = buckets[mk]
            photos = sum(1 for x in mitems if not x["is_video"])
            videos = sum(1 for x in mitems if x["is_video"])
            tz_offsets_set: set[str] = set()
            tz_diff_count = 0
            for x in mitems:
                exp_tz = (x.get("tz_offset") or "") if "tz_offset" in x else None
                ti = compute_tz_info(x.get("date_iso"), tz, explicit_tz_offset=exp_tz)
                if ti["tz_differs"]:
                    tz_diff_count += 1
                    if ti["tz_offset"]:
                        tz_offsets_set.add(str(ti["tz_offset"]))
            tz_diff_total += tz_diff_count
            existing: list[dict[str, Any]] = []
            preview_rel = mk
            if "-" in mk and len(mk) == 7:
                try:
                    y, mo = int(mk[:4]), int(mk[5:7])
                    existing = [ef.to_dict() for ef in events_by_month.get((y, mo), [])]
                    mt = targets.get(mk) or {}
                    ev_name = mt.get("event_name") or ""
                    if mt.get("target_folder"):
                        try:
                            preview_rel = str(
                                Path(mt["target_folder"]).relative_to(cfg.archive_root)
                            )
                        except ValueError:
                            preview_rel = str(mt["target_folder"])
                    else:
                        preview_rel = str(build_month_rel_folder(y, mo, ev_name or None))
                except ValueError:
                    pass
            mt = targets.get(mk) or {}
            sug_name, sug_src = _suggest_month_name(mk, mitems, existing, approved_concats, tz)
            kids_age_sug = _compute_kids_age_suggestion(mk, mitems, tz)
            # Диапазон дат и стартовый NNN для удобных подсказок в UI суффиксов
            item_dates: list[str] = []
            for x in mitems:
                ov = x.get("user_date_override")
                if ov and len(str(ov)) >= 10:
                    item_dates.append(str(ov)[:10])
                elif x.get("date_iso") and len(str(x["date_iso"])) >= 10:
                    item_dates.append(str(x["date_iso"])[:10])
            min_date = min(item_dates) if item_dates else ""
            max_date = max(item_dates) if item_dates else ""
            sel_folder_str = str(mt.get("target_folder") or "")
            base_max_nnn = 0
            if sel_folder_str:
                for ef in existing:
                    if str(ef["folder"]).lower() == sel_folder_str.lower():
                        base_max_nnn = int(ef.get("max_nnn") or 0)
                        break
            elif len(existing) == 1 and not existing[0].get("name") and not mt.get("event_name"):
                base_max_nnn = int(existing[0].get("max_nnn") or 0)
            start_nnn = base_max_nnn + 1
            end_nnn = base_max_nnn + len(mitems)
            months.append(
                {
                    "month_key": mk,
                    "photos": photos,
                    "videos": videos,
                    "total": len(mitems),
                    "samples": [
                        {
                            "path": x["path"],
                            "is_video": x["is_video"],
                            "duration_sec": x.get("duration_sec"),
                        }
                        for x in mitems[:4]
                    ],
                    "existing_folders": existing,
                    "selected_folder": sel_folder_str,
                    "event_name": mt.get("event_name") or "",
                    "file_suffix_rules": mt.get("file_suffix_rules") or [],
                    "min_date": min_date,
                    "max_date": max_date,
                    "start_nnn": start_nnn,
                    "end_nnn": end_nnn,
                    "preview_rel": preview_rel,
                    "suggested_name": sug_name,
                    "suggested_source": sug_src,
                    "kids_age_suggestion": kids_age_sug,
                    "tz_diff_count": tz_diff_count,
                    "tz_offsets": sorted(tz_offsets_set),
                }
            )

        summary = db.compute_session_summary(sid)
        return JSONResponse(
            {
                "months": months,
                "undated_keep": undated_keep,
                "tz_diff_total": tz_diff_total,
                "home_timezone": cfg.timezone,
                "concat_approved_count": len(approved_concats),
                "concat_clips_approved": len(concat_item_ids),
                "summary": summary,
                "archive_root": str(cfg.archive_root),
                "trash_root": str(cfg.trash_root),
            }
        )

    @app.get("/api/session/{sid}/apply-preview")
    def api_session_apply_preview(
        sid: str,
        scope: str = Query("keep"),
        media: str = Query("all"),
        tz_only: bool = Query(False),
        month: str | None = Query(None),
        q: str | None = Query(None),
        keep_visible_ids: str = Query(""),
        offset: int = Query(0, ge=0),
        limit: int = Query(120, ge=1, le=500),
    ) -> JSONResponse:
        cfg = _cfg()
        db = _db()
        if db.get_session(sid) is None:
            raise HTTPException(404, "Сессия не найдена")
        tz = ZoneInfo(cfg.timezone)
        with cache_lock:
            cur_ver = state_ver_holder["ver"]
            cache_key = (sid, cur_ver, cfg.timezone, str(cfg.archive_root), str(cfg.trash_root))
            hit = preview_cache["key"] == cache_key
            cached_rows: list[dict[str, Any]] = list(preview_cache["rows"]) if hit else []
            cached_months: list[str] = list(preview_cache["months"]) if hit else []
            cached_counts: dict[str, int] = dict(preview_cache["counts"]) if hit else {}

        if not hit:
            ops, concats, _ = build_apply_plan(sid, cfg, db, "PREVIEW")
            all_items, _ = db.list_session_items(sid)
            items_by_path: dict[str, dict[str, Any]] = {}
            items_by_norm: dict[str, dict[str, Any]] = {}
            for it in all_items:
                raw_p = str(it["path"])
                items_by_path[raw_p] = it
                items_by_norm[str(Path(raw_p))] = it

            def _rel_str(dst: Path, root: Path) -> str:
                try:
                    return str(dst.relative_to(root))
                except ValueError:
                    return str(dst)

            def _strip_preview_prefix(rel_p: str) -> str:
                parts = Path(rel_p).parts
                if parts and parts[0] == "PREVIEW":
                    rest = parts[1:]
                    return str(Path(*rest)) if rest else ""
                return rel_p

            def _extract_month_key(it: dict[str, Any] | None, dst_rel: str) -> str:
                if it is not None:
                    ov = it.get("user_date_override")
                    if ov and len(str(ov)) >= 7:
                        return str(ov)[:7]
                    di = it.get("date_iso")
                    if di:
                        try:
                            dt = datetime.fromisoformat(str(di))
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=tz)
                            return f"{dt.year:04d}-{dt.month:02d}"
                        except ValueError:
                            pass
                for part in Path(dst_rel).parts:
                    if len(part) >= 7 and part[4] == "-" and part[:4].isdigit() and part[5:7].isdigit():
                        return part[:7]
                return "unknown"

            rows_built: list[dict[str, Any]] = []
            for op in ops:
                is_keep = op.op_type == "move"
                src_str = str(op.src)
                src_item: dict[str, Any] | None = items_by_norm.get(src_str) or items_by_path.get(src_str)
                dst_rel = _rel_str(op.dst, cfg.archive_root if is_keep else cfg.trash_root)
                if not is_keep:
                    dst_rel = _strip_preview_prefix(dst_rel)
                parent_rel = str(Path(dst_rel).parent) if dst_rel else ""
                dst_folder = (
                    ("Корзина" if not is_keep else "")
                    if parent_rel in ("", ".")
                    else (f"Корзина\\{parent_rel}" if not is_keep else parent_rel)
                )
                mk = _extract_month_key(src_item, dst_rel)
                is_vid = bool(src_item["is_video"]) if src_item is not None else is_video_file(op.src)
                exp_tz = (
                    ((src_item.get("tz_offset") or "") if "tz_offset" in src_item else None)
                    if src_item is not None
                    else ""
                )
                rows_built.append(
                    {
                        "item_id": int(src_item["item_id"]) if src_item is not None else None,
                        "group_id": None,
                        "op_type": op.op_type,
                        "src": src_str,
                        "src_name": op.src.name,
                        "dst": str(op.dst),
                        "dst_name": op.dst.name,
                        "dst_folder": dst_folder,
                        "dst_rel": dst_rel,
                        "size": int(op.size),
                        "is_video": is_vid,
                        "duration_sec": src_item.get("duration_sec") if src_item is not None else None,
                        "is_companion": src_item is None,
                        "issues": src_item.get("issues", []) if src_item is not None else [],
                        "date_iso": src_item.get("date_iso") if src_item is not None else None,
                        "reason": (
                            src_item.get("reason", "")
                            if src_item is not None
                            else "Парный файл (RAW / Live Photo)"
                        ),
                        "month_key": mk,
                        "clip_count": None,
                        "bucket": src_item.get("bucket") if src_item is not None else None,
                        "from_series": bool(src_item is not None and src_item.get("bucket") == "series"),
                        "series_reviewed": bool(
                            src_item is not None
                            and src_item.get("bucket") == "series"
                            and src_item.get("user_action") is not None
                        ),
                        **compute_tz_info(
                            src_item.get("date_iso") if src_item is not None else None,
                            tz,
                            explicit_tz_offset=exp_tz,
                        ),
                    }
                )

            for pc in concats:
                first_src = pc.clips[0][0]
                first_it = items_by_norm.get(str(first_src)) or items_by_path.get(str(first_src))
                dst_rel = _rel_str(pc.dst, cfg.archive_root)
                parent_rel = str(Path(dst_rel).parent)
                dst_folder = "" if parent_rel == "." else parent_rel
                clip_count = len(pc.clips)
                total_dur = 0.0
                for c_src, _c_root, _c_sz in pc.clips:
                    c_it = items_by_norm.get(str(c_src)) or items_by_path.get(str(c_src))
                    if c_it is not None and c_it.get("duration_sec"):
                        total_dur += float(c_it["duration_sec"])
                exp_tz_c = (
                    ((first_it.get("tz_offset") or "") if "tz_offset" in first_it else None)
                    if first_it is not None
                    else ""
                )
                rows_built.append(
                    {
                        "item_id": None,
                        "group_id": pc.group_id,
                        "op_type": "concat",
                        "src": str(first_src),
                        "src_name": f"Склейка {clip_count} клипов ({first_src.name})",
                        "dst": str(pc.dst),
                        "dst_name": pc.dst.name,
                        "dst_folder": dst_folder,
                        "dst_rel": dst_rel,
                        "size": sum(int(c[2]) for c in pc.clips),
                        "is_video": True,
                        "duration_sec": round(total_dur, 2) if total_dur > 0 else None,
                        "is_companion": False,
                        "issues": [],
                        "date_iso": pc.first_dt.isoformat(),
                        "reason": f"Склейка {clip_count} видео по времени 1-го клипа",
                        "month_key": f"{pc.first_dt.year:04d}-{pc.first_dt.month:02d}",
                        "clip_count": clip_count,
                        "bucket": "keep",
                        "from_series": False,
                        "series_reviewed": False,
                        **compute_tz_info(
                            pc.first_dt.isoformat(), tz, explicit_tz_offset=exp_tz_c
                        ),
                    }
                )

            def _preview_sort_key(row: dict[str, Any]) -> tuple[bool, float, str, int, str]:
                epoch = row.get("_sort_epoch")
                if epoch is None:
                    di = row.get("date_iso")
                    if di:
                        with contextlib.suppress(ValueError):
                            dt_s = datetime.fromisoformat(str(di))
                            if dt_s.tzinfo is None:
                                dt_s = dt_s.replace(tzinfo=tz)
                            epoch = dt_s.timestamp()
                return (
                    epoch is None,
                    float(epoch) if epoch is not None else 0.0,
                    str(row.get("src_name") or "").lower(),
                    1 if row.get("is_companion") else 0,
                    str(row.get("src") or "").lower(),
                )

            rows_built.sort(key=_preview_sort_key)

            cached_rows = rows_built
            cached_counts = {
                "all": len(rows_built),
                "keep": sum(1 for r in rows_built if r["op_type"] != "trash"),
                "trash": sum(1 for r in rows_built if r["op_type"] == "trash"),
                "keep_videos": sum(1 for r in rows_built if r["op_type"] != "trash" and r["is_video"]),
                "all_videos": sum(1 for r in rows_built if r["is_video"]),
            }
            cached_months = sorted({str(r["month_key"]) for r in rows_built})
            with cache_lock:
                preview_cache["key"] = cache_key
                preview_cache["rows"] = cached_rows
                preview_cache["months"] = cached_months
                preview_cache["counts"] = cached_counts

        rows = cached_rows
        counts = dict(cached_counts)
        months = cached_months

        visible_id_set: set[int] = set()
        if keep_visible_ids:
            for part in keep_visible_ids.split(","):
                part_s = part.strip()
                if part_s.isdigit():
                    visible_id_set.add(int(part_s))

        if scope == "keep":
            filtered = [
                r
                for r in rows
                if r["op_type"] != "trash"
                or (r.get("item_id") is not None and int(r["item_id"]) in visible_id_set)
            ]
        elif scope == "trash":
            filtered = [r for r in rows if r["op_type"] == "trash"]
        else:
            filtered = rows

        if month:
            filtered = [r for r in filtered if r["month_key"] == month]

        counts["scope_videos"] = sum(1 for r in filtered if r["is_video"])
        counts["scope_photos"] = sum(1 for r in filtered if not r["is_video"])
        counts["scope_tz_diff"] = sum(1 for r in filtered if r.get("tz_differs"))

        if media == "video":
            filtered = [r for r in filtered if r["is_video"]]
        elif media == "photo":
            filtered = [r for r in filtered if not r["is_video"]]

        if tz_only:
            filtered = [r for r in filtered if r.get("tz_differs")]

        query = (q or "").strip().lower()
        if query:
            filtered = [
                r
                for r in filtered
                if query in str(r["src_name"]).lower()
                or query in str(r["dst_name"]).lower()
                or query in str(r["dst_rel"]).lower()
            ]

        total = len(filtered)
        page_items = filtered[offset : offset + limit]
        return JSONResponse(
            {
                "items": page_items,
                "total": total,
                "offset": offset,
                "limit": limit,
                "counts": counts,
                "months": months,
            }
        )

    @app.post("/api/session/{sid}/folders")
    async def api_save_folder_target(sid: str, request: Request) -> JSONResponse:
        cfg = _cfg()
        db = _db()
        if db.get_session(sid) is None:
            raise HTTPException(404, "Сессия не найдена")
        body = await request.json()
        month_key = str(body.get("month_key", "")).strip()
        if not month_key:
            raise HTTPException(400, "month_key обязателен")
        raw_target = body.get("target_folder") or None
        if raw_target and not is_path_within(Path(str(raw_target)), [cfg.archive_root]):
            raise HTTPException(403, "Целевая папка должна находиться внутри archive_root")
        suffix_rules = (
            _normalize_suffix_rules(body.get("file_suffix_rules"))
            if "file_suffix_rules" in body
            else None
        )
        db.set_month_target(
            sid,
            month_key,
            str(raw_target) if raw_target else None,
            body.get("event_name") or None,
            file_suffix_rules=suffix_rules,
        )
        _bump_state_ver()
        return JSONResponse({"ok": True})

    @app.post("/api/session/{sid}/apply")
    def api_apply_session(sid: str, confirmed_concat: str = "") -> JSONResponse:
        _ensure_idle()
        cfg = _cfg()
        db = _db()
        sess = db.get_session(sid)
        if sess is None:
            raise HTTPException(404, "Сессия не найдена")
        if sess.get("status") == "applied":
            raise HTTPException(
                409,
                "Сессия уже применена. Откатите предыдущий запуск или выполните новое сканирование.",
            )
        token, warnings = concat_review(db.list_concat_groups(sid), ZoneInfo(cfg.timezone))
        if token and token != confirmed_concat:
            return JSONResponse(
                {"detail": "Проверьте склейки за разные дни. " + ". ".join(warnings),
                 "concat_token": token},
                status_code=409,
            )
        task_state.start("apply")
        cancel_ev = task_state.cancel_event

        def worker() -> None:
            try:
                res = apply_session(
                    sid,
                    cfg,
                    db,
                    confirmed_concat=confirmed_concat,
                    cancel_event=cancel_ev,
                    plan_cb=task_state.set_apply_plan,
                    progress_cb=task_state.apply_progress,
                    sub_cb=task_state.update_sub,
                    log_cb=task_state.append_log,
                )
                _bump_state_ver(drop_archive=True)
                fin_status = "cancelled" if res.get("status") == "cancelled" else "done"
                task_state.finish(fin_status, result=res)
            except Exception as exc:
                log.exception("apply failed")
                task_state.finish("failed", error=str(exc))

        threading.Thread(target=worker, daemon=True).start()
        return JSONResponse({"ok": True, "status": "started"})

    # --- runs, undo, empty trash ---

    @app.get("/api/runs")
    def api_list_runs() -> JSONResponse:
        cfg = _cfg()
        db = _db()
        runs = db.list_runs()
        ops_by_run = db.list_run_ops_for_runs([str(r["run_id"]) for r in runs])
        for r in runs:
            td = Path(r["trash_dir"])
            exists = td.is_dir()
            r["trash_exists"] = exists
            if r["status"] in ("purged", "undone") and not exists:
                r["live_trash_bytes"] = 0
            else:
                r["live_trash_bytes"] = dir_size_bytes(td) if exists else 0
            ops = ops_by_run.get(str(r["run_id"]), [])
            if not r.get("finished_at") and r["status"] in ("applied", "partial", "cancelled"):
                with contextlib.suppress(OSError):
                    stamp = (td / "manifest.json").stat().st_mtime
                    r["estimated_finish"] = datetime.fromtimestamp(stamp).astimezone().isoformat()
            r["merges"] = [
                {"name": Path(op["dst"]).name, "finished_at": op["finished_at"], "status": op["status"]}
                for op in ops if op["op_type"] == "concat_merged"
            ]
            moved_photos = 0
            moved_videos = 0
            trashed_photos = 0
            trashed_videos = 0
            concat_merged_count = 0
            folder_counts: Counter[str] = Counter()
            for op in ops:
                if op.get("status") == "failed":
                    continue
                op_type = op.get("op_type")
                if op_type in ("move", "concat_merged"):
                    dst_p = Path(str(op.get("dst") or ""))
                    if op_type == "concat_merged":
                        concat_merged_count += 1
                    if is_video_file(dst_p):
                        moved_videos += 1
                    else:
                        moved_photos += 1
                    try:
                        rel_dir = str(dst_p.parent.relative_to(cfg.archive_root))
                    except ValueError:
                        rel_dir = str(dst_p.parent)
                    if rel_dir and rel_dir != ".":
                        folder_counts[rel_dir] += 1
                elif op_type == "trash":
                    src_p = Path(str(op.get("src") or ""))
                    if is_video_file(src_p):
                        trashed_videos += 1
                    else:
                        trashed_photos += 1
            r["moved_photos"] = moved_photos
            r["moved_videos"] = moved_videos
            r["trashed_photos"] = trashed_photos
            r["trashed_videos"] = trashed_videos
            r["concat_merged_count"] = concat_merged_count
            r["target_folders"] = [
                {"folder": fld, "count": cnt}
                for fld, cnt in sorted(folder_counts.items(), key=lambda x: (-x[1], x[0]))
            ]
        return JSONResponse({"runs": runs})

    @app.post("/api/runs/{run_id}/undo")
    def api_undo_run(run_id: str) -> JSONResponse:
        _ensure_idle()
        cfg = _cfg()
        db = _db()
        if db.get_run(run_id) is None:
            raise HTTPException(404, "Запуск не найден")
        task_state.start("undo")
        cancel_ev = task_state.cancel_event

        def worker() -> None:
            try:
                res = undo_run(
                    run_id,
                    db,
                    archive_root=cfg.archive_root,
                    cancel_event=cancel_ev,
                    progress_cb=lambda d, t, cur: task_state.update_progress(
                        1, 1, "Откат файлов", d, t, cur
                    ),
                    sub_cb=task_state.update_sub,
                )
                _bump_state_ver(drop_archive=True)
                task_state.finish("done", result=res)
            except Exception as exc:
                log.exception("undo failed")
                task_state.finish("failed", error=str(exc))

        threading.Thread(target=worker, daemon=True).start()
        return JSONResponse({"ok": True, "status": "started"})

    @app.post("/api/runs/{run_id}/empty-trash")
    def api_empty_trash(run_id: str) -> JSONResponse:
        _ensure_idle()
        cfg = _cfg()
        db = _db()
        try:
            res = empty_trash(run_id, cfg, db)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        _bump_state_ver(drop_archive=True)
        return JSONResponse({"ok": True, **res})

    # --- media endpoints (async threadpool!) ---

    @app.get("/api/thumb")
    async def api_thumb(
        path: str = Query(...),
        is_video: bool = Query(False),
        size: int = Query(480, ge=120, le=1200),
    ) -> Response:
        rp, cfg = _check_media_path(path)
        st = rp.stat()
        key = hashlib.sha1(f"{rp}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()[:20]
        cache_name = f"{key}.jpg" if size == 480 else f"{key}_{size}.jpg"
        cached = cfg.thumbs_dir() / cache_name
        if cached.is_file():
            return FileResponse(cached, media_type="image/jpeg")

        def _build() -> bytes:
            data = make_thumbnail_bytes(rp, max_size=size, is_video=is_video)
            _atomic_write_bytes(cached, data)
            return data

        try:
            data = await asyncio.to_thread(_build)
            return Response(content=data, media_type="image/jpeg")
        except Exception as exc:
            log.debug("thumb error %s: %s", rp, exc)
            raise HTTPException(404, f"Превью недоступно: {exc}") from exc

    @app.get("/api/preview-image")
    async def api_preview_image(
        path: str = Query(...),
        max_size: int = Query(2560, ge=480, le=4096),
    ) -> Response:
        """Отдаёт upright JPEG для полноразмерного просмотра HEIC/TIFF/RAW в сравнении и лайтбоксе."""
        rp, cfg = _check_media_path(path)
        st = rp.stat()
        key = hashlib.sha1(
            f"prev|{rp}|{st.st_size}|{st.st_mtime_ns}|{max_size}".encode()
        ).hexdigest()[:20]
        cached = cfg.thumbs_dir() / f"{key}_p{max_size}.jpg"
        if cached.is_file():
            return FileResponse(cached, media_type="image/jpeg")

        def _build() -> bytes:
            data = make_preview_image_bytes(rp, max_size=max_size)
            _atomic_write_bytes(cached, data)
            return data

        try:
            data = await asyncio.to_thread(_build)
            return Response(content=data, media_type="image/jpeg")
        except Exception as exc:
            log.debug("preview-image error %s: %s", rp, exc)
            raise HTTPException(404, f"Просмотр недоступен: {exc}") from exc

    @app.get("/api/face-crop")
    async def api_face_crop(
        path: str = Query(...),
        bbox: str | None = Query(None),
    ) -> Response:
        rp, cfg = _check_media_path(path)
        st = rp.stat()
        key = hashlib.sha1(
            f"crop|{rp}|{st.st_size}|{st.st_mtime_ns}|{bbox or 'center'}".encode()
        ).hexdigest()[:20]
        cached = cfg.crops_dir() / f"{key}.jpg"
        if cached.is_file():
            return FileResponse(cached, media_type="image/jpeg")

        parsed_bbox = _parse_bbox(bbox)

        def _build() -> bytes:
            data = make_face_crop_bytes(rp, parsed_bbox, size=512)
            _atomic_write_bytes(cached, data)
            return data

        try:
            data = await asyncio.to_thread(_build)
            return Response(content=data, media_type="image/jpeg")
        except Exception as exc:
            log.debug("face-crop error %s: %s", rp, exc)
            raise HTTPException(404, f"Кроп недоступен: {exc}") from exc

    @app.get("/api/media")
    def api_media(path: str = Query(...)) -> FileResponse:
        rp, _ = _check_media_path(path)
        media_type, _ = mimetypes.guess_type(str(rp))
        return FileResponse(rp, media_type=media_type or "application/octet-stream")

    @contextlib.asynccontextmanager
    async def _lifespan(_app: FastAPI):  # type: ignore[no-untyped-def]
        yield
        with db_lock:
            existing = db_holder.pop("db", None)
            if existing is not None:
                existing.close()

    app.router.lifespan_context = _lifespan
    return app

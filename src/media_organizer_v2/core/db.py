"""Локальная SQLite БД (WAL): кеш анализа, сессии, решения, журнал операций."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS file_cache (
    path            TEXT PRIMARY KEY,
    size            INTEGER NOT NULL,
    mtime_ns        INTEGER NOT NULL,
    is_video        INTEGER NOT NULL DEFAULT 0,
    head_tail       TEXT,
    sha256          TEXT,
    phash           TEXT,
    width           INTEGER,
    height          INTEGER,
    duration_sec    REAL,
    date_iso        TEXT,
    date_source     TEXT,
    tz_offset       TEXT,
    camera_make     TEXT,
    camera_model    TEXT,
    sharpness       REAL,
    blur_kind       TEXT,
    exposure        REAL,
    dark_frac       REAL,
    bright_frac     REAL,
    noise           REAL,
    contrast        REAL,
    face_count      INTEGER,
    eyes_closed     INTEGER,
    smile           INTEGER,
    face_sharpness  REAL,
    face_area_ratio REAL,
    face_bbox       TEXT,
    is_broken       INTEGER NOT NULL DEFAULT 0,
    video_codec     TEXT,
    audio_codec     TEXT,
    video_fps       REAL,
    video_orientation TEXT,
    video_rotation  INTEGER,
    video_first_sig TEXT,
    video_last_sig  TEXT,
    meta_ver        INTEGER NOT NULL DEFAULT 0,
    cached_home_tz  TEXT,
    color_sig       TEXT,
    updated_at      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_file_cache_size ON file_cache(size);
CREATE INDEX IF NOT EXISTS idx_file_cache_sha ON file_cache(sha256);

CREATE TABLE IF NOT EXISTS archive_cache (
    path        TEXT PRIMARY KEY,
    size        INTEGER NOT NULL,
    mtime_ns    INTEGER NOT NULL,
    head_tail   TEXT,
    sha256      TEXT,
    updated_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_archive_size ON archive_cache(size);
CREATE INDEX IF NOT EXISTS idx_archive_ht ON archive_cache(head_tail);
CREATE INDEX IF NOT EXISTS idx_archive_sha ON archive_cache(sha256);

CREATE TABLE IF NOT EXISTS sessions (
    session_id   TEXT PRIMARY KEY,
    created_at   TEXT NOT NULL,
    status       TEXT NOT NULL,
    summary_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS session_items (
    item_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id         TEXT NOT NULL,
    path               TEXT NOT NULL,
    source_root        TEXT NOT NULL,
    is_video           INTEGER NOT NULL DEFAULT 0,
    size               INTEGER NOT NULL DEFAULT 0,
    width              INTEGER,
    height             INTEGER,
    duration_sec       REAL,
    date_iso           TEXT,
    date_source        TEXT,
    tz_offset          TEXT,
    date_epoch         REAL,
    bucket             TEXT NOT NULL,
    group_id           TEXT,
    default_action     TEXT NOT NULL,
    user_action        TEXT,
    user_date_override TEXT,
    reason             TEXT NOT NULL DEFAULT '',
    issues_json        TEXT NOT NULL DEFAULT '[]',
    quality_score      REAL NOT NULL DEFAULT 0.0,
    sharpness          REAL,
    blur_kind          TEXT,
    exposure           REAL,
    face_count         INTEGER,
    eyes_closed        INTEGER,
    smile              INTEGER,
    face_sharpness     REAL,
    face_bbox          TEXT,
    paired_with        TEXT,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_items_session ON session_items(session_id);
CREATE INDEX IF NOT EXISTS idx_items_bucket ON session_items(session_id, bucket);
CREATE INDEX IF NOT EXISTS idx_items_group ON session_items(session_id, group_id);

CREATE TABLE IF NOT EXISTS month_targets (
    session_id             TEXT NOT NULL,
    month_key              TEXT NOT NULL,
    target_folder          TEXT,
    event_name             TEXT,
    file_suffix_rules_json TEXT,
    PRIMARY KEY (session_id, month_key),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    status        TEXT NOT NULL,
    moved_count   INTEGER NOT NULL DEFAULT 0,
    trashed_count INTEGER NOT NULL DEFAULT 0,
    trashed_bytes INTEGER NOT NULL DEFAULT 0,
    trash_dir     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS run_ops (
    op_id   TEXT NOT NULL,
    run_id  TEXT NOT NULL,
    op_type TEXT NOT NULL,
    src     TEXT NOT NULL,
    dst     TEXT NOT NULL,
    status  TEXT NOT NULL,
    error   TEXT,
    PRIMARY KEY (run_id, op_id),
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS concat_groups (
    session_id     TEXT NOT NULL,
    group_id       TEXT NOT NULL,
    title          TEXT NOT NULL DEFAULT '',
    approved       INTEGER NOT NULL DEFAULT 0,
    is_manual      INTEGER NOT NULL DEFAULT 0,
    orientation    TEXT NOT NULL DEFAULT 'unknown',
    start_iso      TEXT,
    total_duration REAL NOT NULL DEFAULT 0.0,
    reason         TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (session_id, group_id),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS concat_group_clips (
    session_id TEXT NOT NULL,
    group_id   TEXT NOT NULL,
    item_id    INTEGER NOT NULL,
    position   INTEGER NOT NULL,
    included   INTEGER NOT NULL DEFAULT 1,
    gap_sec    REAL,
    similarity REAL,
    PRIMARY KEY (session_id, group_id, item_id),
    FOREIGN KEY (session_id, group_id) REFERENCES concat_groups(session_id, group_id) ON DELETE CASCADE,
    FOREIGN KEY (item_id) REFERENCES session_items(item_id) ON DELETE CASCADE
);
"""

_VIDEO_CACHE_MIGRATIONS = (
    ("video_codec", "TEXT"),
    ("audio_codec", "TEXT"),
    ("video_fps", "REAL"),
    ("video_orientation", "TEXT"),
    ("video_rotation", "INTEGER"),
    ("video_first_sig", "TEXT"),
    ("video_last_sig", "TEXT"),
    ("tz_offset", "TEXT"),
    ("meta_ver", "INTEGER NOT NULL DEFAULT 0"),
    ("cached_home_tz", "TEXT"),
    ("color_sig", "TEXT"),
)

_SESSION_ITEMS_MIGRATIONS = (
    ("tz_offset", "TEXT"),
    ("date_epoch", "REAL"),
)

_MONTH_TARGETS_MIGRATIONS = (
    ("file_suffix_rules_json", "TEXT"),
)


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)


class StateDB:
    """Потокобезопасное хранилище состояния на локальном SSD."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.execute("PRAGMA busy_timeout=15000")
            self.conn.executescript(_SCHEMA)
            self._migrate()
            self.conn.commit()

    def _migrate(self) -> None:
        for table in ("runs", "run_ops"):
            columns = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if "finished_at" not in columns:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN finished_at TEXT")
        existing = {
            r["name"] for r in self.conn.execute("PRAGMA table_info(file_cache)").fetchall()
        }
        for col, sql_type in _VIDEO_CACHE_MIGRATIONS:
            if col not in existing:
                self.conn.execute(f"ALTER TABLE file_cache ADD COLUMN {col} {sql_type}")
        existing_si = {
            r["name"] for r in self.conn.execute("PRAGMA table_info(session_items)").fetchall()
        }
        for col, sql_type in _SESSION_ITEMS_MIGRATIONS:
            if col not in existing_si:
                self.conn.execute(f"ALTER TABLE session_items ADD COLUMN {col} {sql_type}")
        existing_mt = {
            r["name"] for r in self.conn.execute("PRAGMA table_info(month_targets)").fetchall()
        }
        for col, sql_type in _MONTH_TARGETS_MIGRATIONS:
            if col not in existing_mt:
                self.conn.execute(f"ALTER TABLE month_targets ADD COLUMN {col} {sql_type}")

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # --- file_cache ---

    def get_file_cache(self, path: str, size: int, mtime_ns: int) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM file_cache WHERE path=? AND size=? AND mtime_ns=?",
                (path, size, mtime_ns),
            ).fetchone()
        return _row_to_dict(row)

    def upsert_file_cache_batch(self, rows: Iterable[dict[str, Any]]) -> None:
        now = time.time()
        params = [
            (
                r["path"],
                int(r["size"]),
                int(r["mtime_ns"]),
                int(bool(r.get("is_video", False))),
                r.get("head_tail"),
                r.get("sha256"),
                r.get("phash"),
                r.get("width"),
                r.get("height"),
                r.get("duration_sec"),
                r.get("date_iso"),
                r.get("date_source"),
                r.get("tz_offset"),
                r.get("camera_make"),
                r.get("camera_model"),
                r.get("sharpness"),
                r.get("blur_kind"),
                r.get("exposure"),
                r.get("dark_frac"),
                r.get("bright_frac"),
                r.get("noise"),
                r.get("contrast"),
                r.get("face_count"),
                None if r.get("eyes_closed") is None else int(bool(r["eyes_closed"])),
                None if r.get("smile") is None else int(bool(r["smile"])),
                r.get("face_sharpness"),
                r.get("face_area_ratio"),
                r.get("face_bbox"),
                int(bool(r.get("is_broken", False))),
                r.get("video_codec"),
                r.get("audio_codec"),
                r.get("video_fps"),
                r.get("video_orientation"),
                r.get("video_rotation"),
                r.get("video_first_sig"),
                r.get("video_last_sig"),
                int(r.get("meta_ver") or 0),
                r.get("cached_home_tz"),
                r.get("color_sig"),
                now,
            )
            for r in rows
        ]
        if not params:
            return
        with self._lock:
            self.conn.executemany(
                """
                INSERT INTO file_cache (
                    path, size, mtime_ns, is_video, head_tail, sha256, phash,
                    width, height, duration_sec, date_iso, date_source, tz_offset,
                    camera_make, camera_model, sharpness, blur_kind, exposure,
                    dark_frac, bright_frac, noise, contrast, face_count,
                    eyes_closed, smile, face_sharpness, face_area_ratio,
                    face_bbox, is_broken, video_codec, audio_codec, video_fps,
                    video_orientation, video_rotation, video_first_sig, video_last_sig,
                    meta_ver, cached_home_tz, color_sig, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(path) DO UPDATE SET
                    size=excluded.size,
                    mtime_ns=excluded.mtime_ns,
                    is_video=excluded.is_video,
                    head_tail=excluded.head_tail,
                    sha256=excluded.sha256,
                    phash=excluded.phash,
                    width=excluded.width,
                    height=excluded.height,
                    duration_sec=excluded.duration_sec,
                    date_iso=excluded.date_iso,
                    date_source=excluded.date_source,
                    tz_offset=excluded.tz_offset,
                    camera_make=excluded.camera_make,
                    camera_model=excluded.camera_model,
                    sharpness=excluded.sharpness,
                    blur_kind=excluded.blur_kind,
                    exposure=excluded.exposure,
                    dark_frac=excluded.dark_frac,
                    bright_frac=excluded.bright_frac,
                    noise=excluded.noise,
                    contrast=excluded.contrast,
                    face_count=excluded.face_count,
                    eyes_closed=excluded.eyes_closed,
                    smile=excluded.smile,
                    face_sharpness=excluded.face_sharpness,
                    face_area_ratio=excluded.face_area_ratio,
                    face_bbox=excluded.face_bbox,
                    is_broken=excluded.is_broken,
                    video_codec=excluded.video_codec,
                    audio_codec=excluded.audio_codec,
                    video_fps=excluded.video_fps,
                    video_orientation=excluded.video_orientation,
                    video_rotation=excluded.video_rotation,
                    video_first_sig=excluded.video_first_sig,
                    video_last_sig=excluded.video_last_sig,
                    meta_ver=excluded.meta_ver,
                    cached_home_tz=excluded.cached_home_tz,
                    color_sig=excluded.color_sig,
                    updated_at=excluded.updated_at
                """,
                params,
            )
            self.conn.commit()

    # --- archive_cache ---

    def get_archive_cache(self, path: str, size: int, mtime_ns: int) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM archive_cache WHERE path=? AND size=? AND mtime_ns=?",
                (path, size, mtime_ns),
            ).fetchone()
        return _row_to_dict(row)

    def upsert_archive_cache_batch(self, rows: Iterable[dict[str, Any]]) -> None:
        now = time.time()
        params = [
            (
                r["path"],
                int(r["size"]),
                int(r["mtime_ns"]),
                r.get("head_tail"),
                r.get("sha256"),
                now,
            )
            for r in rows
        ]
        if not params:
            return
        with self._lock:
            self.conn.executemany(
                """
                INSERT INTO archive_cache (path, size, mtime_ns, head_tail, sha256, updated_at)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(path) DO UPDATE SET
                    size=excluded.size,
                    mtime_ns=excluded.mtime_ns,
                    head_tail=excluded.head_tail,
                    sha256=excluded.sha256,
                    updated_at=excluded.updated_at
                """,
                params,
            )
            self.conn.commit()

    def prune_archive_cache(self, valid_paths: set[str]) -> None:
        with self._lock:
            existing = [r["path"] for r in self.conn.execute("SELECT path FROM archive_cache")]
            to_del = [(p,) for p in existing if p not in valid_paths]
            if to_del:
                self.conn.executemany("DELETE FROM archive_cache WHERE path=?", to_del)
                self.conn.commit()

    # --- sessions ---

    def save_session(
        self,
        session_id: str,
        created_at: str,
        summary: dict[str, Any],
        items: list[dict[str, Any]],
        *,
        status: str = "ready",
    ) -> None:
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO sessions (session_id, created_at, status, summary_json)
                VALUES (?,?,?,?)
                ON CONFLICT(session_id) DO UPDATE SET
                    status=excluded.status,
                    summary_json=excluded.summary_json
                """,
                (session_id, created_at, status, json.dumps(summary, ensure_ascii=False)),
            )
            self.conn.execute("DELETE FROM session_items WHERE session_id=?", (session_id,))
            self.conn.executemany(
                """
                INSERT INTO session_items (
                    session_id, path, source_root, is_video, size, width, height,
                    duration_sec, date_iso, date_source, tz_offset, date_epoch,
                    bucket, group_id,
                    default_action, user_action, user_date_override, reason,
                    issues_json, quality_score, sharpness, blur_kind, exposure,
                    face_count, eyes_closed, smile, face_sharpness, face_bbox,
                    paired_with
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                [
                    (
                        session_id,
                        it["path"],
                        it["source_root"],
                        int(bool(it.get("is_video", False))),
                        int(it.get("size", 0)),
                        it.get("width"),
                        it.get("height"),
                        it.get("duration_sec"),
                        it.get("date_iso"),
                        it.get("date_source"),
                        it.get("tz_offset"),
                        it.get("date_epoch"),
                        it["bucket"],
                        it.get("group_id"),
                        it["default_action"],
                        it.get("user_action"),
                        it.get("user_date_override"),
                        it.get("reason", ""),
                        json.dumps(it.get("issues", []), ensure_ascii=False),
                        float(it.get("quality_score", 0.0)),
                        it.get("sharpness"),
                        it.get("blur_kind"),
                        it.get("exposure"),
                        it.get("face_count"),
                        None if it.get("eyes_closed") is None else int(bool(it["eyes_closed"])),
                        None if it.get("smile") is None else int(bool(it["smile"])),
                        it.get("face_sharpness"),
                        it.get("face_bbox"),
                        it.get("paired_with"),
                    )
                    for it in items
                ],
            )
            self.conn.commit()

    def get_latest_session(self) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM sessions ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["summary"] = self.compute_session_summary(d["session_id"])
        return d

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["summary"] = self.compute_session_summary(session_id)
        return d

    def update_session_status(self, session_id: str, status: str) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE sessions SET status=? WHERE session_id=?", (status, session_id)
            )
            self.conn.commit()

    def list_session_items(
        self,
        session_id: str,
        *,
        bucket: str | None = None,
        issue: str | None = None,
        offset: int = 0,
        limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses = ["session_id=?"]
        args: list[Any] = [session_id]
        if bucket:
            clauses.append("bucket=?")
            args.append(bucket)
        if issue:
            clauses.append("issues_json LIKE ?")
            args.append(f'%"{issue}"%')
        where = " AND ".join(clauses)
        with self._lock:
            total = int(
                self.conn.execute(
                    f"SELECT COUNT(*) AS c FROM session_items WHERE {where}", args
                ).fetchone()["c"]
            )
            sql = (
                f"SELECT * FROM session_items WHERE {where} "
                "ORDER BY date_epoch IS NULL, date_epoch, date_iso IS NULL, date_iso, path"
            )
            query_args = list(args)
            if limit is not None:
                sql += " LIMIT ? OFFSET ?"
                query_args.extend([limit, offset])
            rows = self.conn.execute(sql, query_args).fetchall()
        out = [self._hydrate_item(dict(r)) for r in rows]
        return out, total

    def list_series_groups(
        self,
        session_id: str,
        *,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        with self._lock:
            total = int(
                self.conn.execute(
                    "SELECT COUNT(DISTINCT group_id) AS c FROM session_items "
                    "WHERE session_id=? AND bucket='series' AND group_id IS NOT NULL",
                    (session_id,),
                ).fetchone()["c"]
            )
            gids = [
                r["group_id"]
                for r in self.conn.execute(
                    "SELECT group_id, MIN(COALESCE(date_epoch, 1e18)) AS min_ep, MIN(date_iso) AS min_dt "
                    "FROM session_items "
                    "WHERE session_id=? AND bucket='series' AND group_id IS NOT NULL "
                    "GROUP BY group_id ORDER BY min_ep, min_dt IS NULL, min_dt, group_id LIMIT ? OFFSET ?",
                    (session_id, limit, offset),
                ).fetchall()
            ]
            if not gids:
                return [], total
            placeholders = ",".join("?" for _ in gids)
            rows = self.conn.execute(
                f"SELECT * FROM session_items WHERE session_id=? AND group_id IN ({placeholders}) "
                "ORDER BY quality_score DESC, path",
                [session_id, *gids],
            ).fetchall()
        by_gid: dict[str, list[dict[str, Any]]] = {g: [] for g in gids}
        for r in rows:
            it = self._hydrate_item(dict(r))
            gid = it["group_id"]
            if gid in by_gid:
                by_gid[gid].append(it)
        groups = []
        for g in gids:
            files = by_gid[g]
            reviewed = any(f["user_action"] is not None for f in files)
            keep_count = sum(1 for f in files if f["effective_action"] == "keep")
            trash_count = sum(1 for f in files if f["effective_action"] == "trash")
            groups.append(
                {
                    "group_id": g,
                    "files": files,
                    "reviewed": reviewed,
                    "keep_count": keep_count,
                    "trash_count": trash_count,
                    "date_iso": next((f["date_iso"] for f in files if f["date_iso"]), None),
                }
            )
        return groups, total

    def update_decisions(self, session_id: str, decisions: list[dict[str, Any]]) -> int:
        """Обновляет user_action / user_date_override. action=None честно сбрасывает решение."""
        if not decisions:
            return 0
        updated = 0
        with self._lock:
            for d in decisions:
                item_id = int(d["item_id"])
                has_action = "action" in d
                has_date = "date_override" in d
                if has_action and has_date:
                    cur = self.conn.execute(
                        "UPDATE session_items SET user_action=?, user_date_override=? "
                        "WHERE session_id=? AND item_id=?",
                        (d["action"], d["date_override"] or None, session_id, item_id),
                    )
                elif has_action:
                    cur = self.conn.execute(
                        "UPDATE session_items SET user_action=? WHERE session_id=? AND item_id=?",
                        (d["action"], session_id, item_id),
                    )
                elif has_date:
                    cur = self.conn.execute(
                        "UPDATE session_items SET user_date_override=? WHERE session_id=? AND item_id=?",
                        (d["date_override"] or None, session_id, item_id),
                    )
                else:
                    continue
                updated += cur.rowcount
            self.conn.commit()
        return updated

    def accept_all_series(self, session_id: str) -> int:
        """Фиксирует выбор программы для всех нетронутых серий."""
        with self._lock:
            cur = self.conn.execute(
                "UPDATE session_items SET user_action=default_action "
                "WHERE session_id=? AND bucket='series' AND user_action IS NULL",
                (session_id,),
            )
            self.conn.commit()
            return cur.rowcount

    def compute_session_summary(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT bucket, group_id, size, is_video, default_action, user_action "
                "FROM session_items WHERE session_id=?",
                (session_id,),
            ).fetchall()
        counts: dict[str, int] = {
            "total": len(rows),
            "total_photos": 0,
            "total_videos": 0,
            "keep": 0,
            "series": 0,
            "series_files": 0,
            "series_groups": 0,
            "series_reviewed": 0,
            "bad": 0,
            "no_date": 0,
            "auto_trash": 0,
            "effective_keep": 0,
            "effective_keep_photos": 0,
            "effective_keep_videos": 0,
            "effective_trash": 0,
            "effective_trash_photos": 0,
            "effective_trash_videos": 0,
            "effective_skip": 0,
        }
        bytes_by: dict[str, int] = {
            "total": 0,
            "total_photos": 0,
            "total_videos": 0,
            "effective_keep": 0,
            "effective_keep_photos": 0,
            "effective_keep_videos": 0,
            "effective_trash": 0,
            "effective_trash_photos": 0,
            "effective_trash_videos": 0,
            "bad": 0,
            "auto_trash": 0,
        }
        series_gids: set[str] = set()
        reviewed_gids: set[str] = set()
        for r in rows:
            b = r["bucket"]
            sz = int(r["size"] or 0)
            is_vid = bool(r["is_video"])
            eff = r["user_action"] if r["user_action"] is not None else r["default_action"]
            counts[b] = counts.get(b, 0) + 1
            bytes_by["total"] += sz
            if is_vid:
                counts["total_videos"] += 1
                bytes_by["total_videos"] += sz
            else:
                counts["total_photos"] += 1
                bytes_by["total_photos"] += sz
            if b == "bad":
                bytes_by["bad"] += sz
            elif b == "auto_trash":
                bytes_by["auto_trash"] += sz
            if b == "series":
                counts["series_files"] += 1
                if r["group_id"]:
                    series_gids.add(r["group_id"])
                    if r["user_action"] is not None:
                        reviewed_gids.add(r["group_id"])
            if eff == "keep":
                counts["effective_keep"] += 1
                bytes_by["effective_keep"] += sz
                if is_vid:
                    counts["effective_keep_videos"] += 1
                    bytes_by["effective_keep_videos"] += sz
                else:
                    counts["effective_keep_photos"] += 1
                    bytes_by["effective_keep_photos"] += sz
            elif eff == "trash":
                counts["effective_trash"] += 1
                bytes_by["effective_trash"] += sz
                if is_vid:
                    counts["effective_trash_videos"] += 1
                    bytes_by["effective_trash_videos"] += sz
                else:
                    counts["effective_trash_photos"] += 1
                    bytes_by["effective_trash_photos"] += sz
            else:
                counts["effective_skip"] += 1
        counts["series_groups"] = len(series_gids)
        counts["series_reviewed"] = len(reviewed_gids)
        with self._lock:
            cg_rows = self.conn.execute(
                "SELECT cg.group_id, cg.approved, "
                "SUM(CASE WHEN cgc.included=1 THEN 1 ELSE 0 END) AS inc_cnt "
                "FROM concat_groups cg "
                "LEFT JOIN concat_group_clips cgc "
                "  ON cg.session_id=cgc.session_id AND cg.group_id=cgc.group_id "
                "WHERE cg.session_id=? GROUP BY cg.group_id",
                (session_id,),
            ).fetchall()
        counts["concat_groups"] = len(cg_rows)
        counts["concat_clips_total"] = sum(int(r["inc_cnt"] or 0) for r in cg_rows)
        counts["concat_approved"] = sum(
            1 for r in cg_rows if r["approved"] and int(r["inc_cnt"] or 0) >= 2
        )
        counts["concat_clips_approved"] = sum(
            int(r["inc_cnt"] or 0) for r in cg_rows if r["approved"] and int(r["inc_cnt"] or 0) >= 2
        )
        return {"counts": counts, "bytes": bytes_by}

    # --- concat_groups ---

    def save_concat_groups(self, session_id: str, groups: list[dict[str, Any]]) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM concat_group_clips WHERE session_id=?", (session_id,))
            self.conn.execute("DELETE FROM concat_groups WHERE session_id=?", (session_id,))
            for g in groups:
                self.conn.execute(
                    """
                    INSERT INTO concat_groups (
                        session_id, group_id, title, approved, is_manual,
                        orientation, start_iso, total_duration, reason
                    ) VALUES (?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        session_id,
                        g["group_id"],
                        g.get("title", ""),
                        int(bool(g.get("approved", False))),
                        int(bool(g.get("is_manual", False))),
                        g.get("orientation", "unknown"),
                        g.get("start_iso"),
                        float(g.get("total_duration", 0.0)),
                        g.get("reason", ""),
                    ),
                )
                self.conn.executemany(
                    """
                    INSERT INTO concat_group_clips (
                        session_id, group_id, item_id, position, included, gap_sec, similarity
                    ) VALUES (?,?,?,?,?,?,?)
                    """,
                    [
                        (
                            session_id,
                            g["group_id"],
                            int(c["item_id"]),
                            int(c["position"]),
                            int(bool(c.get("included", True))),
                            c.get("gap_sec"),
                            c.get("similarity"),
                        )
                        for c in g.get("clips", [])
                    ],
                )
            self.conn.commit()

    def _recompute_concat_group_meta(self, session_id: str, group_id: str) -> None:
        rows = self.conn.execute(
            """
            SELECT si.date_iso, si.duration_sec, si.width, si.height
            FROM concat_group_clips cgc
            JOIN session_items si ON si.item_id = cgc.item_id
            WHERE cgc.session_id=? AND cgc.group_id=? AND cgc.included=1
            ORDER BY cgc.position ASC
            """,
            (session_id, group_id),
        ).fetchall()
        start_iso = next((r["date_iso"] for r in rows if r["date_iso"]), None)
        total_dur = sum(float(r["duration_sec"] or 0.0) for r in rows)
        orientation = "unknown"
        if rows and rows[0]["width"] and rows[0]["height"]:
            orientation = (
                "portrait" if int(rows[0]["height"]) > int(rows[0]["width"]) else "landscape"
            )
        self.conn.execute(
            "UPDATE concat_groups SET start_iso=?, total_duration=?, orientation=? "
            "WHERE session_id=? AND group_id=?",
            (start_iso, total_dur, orientation, session_id, group_id),
        )

    def list_concat_groups(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            groups = [
                dict(r)
                for r in self.conn.execute(
                    "SELECT * FROM concat_groups WHERE session_id=? "
                    "ORDER BY start_iso IS NULL, start_iso, group_id",
                    (session_id,),
                ).fetchall()
            ]
            if not groups:
                return []
            clip_rows = self.conn.execute(
                """
                SELECT cgc.group_id, cgc.position, cgc.included, cgc.gap_sec, cgc.similarity,
                       si.*,
                       fc.video_codec, fc.audio_codec, fc.video_fps, fc.video_orientation, fc.video_rotation
                FROM concat_group_clips cgc
                JOIN session_items si ON si.item_id = cgc.item_id
                LEFT JOIN file_cache fc ON fc.path = si.path
                WHERE cgc.session_id=?
                ORDER BY cgc.group_id, cgc.position ASC
                """,
                (session_id,),
            ).fetchall()
        by_gid: dict[str, list[dict[str, Any]]] = {g["group_id"]: [] for g in groups}
        for r in clip_rows:
            d = self._hydrate_item(dict(r))
            d["included"] = bool(d.get("included"))
            d["orientation"] = d.get("video_orientation") or (
                "portrait"
                if d.get("width") and d.get("height") and int(d["height"]) > int(d["width"])
                else ("landscape" if d.get("width") and d.get("height") else "unknown")
            )
            by_gid[d["group_id"]].append(d)
        for g in groups:
            g["approved"] = bool(g["approved"])
            g["is_manual"] = bool(g["is_manual"])
            g["clips"] = by_gid.get(g["group_id"], [])
            g["included_count"] = sum(1 for c in g["clips"] if c["included"])
        return groups

    def list_unassigned_videos(
        self, session_id: str, assigned_ids: set[int], *, include_trashed: bool = False
    ) -> list[dict[str, Any]]:
        """Одним запросом возвращает свободные видео сессии с параметрами из file_cache."""
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT si.*,
                       fc.video_codec, fc.audio_codec, fc.video_fps, fc.video_orientation, fc.video_rotation
                FROM session_items si
                LEFT JOIN file_cache fc ON fc.path = si.path
                WHERE si.session_id=? AND si.is_video=1
                ORDER BY si.date_epoch IS NULL, si.date_epoch, si.date_iso IS NULL, si.date_iso, si.path
                """,
                (session_id,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = self._hydrate_item(dict(r))
            if int(d["item_id"]) in assigned_ids:
                continue
            if not include_trashed and d["effective_action"] != "keep":
                continue
            d["orientation"] = d.get("video_orientation") or (
                "portrait"
                if d.get("width") and d.get("height") and int(d["height"]) > int(d["width"])
                else ("landscape" if d.get("width") and d.get("height") else "unknown")
            )
            out.append(d)
        return out

    def get_file_cache_by_path(self, path: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM file_cache WHERE path=?", (path,)).fetchone()
        return _row_to_dict(row)

    def create_manual_concat_group(
        self, session_id: str, item_ids: list[int], title: str = ""
    ) -> dict[str, Any]:
        import hashlib

        unique_ids = list(dict.fromkeys(int(x) for x in item_ids))
        if len(unique_ids) < 1:
            raise ValueError("Нужно выбрать минимум 1 видео")
        with self._lock:
            ph = ",".join("?" for _ in unique_ids)
            rows = self.conn.execute(
                f"SELECT item_id, path, date_iso, duration_sec, width, height "
                f"FROM session_items WHERE session_id=? AND is_video=1 AND item_id IN ({ph}) "
                f"ORDER BY date_epoch IS NULL, date_epoch, date_iso IS NULL, date_iso, path",
                [session_id, *unique_ids],
            ).fetchall()
            if len(rows) < 1:
                raise ValueError("Видео не найдено в сессии")
            ordered_ids = [int(r["item_id"]) for r in rows]
            is_approved = 1 if len(ordered_ids) >= 2 else 0
            # Удаляем эти клипы из старых групп, чтобы один файл не попал в 2 склейки
            oph = ",".join("?" for _ in ordered_ids)
            affected_gids = [
                r["group_id"]
                for r in self.conn.execute(
                    f"SELECT DISTINCT group_id FROM concat_group_clips "
                    f"WHERE session_id=? AND item_id IN ({oph})",
                    [session_id, *ordered_ids],
                ).fetchall()
            ]
            self.conn.execute(
                f"DELETE FROM concat_group_clips WHERE session_id=? AND item_id IN ({oph})",
                [session_id, *ordered_ids],
            )
            for ag in affected_gids:
                cnt = int(
                    self.conn.execute(
                        "SELECT COUNT(*) AS c FROM concat_group_clips WHERE session_id=? AND group_id=?",
                        (session_id, ag),
                    ).fetchone()["c"]
                )
                if cnt < 2:
                    self.conn.execute(
                        "DELETE FROM concat_groups WHERE session_id=? AND group_id=?",
                        (session_id, ag),
                    )
                else:
                    self._recompute_concat_group_meta(session_id, ag)

            gid = "m_" + hashlib.sha1(",".join(map(str, ordered_ids)).encode()).hexdigest()[:10]
            # Уникальность group_id если вдруг совпал
            while (
                self.conn.execute(
                    "SELECT 1 FROM concat_groups WHERE session_id=? AND group_id=?",
                    (session_id, gid),
                ).fetchone()
                is not None
            ):
                gid = gid + "x"
            self.conn.execute(
                """
                INSERT INTO concat_groups (
                    session_id, group_id, title, approved, is_manual,
                    orientation, start_iso, total_duration, reason
                ) VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (
                    session_id,
                    gid,
                    title.strip(),
                    is_approved,
                    1,
                    "unknown",
                    None,
                    0.0,
                    f"Ручная группа ({len(ordered_ids)} кл.)",
                ),
            )
            self.conn.executemany(
                """
                INSERT INTO concat_group_clips (
                    session_id, group_id, item_id, position, included, gap_sec, similarity
                ) VALUES (?,?,?,?,?,?,?)
                """,
                [(session_id, gid, iid, pos, 1, None, None) for pos, iid in enumerate(ordered_ids)],
            )
            # Сбрасываем возможный статус trash/bad у добавленных клипов в keep
            self.conn.execute(
                f"UPDATE session_items SET user_action='keep' "
                f"WHERE session_id=? AND item_id IN ({oph})",
                [session_id, *ordered_ids],
            )
            self._recompute_concat_group_meta(session_id, gid)
            self.conn.commit()
        return next(g for g in self.list_concat_groups(session_id) if g["group_id"] == gid)

    def update_concat_group(
        self,
        session_id: str,
        group_id: str,
        *,
        approved: bool | None = None,
        title: str | None = None,
        clips: list[dict[str, Any]] | None = None,
        add_item_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            exists = self.conn.execute(
                "SELECT 1 FROM concat_groups WHERE session_id=? AND group_id=?",
                (session_id, group_id),
            ).fetchone()
            if exists is None:
                raise ValueError(f"Группа {group_id} не найдена")
            if approved is not None:
                self.conn.execute(
                    "UPDATE concat_groups SET approved=? WHERE session_id=? AND group_id=?",
                    (int(bool(approved)), session_id, group_id),
                )
            if title is not None:
                self.conn.execute(
                    "UPDATE concat_groups SET title=? WHERE session_id=? AND group_id=?",
                    (title.strip(), session_id, group_id),
                )
            if clips:
                for c in clips:
                    iid = int(c["item_id"])
                    if "included" in c and "position" in c:
                        self.conn.execute(
                            "UPDATE concat_group_clips SET included=?, position=? "
                            "WHERE session_id=? AND group_id=? AND item_id=?",
                            (int(bool(c["included"])), int(c["position"]), session_id, group_id, iid),
                        )
                    elif "included" in c:
                        self.conn.execute(
                            "UPDATE concat_group_clips SET included=? "
                            "WHERE session_id=? AND group_id=? AND item_id=?",
                            (int(bool(c["included"])), session_id, group_id, iid),
                        )
                    elif "position" in c:
                        self.conn.execute(
                            "UPDATE concat_group_clips SET position=? "
                            "WHERE session_id=? AND group_id=? AND item_id=?",
                            (int(c["position"]), session_id, group_id, iid),
                        )
            if add_item_ids:
                max_pos_row = self.conn.execute(
                    "SELECT COALESCE(MAX(position), -1) AS mp FROM concat_group_clips "
                    "WHERE session_id=? AND group_id=?",
                    (session_id, group_id),
                ).fetchone()
                next_pos = int(max_pos_row["mp"]) + 1
                for raw_id in add_item_ids:
                    iid = int(raw_id)
                    valid = self.conn.execute(
                        "SELECT 1 FROM session_items WHERE session_id=? AND item_id=? AND is_video=1",
                        (session_id, iid),
                    ).fetchone()
                    if valid is None:
                        continue
                    self.conn.execute(
                        "DELETE FROM concat_group_clips WHERE session_id=? AND item_id=?",
                        (session_id, iid),
                    )
                    self.conn.execute(
                        "INSERT INTO concat_group_clips "
                        "(session_id, group_id, item_id, position, included, gap_sec, similarity) "
                        "VALUES (?,?,?,?,1,NULL,NULL)",
                        (session_id, group_id, iid, next_pos),
                    )
                    # Сбрасываем возможный статус trash/bad у добавленного клипа в keep
                    self.conn.execute(
                        "UPDATE session_items SET user_action='keep' WHERE session_id=? AND item_id=?",
                        (session_id, iid),
                    )
                    next_pos += 1
                if approved is None:
                    inc_cnt_row = self.conn.execute(
                        "SELECT COUNT(*) AS c FROM concat_group_clips "
                        "WHERE session_id=? AND group_id=? AND included=1",
                        (session_id, group_id),
                    ).fetchone()
                    if inc_cnt_row and int(inc_cnt_row["c"]) >= 2:
                        self.conn.execute(
                            "UPDATE concat_groups SET approved=1 "
                            "WHERE session_id=? AND group_id=? AND is_manual=1",
                            (session_id, group_id),
                        )
            self._recompute_concat_group_meta(session_id, group_id)
            self.conn.commit()
        return next(g for g in self.list_concat_groups(session_id) if g["group_id"] == group_id)

    def delete_concat_group(self, session_id: str, group_id: str) -> None:
        with self._lock:
            self.conn.execute(
                "DELETE FROM concat_group_clips WHERE session_id=? AND group_id=?",
                (session_id, group_id),
            )
            self.conn.execute(
                "DELETE FROM concat_groups WHERE session_id=? AND group_id=?",
                (session_id, group_id),
            )
            self.conn.commit()

    def trash_concat_group(self, session_id: str, group_id: str) -> int:
        """Отправляет все клипы группы в корзину и удаляет саму группу склейки."""
        with self._lock:
            exists = self.conn.execute(
                "SELECT 1 FROM concat_groups WHERE session_id=? AND group_id=?",
                (session_id, group_id),
            ).fetchone()
            if exists is None:
                raise ValueError(f"Группа {group_id} не найдена")
            item_ids = [
                int(r["item_id"])
                for r in self.conn.execute(
                    "SELECT item_id FROM concat_group_clips WHERE session_id=? AND group_id=?",
                    (session_id, group_id),
                ).fetchall()
            ]
            if item_ids:
                ph = ",".join("?" for _ in item_ids)
                self.conn.execute(
                    f"UPDATE session_items SET user_action='trash' "
                    f"WHERE session_id=? AND item_id IN ({ph})",
                    [session_id, *item_ids],
                )
            self.conn.execute(
                "DELETE FROM concat_group_clips WHERE session_id=? AND group_id=?",
                (session_id, group_id),
            )
            self.conn.execute(
                "DELETE FROM concat_groups WHERE session_id=? AND group_id=?",
                (session_id, group_id),
            )
            self.conn.commit()
            return len(item_ids)

    def trash_concat_clip(self, session_id: str, group_id: str, item_id: int) -> bool:
        """Удаляет один клип из группы склейки и отправляет его в корзину.

        Возвращает True, если группа расформирована (осталось меньше 2 клипов).
        """
        with self._lock:
            exists = self.conn.execute(
                "SELECT 1 FROM concat_group_clips WHERE session_id=? AND group_id=? AND item_id=?",
                (session_id, group_id, item_id),
            ).fetchone()
            if exists is None:
                raise ValueError(f"Клип {item_id} не найден в группе {group_id}")
            self.conn.execute(
                "DELETE FROM concat_group_clips WHERE session_id=? AND group_id=? AND item_id=?",
                (session_id, group_id, item_id),
            )
            self.conn.execute(
                "UPDATE session_items SET user_action='trash' WHERE session_id=? AND item_id=?",
                (session_id, item_id),
            )
            rem_rows = self.conn.execute(
                "SELECT item_id FROM concat_group_clips "
                "WHERE session_id=? AND group_id=? ORDER BY position ASC",
                (session_id, group_id),
            ).fetchall()
            if len(rem_rows) < 2:
                self.conn.execute(
                    "DELETE FROM concat_group_clips WHERE session_id=? AND group_id=?",
                    (session_id, group_id),
                )
                self.conn.execute(
                    "DELETE FROM concat_groups WHERE session_id=? AND group_id=?",
                    (session_id, group_id),
                )
                self.conn.commit()
                return True
            self.conn.executemany(
                "UPDATE concat_group_clips SET position=? "
                "WHERE session_id=? AND group_id=? AND item_id=?",
                [(pos, session_id, group_id, int(r["item_id"])) for pos, r in enumerate(rem_rows)],
            )
            self._recompute_concat_group_meta(session_id, group_id)
            self.conn.commit()
            return False

    def remove_concat_clip(self, session_id: str, group_id: str, item_id: int) -> bool:
        """Выводит клип из группы склейки — он остаётся отдельным видео в архиве.

        Возвращает True, если группа расформирована (осталось меньше 2 клипов).
        """
        with self._lock:
            exists = self.conn.execute(
                "SELECT 1 FROM concat_group_clips WHERE session_id=? AND group_id=? AND item_id=?",
                (session_id, group_id, item_id),
            ).fetchone()
            if exists is None:
                raise ValueError(f"Клип {item_id} не найден в группе {group_id}")
            self.conn.execute(
                "DELETE FROM concat_group_clips WHERE session_id=? AND group_id=? AND item_id=?",
                (session_id, group_id, item_id),
            )
            rem_rows = self.conn.execute(
                "SELECT item_id FROM concat_group_clips "
                "WHERE session_id=? AND group_id=? ORDER BY position ASC",
                (session_id, group_id),
            ).fetchall()
            if len(rem_rows) < 2:
                self.conn.execute(
                    "DELETE FROM concat_group_clips WHERE session_id=? AND group_id=?",
                    (session_id, group_id),
                )
                self.conn.execute(
                    "DELETE FROM concat_groups WHERE session_id=? AND group_id=?",
                    (session_id, group_id),
                )
                self.conn.commit()
                return True
            self.conn.executemany(
                "UPDATE concat_group_clips SET position=? "
                "WHERE session_id=? AND group_id=? AND item_id=?",
                [(pos, session_id, group_id, int(r["item_id"])) for pos, r in enumerate(rem_rows)],
            )
            self._recompute_concat_group_meta(session_id, group_id)
            self.conn.commit()
            return False

    def approve_all_concat_groups(self, session_id: str) -> int:
        with self._lock:
            cur = self.conn.execute(
                """
                UPDATE concat_groups SET approved=1
                WHERE session_id=? AND (
                    SELECT COUNT(*) FROM concat_group_clips cgc
                    WHERE cgc.session_id=concat_groups.session_id
                      AND cgc.group_id=concat_groups.group_id
                      AND cgc.included=1
                ) >= 2
                """,
                (session_id,),
            )
            self.conn.commit()
            return cur.rowcount

    # --- month_targets ---

    def get_month_targets(self, session_id: str) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM month_targets WHERE session_id=?", (session_id,)
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            d = dict(r)
            raw_rules = d.get("file_suffix_rules_json")
            if raw_rules:
                try:
                    parsed = json.loads(str(raw_rules))
                    d["file_suffix_rules"] = parsed if isinstance(parsed, list) else []
                except json.JSONDecodeError:
                    d["file_suffix_rules"] = []
            else:
                d["file_suffix_rules"] = []
            out[str(d["month_key"])] = d
        return out

    def set_month_target(
        self,
        session_id: str,
        month_key: str,
        target_folder: str | None,
        event_name: str | None,
        file_suffix_rules: list[dict[str, Any]] | None = None,
    ) -> None:
        with self._lock:
            if file_suffix_rules is None:
                prev = self.conn.execute(
                    "SELECT file_suffix_rules_json FROM month_targets "
                    "WHERE session_id=? AND month_key=?",
                    (session_id, month_key),
                ).fetchone()
                rules_json: str | None = prev["file_suffix_rules_json"] if prev is not None else None
            else:
                rules_json = (
                    json.dumps(file_suffix_rules, ensure_ascii=False)
                    if file_suffix_rules
                    else None
                )
            self.conn.execute(
                """
                INSERT INTO month_targets (
                    session_id, month_key, target_folder, event_name, file_suffix_rules_json
                )
                VALUES (?,?,?,?,?)
                ON CONFLICT(session_id, month_key) DO UPDATE SET
                    target_folder=excluded.target_folder,
                    event_name=excluded.event_name,
                    file_suffix_rules_json=excluded.file_suffix_rules_json
                """,
                (session_id, month_key, target_folder or None, event_name or None, rules_json),
            )
            self.conn.commit()

    # --- runs & run_ops ---

    def create_run(
        self,
        run_id: str,
        session_id: str,
        created_at: str,
        trash_dir: str,
    ) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO runs (run_id, session_id, created_at, status, trash_dir) "
                "VALUES (?,?,?,?,?)",
                (run_id, session_id, created_at, "running", trash_dir),
            )
            self.conn.commit()

    def record_run_op(
        self,
        run_id: str,
        op_id: str,
        op_type: str,
        src: str,
        dst: str,
        status: str,
        error: str | None = None,
    ) -> None:
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO run_ops (op_id, run_id, op_type, src, dst, status, error, finished_at)
                VALUES (?,?,?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                ON CONFLICT(run_id, op_id) DO UPDATE SET
                    status=excluded.status,
                    finished_at=excluded.finished_at,
                    error=excluded.error
                """,
                (op_id, run_id, op_type, src, dst, status, error),
            )
            self.conn.commit()

    def update_run_op_status(self, run_id: str, op_id: str, status: str) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE run_ops SET status=? WHERE run_id=? AND op_id=?",
                (status, run_id, op_id),
            )
            self.conn.commit()

    def finish_run(
        self,
        run_id: str,
        status: str,
        moved_count: int,
        trashed_count: int,
        trashed_bytes: int,
    ) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE runs SET status=?, moved_count=?, trashed_count=?, trashed_bytes=?, "
                "finished_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                "WHERE run_id=?",
                (status, moved_count, trashed_count, trashed_bytes, run_id),
            )
            self.conn.commit()

    def update_run_status(self, run_id: str, status: str) -> None:
        with self._lock:
            self.conn.execute("UPDATE runs SET status=? WHERE run_id=?", (status, run_id))
            self.conn.commit()

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return _row_to_dict(row)

    def list_runs(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def list_run_ops_for_runs(self, run_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        """Возвращает run_ops для списка запусков одним SQL-запросом."""
        if not run_ids:
            return {}
        placeholders = ",".join("?" for _ in run_ids)
        with self._lock:
            rows = self.conn.execute(
                f"SELECT run_id, op_type, src, dst, status, finished_at FROM run_ops "
                f"WHERE run_id IN ({placeholders}) ORDER BY rowid",
                run_ids,
            ).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = {rid: [] for rid in run_ids}
        for r in rows:
            grouped.setdefault(r["run_id"], []).append(dict(r))
        return grouped

    def list_run_ops(self, run_id: str, *, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self.conn.execute(
                    "SELECT * FROM run_ops WHERE run_id=? AND status=? ORDER BY rowid DESC",
                    (run_id, status),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM run_ops WHERE run_id=? ORDER BY rowid ASC",
                    (run_id,),
                ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _hydrate_item(d: dict[str, Any]) -> dict[str, Any]:
        try:
            d["issues"] = json.loads(d.get("issues_json") or "[]")
        except json.JSONDecodeError:
            d["issues"] = []
        try:
            d["face_bbox"] = json.loads(d["face_bbox"]) if d.get("face_bbox") else None
        except json.JSONDecodeError:
            d["face_bbox"] = None
        d["is_video"] = bool(d.get("is_video"))
        d["eyes_closed"] = None if d.get("eyes_closed") is None else bool(d["eyes_closed"])
        d["smile"] = None if d.get("smile") is None else bool(d["smile"])
        d["effective_action"] = (
            d["user_action"] if d["user_action"] is not None else d["default_action"]
        )
        return d

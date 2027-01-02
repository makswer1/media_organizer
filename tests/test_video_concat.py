from __future__ import annotations

import json
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import uvicorn

from media_organizer_v2.config import AppConfig, save_config
from media_organizer_v2.core.db import StateDB
from media_organizer_v2.core.executor import apply_session, undo_run
from media_organizer_v2.core.paths import find_binary
from media_organizer_v2.core.pipeline import run_scan_pipeline
from media_organizer_v2.core.video_concat import (
    VideoDetails,
    _fast_copy_compatible,
    _normalize_rotation,
    concat_videos,
    extract_video_signatures,
    probe_video_details,
    suggest_concat_groups,
    topic_similarity,
)
from media_organizer_v2.web.app import _TaskState, create_app


def _make_mp4(
    path: Path,
    *,
    color: str = "blue",
    size: str = "320x240",
    duration: float = 2.0,
    creation_time: str = "2025-04-19T08:00:00Z",
    with_audio: bool = True,
) -> Path:
    ffmpeg = find_binary("ffmpeg")
    assert ffmpeg is not None, "ffmpeg required for video concat tests"
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(ffmpeg),
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c={color}:s={size}:r=24:d={duration}",
    ]
    if with_audio:
        cmd.extend(["-f", "lavfi", "-i", f"anullsrc=r=44100:cl=stereo:d={duration}"])
    cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p", "-shortest" if with_audio else "-an"])
    if with_audio:
        cmd.extend(["-c:a", "aac"])
    cmd.extend(["-metadata", f"creation_time={creation_time}", str(path)])
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    assert res.returncode == 0, f"ffmpeg failed: {res.stderr}"
    return path


def test_db_migration_from_old_schema(tmp_path: Path) -> None:
    db_file = tmp_path / "old.sqlite"
    conn = sqlite3.connect(str(db_file))
    conn.execute(
        """
        CREATE TABLE file_cache (
            path TEXT PRIMARY KEY,
            size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            is_video INTEGER NOT NULL DEFAULT 0,
            sha256 TEXT,
            updated_at REAL NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()

    db = StateDB(db_file)
    try:
        cols = {r["name"] for r in db.conn.execute("PRAGMA table_info(file_cache)").fetchall()}
        assert "video_codec" in cols
        assert "video_orientation" in cols
        assert "video_first_sig" in cols
        assert "video_last_sig" in cols
        tables = {
            r["name"]
            for r in db.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "concat_groups" in tables
        assert "concat_group_clips" in tables
    finally:
        db.close()


def test_probe_signatures_and_1hour_grouping(tmp_path: Path) -> None:
    if find_binary("ffmpeg") is None:
        pytest.skip("ffmpeg missing")

    v1 = _make_mp4(tmp_path / "v1.mp4", color="royalblue", size="320x240", duration=2.0)
    v2 = _make_mp4(tmp_path / "v2.mp4", color="royalblue", size="320x240", duration=2.0)
    v3_diff = _make_mp4(tmp_path / "v3.mp4", color="darkred", size="320x240", duration=2.0)
    v4_port = _make_mp4(tmp_path / "v4.mp4", color="royalblue", size="240x320", duration=2.0)

    d1 = probe_video_details(v1)
    assert d1.orientation == "landscape"
    assert d1.width == 320 and d1.height == 240
    assert d1.duration_sec is not None and d1.duration_sec >= 1.8

    s1f, s1l = extract_video_signatures(v1, d1.duration_sec)
    s2f, s2l = extract_video_signatures(v2, 2.0)
    s3f, s3l = extract_video_signatures(v3_diff, 2.0)
    s4f, s4l = extract_video_signatures(v4_port, 2.0)

    sim_same = topic_similarity(s1l, s2f)
    sim_diff = topic_similarity(s2l, s3f)
    assert sim_same is not None and sim_same > 0.8
    assert sim_diff is not None and sim_diff < 0.7

    # v1 + v2 (10 min apart, same topic, same orientation) -> grouped!
    # v3 (15 min later, different color/topic) -> NOT grouped with v1/v2
    # v4 (2 min later, portrait vs landscape) -> NOT grouped with v3
    # v5 (90 min later, same color) -> NOT grouped (> 1 hour)
    items = [
        {"item_id": 1, "path": str(v1), "date_iso": "2025-04-19T10:00:00+08:00", "date_source": "video:creation_time", "duration_sec": 2.0, "video_orientation": "landscape", "video_first_sig": s1f, "video_last_sig": s1l},
        {"item_id": 2, "path": str(v2), "date_iso": "2025-04-19T10:10:00+08:00", "date_source": "video:creation_time", "duration_sec": 2.0, "video_orientation": "landscape", "video_first_sig": s2f, "video_last_sig": s2l},
        {"item_id": 3, "path": str(v3_diff), "date_iso": "2025-04-19T10:25:00+08:00", "date_source": "video:creation_time", "duration_sec": 2.0, "video_orientation": "landscape", "video_first_sig": s3f, "video_last_sig": s3l},
        {"item_id": 4, "path": str(v4_port), "date_iso": "2025-04-19T10:27:00+08:00", "date_source": "video:creation_time", "duration_sec": 2.0, "video_orientation": "portrait", "video_first_sig": s4f, "video_last_sig": s4l},
        {"item_id": 5, "path": str(tmp_path / "v5.mp4"), "date_iso": "2025-04-19T12:15:00+08:00", "date_source": "video:creation_time", "duration_sec": 2.0, "video_orientation": "landscape", "video_first_sig": s1f, "video_last_sig": s1l},
    ]
    groups = suggest_concat_groups(items, min_similarity=0.7)
    assert len(groups) == 1
    assert [c["item_id"] for c in groups[0]["clips"]] == [1, 2]
    assert groups[0]["start_iso"].startswith("2025-04-19T10:00:00")


def test_concat_copy_and_reencode_preserve_first_time(tmp_path: Path) -> None:
    if find_binary("ffmpeg") is None:
        pytest.skip("ffmpeg missing")

    c1 = _make_mp4(tmp_path / "c1.mp4", color="green", size="320x240", duration=2.0, with_audio=True)
    c2 = _make_mp4(tmp_path / "c2.mp4", color="green", size="320x240", duration=2.0, with_audio=True)
    c3_mixed = _make_mp4(tmp_path / "c3.mp4", color="navy", size="240x320", duration=2.0, with_audio=False)
    first_dt = datetime(2025, 4, 19, 10, 15, tzinfo=timezone.utc)

    # Fast copy path
    out_copy = tmp_path / "merged_copy.mp4"
    assert concat_videos([c1, c2], out_copy, first_dt) is True
    assert out_copy.is_file() and out_copy.stat().st_size > 0
    det = probe_video_details(out_copy)
    assert det.duration_sec is not None and det.duration_sec >= 3.5
    assert abs(out_copy.stat().st_mtime - first_dt.timestamp()) < 2.0

    # Re-encode fallback path (mixed resolution + mixed audio) with live progress callback
    out_re = tmp_path / "merged_re.mp4"
    events: list[tuple[float | None, str]] = []
    assert (
        concat_videos([c1, c3_mixed], out_re, first_dt, progress_cb=lambda p, d: events.append((p, d)))
        is True
    )
    assert out_re.is_file() and out_re.stat().st_size > 0
    det2 = probe_video_details(out_re)
    assert det2.duration_sec is not None and det2.duration_sec >= 3.5
    assert len(events) >= 2
    assert any("Перекодирование" in msg for _, msg in events)
    assert any(pct == 100.0 for pct, _ in events)

    # Cancelled before start returns False cleanly
    ev = threading.Event()
    ev.set()
    out_cancel = tmp_path / "cancelled.mp4"
    assert concat_videos([c1, c2], out_cancel, first_dt, cancel_event=ev) is False
    assert not out_cancel.exists()


def test_video_phase_progress_uses_duration_and_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 100.0
    monkeypatch.setattr(time, "monotonic", lambda: now)
    task = _TaskState()
    task.start("apply")
    task.set_apply_plan(1000, [10, 90])
    task.apply_progress(999, 1002, "photo")
    task.update_sub(100, "done")
    now += 10
    task.apply_progress(1000, 1002, "video1")
    assert task.snapshot()["phase_pct"] == 0
    assert task.snapshot()["eta_sec"] is None
    now += 10
    task.apply_progress(1001, 1002, "video2")
    task.update_sub(50, "encoding")
    now += 45
    snapshot = task.snapshot()
    assert snapshot["phase_pct"] == 55
    assert snapshot["eta_sec"] == 45
    assert snapshot["elapsed_sec"] == 65


def test_pipeline_concat_apply_and_undo_roundtrip(env_cfg: AppConfig) -> None:
    if find_binary("ffmpeg") is None:
        pytest.skip("ffmpeg missing")

    src = env_cfg.sources[0]
    v1 = _make_mp4(src / "20250419_100000.mp4", color="royalblue", size="320x240", duration=2.0, creation_time="2025-04-19T02:00:00Z")
    v2 = _make_mp4(src / "20250419_101500.mp4", color="royalblue", size="320x240", duration=2.0, creation_time="2025-04-19T02:15:00Z")

    db = StateDB(env_cfg.db_path())
    try:
        res = run_scan_pipeline(env_cfg, db, enable_faces=False)
        sid = res["session_id"]
        groups = db.list_concat_groups(sid)
        assert len(groups) == 1
        gid = groups[0]["group_id"]

        # Approve group
        db.update_concat_group(sid, gid, approved=True, title="Прогулка")
        apply_res = apply_session(sid, env_cfg, db)
        assert apply_res["merged_groups"] == 1
        assert apply_res["trashed"] == 2
        assert apply_res["failed"] == 0
        run = db.get_run(apply_res["run_id"])
        assert run and run["finished_at"]
        merged = next(op for op in db.list_run_ops(run["run_id"]) if op["op_type"] == "concat_merged")
        assert datetime.fromisoformat(run["created_at"]) <= datetime.fromisoformat(
            merged["finished_at"]
        ) <= datetime.fromisoformat(run["finished_at"])

        # Merged file exists in archive with first clip's timestamp (10.00 local Asia/Irkutsk)
        merged_files = list(env_cfg.archive_root.rglob("*.mp4"))
        assert len(merged_files) == 1
        assert "2025-04-19 10.00" in merged_files[0].name
        assert not v1.exists() and not v2.exists()

        # Undo restores both originals and deletes merged file!
        undo_res = undo_run(apply_res["run_id"], db)
        assert undo_res["failed"] == 0
        assert undo_res["reverted"] == 3
        assert v1.is_file() and v2.is_file()
        assert not merged_files[0].exists()
    finally:
        db.close()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _req(base: str, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def test_concat_web_api_crud(env_cfg: AppConfig, tmp_path: Path) -> None:
    if find_binary("ffmpeg") is None:
        pytest.skip("ffmpeg missing")

    src = env_cfg.sources[0]
    _make_mp4(src / "20250419_100000.mp4", color="teal", size="320x240", duration=2.0, creation_time="2025-04-19T02:00:00Z")
    _make_mp4(src / "20250419_130000.mp4", color="orange", size="320x240", duration=2.0, creation_time="2025-04-19T05:00:00Z")

    cfg_path = tmp_path / "config.yaml"
    save_config(cfg_path, env_cfg)

    port = _free_port()
    app = create_app(cfg_path, enable_faces=False)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(50):
            try:
                if _req(base, "GET", "/api/config")[0] == 200:
                    break
            except Exception:
                time.sleep(0.05)

        _req(base, "POST", "/api/scan")
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            _, st = _req(base, "GET", "/api/task")
            if not st["running"]:
                assert st["status"] == "done"
                break
            time.sleep(0.1)

        _, sdata = _req(base, "GET", "/api/session/latest")
        sid = sdata["session"]["session_id"]

        # Verify enriched /api/task telemetry fields
        _, tdata = _req(base, "GET", "/api/task")
        for key in ("elapsed_sec", "idle_sec", "sub_pct", "sub_detail"):
            assert key in tdata

        # Initially not auto-grouped (3h apart, diff colors)
        code, cdata = _req(base, "GET", f"/api/session/{sid}/concat")
        assert code == 200
        assert len(cdata["groups"]) == 0
        assert len(cdata["unassigned_videos"]) == 2
        ids = [v["item_id"] for v in cdata["unassigned_videos"]]

        # Create manual group
        code, created = _req(base, "POST", f"/api/session/{sid}/concat/groups", {"item_ids": ids, "title": "Вручную"})
        assert code == 200 and created["group"]["approved"] is True
        gid = created["group"]["group_id"]

        # Exclude 1 clip
        code, patched = _req(base, "PATCH", f"/api/session/{sid}/concat/groups/{gid}", {"clips": [{"item_id": ids[1], "included": False}]})
        assert code == 200 and patched["group"]["included_count"] == 1

        # Re-include clip and verify folders endpoint counts 1 merged video
        _req(base, "PATCH", f"/api/session/{sid}/concat/groups/{gid}", {"clips": [{"item_id": ids[1], "included": True}]})
        _, fdata = _req(base, "GET", f"/api/session/{sid}/folders")
        assert fdata["concat_approved_count"] == 1

        # Delete (ungroup) group — clips remain unassigned in archive
        code, _ = _req(base, "DELETE", f"/api/session/{sid}/concat/groups/{gid}")
        assert code == 200
        _, cdata2 = _req(base, "GET", f"/api/session/{sid}/concat")
        assert len(cdata2["groups"]) == 0
        assert len(cdata2["unassigned_videos"]) == 2

        # Re-create, trash a SINGLE clip (2->1 dissolves group, 1 remains unassigned), verify!
        code, created2 = _req(base, "POST", f"/api/session/{sid}/concat/groups", {"item_ids": ids, "title": "Один"})
        assert code == 200
        gid2 = created2["group"]["group_id"]
        code, tcres = _req(base, "POST", f"/api/session/{sid}/concat/groups/{gid2}/clips/{ids[0]}/trash")
        assert code == 200 and tcres["group_deleted"] is True
        _, cdata_mid = _req(base, "GET", f"/api/session/{sid}/concat")
        assert len(cdata_mid["groups"]) == 0
        assert [v["item_id"] for v in cdata_mid["unassigned_videos"]] == [ids[1]]
        # Restore clip 0 so group trash check below still works cleanly
        _req(base, "POST", f"/api/session/{sid}/decisions", {"decisions": [{"item_id": ids[0], "action": "keep"}]})

        # Re-create and DETACH a single clip (2->1 dissolves group, BOTH remain unassigned in archive)
        code, created_d = _req(base, "POST", f"/api/session/{sid}/concat/groups", {"item_ids": ids, "title": "Отделить"})
        assert code == 200
        gid_d = created_d["group"]["group_id"]
        code, dres = _req(base, "DELETE", f"/api/session/{sid}/concat/groups/{gid_d}/clips/{ids[0]}")
        assert code == 200 and dres["group_deleted"] is True
        _, cdata_det = _req(base, "GET", f"/api/session/{sid}/concat")
        assert len(cdata_det["groups"]) == 0
        assert {v["item_id"] for v in cdata_det["unassigned_videos"]} == set(ids)

        # Re-create and TRASH whole group — group deleted AND clips sent to trash
        code, created3 = _req(base, "POST", f"/api/session/{sid}/concat/groups", {"item_ids": ids, "title": "Удалить"})
        assert code == 200
        gid3 = created3["group"]["group_id"]
        code, tres = _req(base, "POST", f"/api/session/{sid}/concat/groups/{gid3}/trash")
        assert code == 200 and tres["trashed"] == 2
        assert tres["summary"]["counts"]["effective_trash"] >= 2
        _, cdata3 = _req(base, "GET", f"/api/session/{sid}/concat")
        assert len(cdata3["groups"]) == 0
        assert len(cdata3["unassigned_videos"]) == 0

        # include_all=true returns trashed videos too; adding them resets status to keep!
        _, cdata_all = _req(base, "GET", f"/api/session/{sid}/concat?include_all=true")
        assert {v["item_id"] for v in cdata_all["unassigned_videos"]} == set(ids)
        code, restored_g = _req(base, "POST", f"/api/session/{sid}/concat/groups", {"item_ids": ids, "title": "Из корзины"})
        assert code == 200 and restored_g["group"]["included_count"] == 2
        assert all(c["effective_action"] == "keep" for c in restored_g["group"]["clips"])
    finally:
        server.should_exit = True
        th.join(timeout=5)


def test_rotation_mismatch_forces_reencode_and_android_negative_gap() -> None:
    assert _normalize_rotation(-90) == 270
    assert _normalize_rotation(90) == 90
    assert _normalize_rotation(360) == 0

    m90 = VideoDetails(
        video_codec="h264", audio_codec="aac", width=1080, height=1920,
        fps=30.0, orientation="portrait", rotation_deg=90, duration_sec=5.0,
    )
    m270 = VideoDetails(
        video_codec="h264", audio_codec="aac", width=1080, height=1920,
        fps=30.0, orientation="portrait", rotation_deg=270, duration_sec=5.0,
    )
    assert _fast_copy_compatible([m90, m90]) is True
    assert _fast_copy_compatible([m90, m270]) is False

    # Android end-of-recording: 120s clip at 10:02:00, followed by 10s clip at 10:02:15 (gap from start ~15s)
    sig = "0000000000000000|" + ",".join(["0.1"] * 18)
    items = [
        {"item_id": i, "path": f"v{i}.mp4", "date_iso": iso, "date_source": "video:creation_time",
         "duration_sec": dur, "video_orientation": "landscape", "video_first_sig": sig, "video_last_sig": sig}
        for i, iso, dur in [
            (1, "2025-04-19T10:02:00+08:00", 120.0),
            (2, "2025-04-19T10:02:15+08:00", 10.0),
            (3, "2025-04-19T10:03:00+08:00", 10.0),
            (4, "2025-04-19T10:04:00+08:00", 10.0),
            (5, "2025-04-19T10:05:00+08:00", 10.0),
            (6, "2025-04-19T10:06:00+08:00", 10.0),
        ]
    ]
    groups = suggest_concat_groups(items, min_similarity=0.5)
    assert len(groups) == 1
    assert len(groups[0]["clips"]) == 6
    assert "6 клипов" in groups[0]["reason"]


def test_concat_preserves_local_qt_tz_tag_and_60fps(tmp_path: Path) -> None:
    if find_binary("ffmpeg") is None:
        pytest.skip("ffmpeg missing")
    ffmpeg = find_binary("ffmpeg")
    assert ffmpeg is not None

    def _make_60(p: Path, size: str, color: str) -> Path:
        res = subprocess.run(
            [str(ffmpeg), "-v", "error", "-y", "-f", "lavfi",
             "-i", f"color=c={color}:s={size}:r=60:d=1.0",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(p)],
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert res.returncode == 0, res.stderr
        return p

    c1 = _make_60(tmp_path / "f60_1.mp4", "320x240", "blue")
    c2 = _make_60(tmp_path / "f60_2.mp4", "240x320", "green")
    out = tmp_path / "merged_60.mp4"
    first_dt = datetime.fromisoformat("2025-04-19T19:40:28+06:00")
    assert concat_videos([c1, c2], out, first_dt) is True
    det = probe_video_details(out)
    assert det.fps is not None and det.fps >= 55.0

    info = subprocess.run(
        [str(ffmpeg), "-hide_banner", "-i", str(out)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20, check=False,
    )
    assert "2025-04-19T19:40:28+0600" in info.stderr


def test_manual_concat_group_with_single_clip_and_append(env_cfg: AppConfig) -> None:
    db = StateDB(env_cfg.db_path())
    try:
        sid = "s_single_manual"
        in_dir = env_cfg.sources[0]
        v1 = in_dir / "v1.mp4"
        v2 = in_dir / "v2.mp4"
        v1.write_bytes(b"v1")
        v2.write_bytes(b"v2")
        db.save_session(
            sid,
            "2025-05-01T10:00:00",
            {"counts": {}},
            [
                {
                    "path": str(v1),
                    "source_root": str(in_dir),
                    "is_video": 1,
                    "size": 2,
                    "width": 1920,
                    "height": 1080,
                    "duration_sec": 5.0,
                    "date_iso": "2025-05-01T10:00:00+08:00",
                    "date_source": "video:creation_time",
                    "bucket": "keep",
                    "group_id": None,
                    "default_action": "keep",
                },
                {
                    "path": str(v2),
                    "source_root": str(in_dir),
                    "is_video": 1,
                    "size": 2,
                    "width": 1920,
                    "height": 1080,
                    "duration_sec": 6.0,
                    "date_iso": "2025-05-01T10:01:00+08:00",
                    "date_source": "video:creation_time",
                    "bucket": "keep",
                    "group_id": None,
                    "default_action": "keep",
                },
            ],
        )
        items, _ = db.list_session_items(sid)
        id1, id2 = int(items[0]["item_id"]), int(items[1]["item_id"])
        g = db.create_manual_concat_group(sid, [id1], title="Прогулка")
        assert len(g["clips"]) == 1
        assert g["approved"] is False

        g2 = db.update_concat_group(sid, g["group_id"], add_item_ids=[id2])
        assert len(g2["clips"]) == 2
        assert g2["approved"] is True

        db.set_month_target(sid, "2025-05", None, "Жене 12 лет, Еве 6 лет")
        from media_organizer_v2.core.executor import build_apply_plan, concat_review

        _ops, concats, _trash = build_apply_plan(sid, env_cfg, db, "run_test_title")
        assert len(concats) == 1
        assert concats[0].dst.name == "001 2025-05-01 10.00 Жене 12 лет, Еве 6 лет Прогулка.mp4"

        tz = ZoneInfo(env_cfg.timezone)
        assert concat_review([g2], tz) == ("", [])
        db.update_decisions(sid, [{"item_id": id2, "date_override": "2025-07-16"}])
        token, warnings = concat_review(db.list_concat_groups(sid), tz)
        assert token and "16.07.2025" in warnings[0]
        with pytest.raises(ValueError, match="разные дни"):
            apply_session(sid, env_cfg, db)
        assert not db.list_runs() and v1.exists() and v2.exists()
        build_apply_plan(sid, env_cfg, db, "confirmed", confirmed_concat=token)
        db.update_decisions(sid, [{"item_id": id2, "date_override": "2025-07-17"}])
        with pytest.raises(ValueError, match=r"17\.07\.2025"):
            apply_session(sid, env_cfg, db, confirmed_concat=token)
        g3 = db.update_concat_group(sid, g["group_id"], clips=[{"item_id": id2, "included": False}])
        assert concat_review([g3], tz) == ("", [])
    finally:
        db.close()

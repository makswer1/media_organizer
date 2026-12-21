from __future__ import annotations

import shutil
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from conftest import make_jpeg
from media_organizer_v2.config import AppConfig
from media_organizer_v2.core.archive import scan_archive
from media_organizer_v2.core.dates import compute_tz_info
from media_organizer_v2.core.db import StateDB
from media_organizer_v2.core.pipeline import run_scan_pipeline


def test_archive_scanner_keeps_multiple_events_per_month(env_cfg: AppConfig) -> None:
    ev1 = env_cfg.archive_root / "2025-2029" / "2025" / "2025-04"
    ev2 = env_cfg.archive_root / "2025-2029" / "2025" / "2025-04 День рождения"
    make_jpeg(ev1 / "001 2025-04-02 10.00.jpg")
    make_jpeg(ev2 / "005 2025-04-19 16.00 День рождения.jpg")

    db = StateDB(env_cfg.db_path())
    try:
        idx = scan_archive(env_cfg.archive_root, db)
    finally:
        db.close()

    folders = idx.events_by_month[(2025, 4)]
    assert len(folders) == 2
    assert {f.name for f in folders} == {"", "День рождения"}
    assert idx.file_count == 2
    assert len(idx.sha256_set) == 1  # identical bytes share sha256


def test_pipeline_dedup_archive_exact_series_and_cache(env_cfg: AppConfig) -> None:
    src = env_cfg.sources[0]
    # 1. Файл, уже лежащий в архиве -> должен попасть в auto_trash
    arch_file = env_cfg.archive_root / "2025-2029" / "2025" / "2025-04" / "001 2025-04-01 10.00.jpg"
    make_jpeg(arch_file, size=(500, 400), color=(20, 180, 90))
    shutil.copy2(arch_file, src / "20250401_100000.jpg")

    # 2. Точный дубль внутри входящих
    dup1 = make_jpeg(src / "20250410_120000.jpg", size=(480, 360), color=(180, 40, 40))
    shutil.copy2(dup1, src / "IMG-20250410-WA0001.jpg")

    # 3. Серия из 2 похожих фото (одно выше разрешением) -> победит более крупное
    make_jpeg(src / "20250412_150000.jpg", size=(800, 600), color=(40, 90, 200))
    make_jpeg(src / "20250412_150003.jpg", size=(400, 300), color=(40, 90, 200))

    # 4. Мусор (не медиа) должен игнорироваться
    (src / "notes.txt").write_text("hello", encoding="utf-8")

    # 5. Тёмный кадр -> bad
    make_jpeg(src / "20250415_200000.jpg", size=(320, 240), pattern="dark")

    # 6. Битый файл -> auto_trash
    (src / "20250416_100000.jpg").write_bytes(b"")

    db = StateDB(env_cfg.db_path())
    try:
        res1 = run_scan_pipeline(env_cfg, db, enable_faces=False)
        sid = res1["session_id"]
        counts = res1["summary"]["counts"]
        assert counts["auto_trash"] >= 3  # archive dup + exact dup + empty broken
        assert counts["series_groups"] == 1
        assert counts["bad"] == 1

        # Проверяем, что победитель серии — 800x600
        groups, _ = db.list_series_groups(sid)
        assert len(groups) == 1
        winner = next(f for f in groups[0]["files"] if f["effective_action"] == "keep")
        assert Path(winner["path"]).name == "20250412_150000.jpg"

        # Проверяем сброс user_action=None
        loser = next(f for f in groups[0]["files"] if f["effective_action"] == "trash")
        db.update_decisions(sid, [{"item_id": loser["item_id"], "action": "keep"}])
        g_after, _ = db.list_series_groups(sid)
        assert sum(1 for f in g_after[0]["files"] if f["effective_action"] == "keep") == 2
        db.update_decisions(sid, [{"item_id": loser["item_id"], "action": None}])
        g_reset, _ = db.list_series_groups(sid)
        assert sum(1 for f in g_reset[0]["files"] if f["effective_action"] == "keep") == 1

        # Повторный скан из кеша должен сохранять ВСЕ категории и результаты!
        res2 = run_scan_pipeline(env_cfg, db, enable_faces=False)
        assert res2["summary"]["counts"]["bad"] == counts["bad"]
        assert res2["summary"]["counts"]["auto_trash"] == counts["auto_trash"]
        assert res2["summary"]["counts"]["series_groups"] == counts["series_groups"]
    finally:
        db.close()


def test_overlapping_sources_archive_trash_rejected(tmp_path: Path) -> None:
    root = tmp_path / "photos"
    nested = root / "archive"
    trash = tmp_path / "trash"
    root.mkdir()
    nested.mkdir()
    trash.mkdir()

    with pytest.raises(ValidationError):
        AppConfig(sources=[root], archive_root=nested, trash_root=trash, data_dir=tmp_path / "data")
    with pytest.raises(ValidationError):
        AppConfig(sources=[root], archive_root=root, trash_root=trash, data_dir=tmp_path / "data")
    with pytest.raises(ValidationError):
        AppConfig(sources=[tmp_path / "in"], archive_root=nested, trash_root=nested / "bin", data_dir=tmp_path / "data")


def test_timezone_change_invalidates_naive_cache_no_false_diff(env_cfg: AppConfig) -> None:
    src = env_cfg.sources[0]
    make_jpeg(src / "20250419_120000.jpg", size=(400, 300), exif_dt="2025:04:19 12:00:00")

    db = StateDB(env_cfg.db_path())
    try:
        r1 = run_scan_pipeline(env_cfg, db, enable_faces=False)
        items1, _ = db.list_session_items(r1["session_id"])
        assert items1[0]["tz_offset"] is None

        # Switch home timezone to Europe/Moscow (+03:00)
        cfg2 = env_cfg.model_copy(update={"timezone": "Europe/Moscow"})
        r2 = run_scan_pipeline(cfg2, db, enable_faces=False)
        items2, _ = db.list_session_items(r2["session_id"])
        assert items2[0]["date_iso"].startswith("2025-04-19T12:00:00+03:00")
        assert items2[0]["tz_offset"] is None
        tz_info = compute_tz_info(items2[0]["date_iso"], ZoneInfo("Europe/Moscow"), items2[0]["tz_offset"])
        assert tz_info["tz_differs"] is False
    finally:
        db.close()


def test_flat_dark_and_bright_frames_not_grouped_into_series(env_cfg: AppConfig) -> None:
    src = env_cfg.sources[0]
    make_jpeg(src / "20250419_120000.jpg", size=(400, 300), pattern="dark")
    make_jpeg(src / "20250419_120002.jpg", size=(400, 300), pattern="bright")

    db = StateDB(env_cfg.db_path())
    try:
        res = run_scan_pipeline(env_cfg, db, enable_faces=False)
        counts = res["summary"]["counts"]
        assert counts["series_groups"] == 0
        assert counts["bad"] == 2
    finally:
        db.close()


def test_midnight_burst_grouped_into_single_series(env_cfg: AppConfig) -> None:
    src = env_cfg.sources[0]
    make_jpeg(src / "20250419_235958.jpg", size=(640, 480), color=(40, 90, 200))
    make_jpeg(src / "20250420_000002.jpg", size=(320, 240), color=(40, 90, 200))

    db = StateDB(env_cfg.db_path())
    try:
        res = run_scan_pipeline(env_cfg, db, enable_faces=False)
        assert res["summary"]["counts"]["series_groups"] == 1
    finally:
        db.close()


def test_paired_with_bonus_protects_raw_pair_in_exact_dup(env_cfg: AppConfig) -> None:
    import os

    src = env_cfg.sources[0]
    p_orig = make_jpeg(src / "20250419_120000.jpg", size=(640, 480), color=(100, 150, 200))
    (src / "20250419_120000.cr3").write_bytes(b"UNIQUE_RAW")
    p_orphan = make_jpeg(src / "20250419_120001_copy.jpg", size=(640, 480), color=(100, 150, 200))
    shutil.copy2(p_orig, p_orphan)
    # Give orphan an older mtime so only the paired_with bonus saves the JPG+CR3 pair
    os.utime(p_orphan, (1700000000, 1700000000))
    os.utime(p_orig, (1700001000, 1700001000))

    db = StateDB(env_cfg.db_path())
    try:
        res = run_scan_pipeline(env_cfg, db, enable_faces=False)
        items, _ = db.list_session_items(res["session_id"])
        by_name = {Path(it["path"]).name: it for it in items}
        assert by_name["20250419_120000.jpg"]["default_action"] == "keep"
        assert by_name["20250419_120001_copy.jpg"]["default_action"] == "trash"
    finally:
        db.close()

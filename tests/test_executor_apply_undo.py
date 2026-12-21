from __future__ import annotations

import errno
import json
import shutil
import threading
from pathlib import Path
from typing import Any

import pytest

from conftest import make_jpeg
from media_organizer_v2.config import AppConfig
from media_organizer_v2.core.db import StateDB
from media_organizer_v2.core.executor import (
    _parse_paired_paths,
    _safe_move,
    apply_session,
    empty_trash,
    undo_run,
)
from media_organizer_v2.core.pipeline import run_scan_pipeline


def test_apply_pairs_collisions_undo_and_empty_trash(env_cfg: AppConfig) -> None:
    src = env_cfg.sources[0]
    # Live/RAW pair
    make_jpeg(src / "20250419_160600.jpg", size=(600, 400), color=(90, 140, 210))
    (src / "20250419_160600.cr2").write_bytes(b"RAWDATA")
    # Bad dark photo -> trash
    make_jpeg(src / "20250419_170000.jpg", size=(300, 200), pattern="dark")
    # Already existing colliding filename in archive
    existing_dir = env_cfg.archive_root / "2025-2029" / "2025" / "2025-04 Праздник"
    make_jpeg(existing_dir / "001 2025-04-19 16.06 Праздник.jpg", size=(200, 200), color=(10, 10, 10))

    db = StateDB(env_cfg.db_path())
    try:
        res = run_scan_pipeline(env_cfg, db, enable_faces=False)
        sid = res["session_id"]
        db.set_month_target(sid, "2025-04", str(existing_dir), "Праздник")

        apply_res = apply_session(sid, env_cfg, db)
        run_id = apply_res["run_id"]
        assert apply_res["moved"] == 2  # jpg + cr2 pair!
        assert apply_res["trashed"] == 1
        assert apply_res["failed"] == 0

        # Пара получила следующий номер 002 в той же папке
        assert (existing_dir / "002 2025-04-19 16.06 Праздник.jpg").is_file()
        assert (existing_dir / "002 2025-04-19 16.06 Праздник.cr2").is_file()
        # Исходник убран
        assert not (src / "20250419_160600.jpg").exists()
        assert not (src / "20250419_160600.cr2").exists()
        # Тёмное фото в корзине
        trash_dir = Path(apply_res["trash_dir"])
        assert (trash_dir / "20250419_170000.jpg").is_file()
        assert (trash_dir / "manifest.json").is_file()

        # Откат возвращает все 3 файла на место и очищает пустую папку корзины/архива
        undo_res = undo_run(run_id, db, archive_root=env_cfg.archive_root)
        assert undo_res == {"reverted": 3, "skipped": 0, "failed": 0}
        assert (src / "20250419_160600.jpg").is_file()
        assert (src / "20250419_160600.cr2").is_file()
        assert (src / "20250419_170000.jpg").is_file()
        assert not trash_dir.exists()
        sess = db.get_session(sid)
        assert sess is not None and sess["status"] == "ready"

        # Очистка корзины на уже очищенной папке завершается безопасно
        empty_res = empty_trash(run_id, env_cfg, db)
        assert empty_res["status"] == "purged"
        assert not trash_dir.exists()
        assert env_cfg.trash_root.is_dir()
    finally:
        db.close()


def test_safe_move_cross_device_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "a.bin"
    dst = tmp_path / "sub" / "b.bin"
    src.write_bytes(b"hello-world-123456")

    orig_replace = Path.replace

    def fake_replace(self: Path, target: Any) -> Path:
        if self.name.endswith(".mo2part"):
            return orig_replace(self, target)
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(Path, "replace", fake_replace)
    sub_events: list[tuple[float | None, str]] = []
    _safe_move(src, dst, sub_cb=lambda p, d: sub_events.append((p, d)))
    assert not src.exists()
    assert dst.read_bytes() == b"hello-world-123456"
    assert not list(dst.parent.glob("*.mo2part"))
    assert any("Копирование" in d for _, d in sub_events)
    assert any("SHA-256" in d for _, d in sub_events)


def test_safe_move_cleans_mo2part_on_write_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "a.bin"
    dst = tmp_path / "sub" / "b.bin"
    src.write_bytes(b"hello-world-123456")

    orig_replace = Path.replace

    def fake_replace(self: Path, target: Any) -> Path:
        if self.name.endswith(".mo2part"):
            return orig_replace(self, target)
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    orig_fsync = __import__("os").fsync

    def fake_fsync(fd: int) -> None:
        _ = orig_fsync
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(Path, "replace", fake_replace)
    monkeypatch.setattr("media_organizer_v2.core.executor.os.fsync", fake_fsync)
    with pytest.raises(OSError):
        _safe_move(src, dst)
    assert src.is_file()
    assert not dst.exists()
    assert not list(dst.parent.glob("*.mo2part"))


def test_apply_cancelled_and_partial_status_keep_session_ready(env_cfg: AppConfig) -> None:
    src = env_cfg.sources[0]
    make_jpeg(src / "20250419_120000.jpg", size=(400, 300), color=(40, 120, 220))
    make_jpeg(src / "20250419_130000.jpg", size=(400, 300), color=(220, 120, 40))

    db = StateDB(env_cfg.db_path())
    try:
        res = run_scan_pipeline(env_cfg, db, enable_faces=False)
        sid = res["session_id"]

        # Cancel before apply moves files
        ev = threading.Event()
        ev.set()
        cres = apply_session(sid, env_cfg, db, cancel_event=ev)
        assert cres["status"] == "cancelled"
        sess = db.get_session(sid)
        assert sess is not None and sess["status"] == "ready"
        run_row = db.get_run(cres["run_id"])
        assert run_row is not None and run_row["status"] == "cancelled"

        # Remove one file to trigger partial failure on apply
        (src / "20250419_130000.jpg").unlink()
        pres = apply_session(sid, env_cfg, db)
        assert pres["status"] == "partial"
        assert pres["moved"] == 1
        assert pres["failed"] == 1
        sess2 = db.get_session(sid)
        assert sess2 is not None and sess2["status"] == "ready"
        run_row2 = db.get_run(pres["run_id"])
        assert run_row2 is not None and run_row2["status"] == "partial"
    finally:
        db.close()


def test_multi_companion_pair_all_moved_and_undone(env_cfg: AppConfig) -> None:
    src = env_cfg.sources[0]
    make_jpeg(src / "20250419_160600.jpg", size=(600, 400), color=(90, 140, 210))
    (src / "20250419_160600.cr3").write_bytes(b"CR3DATA")
    (src / "20250419_160600.dng").write_bytes(b"DNGDATA")

    assert _parse_paired_paths(json.dumps(["a.cr3", "a.dng"])) == [Path("a.cr3"), Path("a.dng")]
    assert _parse_paired_paths("a.cr3") == [Path("a.cr3")]

    db = StateDB(env_cfg.db_path())
    try:
        res = run_scan_pipeline(env_cfg, db, enable_faces=False)
        sid = res["session_id"]
        apply_res = apply_session(sid, env_cfg, db)
        assert apply_res["moved"] == 3
        assert apply_res["failed"] == 0
        assert not (src / "20250419_160600.jpg").exists()
        assert not (src / "20250419_160600.cr3").exists()
        assert not (src / "20250419_160600.dng").exists()

        undo_res = undo_run(apply_res["run_id"], db, archive_root=env_cfg.archive_root)
        assert undo_res == {"reverted": 3, "skipped": 0, "failed": 0}
        assert (src / "20250419_160600.jpg").is_file()
        assert (src / "20250419_160600.cr3").is_file()
        assert (src / "20250419_160600.dng").is_file()
    finally:
        db.close()


def test_file_suffix_rules_by_nnn_and_date(env_cfg: AppConfig) -> None:
    src = env_cfg.sources[0]
    make_jpeg(src / "20250410_100000.jpg", size=(600, 400), color=(90, 140, 210))
    make_jpeg(src / "20250419_120000.jpg", size=(600, 400), color=(40, 160, 120))
    (src / "20250419_120000.cr3").write_bytes(b"RAWPAIR")
    make_jpeg(src / "20250425_180000.jpg", size=(600, 400), color=(210, 110, 70))

    db = StateDB(env_cfg.db_path())
    try:
        res = run_scan_pipeline(env_cfg, db, enable_faces=False)
        sid = res["session_id"]

        # 1. Range by counter: from NNN=2 to end of month
        db.set_month_target(
            sid,
            "2025-04",
            None,
            "Жене 12 лет",
            file_suffix_rules=[
                {"enabled": True, "mode": "nnn", "from_nnn": 2, "to_nnn": None, "text": "поездка в Омск"}
            ],
        )
        from media_organizer_v2.core.executor import build_apply_plan

        ops, _, _ = build_apply_plan(sid, env_cfg, db, "TEST1")
        names = sorted(op.dst.name for op in ops if op.op_type == "move")
        assert names == [
            "001 2025-04-10 10.00 Жене 12 лет.jpg",
            "002 2025-04-19 12.00 Жене 12 лет, поездка в Омск.cr3",
            "002 2025-04-19 12.00 Жене 12 лет, поездка в Омск.jpg",
            "003 2025-04-25 18.00 Жене 12 лет, поездка в Омск.jpg",
        ]
        # Folder itself stays clean without suffix!
        for op in ops:
            if op.op_type == "move":
                assert op.dst.parent.name == "2025-04 Жене 12 лет"

        # 2. Range by date: from 2025-04-19 to end of month + NNN=1..1 range
        db.set_month_target(
            sid,
            "2025-04",
            None,
            "Жене 12 лет",
            file_suffix_rules=[
                {"enabled": True, "mode": "nnn", "from_nnn": 1, "to_nnn": 1, "text": "(дома)"},
                {"enabled": True, "mode": "date", "from_date": "2025-04-19", "to_date": "", "text": "Омск"},
            ],
        )
        ops2, _, _ = build_apply_plan(sid, env_cfg, db, "TEST2")
        names2 = sorted(op.dst.name for op in ops2 if op.op_type == "move")
        assert names2 == [
            "001 2025-04-10 10.00 Жене 12 лет (дома).jpg",
            "002 2025-04-19 12.00 Жене 12 лет, Омск.cr3",
            "002 2025-04-19 12.00 Жене 12 лет, Омск.jpg",
            "003 2025-04-25 18.00 Жене 12 лет, Омск.jpg",
        ]
    finally:
        db.close()


def test_empty_trash_rejects_outside_root(env_cfg: AppConfig, tmp_path: Path) -> None:
    outside = tmp_path / "important_folder"
    outside.mkdir()
    (outside / "keep.txt").write_text("safe", encoding="utf-8")

    db = StateDB(env_cfg.db_path())
    try:
        db.create_run("r_evil", "s1", "2026-01-01T00:00:00+00:00", str(outside))
        with pytest.raises(PermissionError):
            empty_trash("r_evil", env_cfg, db)
        assert (outside / "keep.txt").is_file()
    finally:
        db.close()
        shutil.rmtree(outside, ignore_errors=True)

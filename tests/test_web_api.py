from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import uvicorn

from conftest import make_jpeg
from media_organizer_v2.config import AppConfig, save_config
from media_organizer_v2.web.app import create_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _req(
    base: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            if "application/json" in ctype:
                return resp.status, json.loads(raw.decode("utf-8"))
            return resp.status, raw
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def _wait_idle(base: str, timeout: float = 15.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _, st = _req(base, "GET", "/api/task")
        if not st["running"]:
            return st
        time.sleep(0.1)
    raise TimeoutError("Task did not finish in time")


def test_full_web_api_flow(env_cfg: AppConfig, tmp_path: Path) -> None:
    src = env_cfg.sources[0]
    p_good = make_jpeg(src / "20250419_120000.jpg", size=(640, 480), color=(40, 120, 220))
    make_jpeg(src / "20250419_120002.jpg", size=(320, 240), color=(40, 120, 220))
    make_jpeg(src / "20250420_090000.jpg", size=(300, 200), pattern="dark")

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
                code, _ = _req(base, "GET", "/api/config")
                if code == 200:
                    break
            except Exception:
                time.sleep(0.05)

        # Static shell
        code, html = _req(base, "GET", "/")
        assert code == 200 and b"Media Organizer" in html

        # Config timezones list & invalid timezone rejection
        code, cfg_data = _req(base, "GET", "/api/config")
        assert code == 200
        pop_ids = {z["id"] for z in cfg_data["timezones"]["popular"]}
        all_ids = {z["id"] for z in cfg_data["timezones"]["all"]}
        assert "Asia/Irkutsk" in pop_ids and "Europe/Moscow" in pop_ids
        assert "Asia/Irkutsk" in all_ids and "Europe/Moscow" in all_ids
        bad_cfg = dict(cfg_data["config"])
        bad_cfg["timezone"] = "Mars/Olympus"
        code, err_res = _req(base, "POST", "/api/config", bad_cfg)
        assert code == 400 and "error" in err_res

        # Scan
        code, _ = _req(base, "POST", "/api/scan")
        assert code == 200
        st = _wait_idle(base)
        assert st["status"] == "done"

        # Session summary
        _, sdata = _req(base, "GET", "/api/session/latest")
        sid = sdata["session"]["session_id"]
        assert sdata["session"]["summary"]["counts"]["series_groups"] == 1
        assert sdata["session"]["summary"]["counts"]["bad"] == 1

        # Thumb (default & custom HD size) + Face crop
        q = urllib.parse.quote(str(p_good), safe="")
        code, thumb = _req(base, "GET", f"/api/thumb?path={q}")
        assert code == 200 and thumb.startswith(b"\xff\xd8")
        code, thumb_hd = _req(base, "GET", f"/api/thumb?path={q}&size=800")
        assert code == 200 and thumb_hd.startswith(b"\xff\xd8")
        code, crop = _req(base, "GET", f"/api/face-crop?path={q}")
        assert code == 200 and crop.startswith(b"\xff\xd8")

        # Forbidden path outside working folders
        code, _ = _req(base, "GET", "/api/media?path=" + urllib.parse.quote("C:\\Windows\\System32\\drivers\\etc\\hosts", safe=""))
        assert code == 403

        # Series & accept-all
        _, ser = _req(base, "GET", f"/api/session/{sid}/series")
        assert ser["total"] == 1
        loser = next(f for f in ser["groups"][0]["files"] if f["effective_action"] == "trash")
        _req(base, "POST", f"/api/session/{sid}/decisions", {"decisions": [{"item_id": loser["item_id"], "action": "keep"}]})
        _, ser2 = _req(base, "GET", f"/api/session/{sid}/series")
        assert ser2["groups"][0]["keep_count"] == 2
        # Reset back to default
        _req(base, "POST", f"/api/session/{sid}/decisions", {"decisions": [{"item_id": loser["item_id"], "action": None}]})
        _, ser3 = _req(base, "GET", f"/api/session/{sid}/series")
        assert ser3["groups"][0]["keep_count"] == 1

        # Folders, suggested name & event name
        _, fdata = _req(base, "GET", f"/api/session/{sid}/folders")
        assert len(fdata["months"]) == 1
        assert fdata["months"][0]["suggested_name"]
        assert fdata["months"][0]["suggested_source"]
        _req(base, "POST", f"/api/session/{sid}/folders", {"month_key": "2025-04", "event_name": "Тест"})

        # Apply preview before move/rename (including media filter & duration_sec)
        code, pdata = _req(base, "GET", f"/api/session/{sid}/apply-preview?scope=keep")
        assert code == 200
        assert pdata["counts"]["keep"] == 1
        assert pdata["counts"]["trash"] == 2
        assert pdata["counts"]["scope_photos"] == 1
        assert pdata["counts"]["scope_videos"] == 0
        assert pdata["months"] == ["2025-04"]
        assert "duration_sec" in pdata["items"][0]
        assert pdata["items"][0]["from_series"] is True
        assert pdata["items"][0]["bucket"] == "series"
        assert "Тест" in pdata["items"][0]["dst_name"]
        assert "2025-04 Тест" in pdata["items"][0]["dst_folder"]
        code, pphoto = _req(base, "GET", f"/api/session/{sid}/apply-preview?scope=keep&media=photo")
        assert code == 200 and pphoto["total"] == 1
        code, pvid = _req(base, "GET", f"/api/session/{sid}/apply-preview?scope=keep&media=video")
        assert code == 200 and pvid["total"] == 0
        code, ptrash = _req(base, "GET", f"/api/session/{sid}/apply-preview?scope=trash")
        assert code == 200 and ptrash["total"] == 2
        q_search = urllib.parse.quote("Тест", safe="")
        code, pq = _req(base, "GET", f"/api/session/{sid}/apply-preview?scope=all&q={q_search}")
        assert code == 200 and pq["total"] == 1

        # Apply
        code, _ = _req(base, "POST", f"/api/session/{sid}/apply")
        assert code == 200
        ast = _wait_idle(base)
        assert ast["status"] == "done"
        run_id = ast["result"]["run_id"]
        assert ast["result"]["moved"] == 1
        assert ast["result"]["trashed"] == 2

        # Runs list & Undo
        _, rdata = _req(base, "GET", "/api/runs")
        assert rdata["runs"][0]["run_id"] == run_id
        _req(base, "POST", f"/api/runs/{run_id}/undo")
        ust = _wait_idle(base)
        assert ust["status"] == "done"
        assert ust["result"]["reverted"] == 3

        # Empty trash
        code, eres = _req(base, "POST", f"/api/runs/{run_id}/empty-trash")
        assert code == 200 and eres["status"] == "purged"
    finally:
        server.should_exit = True
        th.join(timeout=5)


def test_exif_timezone_rename_and_preview_badges(env_cfg: AppConfig, tmp_path: Path) -> None:
    from PIL import Image

    src = env_cfg.sources[0]
    p_msk = src / "travel.jpg"
    make_jpeg(p_msk, size=(640, 480), color=(60, 120, 180))
    with Image.open(p_msk) as img:
        exif = Image.Exif()
        ifd = exif.get_ifd(0x8769)
        ifd[0x9003] = "2025:04:19 14:30:00"
        ifd[0x9011] = "+03:00"
        img.save(p_msk, format="JPEG", exif=exif.tobytes(), quality=95)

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
        st = _wait_idle(base)
        assert st["status"] == "done"

        _, sdata = _req(base, "GET", "/api/session/latest")
        sid = sdata["session"]["session_id"]

        _, fdata = _req(base, "GET", f"/api/session/{sid}/folders")
        assert fdata["tz_diff_total"] == 1
        assert fdata["months"][0]["tz_diff_count"] == 1
        assert fdata["months"][0]["tz_offsets"] == ["UTC+03:00"]

        _, pdata = _req(base, "GET", f"/api/session/{sid}/apply-preview?scope=keep&tz_only=true")
        assert pdata["total"] == 1
        assert pdata["counts"]["scope_tz_diff"] == 1
        assert pdata["items"][0]["tz_differs"] is True
        assert pdata["items"][0]["dst_name"].startswith("001 2025-04-19 14.30")

        _req(base, "POST", f"/api/session/{sid}/apply")
        ast = _wait_idle(base)
        assert ast["status"] == "done"
        moved = list(env_cfg.archive_root.rglob("*.jpg"))
        assert len(moved) == 1
        assert moved[0].name == "001 2025-04-19 14.30.jpg"
    finally:
        server.should_exit = True
        th.join(timeout=5)


def test_kids_age_suggestion_and_enriched_summary_runs(env_cfg: AppConfig, tmp_path: Path) -> None:
    from zoneinfo import ZoneInfo

    from media_organizer_v2.web.app import _compute_kids_age_suggestion

    tz = ZoneInfo("Asia/Irkutsk")
    assert _compute_kids_age_suggestion("2025-07", [{"date_iso": "2025-07-15T12:00:00+08:00"}], tz) == "Жене 12 лет, Еве 6 лет"
    assert _compute_kids_age_suggestion("2025-08", [{"date_iso": "2025-08-10T12:00:00+08:00"}], tz) == "Жене 13 лет, Еве 6 лет"
    assert _compute_kids_age_suggestion("2025-12", [{"date_iso": "2025-12-28T12:00:00+08:00"}], tz) == "Жене 13 лет, Еве 7 лет"
    assert _compute_kids_age_suggestion("2015-09", [{"date_iso": "2015-09-10T12:00:00+08:00"}], tz) == "Жене 3 года"
    assert _compute_kids_age_suggestion("2019-03", [{"date_iso": "2019-03-10T12:00:00+08:00"}], tz) == "Жене 6 лет, Еве 2 месяца"

    src = env_cfg.sources[0]
    make_jpeg(src / "20250810_120000.jpg", size=(640, 480), color=(60, 120, 180))
    make_jpeg(src / "20250811_120000.jpg", size=(300, 200), pattern="dark")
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
        st = _wait_idle(base)
        assert st["status"] == "done"

        _, sdata = _req(base, "GET", "/api/session/latest")
        sid = sdata["session"]["session_id"]
        sc = sdata["session"]["summary"]["counts"]
        sb = sdata["session"]["summary"]["bytes"]
        assert sc["total_photos"] == 2
        assert sc["total_videos"] == 0
        assert sc["effective_keep_photos"] == 1
        assert sc["effective_trash_photos"] == 1
        assert sb["effective_keep_photos"] > 0
        assert sb["effective_trash_photos"] > 0

        _, fdata = _req(base, "GET", f"/api/session/{sid}/folders")
        assert fdata["months"][0]["kids_age_suggestion"] == "Жене 13 лет, Еве 6 лет"

        # Save range-based file suffix rule and verify roundtrip in folders + apply-preview
        code, _ = _req(
            base,
            "POST",
            f"/api/session/{sid}/folders",
            {
                "month_key": "2025-08",
                "event_name": "Жене 13 лет, Еве 6 лет",
                "file_suffix_rules": [
                    {
                        "enabled": True,
                        "mode": "date",
                        "from_date": "2025-08-10",
                        "to_date": "",
                        "text": "поездка в Омск",
                    }
                ],
            },
        )
        assert code == 200
        _, fdata2 = _req(base, "GET", f"/api/session/{sid}/folders")
        assert fdata2["months"][0]["file_suffix_rules"][0]["text"] == "поездка в Омск"
        _, pdata2 = _req(base, "GET", f"/api/session/{sid}/apply-preview?scope=keep")
        assert "поездка в Омск" in pdata2["items"][0]["dst_name"]
        assert "поездка в Омск" not in pdata2["items"][0]["dst_folder"]

        _req(base, "POST", f"/api/session/{sid}/apply")
        ast = _wait_idle(base)
        assert ast["status"] == "done"

        _, rdata = _req(base, "GET", "/api/runs")
        run0 = rdata["runs"][0]
        assert run0["moved_photos"] == 1
        assert run0["moved_videos"] == 0
        assert run0["trashed_photos"] == 1
        assert run0["trashed_videos"] == 0
        assert len(run0["target_folders"]) == 1
        assert run0["target_folders"][0]["count"] == 1
        assert "2025-08" in run0["target_folders"][0]["folder"]
    finally:
        server.should_exit = True
        th.join(timeout=5)


def test_security_csrf_target_folder_reapply_and_preview_image(env_cfg: AppConfig, tmp_path: Path) -> None:
    from PIL import Image

    src = env_cfg.sources[0]
    p_jpg = make_jpeg(src / "20250419_120000.jpg", size=(640, 480), color=(40, 120, 220))
    make_jpeg(src / "20250419_130000.jpg", size=(300, 200), pattern="dark")

    # Optional HEIC preview-image test if pillow-heif is installed
    p_heic: Path | None = None
    try:
        from media_organizer_v2.core.image_io import ensure_heif_registered

        if ensure_heif_registered():
            p_heic = src / "20250419_140000.heic"
            tmp_src = make_jpeg(tmp_path / "heic_src.jpg", size=(320, 480), color=(60, 160, 90))
            with Image.open(tmp_src) as himg:
                himg.transpose(Image.Transpose.FLIP_LEFT_RIGHT).save(p_heic, format="HEIF")
    except Exception:
        p_heic = None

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

        # Config diagnostics include sources_status & archive_exists
        code, cfg_res = _req(base, "GET", "/api/config")
        assert code == 200
        assert cfg_res["diagnostics"]["archive_exists"] is True
        assert cfg_res["diagnostics"]["sources_status"][0]["exists"] is True

        # CSRF checks
        code, _ = _req(base, "POST", "/api/scan", extra_headers={"Origin": "https://evil.example"})
        assert code == 403
        code, _ = _req(base, "POST", "/api/scan", extra_headers={"Origin": base})
        assert code == 403

        # Local Origin + X-MO2-Client succeeds
        code, _ = _req(base, "POST", "/api/scan", extra_headers={"Origin": base, "X-MO2-Client": "1"})
        assert code == 200
        st = _wait_idle(base)
        assert st["status"] == "done"

        _, sdata = _req(base, "GET", "/api/session/latest")
        sid = sdata["session"]["session_id"]

        # target_folder outside archive_root -> 403
        outside = str(tmp_path / "outside_archive")
        code, _ = _req(base, "POST", f"/api/session/{sid}/folders", {"month_key": "2025-04", "target_folder": outside})
        assert code == 403

        # apply-preview strips PREVIEW\ prefix for trash items
        _, ptrash = _req(base, "GET", f"/api/session/{sid}/apply-preview?scope=trash")
        assert ptrash["total"] == 1
        assert not ptrash["items"][0]["dst_folder"].startswith("PREVIEW")
        assert ptrash["items"][0]["dst_folder"].startswith("Корзина")

        # /api/preview-image works for JPEG and HEIC
        q_jpg = urllib.parse.quote(str(p_jpg), safe="")
        code, body_jpg = _req(base, "GET", f"/api/preview-image?path={q_jpg}")
        assert code == 200 and body_jpg.startswith(b"\xff\xd8")
        if p_heic is not None:
            q_heic = urllib.parse.quote(str(p_heic), safe="")
            code, body_heic = _req(base, "GET", f"/api/preview-image?path={q_heic}")
            assert code == 200 and body_heic.startswith(b"\xff\xd8")

        # Apply -> second Apply returns HTTP 409
        code, _ = _req(base, "POST", f"/api/session/{sid}/apply")
        assert code == 200
        ast = _wait_idle(base)
        assert ast["status"] == "done"
        code, _ = _req(base, "POST", f"/api/session/{sid}/apply")
        assert code == 409
    finally:
        server.should_exit = True
        th.join(timeout=5)

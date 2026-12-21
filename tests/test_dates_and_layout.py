from __future__ import annotations

import json
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

from media_organizer_v2.core.dates import (
    MediaMetadata,
    _infer_video_tz_from_filename,
    _parse_exif_dt,
    _parse_video_ct,
    _read_exiftool_fallback,
    _read_photo_pillow,
    _read_video_ffmpeg,
    _read_video_ffprobe,
    compute_tz_info,
    is_media_file,
    is_messenger_name,
    is_screenshot_name,
    parse_filename_date,
)
from media_organizer_v2.core.paths import (
    build_month_rel_folder,
    find_binary,
    five_year_bucket,
    format_archive_filename,
    plural_ru,
    sanitize_component,
)

TZ = ZoneInfo("Asia/Irkutsk")


@pytest.mark.parametrize(
    ("name", "expected_prefix", "expected_src"),
    [
        ("20250419_160623.jpg", "2025-04-19T16:06:23", "filename:ymd_hms"),
        ("20250419_160623_456.jpg", "2025-04-19T16:06:23", "filename:ymd_hms"),
        ("2025-04-19 16.06.jpg", "2025-04-19T16:06:00", "filename:iso_hms"),
        ("IMG-20250502-WA0012.jpg", "2025-05-02T00:00:00", "filename:wa"),
        ("VID-20250503-WA0005.mp4", "2025-05-03T00:00:00", "filename:wa"),
        ("photo_12@07-06-2024_18-30-15.jpg", "2024-06-07T18:30:15", "filename:telegram"),
        ("2023-11-25.jpg", "2023-11-25T00:00:00", "filename:iso_date"),
    ],
)
def test_parse_filename_dates(name: str, expected_prefix: str, expected_src: str) -> None:
    res = parse_filename_date(name, TZ)
    assert res is not None
    dt, src = res
    assert dt.isoformat().startswith(expected_prefix)
    assert src == expected_src


def test_bad_dates_rejected() -> None:
    assert parse_filename_date("1970-01-01.jpg", TZ) is None
    assert parse_filename_date("2000-01-01.jpg", TZ) is None
    assert parse_filename_date("1985-05-05.jpg", TZ) is None
    assert parse_filename_date("2099-05-05.jpg", TZ) is None


def test_media_allowlist_and_classifiers() -> None:
    assert is_media_file(Path("a.jpg"))
    assert is_media_file(Path("b.HEIC"))
    assert is_media_file(Path("c.mp4"))
    assert is_media_file(Path("d.CR3"))
    assert not is_media_file(Path("notes.txt"))
    assert not is_media_file(Path("doc.pdf"))
    assert not is_media_file(Path("archive.zip"))

    assert is_screenshot_name("Screenshot_20250502.png")
    assert is_screenshot_name("015 Screenshot_20250502.jpg")
    assert is_messenger_name("IMG-20250101-WA0001.jpg")
    assert is_messenger_name("VID-20250101-WA0002.mp4")


def test_archive_layout_and_sanitize() -> None:
    assert five_year_bucket(2025) == "2025-2029"
    assert five_year_bucket(2030) == "2030-2034"
    assert sanitize_component('A:B*C?"<>|  ') == "A B C"
    assert sanitize_component("CON") == "_CON"

    rel = build_month_rel_folder(2025, 4, "Жене 12 лет, Еве 6 лет")
    assert rel == Path("2025-2029") / "2025" / "2025-04 Жене 12 лет, Еве 6 лет"

    dt = datetime(2025, 4, 19, 16, 6, tzinfo=TZ)
    assert (
        format_archive_filename(dt, nnn=4, width=3, ext=".jpg", event_name="Жене 12 лет")
        == "004 2025-04-19 16.06 Жене 12 лет.jpg"
    )
    assert format_archive_filename(dt, nnn=1000, width=4, ext=".mp4") == "1000 2025-04-19 16.06.mp4"


def _save_jpeg_with_exif_tz(path: Path, dto: str, offset: str) -> None:
    img = Image.new("RGB", (320, 240), (90, 140, 200))
    exif = Image.Exif()
    ifd = exif.get_ifd(0x8769)
    ifd[0x9003] = dto
    ifd[0x9011] = offset
    img.save(path, format="JPEG", exif=exif.tobytes())


def test_exif_timezone_preserved_and_diff_computed(tmp_path: Path) -> None:
    p_msk = tmp_path / "msk.jpg"
    _save_jpeg_with_exif_tz(p_msk, "2025:04:19 14:30:00", "+03:00")
    meta = _read_photo_pillow(p_msk, TZ)
    assert meta.date is not None
    assert meta.date.isoformat() == "2025-04-19T14:30:00+03:00"
    assert meta.tz_offset == "+03:00"
    info = compute_tz_info(meta.date.isoformat(), TZ)
    assert info["tz_differs"] is True
    assert info["tz_offset"] == "UTC+03:00"
    assert info["tz_home_offset"] == "UTC+08:00"
    assert info["tz_diff_hours"] == -5.0
    assert "UTC+03:00" in info["tz_diff_label"]

    p_home = tmp_path / "home.jpg"
    _save_jpeg_with_exif_tz(p_home, "2025:04:19 14:30:00", "+08:00")
    meta_home = _read_photo_pillow(p_home, TZ)
    assert meta_home.date is not None
    info_home = compute_tz_info(meta_home.date.isoformat(), TZ)
    assert info_home["tz_differs"] is False
    assert info_home["tz_diff_hours"] == 0.0


def test_parse_exif_and_video_timezone_offsets(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    dt, off = _parse_exif_dt("2025:04:19 09:15:00", "+03:00", TZ)
    assert dt is not None and dt.isoformat() == "2025-04-19T09:15:00+03:00"
    assert off == "+03:00"

    dt_inline, off_inline = _parse_exif_dt("2025-04-19T09:15:00+05:30", None, TZ)
    assert dt_inline is not None and dt_inline.isoformat() == "2025-04-19T09:15:00+05:30"
    assert off_inline == "+05:30"

    dt_z, off_z = _parse_video_ct("2025-04-19T02:00:00Z", TZ)
    assert dt_z is not None and dt_z.isoformat() == "2025-04-19T10:00:00+08:00"
    assert off_z is None

    fake_stderr = (
        "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'clip.mov':\n"
        "  Metadata:\n"
        "    creation_time   : 2025-04-19T11:30:00.000000Z\n"
        "    com.apple.quicktime.creationdate: 2025-04-19T14:30:00+0300\n"
        "  Duration: 00:00:05.00, start: 0.000000, bitrate: 1000 kb/s\n"
        "  Stream #0:0: Video: h264, yuv420p, 1920x1080, 30 fps\n"
    )

    def _fake_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=fake_stderr)

    monkeypatch.setattr("media_organizer_v2.core.dates.find_binary", lambda _n: Path("ffmpeg"))
    monkeypatch.setattr("media_organizer_v2.core.dates.subprocess.run", _fake_run)
    vmeta = _read_video_ffmpeg(tmp_path / "clip.mov", TZ)
    assert vmeta.date is not None
    assert vmeta.date.isoformat() == "2025-04-19T14:30:00+03:00"
    assert vmeta.tz_offset == "+03:00"
    assert vmeta.width == 1920 and vmeta.height == 1080


def test_samsung_android_tz_and_space_date_in_ffmpeg_and_ffprobe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    samsung_stderr = (
        "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from '20250429_193924.mp4':\n"
        "  Metadata:\n"
        "    creation_time   : 2025-04-29T13:40:28.000000Z\n"
        "    com.samsung.android.utc_offset: +0600\n"
        "  Duration: 00:01:02.73, start: 0.000000, bitrate: 15000 kb/s\n"
        "  Stream #0:0: Video: hevc, yuv420p, 1920x1080, 30 fps\n"
    )
    space_stderr = (
        "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'space.mov':\n"
        "  Metadata:\n"
        "    com.apple.quicktime.creationdate: 2025-04-19 14:30:00+0300\n"
        "  Duration: 00:00:05.00, start: 0.000000, bitrate: 1000 kb/s\n"
        "  Stream #0:0: Video: h264, yuv420p, 1280x720, 30 fps\n"
    )
    payloads = [samsung_stderr, space_stderr]

    def _fake_ffmpeg(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=payloads.pop(0))

    monkeypatch.setattr("media_organizer_v2.core.dates.find_binary", lambda _n: Path("ffmpeg"))
    monkeypatch.setattr("media_organizer_v2.core.dates.subprocess.run", _fake_ffmpeg)

    s_meta = _read_video_ffmpeg(tmp_path / "20250429_193924.mp4", TZ)
    assert s_meta.date is not None
    assert s_meta.date.isoformat() == "2025-04-29T19:40:28+06:00"
    assert s_meta.tz_offset == "+06:00"

    sp_meta = _read_video_ffmpeg(tmp_path / "space.mov", TZ)
    assert sp_meta.date is not None
    assert sp_meta.date.isoformat() == "2025-04-19T14:30:00+03:00"
    assert sp_meta.tz_offset == "+03:00"

    probe_json = json.dumps(
        {
            "format": {
                "duration": "62.73",
                "tags": {
                    "creation_time": "2025-04-29T13:40:28.000000Z",
                    "com.samsung.android.utc_offset": "+0600",
                },
            },
            "streams": [{"codec_type": "video", "width": 1920, "height": 1080}],
        }
    )
    monkeypatch.setattr("media_organizer_v2.core.dates.find_binary", lambda n: Path(n))
    monkeypatch.setattr(
        "media_organizer_v2.core.dates.subprocess.run",
        lambda *_a, **_kw: subprocess.CompletedProcess(args=[], returncode=0, stdout=probe_json, stderr=""),
    )
    p_meta = _read_video_ffprobe(tmp_path / "20250429_193924.mp4", TZ)
    assert p_meta.date is not None
    assert p_meta.date.isoformat() == "2025-04-29T19:40:28+06:00"
    assert p_meta.tz_offset == "+06:00"


def test_infer_video_tz_from_filename_android_end_of_recording() -> None:
    # UTC end-of-recording: 13:40:28Z, duration 63s => start ~13:39:25Z, filename 19:39:24 => +06:00
    meta = MediaMetadata(
        date=datetime.fromisoformat("2025-04-29T21:40:28+08:00"),
        date_source="video:creation_time",
        tz_offset=None,
        duration_sec=63.0,
    )
    _infer_video_tz_from_filename(meta, "20250429_193924.mp4", TZ)
    assert meta.tz_offset == "+06:00"
    assert meta.date is not None
    assert meta.date.isoformat().startswith("2025-04-29T19:39:25+06:00")


def test_tiff_timezone_offset_and_explicit_empty_tz_info(tmp_path: Path) -> None:
    p = tmp_path / "tiff_tz.jpg"
    img = Image.new("RGB", (160, 120), (100, 120, 140))
    exif = Image.Exif()
    ifd = exif.get_ifd(0x8769)
    ifd[0x9003] = "2025:04:19 11:00:00"
    ifd[0x882A] = 3
    img.save(p, format="JPEG", exif=exif.tobytes())

    meta = _read_photo_pillow(p, TZ)
    assert meta.date is not None
    assert meta.date.isoformat() == "2025-04-19T11:00:00+03:00"
    assert meta.tz_offset == "+03:00"

    # Naive file (explicit_tz_offset == "") must NOT show tz_differs even if home tz changed
    info = compute_tz_info("2025-04-19T11:00:00+08:00", ZoneInfo("Europe/Moscow"), explicit_tz_offset="")
    assert info["tz_differs"] is False


def test_exiftool_utf8_argfile_cyrillic_and_emoji(tmp_path: Path) -> None:
    if find_binary("exiftool") is None:
        pytest.skip("exiftool missing")
    folder = tmp_path / "Отпуск_🌅"
    folder.mkdir()
    p = folder / "фото_тест.jpg"
    img = Image.new("RGB", (160, 120), (50, 100, 150))
    exif = Image.Exif()
    ifd = exif.get_ifd(0x8769)
    ifd[0x9003] = "2025:04:19 14:30:00"
    ifd[0x9011] = "+03:00"
    img.save(p, format="JPEG", exif=exif.tobytes())

    meta = _read_exiftool_fallback(p, TZ)
    assert meta.date is not None
    assert meta.date.isoformat() == "2025-04-19T14:30:00+03:00"
    assert meta.tz_offset == "+03:00"


def test_plural_ru_and_suffix_sanitization() -> None:
    assert plural_ru(1, ("клип", "клипа", "клипов")) == "клип"
    assert plural_ru(2, ("клип", "клипа", "клипов")) == "клипа"
    assert plural_ru(6, ("клип", "клипа", "клипов")) == "клипов"
    assert plural_ru(11, ("клип", "клипа", "клипов")) == "клипов"
    assert plural_ru(21, ("клип", "клипа", "клипов")) == "клип"
    assert plural_ru(24, ("клип", "клипа", "клипов")) == "клипа"

    dt = datetime(2025, 4, 19, 16, 6, tzinfo=TZ)
    assert (
        format_archive_filename(dt, nnn=1, width=3, ext=".mp4", suffix=" bad:name?")
        == "001 2025-04-19 16.06 bad name.mp4"
    )

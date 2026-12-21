from __future__ import annotations

from pathlib import Path

from conftest import make_jpeg
from media_organizer_v2.config import CULL_PRESETS
from media_organizer_v2.core.image_io import make_face_crop_bytes, open_upright
from media_organizer_v2.core.pipeline import _detect_issues, _Entry, _is_screenshot
from media_organizer_v2.core.quality import analyze_photo


def test_open_upright_applies_exif_orientation(tmp_path: Path) -> None:
    # Создаём landscape 400x200 с Orientation=6 (поворот 90° CW -> должно стать 200x400)
    p = make_jpeg(tmp_path / "rot.jpg", size=(400, 200), orientation=6)
    img = open_upright(p)
    try:
        assert img.size == (200, 400)
    finally:
        img.close()


def test_truncated_image_detected_as_broken(tmp_path: Path) -> None:
    p = tmp_path / "broken.jpg"
    p.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 40)
    pq = analyze_photo(p, face_analyzer=None)
    assert pq.is_broken is True


def test_dark_and_overexposed_detected(tmp_path: Path) -> None:
    dark_p = make_jpeg(tmp_path / "dark.jpg", pattern="dark")
    bright_p = make_jpeg(tmp_path / "bright.jpg", pattern="bright")
    pq_dark = analyze_photo(dark_p, face_analyzer=None)
    pq_bright = analyze_photo(bright_p, face_analyzer=None)

    preset = CULL_PRESETS["balanced"]
    e_dark = _Entry(
        dark_p, tmp_path, dark_p.stat().st_size, 0, 0.0, False, pq_dark.__dict__
    )
    e_bright = _Entry(
        bright_p, tmp_path, bright_p.stat().st_size, 0, 0.0, False, pq_bright.__dict__
    )
    dark_codes = [c for c, _ in _detect_issues(e_dark, preset)]
    bright_codes = [c for c, _ in _detect_issues(e_bright, preset)]
    assert "dark_or_overexposed" in dark_codes
    assert "dark_or_overexposed" in bright_codes


def test_portrait_bokeh_not_marked_blurry(tmp_path: Path) -> None:
    p = tmp_path / "portrait.jpg"
    cache = {
        "sharpness": 20.0,
        "blur_kind": "defocus",
        "exposure": 0.0,
        "dark_frac": 0.0,
        "bright_frac": 0.0,
        "face_count": 1,
        "face_sharpness": 260.0,
        "face_area_ratio": 0.12,
        "eyes_closed": False,
    }
    e = _Entry(p, tmp_path, 1000, 0, 0.0, False, cache)
    codes = [c for c, _ in _detect_issues(e, CULL_PRESETS["balanced"])]
    assert "blurry" not in codes


def test_jpeg_1080x1920_not_flagged_as_screenshot(tmp_path: Path) -> None:
    p = tmp_path / "vertical.jpg"
    e = _Entry(p, tmp_path, 1000, 0, 0.0, False, {"width": 1080, "height": 1920})
    assert not _is_screenshot(e)
    p_png = tmp_path / "screen.png"
    e_png = _Entry(p_png, tmp_path, 1000, 0, 0.0, False, {"width": 1080, "height": 1920})
    assert _is_screenshot(e_png)


def test_face_crop_returns_jpeg(tmp_path: Path) -> None:
    p = make_jpeg(tmp_path / "pic.jpg", size=(600, 400))
    data = make_face_crop_bytes(p, (0.25, 0.25, 0.55, 0.65), size=256)
    assert data.startswith(b"\xff\xd8")
    data_center = make_face_crop_bytes(p, None, size=256)
    assert data_center.startswith(b"\xff\xd8")

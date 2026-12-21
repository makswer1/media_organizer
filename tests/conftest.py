from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

from media_organizer_v2.config import AppConfig


def make_jpeg(
    path: Path,
    size: tuple[int, int] = (400, 300),
    *,
    color: tuple[int, int, int] = (120, 150, 180),
    pattern: str = "checker",
    exif_dt: str | None = None,
    orientation: int | None = None,
    quality: int = 92,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if pattern == "checker":
        y, x = np.indices((size[1], size[0]))
        cell = max(8, size[0] // 16)
        arr = np.zeros((size[1], size[0], 3), dtype=np.uint8)
        mask = ((x // cell + y // cell) % 2) == 0
        arr[mask] = color
        arr[~mask] = (max(0, color[0] - 80), max(0, color[1] - 80), max(0, color[2] - 80))
        img = Image.fromarray(arr, mode="RGB")
        draw = ImageDraw.Draw(img)
        pad = max(8, size[0] // 20)
        draw.rectangle([pad, pad, size[0] - pad, size[1] - pad], outline=(240, 240, 240), width=max(2, size[0] // 100))
        draw.line([0, 0, size[0], size[1]], fill=(255, 220, 100), width=max(2, size[0] // 120))
    elif pattern == "dark":
        img = Image.new("RGB", size, (2, 2, 2))
    elif pattern == "bright":
        img = Image.new("RGB", size, (254, 254, 254))
    else:
        img = Image.new("RGB", size, color)

    exif = img.getexif()
    if orientation is not None:
        exif[0x0112] = orientation
    if exif_dt is not None:
        exif[0x0132] = exif_dt
        exif.get_ifd(0x8769)[0x9003] = exif_dt
    exif_bytes = exif.tobytes() if (exif_dt or orientation) else None
    if exif_bytes:
        img.save(path, format="JPEG", quality=quality, exif=exif_bytes)
    else:
        img.save(path, format="JPEG", quality=quality)
    return path


@pytest.fixture
def env_cfg(tmp_path: Path) -> AppConfig:
    src = tmp_path / "in"
    archive = tmp_path / "archive"
    trash = tmp_path / "trash"
    data = tmp_path / "data"
    src.mkdir()
    archive.mkdir()
    trash.mkdir()
    data.mkdir()
    return AppConfig(
        sources=[src],
        archive_root=archive,
        trash_root=trash,
        data_dir=data,
        skip_recent_seconds=0,
        timezone="Asia/Irkutsk",
    )

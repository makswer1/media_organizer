"""Единая загрузка изображений (HEIC + exif_transpose), превью и кроп лиц 1:1."""

from __future__ import annotations

import contextlib
import io
import logging
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageOps

from .paths import find_binary, long_path

log = logging.getLogger(__name__)

_HEIF_REGISTERED = False
_RAW_PREVIEW_EXTS = frozenset({".cr2", ".cr3", ".nef", ".arw", ".dng", ".raf", ".orf", ".rw2"})


def _extract_raw_preview_bytes(path: Path) -> bytes | None:
    """Извлекает встроенное JPEG-превью из RAW через exiftool (UTF-8 argfile)."""
    exiftool = find_binary("exiftool")
    if exiftool is None:
        return None
    for tag in ("-PreviewImage", "-JpgFromRaw", "-OtherImage"):
        tmp_args: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", suffix=".args", delete=False
            ) as tf:
                tf.write(f"-b\n{tag}\n--\n{path}\n")
                tmp_args = Path(tf.name)
            res = subprocess.run(
                [str(exiftool), "-charset", "filename=utf8", "-@", str(tmp_args)],
                capture_output=True,
                timeout=20,
                check=False,
            )
            if res.returncode == 0 and res.stdout and res.stdout.startswith(b"\xff\xd8"):
                return res.stdout
        except Exception as exc:
            log.debug("extract raw preview error %s (%s): %s", path, tag, exc)
        finally:
            if tmp_args is not None:
                tmp_args.unlink(missing_ok=True)
    return None


def ensure_heif_registered() -> bool:
    global _HEIF_REGISTERED
    if _HEIF_REGISTERED:
        return True
    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
        _HEIF_REGISTERED = True
        return True
    except Exception:
        return False


ensure_heif_registered()


def open_upright(path: Path) -> Image.Image:
    """Открывает изображение, полностью декодирует (ловит обрезанные файлы) и поворачивает по EXIF."""
    ensure_heif_registered()
    with Image.open(long_path(path)) as raw:
        raw.load()
        transposed = ImageOps.exif_transpose(raw)
        if transposed.mode not in ("RGB", "RGBA", "L"):
            return transposed.convert("RGB")
        return transposed.copy()


def _to_rgb(img: Image.Image) -> Image.Image:
    if img.mode == "RGB":
        return img
    if img.mode == "RGBA":
        bg = Image.new("RGB", img.size, (18, 18, 22))
        bg.paste(img, mask=img.split()[3])
        return bg
    return img.convert("RGB")


def extract_video_frame(path: Path, out_jpg: Path, *, seek_sec: float = 0.5) -> bool:
    ffmpeg = find_binary("ffmpeg")
    if ffmpeg is None:
        return False
    for ss in (seek_sec, 0.0):
        cmd = [
            str(ffmpeg),
            "-v",
            "error",
            "-y",
            "-ss",
            f"{ss:.2f}",
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-q:v",
            "3",
            str(out_jpg),
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=20, check=False)
            if res.returncode == 0 and out_jpg.is_file() and out_jpg.stat().st_size > 0:
                return True
        except Exception as e:
            log.debug("extract_video_frame error %s: %s", path, e)
    return False


def make_thumbnail_bytes(
    path: Path,
    *,
    max_size: int = 480,
    is_video: bool = False,
    quality: int = 90,
) -> bytes:
    """Генерирует JPEG-превью для фото, RAW или видео."""
    if is_video:
        with tempfile.TemporaryDirectory(prefix="mo2_vth_") as td:
            frame_jpg = Path(td) / "frame.jpg"
            if not extract_video_frame(path, frame_jpg):
                raise RuntimeError(f"Не удалось извлечь кадр из видео: {path}")
            with Image.open(frame_jpg) as raw_v:
                rgb_v = _to_rgb(raw_v)
                rgb_v.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
                buf_v = io.BytesIO()
                rgb_v.save(buf_v, format="JPEG", quality=quality)
                return buf_v.getvalue()

    try:
        img = open_upright(path)
    except Exception:
        if path.suffix.lower() in _RAW_PREVIEW_EXTS:
            raw_jpg = _extract_raw_preview_bytes(path)
            if raw_jpg:
                with Image.open(io.BytesIO(raw_jpg)) as raw_im:
                    transposed = ImageOps.exif_transpose(raw_im)
                    rgb_r = _to_rgb(transposed)
                    rgb_r.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
                    buf_r = io.BytesIO()
                    rgb_r.save(buf_r, format="JPEG", quality=quality)
                    return buf_r.getvalue()
        raise
    try:
        rgb = _to_rgb(img)
        rgb.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=quality)
        return buf.getvalue()
    finally:
        with contextlib.suppress(Exception):
            img.close()


def make_preview_image_bytes(
    path: Path,
    *,
    max_size: int = 2560,
    quality: int = 90,
) -> bytes:
    """Генерирует крупный upright JPEG для просмотра HEIC/TIFF/RAW в сравнении и лайтбоксе."""
    return make_thumbnail_bytes(path, max_size=max_size, is_video=False, quality=quality)


def make_face_crop_bytes(
    path: Path,
    bbox: tuple[float, float, float, float] | None,
    *,
    size: int = 512,
    pad_ratio: float = 0.60,
    quality: int = 88,
) -> bytes:
    """Кропает лицо (или центр кадра, если лиц нет) из полноразмерного upright-оригинала."""
    img = open_upright(path)
    try:
        rgb = _to_rgb(img)
        w, h = rgb.size
        if w == 0 or h == 0:
            raise RuntimeError("Пустое изображение")

        if bbox is not None:
            bx1, by1, bx2, by2 = bbox
            bw = max(0.02, bx2 - bx1) * w
            bh = max(0.02, by2 - by1) * h
            cx = ((bx1 + bx2) / 2.0) * w
            cy = ((by1 + by2) / 2.0) * h
            side = max(bw, bh) * (1.0 + pad_ratio * 2.0)
            side = min(side, float(max(w, h)))
            # Если сторона меньше целевого size, не размываем лишним апскейлом слишком сильно,
            # но отдаём квадратный кроп минимум side
            half = side / 2.0
            x0 = max(0.0, cx - half)
            y0 = max(0.0, cy - half)
            x1 = min(float(w), x0 + side)
            y1 = min(float(h), y0 + side)
            # Сдвигаем назад при упоре в правый/нижний край
            x0 = max(0.0, x1 - side)
            y0 = max(0.0, y1 - side)
            crop = rgb.crop((int(x0), int(y0), int(max(x0 + 1, x1)), int(max(y0 + 1, y1))))
        else:
            side_i = min(w, h)
            x0_i = (w - side_i) // 2
            y0_i = (h - side_i) // 2
            crop = rgb.crop((x0_i, y0_i, x0_i + side_i, y0_i + side_i))

        if crop.size[0] > size or crop.size[1] > size:
            crop.thumbnail((size, size), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        crop.save(buf, format="JPEG", quality=quality)
        return buf.getvalue()
    finally:
        with contextlib.suppress(Exception):
            img.close()

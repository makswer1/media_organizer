"""Единый проход оценки фото: pHash, технические метрики и лица (MediaPipe)."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from .image_io import open_upright
from .paths import find_model

log = logging.getLogger(__name__)

_OVEREXPOSED = 245
_UNDEREXPOSED = 10
_MOTION_BLUR_RATIO = 1.8
_NOISE_MAX_STD = 15.0
_BLINK_THRESHOLD = 0.45
_SMILE_THRESHOLD = 0.30


@dataclass
class PhotoQuality:
    is_broken: bool = False
    width: int | None = None
    height: int | None = None
    phash: str | None = None
    color_sig: str | None = None
    sharpness: float | None = None
    blur_kind: str = "none"
    exposure: float = 0.0
    dark_frac: float = 0.0
    bright_frac: float = 0.0
    noise: float = 0.0
    contrast: float = 0.0
    face_count: int | None = None
    eyes_closed: bool | None = None
    smile: bool | None = None
    face_sharpness: float | None = None
    face_area_ratio: float | None = None
    face_bbox_json: str | None = None


def compute_color_sig(rgb_img: Image.Image) -> str:
    """Компактная нормализованная HSV-гистограмма (12 H + 6 S) для коротких серий."""
    small = rgb_img.resize((128, 128), Image.Resampling.BILINEAR)
    hsv = np.asarray(small.convert("HSV"), dtype=np.float32)
    h_hist, _ = np.histogram(hsv[:, :, 0], bins=12, range=(0, 256))
    s_hist, _ = np.histogram(hsv[:, :, 1], bins=6, range=(0, 256))
    h_norm = h_hist / max(1.0, float(h_hist.sum()))
    s_norm = s_hist / max(1.0, float(s_hist.sum()))
    vals = [float(v) for v in h_norm] + [float(v) for v in s_norm]
    return ",".join(f"{v:.4f}" for v in vals)


def color_hist_similarity(sig_a: str | None, sig_b: str | None) -> float | None:
    """Сходство двух HSV-гистограмм (0..1): 0.65 * Hue + 0.35 * Saturation."""
    if not sig_a or not sig_b:
        return None
    try:
        va = np.fromstring(sig_a, sep=",", dtype=np.float32)
        vb = np.fromstring(sig_b, sep=",", dtype=np.float32)
        if va.size != 18 or vb.size != 18:
            return None
        h_sim = 1.0 - 0.5 * float(np.abs(va[:12] - vb[:12]).sum())
        s_sim = 1.0 - 0.5 * float(np.abs(va[12:] - vb[12:]).sum())
        return max(0.0, min(1.0, 0.65 * h_sim + 0.35 * s_sim))
    except Exception:
        return None


def compute_technical_from_gray(gray_arr: np.ndarray[Any, Any]) -> dict[str, Any]:
    """Считает резкость, тип размытия, экспозицию, долю чёрного/белого, шум и контраст."""
    total = int(gray_arr.size)
    if total < 64 or gray_arr.shape[0] < 3 or gray_arr.shape[1] < 3:
        return {
            "sharpness": 0.0,
            "blur_kind": "none",
            "exposure": 0.0,
            "dark_frac": 0.0,
            "bright_frac": 0.0,
            "noise": 0.0,
            "contrast": 0.0,
        }

    dark_frac = float((gray_arr <= _UNDEREXPOSED).sum()) / total
    bright_frac = float((gray_arr >= _OVEREXPOSED).sum()) / total
    exposure = max(-1.0, min(1.0, (bright_frac - dark_frac) / 0.25))
    contrast = float(np.std(gray_arr)) / 128.0

    lap = (
        gray_arr[:-2, 1:-1]
        + gray_arr[2:, 1:-1]
        + gray_arr[1:-1, :-2]
        + gray_arr[1:-1, 2:]
        - 4.0 * gray_arr[1:-1, 1:-1]
    )
    sharpness = float(lap.var())

    if sharpness >= 500.0:
        blur_kind = "none"
    else:
        gx = float(np.abs(np.diff(gray_arr, axis=1)).var())
        gy = float(np.abs(np.diff(gray_arr, axis=0)).var())
        ratio = max(gx, gy) / max(1.0, min(gx, gy))
        if sharpness < 50.0:
            blur_kind = "motion" if ratio > _MOTION_BLUR_RATIO else "defocus"
        else:
            blur_kind = "soft"

    h, w = gray_arr.shape
    h_cut = (h // 8) * 8
    w_cut = (w // 8) * 8
    noise = 0.0
    if h_cut > 0 and w_cut > 0:
        cropped = gray_arr[:h_cut, :w_cut]
        blocks = cropped.reshape(h_cut // 8, 8, w_cut // 8, 8).transpose(0, 2, 1, 3).reshape(-1, 64)
        stds = blocks.std(axis=1)
        if stds.size > 0:
            cutoff = float(np.percentile(stds, 25.0))
            flat = stds[stds <= cutoff]
            if flat.size > 0:
                noise = max(0.0, min(1.0, float(np.median(flat)) / _NOISE_MAX_STD))

    return {
        "sharpness": sharpness,
        "blur_kind": blur_kind,
        "exposure": exposure,
        "dark_frac": dark_frac,
        "bright_frac": bright_frac,
        "noise": noise,
        "contrast": contrast,
    }


def _crop_laplacian_var(rgb_arr: np.ndarray[Any, Any], x0: int, y0: int, x1: int, y1: int) -> float:
    crop = rgb_arr[y0:y1, x0:x1]
    if crop.shape[0] < 6 or crop.shape[1] < 6:
        return 0.0
    gray = crop.astype(np.float32).mean(axis=2)
    lap = (
        gray[:-2, 1:-1]
        + gray[2:, 1:-1]
        + gray[1:-1, :-2]
        + gray[1:-1, 2:]
        - 4.0 * gray[1:-1, 1:-1]
    )
    return float(lap.var())


class FaceAnalyzer:
    """Потокобезопасная обёртка над MediaPipe FaceDetector + FaceLandmarker (thread-local)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._local = threading.local()
        self._instances: list[tuple[Any, Any]] = []
        self._init_done = False
        self._available = False
        self._det_path: Path | None = None
        self._lm_path: Path | None = None

    def _ensure_init(self) -> bool:
        if self._init_done:
            return self._available
        with self._lock:
            if self._init_done:
                return self._available
            self._init_done = True
            det_path = find_model("blaze_face_full_range.tflite")
            lm_path = find_model("face_landmarker.task")
            if det_path is None or lm_path is None:
                log.info("Модели MediaPipe не найдены — анализ лиц отключён")
                return False
            self._det_path = det_path
            self._lm_path = lm_path
            os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")
            os.environ.setdefault("GLOG_minloglevel", "3")
            try:
                import absl.logging

                absl.logging.set_verbosity("error")
            except Exception:
                pass
            try:
                import mediapipe  # noqa: F401
                from mediapipe.tasks.python import vision  # noqa: F401

                self._available = True
                return True
            except Exception as e:
                log.warning("Не удалось инициализировать MediaPipe: %s", e)
                return False

    def _get_thread_models(self) -> tuple[Any, Any] | None:
        pair: tuple[Any, Any] | None = getattr(self._local, "models", None)
        if pair is not None:
            return pair
        if not self._ensure_init() or self._det_path is None or self._lm_path is None:
            return None
        try:
            from mediapipe.tasks.python import vision
            from mediapipe.tasks.python.core.base_options import BaseOptions

            det_opts = vision.FaceDetectorOptions(
                base_options=BaseOptions(model_asset_path=str(self._det_path)),
                min_detection_confidence=0.35,
            )
            detector = vision.FaceDetector.create_from_options(det_opts)

            lm_opts = vision.FaceLandmarkerOptions(
                base_options=BaseOptions(model_asset_path=str(self._lm_path)),
                num_faces=1,
                output_face_blendshapes=True,
            )
            landmarker = vision.FaceLandmarker.create_from_options(lm_opts)
            pair = (detector, landmarker)
            self._local.models = pair
            with self._lock:
                self._instances.append(pair)
            return pair
        except Exception as e:
            log.warning("Не удалось создать инстанс MediaPipe для потока: %s", e)
            return None

    def close(self) -> None:
        with self._lock:
            for det, lm in self._instances:
                with contextlib.suppress(Exception):
                    det.close()
                with contextlib.suppress(Exception):
                    lm.close()
            self._instances.clear()

    @property
    def is_available(self) -> bool:
        return self._ensure_init()

    def analyze_rgb(self, rgb_img: Image.Image) -> dict[str, Any] | None:
        models = self._get_thread_models()
        if models is None:
            return None
        detector, landmarker = models
        try:
            import mediapipe as mp
        except ImportError:
            return None

        work = rgb_img.copy()
        work.thumbnail((1600, 1600), Image.Resampling.BILINEAR)
        arr = np.ascontiguousarray(np.asarray(work))
        h, w = arr.shape[:2]
        if h < 32 or w < 32:
            return None

        try:
            mp_img = mp.Image(image_format=mp.ImageFormat.SRGB, data=arr)
            det_result = detector.detect(mp_img)
        except Exception as e:
            log.debug("FaceDetector error: %s", e)
            return None

        detections = getattr(det_result, "detections", None) or []
        if not detections:
            return {
                "face_count": 0,
                "eyes_closed": False,
                "smile": False,
                "face_sharpness": None,
                "face_area_ratio": 0.0,
                "face_bbox_json": None,
            }

        dets = sorted(
            detections,
            key=lambda d: d.bounding_box.width * d.bounding_box.height,
            reverse=True,
        )
        bb = dets[0].bounding_box
        x0 = max(0, int(bb.origin_x))
        y0 = max(0, int(bb.origin_y))
        x1 = min(w, int(bb.origin_x + bb.width))
        y1 = min(h, int(bb.origin_y + bb.height))
        area = max(0.0, min(1.0, ((x1 - x0) * (y1 - y0)) / float(w * h)))
        bbox_norm = [round(x0 / w, 4), round(y0 / h, 4), round(x1 / w, 4), round(y1 / h, 4)]
        sharp = _crop_laplacian_var(arr, x0, y0, x1, y1)

        pad_x = int((x1 - x0) * 0.25)
        pad_y = int((y1 - y0) * 0.25)
        cx0 = max(0, x0 - pad_x)
        cy0 = max(0, y0 - pad_y)
        cx1 = min(w, x1 + pad_x)
        cy1 = min(h, y1 + pad_y)
        eyes_closed = False
        smile = False
        if cx1 - cx0 >= 24 and cy1 - cy0 >= 24:
            try:
                crop = np.ascontiguousarray(arr[cy0:cy1, cx0:cx1])
                crop_mp = mp.Image(image_format=mp.ImageFormat.SRGB, data=crop)
                lm_res = landmarker.detect(crop_mp)
                bs_list = getattr(lm_res, "face_blendshapes", None) or []
                if bs_list:
                    bs = {c.category_name: float(c.score) for c in bs_list[0]}
                    blink = max(bs.get("eyeBlinkLeft", 0.0), bs.get("eyeBlinkRight", 0.0))
                    eyes_closed = blink > _BLINK_THRESHOLD
                    sm = (bs.get("mouthSmileLeft", 0.0) + bs.get("mouthSmileRight", 0.0)) / 2.0
                    smile = sm > _SMILE_THRESHOLD
            except Exception as e:
                log.debug("FaceLandmarker error: %s", e)

        return {
            "face_count": len(dets),
            "eyes_closed": eyes_closed,
            "smile": smile,
            "face_sharpness": sharp,
            "face_area_ratio": area,
            "face_bbox_json": json.dumps(bbox_norm),
        }


def analyze_photo(path: Path, face_analyzer: FaceAnalyzer | None = None) -> PhotoQuality:
    """Открывает фото ОДИН раз: проверяет целостность, считает pHash, метрики и лица."""
    try:
        img = open_upright(path)
    except Exception as e:
        log.debug("Битое фото %s: %s", path, e)
        return PhotoQuality(is_broken=True)

    try:
        if img.mode != "RGB":
            if img.mode == "RGBA":
                bg = Image.new("RGB", img.size, (0, 0, 0))
                bg.paste(img, mask=img.split()[3])
                rgb = bg
            else:
                rgb = img.convert("RGB")
        else:
            rgb = img

        w, h = rgb.size
        phash_str: str | None = None
        try:
            import imagehash

            phash_str = str(imagehash.phash(rgb))
        except Exception:
            phash_str = None

        color_sig_str: str | None = None
        try:
            color_sig_str = compute_color_sig(rgb)
        except Exception:
            color_sig_str = None

        gray = rgb.convert("L")
        gray.thumbnail((512, 512), Image.Resampling.LANCZOS)
        gray_arr = np.asarray(gray, dtype=np.float32)
        tech = compute_technical_from_gray(gray_arr)

        face_res: dict[str, Any] | None = None
        if face_analyzer is not None:
            face_res = face_analyzer.analyze_rgb(rgb)

        return PhotoQuality(
            is_broken=False,
            width=w,
            height=h,
            phash=phash_str,
            color_sig=color_sig_str,
            sharpness=tech["sharpness"],
            blur_kind=tech["blur_kind"],
            exposure=tech["exposure"],
            dark_frac=tech["dark_frac"],
            bright_frac=tech["bright_frac"],
            noise=tech["noise"],
            contrast=tech["contrast"],
            face_count=face_res["face_count"] if face_res else None,
            eyes_closed=face_res["eyes_closed"] if face_res else None,
            smile=face_res["smile"] if face_res else None,
            face_sharpness=face_res["face_sharpness"] if face_res else None,
            face_area_ratio=face_res["face_area_ratio"] if face_res else None,
            face_bbox_json=face_res["face_bbox_json"] if face_res else None,
        )
    finally:
        img.close()


def diagnostic_status() -> dict[str, bool]:
    """Проверяет доступность опциональных компонентов и моделей."""
    from .paths import find_binary

    heif_ok = False
    try:
        import pillow_heif  # noqa: F401

        heif_ok = True
    except ImportError:
        pass

    mp_ok = False
    try:
        import mediapipe  # noqa: F401

        mp_ok = True
    except ImportError:
        pass

    models_ok = (
        find_model("blaze_face_full_range.tflite") is not None
        and find_model("face_landmarker.task") is not None
    )

    return {
        "pillow_heif": heif_ok,
        "mediapipe": mp_ok,
        "face_models": models_ok,
        "ffmpeg": find_binary("ffmpeg") is not None,
        "ffprobe": find_binary("ffprobe") is not None,
        "exiftool": find_binary("exiftool") is not None,
    }

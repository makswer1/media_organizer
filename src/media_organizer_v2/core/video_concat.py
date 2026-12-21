"""Анализ тем видео (1 час, ориентация, визуальное сходство) и безопасная склейка ffmpeg."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import imagehash
import numpy as np
from PIL import Image

from .paths import find_binary, long_path, plural_ru

log = logging.getLogger(__name__)

_MAX_GAP_SEC = 3600.0
_MAX_TOTAL_DURATION_SEC = 7200.0
_MIN_TOPIC_SIMILARITY = 0.52

ConcatProgressCB = Callable[[float | None, str], None]


def _fmt_mmss(sec: float) -> str:
    s = max(0, round(sec))
    m, r = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{r:02d}" if h > 0 else f"{m:02d}:{r:02d}"


def _parse_out_time_str(val: str) -> float | None:
    parts = val.strip().split(":")
    if len(parts) != 3:
        return None
    try:
        return int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2])
    except ValueError:
        return None


def _run_ffmpeg_with_progress(
    cmd: list[str],
    total_duration_sec: float,
    mode_label: str,
    *,
    cancel_event: threading.Event | None = None,
    progress_cb: ConcatProgressCB | None = None,
) -> bool:
    """Запускает ffmpeg с `-progress pipe:1` и стримит реальный %, время и скорость."""
    full_cmd = [cmd[0], "-progress", "pipe:1", "-nostats", *cmd[1:]]
    if progress_cb:
        progress_cb(0.0, f"{mode_label} · старт...")

    try:
        proc = subprocess.Popen(
            full_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        log.error("ffmpeg spawn failed: %s", exc)
        return False

    cur_sec = 0.0
    speed = ""
    last_emit = 0.0
    cancelled = False

    assert proc.stdout is not None
    try:
        for raw in proc.stdout:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                proc.terminate()
                break
            line = raw.strip()
            if not line or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k in ("out_time_us", "out_time_ms"):
                with contextlib.suppress(ValueError):
                    cur_sec = max(cur_sec, float(v) / 1_000_000.0)
            elif k == "out_time":
                parsed = _parse_out_time_str(v)
                if parsed is not None:
                    cur_sec = max(cur_sec, parsed)
            elif k == "speed":
                speed = v.strip()
            elif k == "progress":
                now = time.monotonic()
                if progress_cb and (v == "end" or now - last_emit >= 0.25):
                    last_emit = now
                    pct = (
                        min(99.0, (cur_sec / total_duration_sec) * 100.0)
                        if total_duration_sec > 0
                        else None
                    )
                    time_part = (
                        f"{_fmt_mmss(cur_sec)} / {_fmt_mmss(total_duration_sec)}"
                        if total_duration_sec > 0
                        else _fmt_mmss(cur_sec)
                    )
                    speed_part = f" · {speed}" if speed and speed != "N/A" else ""
                    progress_cb(pct, f"{mode_label} · {time_part}{speed_part}")
    finally:
        stderr_txt = ""
        try:
            _, stderr_txt = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            _, stderr_txt = proc.communicate(timeout=5)

    if cancelled:
        if progress_cb:
            progress_cb(None, f"{mode_label} · отменено")
        return False

    if proc.returncode != 0:
        log.debug("ffmpeg failed (%s): %s", mode_label, stderr_txt)
        return False

    if progress_cb:
        progress_cb(100.0, f"{mode_label} · готово")
    return True


@dataclass
class VideoDetails:
    video_codec: str | None = None
    audio_codec: str | None = None
    fps: float | None = None
    width: int | None = None
    height: int | None = None
    duration_sec: float | None = None
    orientation: str = "unknown"
    rotation_deg: int = 0


def _parse_fps(raw: str | None) -> float | None:
    if not raw or raw in ("0/0", "0"):
        return None
    if "/" in raw:
        a, b = raw.split("/", 1)
        try:
            num, den = float(a), float(b)
            return round(num / den, 3) if den > 0 else None
        except ValueError:
            return None
    try:
        return round(float(raw), 3)
    except ValueError:
        return None


def _normalize_rotation(raw_deg: float) -> int:
    """Нормализует угол поворота с сохранением знака: -90 -> 270, 90 -> 90, 180 -> 180."""
    deg = round(raw_deg) % 360
    return (round(deg / 90.0) * 90) % 360


def _probe_video_via_ffmpeg(path: Path, ffmpeg: Path) -> VideoDetails:
    """Резервное чтение параметров видео через `ffmpeg -hide_banner -i` (если нет ffprobe)."""
    details = VideoDetails()
    cmd = [str(ffmpeg), "-hide_banner", "-i", str(path)]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
        txt = res.stderr or ""
        m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", txt)
        if m_dur:
            details.duration_sec = (
                int(m_dur.group(1)) * 3600.0
                + int(m_dur.group(2)) * 60.0
                + float(m_dur.group(3))
            )

        rot = 0
        m_rot = re.search(r"displaymatrix:\s*rotation of\s*(-?\d+(?:\.\d+)?)\s*degrees", txt)
        if m_rot:
            rot = _normalize_rotation(float(m_rot.group(1)))
        else:
            m_rot2 = re.search(r"(?m)^\s*rotate\s*:\s*(-?\d+(?:\.\d+)?)", txt)
            if m_rot2:
                rot = _normalize_rotation(float(m_rot2.group(1)))
        details.rotation_deg = rot

        m_v = re.search(r"Stream #\d+:\d+.*?:\s*Video:\s*([A-Za-z0-9_]+)(.*)", txt)
        if m_v:
            details.video_codec = m_v.group(1).lower()
            rest = m_v.group(2)
            m_dim = re.search(r"\b(\d{2,5})x(\d{2,5})\b", rest)
            if m_dim:
                wi, hi = int(m_dim.group(1)), int(m_dim.group(2))
                if rot in (90, 270):
                    wi, hi = hi, wi
                details.width = wi
                details.height = hi
                details.orientation = "portrait" if hi > wi else "landscape"
            m_fps = re.search(r"(\d+(?:\.\d+)?)\s*(?:fps|tbr)\b", rest)
            if m_fps:
                with contextlib.suppress(ValueError):
                    details.fps = round(float(m_fps.group(1)), 3)

        m_a = re.search(r"Stream #\d+:\d+.*?:\s*Audio:\s*([A-Za-z0-9_]+)", txt)
        if m_a:
            details.audio_codec = m_a.group(1).lower()
    except Exception as exc:
        log.debug("_probe_video_via_ffmpeg error %s: %s", path, exc)
    return details


def probe_video_details(path: Path) -> VideoDetails:
    """Читает кодеки, fps, реальное разрешение (с учётом rotation) и ориентацию."""
    ffprobe = find_binary("ffprobe")
    details = VideoDetails()
    if ffprobe is None:
        ffmpeg = find_binary("ffmpeg")
        if ffmpeg is not None:
            return _probe_video_via_ffmpeg(path, ffmpeg)
        return details
    cmd = [
        str(ffprobe),
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return details
        data = json.loads(res.stdout)
        fmt = data.get("format") or {}
        if fmt.get("duration") is not None:
            details.duration_sec = float(fmt["duration"])

        for st in data.get("streams") or []:
            ctype = st.get("codec_type")
            if ctype == "video" and details.video_codec is None:
                details.video_codec = str(st.get("codec_name") or "").lower() or None
                details.fps = _parse_fps(st.get("avg_frame_rate")) or _parse_fps(
                    st.get("r_frame_rate")
                )
                w = st.get("width")
                h = st.get("height")
                rot = 0
                for sd in st.get("side_data_list") or []:
                    if sd.get("rotation") is not None:
                        rot = _normalize_rotation(float(sd["rotation"]))
                st_tags = st.get("tags") or {}
                if rot == 0 and st_tags.get("rotate"):
                    rot = _normalize_rotation(float(st_tags["rotate"]))
                details.rotation_deg = rot
                if w and h:
                    wi, hi = int(w), int(h)
                    if rot in (90, 270):
                        wi, hi = hi, wi
                    details.width = wi
                    details.height = hi
                    details.orientation = "portrait" if hi > wi else "landscape"
            elif ctype == "audio" and details.audio_codec is None:
                details.audio_codec = str(st.get("codec_name") or "").lower() or None
    except Exception as exc:
        log.debug("probe_video_details error %s: %s", path, exc)
    return details


def _frame_signature(img_path: Path) -> str | None:
    try:
        with Image.open(img_path) as raw:
            rgb = raw.convert("RGB")
            ph = str(imagehash.phash(rgb))
            small = rgb.resize((128, 128), Image.Resampling.BILINEAR)
            hsv = np.asarray(small.convert("HSV"), dtype=np.float32)
            h_hist, _ = np.histogram(hsv[:, :, 0], bins=12, range=(0, 256))
            s_hist, _ = np.histogram(hsv[:, :, 1], bins=6, range=(0, 256))
            v_hist, _ = np.histogram(hsv[:, :, 2], bins=6, range=(0, 256))
            vec = np.concatenate([h_hist, s_hist, v_hist]).astype(np.float32)
            norm = float(np.linalg.norm(vec))
            if norm > 0:
                vec = vec / norm
            payload = {"phash": ph, "hist": [round(float(x), 4) for x in vec]}
            return json.dumps(payload, separators=(",", ":"))
    except Exception as exc:
        log.debug("_frame_signature error %s: %s", img_path, exc)
        return None


def _extract_single_frame(ffmpeg: Path, video: Path, out_jpg: Path, args: list[str]) -> bool:
    cmd = [str(ffmpeg), "-v", "error", "-y", *args, "-i", str(video), "-frames:v", "1", "-q:v", "4", str(out_jpg)]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=20, check=False)
        return res.returncode == 0 and out_jpg.is_file() and out_jpg.stat().st_size > 0
    except Exception:
        return False


def extract_video_signatures(
    path: Path, duration_sec: float | None = None
) -> tuple[str | None, str | None]:
    """Извлекает компактные визуальные сигнатуры первого и последнего кадров через ffmpeg."""
    ffmpeg = find_binary("ffmpeg")
    if ffmpeg is None:
        return None, None
    with tempfile.TemporaryDirectory(prefix="mo2_vsig_") as td:
        first_jpg = Path(td) / "first.jpg"
        last_jpg = Path(td) / "last.jpg"

        ok_first = _extract_single_frame(ffmpeg, path, first_jpg, ["-ss", "0.2"])
        if not ok_first:
            ok_first = _extract_single_frame(ffmpeg, path, first_jpg, ["-ss", "0.0"])

        ok_last = _extract_single_frame(ffmpeg, path, last_jpg, ["-sseof", "-0.5"])
        if not ok_last and duration_sec and duration_sec > 0.6:
            seek = max(0.0, duration_sec - 0.5)
            ok_last = _extract_single_frame(ffmpeg, path, last_jpg, ["-ss", f"{seek:.2f}"])

        first_sig = _frame_signature(first_jpg) if ok_first else None
        last_sig = _frame_signature(last_jpg) if ok_last else first_sig
        return first_sig, last_sig


def topic_similarity(sig_a_json: str | None, sig_b_json: str | None) -> float | None:
    """Сходство двух сцен (0..1): 65% HSV-гистограмма (косинус) + 35% pHash."""
    if not sig_a_json or not sig_b_json:
        return None
    try:
        a = json.loads(sig_a_json)
        b = json.loads(sig_b_json)
        ha = np.asarray(a["hist"], dtype=np.float32)
        hb = np.asarray(b["hist"], dtype=np.float32)
        denom = float(np.linalg.norm(ha) * np.linalg.norm(hb))
        hist_cos = max(0.0, min(1.0, float(np.dot(ha, hb)) / denom)) if denom > 0 else 0.0
        dist = imagehash.hex_to_hash(a["phash"]) - imagehash.hex_to_hash(b["phash"])
        phash_sim = max(0.0, min(1.0, 1.0 - float(dist) / 64.0))
        return round(0.65 * hist_cos + 0.35 * phash_sim, 3)
    except Exception:
        return None


def _parse_iso(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        return datetime.fromisoformat(val)
    except ValueError:
        return None


def _clip_orientation(item: dict[str, Any]) -> str:
    ori = item.get("video_orientation") or item.get("orientation")
    if ori in ("portrait", "landscape"):
        return str(ori)
    w, h = item.get("width"), item.get("height")
    if w and h:
        return "portrait" if int(h) > int(w) else "landscape"
    return "unknown"


def suggest_concat_groups(
    video_items: list[dict[str, Any]],
    *,
    max_gap_sec: float = _MAX_GAP_SEC,
    max_total_duration_sec: float = _MAX_TOTAL_DURATION_SEC,
    min_similarity: float = _MIN_TOPIC_SIMILARITY,
) -> list[dict[str, Any]]:
    """Группирует видео с одной темой, снятые в течение 1 часа (по времени первого клипа)."""
    dated: list[tuple[datetime, dict[str, Any]]] = []
    for it in video_items:
        if it.get("date_source") == "mtime":
            continue
        dt = _parse_iso(it.get("date_iso"))
        if dt is None:
            continue
        dated.append((dt, it))
    dated.sort(key=lambda pair: (pair[0], str(pair[1].get("path", "")).lower()))

    if len(dated) < 2:
        return []

    groups: list[dict[str, Any]] = []
    i = 0
    while i < len(dated):
        cur: list[tuple[datetime, dict[str, Any], float | None, float | None]] = [
            (dated[i][0], dated[i][1], None, None)
        ]
        total_dur = float(dated[i][1].get("duration_sec") or 0.0)
        j = i + 1
        while j < len(dated):
            prev_dt, prev_it, _, _ = cur[-1]
            nxt_dt, nxt_it = dated[j]
            prev_end = prev_dt + timedelta(seconds=float(prev_it.get("duration_sec") or 0.0))
            gap = (nxt_dt - prev_end).total_seconds()
            nxt_dur = float(nxt_it.get("duration_sec") or 0.0)
            if gap > max_gap_sec:
                break
            if gap < -5.0:
                start_gap = (nxt_dt - prev_dt).total_seconds()
                if start_gap > 0 and start_gap <= max_gap_sec:
                    gap = max(0.0, start_gap - nxt_dur)
                else:
                    j += 1
                    continue
            if total_dur + nxt_dur > max_total_duration_sec:
                break
            ori_a = _clip_orientation(prev_it)
            ori_b = _clip_orientation(nxt_it)
            if ori_a != "unknown" and ori_b != "unknown" and ori_a != ori_b:
                break
            sim_last_first = topic_similarity(prev_it.get("video_last_sig"), nxt_it.get("video_first_sig"))
            sim_first_first = topic_similarity(prev_it.get("video_first_sig"), nxt_it.get("video_first_sig"))
            sims = [s for s in (sim_last_first, sim_first_first) if s is not None]
            sim = max(sims) if sims else None
            if sim is not None and sim < min_similarity:
                break
            cur.append((nxt_dt, nxt_it, max(0.0, round(gap, 1)), sim))
            total_dur += nxt_dur
            j += 1

        if len(cur) >= 2:
            paths_key = "|".join(sorted(str(it["path"]) for _, it, _, _ in cur))
            gid = "v_" + hashlib.sha1(paths_key.encode()).hexdigest()[:10]
            gaps = [g for _, _, g, _ in cur if g is not None]
            sims_g = [s for _, _, _, s in cur if s is not None]
            max_gap_min = math.ceil(max(gaps) / 60.0) if gaps else 0
            avg_sim = (sum(sims_g) / len(sims_g)) if sims_g else None
            reason_parts = [f"{len(cur)} {plural_ru(len(cur), ('клип', 'клипа', 'клипов'))}"]
            if max_gap_min > 0:
                reason_parts.append(f"паузы до {max_gap_min} мин")
            if avg_sim is not None:
                reason_parts.append(f"сходство {round(avg_sim * 100)}%")
            groups.append(
                {
                    "group_id": gid,
                    "title": "",
                    "approved": False,
                    "is_manual": False,
                    "orientation": _clip_orientation(cur[0][1]),
                    "start_iso": cur[0][0].isoformat(),
                    "total_duration": round(total_dur, 2),
                    "reason": " · ".join(reason_parts),
                    "clips": [
                        {
                            "item_id": int(it["item_id"]),
                            "position": pos,
                            "included": True,
                            "gap_sec": gap_val,
                            "similarity": sim_val,
                        }
                        for pos, (_, it, gap_val, sim_val) in enumerate(cur)
                    ],
                }
            )
            i = j
        else:
            i += 1
    return groups


def _even(val: int) -> int:
    return val if val % 2 == 0 else max(2, val - 1)


def _fast_copy_compatible(metas: list[VideoDetails]) -> bool:
    if len(metas) < 2:
        return False
    first = metas[0]
    if not first.video_codec or not first.width or not first.height:
        return False
    for m in metas[1:]:
        if m.video_codec != first.video_codec:
            return False
        if m.width != first.width or m.height != first.height:
            return False
        if m.orientation != first.orientation:
            return False
        if m.rotation_deg != first.rotation_deg:
            return False
        if m.audio_codec != first.audio_codec:
            return False
        if first.fps and m.fps and abs(first.fps - m.fps) > 0.5:
            return False
    return True


def _local_qt_creationdate(creation_dt: datetime) -> str:
    """Форматирует дату с локальным смещением для тега com.apple.quicktime.creationdate."""
    if creation_dt.tzinfo is None:
        return creation_dt.strftime("%Y-%m-%dT%H:%M:%S+0000")
    off = creation_dt.utcoffset() or timedelta(0)
    total_min = round(off.total_seconds() / 60.0)
    sign = "+" if total_min >= 0 else "-"
    hh, mm = divmod(abs(total_min), 60)
    return f"{creation_dt.strftime('%Y-%m-%dT%H:%M:%S')}{sign}{hh:02d}{mm:02d}"


def _run_concat_copy(
    ffmpeg: Path,
    clips: list[Path],
    dst: Path,
    utc_iso: str,
    local_qt_iso: str,
    total_duration_sec: float,
    *,
    cancel_event: threading.Event | None = None,
    progress_cb: ConcatProgressCB | None = None,
) -> bool:
    with tempfile.TemporaryDirectory(prefix="mo2_cat_") as td:
        list_file = Path(td) / "concat.txt"
        lines = []
        for c in clips:
            escaped = str(c.resolve()).replace("'", "'\\''")
            lines.append(f"file '{escaped}'")
        list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        cmd = [
            str(ffmpeg),
            "-v",
            "error",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_file),
            "-c",
            "copy",
            "-movflags",
            "+faststart+use_metadata_tags",
            "-metadata",
            f"creation_time={utc_iso}",
            "-metadata",
            f"com.apple.quicktime.creationdate={local_qt_iso}",
            str(dst),
        ]
        ok = _run_ffmpeg_with_progress(
            cmd,
            total_duration_sec,
            "Быстрая склейка (без перекодирования)",
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )
        if not ok:
            return False
    return dst.is_file() and dst.stat().st_size > 0


def _run_concat_reencode(
    ffmpeg: Path,
    clips: list[Path],
    metas: list[VideoDetails],
    dst: Path,
    utc_iso: str,
    local_qt_iso: str,
    total_duration_sec: float,
    *,
    cancel_event: threading.Event | None = None,
    progress_cb: ConcatProgressCB | None = None,
) -> bool:
    first = metas[0]
    tw = _even(first.width or 1280)
    th = _even(first.height or 720)
    target_fps = max(24, min(60, round(first.fps or 30.0)))
    any_audio = any(m.audio_codec is not None for m in metas)

    inputs: list[str] = []
    filters: list[str] = []
    concat_ins: list[str] = []

    for i, (clip, meta) in enumerate(zip(clips, metas, strict=True)):
        inputs.extend(["-i", str(clip)])
        filters.append(
            f"[{i}:v]scale={tw}:{th}:force_original_aspect_ratio=decrease,"
            f"pad={tw}:{th}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={target_fps},format=yuv420p[v{i}]"
        )
        if any_audio:
            if meta.audio_codec is not None:
                filters.append(
                    f"[{i}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]"
                )
            else:
                dur = max(0.1, float(meta.duration_sec or 1.0))
                filters.append(
                    f"anullsrc=channel_layout=stereo:sample_rate=44100,atrim=0:{dur:.3f}[a{i}]"
                )
            concat_ins.append(f"[v{i}][a{i}]")
        else:
            concat_ins.append(f"[v{i}]")

    a_flag = "1" if any_audio else "0"
    map_out = "[outv][outa]" if any_audio else "[outv]"
    filters.append(f"{''.join(concat_ins)}concat=n={len(clips)}:v=1:a={a_flag}{map_out}")
    fc = ";".join(filters)

    cmd = [
        str(ffmpeg),
        "-v",
        "error",
        "-y",
        *inputs,
        "-filter_complex",
        fc,
        "-map",
        "[outv]",
    ]
    if any_audio:
        cmd.extend(["-map", "[outa]", "-c:a", "aac", "-b:a", "128k"])
    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart+use_metadata_tags",
            "-metadata",
            f"creation_time={utc_iso}",
            "-metadata",
            f"com.apple.quicktime.creationdate={local_qt_iso}",
            str(dst),
        ]
    )
    ok = _run_ffmpeg_with_progress(
        cmd,
        total_duration_sec,
        "Перекодирование видео (H.264/AAC)",
        cancel_event=cancel_event,
        progress_cb=progress_cb,
    )
    if not ok:
        return False
    return dst.is_file() and dst.stat().st_size > 0


def concat_videos(
    clips: list[Path],
    dst: Path,
    creation_dt: datetime,
    *,
    cancel_event: threading.Event | None = None,
    progress_cb: ConcatProgressCB | None = None,
) -> bool:
    """Склеивает видео: сначала без перекодирования (-c copy), при несовместимости — re-encode."""
    ffmpeg = find_binary("ffmpeg")
    if ffmpeg is None or len(clips) < 2:
        return False
    Path(long_path(dst.parent)).mkdir(parents=True, exist_ok=True)
    utc_dt = (
        creation_dt.astimezone(timezone.utc)
        if creation_dt.tzinfo is not None
        else creation_dt.replace(tzinfo=timezone.utc)
    )
    utc_iso = utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    local_qt_iso = _local_qt_creationdate(creation_dt)
    if progress_cb:
        progress_cb(0.0, f"Проверка параметров {len(clips)} клипов...")
    metas = [probe_video_details(c) for c in clips]
    total_dur = sum(float(m.duration_sec or 0.0) for m in metas)

    ok = False
    if _fast_copy_compatible(metas):
        ok = _run_concat_copy(
            ffmpeg,
            clips,
            dst,
            utc_iso,
            local_qt_iso,
            total_dur,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )
    if not ok and not (cancel_event is not None and cancel_event.is_set()):
        with contextlib.suppress(OSError):
            if dst.exists():
                dst.unlink()
        ok = _run_concat_reencode(
            ffmpeg,
            clips,
            metas,
            dst,
            utc_iso,
            local_qt_iso,
            total_dur,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )

    if ok:
        with contextlib.suppress(OSError):
            ts = creation_dt.timestamp()
            os.utime(long_path(dst), (ts, ts))
        return True

    with contextlib.suppress(OSError):
        if dst.exists():
            dst.unlink()
    return False

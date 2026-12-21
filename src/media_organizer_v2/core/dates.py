"""Определение даты съёмки, ориентации и метаданных фото/видео."""

from __future__ import annotations

import json
import logging
import re
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from PIL import Image

from .image_io import ensure_heif_registered
from .paths import find_binary, long_path

log = logging.getLogger(__name__)

RAW_EXTS: frozenset[str] = frozenset(
    {".cr2", ".cr3", ".nef", ".arw", ".dng", ".raf", ".orf", ".rw2"}
)
DISPLAY_IMAGE_EXTS: frozenset[str] = frozenset(
    {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".tif", ".tiff", ".bmp"}
)
PHOTO_EXTS: frozenset[str] = DISPLAY_IMAGE_EXTS | RAW_EXTS
VIDEO_EXTS: frozenset[str] = frozenset(
    {".mp4", ".mov", ".avi", ".mkv", ".m4v", ".3gp", ".mts", ".m2ts", ".webm", ".wmv"}
)
MEDIA_EXTS: frozenset[str] = PHOTO_EXTS | VIDEO_EXTS

_TAG_ORIENTATION = 0x0112
_TAG_MAKE = 0x010F
_TAG_MODEL = 0x0110
_TAG_DATETIME = 0x0132
_TAG_TZ_OFFSET = 0x882A
_TAG_DTO = 0x9003
_TAG_DTD = 0x9004
_TAG_OFFSET_TIME = 0x9010
_TAG_OFFSET_DTO = 0x9011
_TAG_OFFSET_DTD = 0x9012

_KNOWN_BAD_DATES = frozenset({"1970-01-01", "1904-01-01", "2000-01-01", "0000-00-00"})

# Парсеры имён файлов
_P_WA = re.compile(
    r"(?<![A-Za-z0-9])(?:IMG|VID)-(?P<y>\d{4})(?P<mo>\d{2})(?P<d>\d{2})-WA\d+",
    re.IGNORECASE,
)
_P_TELEGRAM = re.compile(
    r"(?:photo|video)_\d+@(?P<d>\d{2})-(?P<mo>\d{2})-(?P<y>\d{4})"
    r"_(?P<h>\d{2})-(?P<mi>\d{2})-(?P<s>\d{2})",
    re.IGNORECASE,
)
_P_YMD_HMS_MS = re.compile(
    r"(?<!\d)(?P<y>\d{4})(?P<mo>\d{2})(?P<d>\d{2})[_\-. ]"
    r"(?P<h>\d{2})(?P<mi>\d{2})(?P<s>\d{2})[_\-. ]?(?P<ms>\d{1,3})(?!\d)"
)
_P_YMD_HMS = re.compile(
    r"(?<!\d)(?P<y>\d{4})(?P<mo>\d{2})(?P<d>\d{2})[_\-. ]"
    r"(?P<h>\d{2})(?P<mi>\d{2})(?P<s>\d{2})(?!\d)"
)
_P_ISO_HMS = re.compile(
    r"(?<![\d-])(?P<y>\d{4})-(?P<mo>\d{2})-(?P<d>\d{2})[ T_]+"
    r"(?P<h>\d{2})[.\-:](?P<mi>\d{2})(?:[.\-:](?P<s>\d{2}))?(?!\d)"
)
_P_ISO_DATE = re.compile(r"(?<![\d-])(?P<y>\d{4})-(?P<mo>\d{2})-(?P<d>\d{2})(?![\d-])")
_P_UNIX_MS = re.compile(r"(?<!\d)(?P<ts>\d{13})(?!\d)")
_P_UNIX_SEC = re.compile(r"(?<!\d)(?P<ts>\d{10})(?!\d)")
_P_FOLDER_YMD = re.compile(r"(?<!\d)(?P<y>19\d{2}|20\d{2})-(?P<mo>0[1-9]|1[0-2])-(?P<d>0[1-9]|[12]\d|3[01])(?!\d)")
_P_FOLDER_YM = re.compile(r"(?<!\d)(?P<y>19\d{2}|20\d{2})-(?P<mo>0[1-9]|1[0-2])(?!\d)")

_EXIF_DT_RE = re.compile(
    r"^(?P<y>\d{4})[:\-](?P<mo>\d{2})[:\-](?P<d>\d{2})[ T]"
    r"(?P<h>\d{2}):(?P<mi>\d{2}):(?P<s>\d{2})"
)
_OFFSET_RE = re.compile(r"^(?P<sign>[+\-])(?P<h>\d{2}):?(?P<m>\d{2})$")

_SCREENSHOT_NAME_RE = re.compile(
    r"^(?:\d+\s+)?(screenshot|screen[\s_\-]?shot|skype|снимок\s+экрана)(?:[\s_\-\.]|$)",
    re.IGNORECASE,
)
_MESSENGER_NAME_RE = re.compile(
    r"(?:(?:IMG|VID)-\d{8}-WA\d+|(?:photo|video)_\d+@|telegram|viber|whatsapp)",
    re.IGNORECASE,
)


@dataclass
class MediaMetadata:
    date: datetime | None = None
    date_source: str | None = None
    tz_offset: str | None = None
    width: int | None = None
    height: int | None = None
    duration_sec: float | None = None
    camera_make: str | None = None
    camera_model: str | None = None


def format_utc_offset(delta: timedelta) -> str:
    """Форматирует сдвиг UTC в вид '+03:00' / '-05:00' / '+00:00'."""
    total_min = round(delta.total_seconds() / 60.0)
    sign = "+" if total_min >= 0 else "-"
    hh, mm = divmod(abs(total_min), 60)
    return f"{sign}{hh:02d}:{mm:02d}"


def format_utc_label(delta: timedelta) -> str:
    """Форматирует сдвиг UTC в вид 'UTC+03:00'."""
    return f"UTC{format_utc_offset(delta)}"


def _parse_offset_str(raw: str | None) -> timezone | None:
    if not raw:
        return None
    om = _OFFSET_RE.match(raw.strip().strip("\x00"))
    if not om:
        return None
    sign = 1 if om["sign"] == "+" else -1
    hours = int(om["h"])
    minutes = int(om["m"])
    if hours > 14 or minutes >= 60:
        return None
    delta = timedelta(hours=hours, minutes=minutes) * sign
    return timezone(delta)


def _parse_tz_value(
    raw: str | None, ref_utc: datetime | None = None
) -> tuple[timezone | ZoneInfo | None, str | None]:
    """Парсит смещение (+0600, +06:00) или IANA-пояс (Asia/Omsk)."""
    if not raw:
        return None, None
    s = str(raw).strip().strip("\x00")
    if not s:
        return None, None
    tz_off = _parse_offset_str(s)
    if tz_off is not None:
        probe = ref_utc.astimezone(tz_off) if ref_utc is not None else datetime(2025, 1, 1, tzinfo=tz_off)
        off = probe.utcoffset()
        return tz_off, (format_utc_offset(off) if off is not None else None)
    try:
        zi = ZoneInfo(s)
        probe = ref_utc.astimezone(zi) if ref_utc is not None else datetime(2025, 1, 1, tzinfo=zi)
        off = probe.utcoffset()
        return zi, (format_utc_offset(off) if off is not None else None)
    except (ZoneInfoNotFoundError, ValueError):
        return None, None


def _parse_tiff_tz_offset(raw: Any) -> str | None:
    """Конвертирует TIFF/EP TimeZoneOffset (0x882A) в строку '±HH:00'."""
    if raw is None:
        return None
    val: Any = raw[0] if isinstance(raw, (list, tuple)) and raw else raw
    try:
        hours = int(str(val).strip())
    except (ValueError, TypeError):
        return None
    if not (-14 <= hours <= 14):
        return None
    return f"{hours:+03d}:00"


def compute_tz_info(
    date_iso: str | None,
    home_tz: ZoneInfo,
    explicit_tz_offset: str | None = None,
) -> dict[str, Any]:
    """Сравнивает часовой пояс съёмки (date_iso) с текущим поясом пользователя."""
    empty: dict[str, Any] = {
        "tz_differs": False,
        "tz_offset": None,
        "tz_home_offset": None,
        "tz_diff_hours": 0.0,
        "tz_diff_label": "",
        "tz_local_hm": "",
        "tz_home_hm": "",
    }
    if not date_iso:
        return empty
    # Если явно передана пустая строка — известно, что в метаданных файла не было своего TZ.
    if explicit_tz_offset is not None and not str(explicit_tz_offset).strip():
        return empty
    try:
        dt = datetime.fromisoformat(str(date_iso))
    except ValueError:
        return empty
    if dt.tzinfo is None:
        return empty
    file_off = dt.utcoffset()
    dt_home = dt.astimezone(home_tz)
    home_off = dt_home.utcoffset()
    if file_off is None or home_off is None:
        return empty
    file_lbl = format_utc_label(file_off)
    home_lbl = format_utc_label(home_off)
    local_hm = dt.strftime("%H:%M")
    home_hm = dt_home.strftime("%H:%M")
    diff_min = round((file_off - home_off).total_seconds() / 60.0)
    if diff_min == 0:
        return {
            "tz_differs": False,
            "tz_offset": file_lbl,
            "tz_home_offset": home_lbl,
            "tz_diff_hours": 0.0,
            "tz_diff_label": "",
            "tz_local_hm": local_hm,
            "tz_home_hm": home_hm,
        }
    diff_h = round(diff_min / 60.0, 2)
    h_str = f"{diff_h:+.0f}ч" if diff_min % 60 == 0 else f"{diff_h:+.1f}ч"
    return {
        "tz_differs": True,
        "tz_offset": file_lbl,
        "tz_home_offset": home_lbl,
        "tz_diff_hours": diff_h,
        "tz_diff_label": f"{file_lbl} ({h_str})",
        "tz_local_hm": local_hm,
        "tz_home_hm": home_hm,
    }


def is_media_file(path: Path) -> bool:
    return path.suffix.lower() in MEDIA_EXTS


def is_video_file(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXTS


def is_raw_file(path: Path) -> bool:
    return path.suffix.lower() in RAW_EXTS


def is_messenger_name(name: str) -> bool:
    return bool(_MESSENGER_NAME_RE.search(name))


def is_screenshot_name(name: str) -> bool:
    return bool(_SCREENSHOT_NAME_RE.match(name))


def _safe_dt(
    y: int, mo: int, d: int, h: int = 0, mi: int = 0, s: int = 0, *, tz: ZoneInfo
) -> datetime | None:
    try:
        return datetime(y, mo, d, h, mi, s, tzinfo=tz)
    except ValueError:
        return None


def _is_valid_date(dt: datetime | None, *, tz: ZoneInfo) -> bool:
    if dt is None:
        return False
    if dt.year < 1990:
        return False
    if dt.strftime("%Y-%m-%d") in _KNOWN_BAD_DATES:
        return False
    limit = datetime.now(tz) + timedelta(days=1)
    check_dt = dt.astimezone(tz) if dt.tzinfo is not None else dt.replace(tzinfo=tz)
    return check_dt <= limit


_EXIF_DT_WITH_OFF_RE = re.compile(
    r"^(?P<y>\d{4})[:\-](?P<mo>\d{2})[:\-](?P<d>\d{2})[ T]"
    r"(?P<h>\d{2}):(?P<mi>\d{2}):(?P<s>\d{2})"
    r"(?:\.\d+)?(?P<tz>Z|[+\-]\d{2}:?\d{2})?$"
)


def _parse_exif_dt(
    raw: str | None, offset_str: str | None, tz: ZoneInfo
) -> tuple[datetime | None, str | None]:
    """Парсит дату EXIF/QuickTime, сохраняя локальный часовой пояс съёмки при его наличии."""
    if not raw:
        return None, None
    s = raw.strip().strip("\x00")
    if not s or s.startswith("0000"):
        return None, None
    m_full = _EXIF_DT_WITH_OFF_RE.match(s)
    if m_full:
        inline_tz = m_full["tz"]
        if inline_tz:
            if inline_tz == "Z":
                dt_utc = datetime(
                    int(m_full["y"]),
                    int(m_full["mo"]),
                    int(m_full["d"]),
                    int(m_full["h"]),
                    int(m_full["mi"]),
                    int(m_full["s"]),
                    tzinfo=timezone.utc,
                )
                return dt_utc.astimezone(tz), None
            tz_inline = _parse_offset_str(inline_tz)
            if tz_inline is not None:
                dt_local = datetime(
                    int(m_full["y"]),
                    int(m_full["mo"]),
                    int(m_full["d"]),
                    int(m_full["h"]),
                    int(m_full["mi"]),
                    int(m_full["s"]),
                    tzinfo=tz_inline,
                )
                off = tz_inline.utcoffset(dt_local)
                return dt_local, (format_utc_offset(off) if off is not None else None)
    m = _EXIF_DT_RE.match(s)
    if not m:
        try:
            if s.endswith("Z"):
                parsed = datetime.fromisoformat(s[:-1] + "+00:00")
                return parsed.astimezone(tz), None
            parsed = datetime.fromisoformat(s)
            if parsed.tzinfo is not None:
                parsed_off = parsed.utcoffset()
                return parsed, (format_utc_offset(parsed_off) if parsed_off is not None else None)
            return parsed.replace(tzinfo=tz), None
        except ValueError:
            return None, None
    tz_explicit = _parse_offset_str(offset_str)
    tz_use: timezone | ZoneInfo = tz_explicit if tz_explicit is not None else tz
    dt = datetime(
        int(m["y"]),
        int(m["mo"]),
        int(m["d"]),
        int(m["h"]),
        int(m["mi"]),
        int(m["s"]),
        tzinfo=tz_use,
    )
    if tz_explicit is not None:
        off = tz_explicit.utcoffset(dt)
        return dt, (format_utc_offset(off) if off is not None else None)
    return dt, None


def parse_filename_date(name: str, tz: ZoneInfo) -> tuple[datetime, str] | None:
    """Возвращает (datetime, pattern_name) лучшей даты из имени файла."""
    hits: list[tuple[int, int, str, datetime]] = []

    def add(span: tuple[int, int], label: str, dt: datetime | None) -> None:
        if dt is not None and _is_valid_date(dt, tz=tz):
            hits.append((span[0], -(span[1] - span[0]), label, dt))

    for m in _P_WA.finditer(name):
        add(m.span(), "filename:wa", _safe_dt(int(m["y"]), int(m["mo"]), int(m["d"]), tz=tz))
    for m in _P_TELEGRAM.finditer(name):
        add(
            m.span(),
            "filename:telegram",
            _safe_dt(
                int(m["y"]), int(m["mo"]), int(m["d"]),
                int(m["h"]), int(m["mi"]), int(m["s"]),
                tz=tz,
            ),
        )
    for m in _P_ISO_HMS.finditer(name):
        sec = int(m["s"]) if m["s"] else 0
        add(
            m.span(),
            "filename:iso_hms",
            _safe_dt(int(m["y"]), int(m["mo"]), int(m["d"]), int(m["h"]), int(m["mi"]), sec, tz=tz),
        )
    for m in _P_YMD_HMS_MS.finditer(name):
        add(
            m.span(),
            "filename:ymd_hms",
            _safe_dt(
                int(m["y"]), int(m["mo"]), int(m["d"]),
                int(m["h"]), int(m["mi"]), int(m["s"]),
                tz=tz,
            ),
        )
    for m in _P_YMD_HMS.finditer(name):
        add(
            m.span(),
            "filename:ymd_hms",
            _safe_dt(
                int(m["y"]), int(m["mo"]), int(m["d"]),
                int(m["h"]), int(m["mi"]), int(m["s"]),
                tz=tz,
            ),
        )
    for m in _P_ISO_DATE.finditer(name):
        add(m.span(), "filename:iso_date", _safe_dt(int(m["y"]), int(m["mo"]), int(m["d"]), tz=tz))
    for m in _P_UNIX_MS.finditer(name):
        try:
            dt = datetime.fromtimestamp(int(m["ts"]) // 1000, tz=timezone.utc).astimezone(tz)
            add(m.span(), "filename:unix", dt)
        except (ValueError, OSError, OverflowError):
            pass
    for m in _P_UNIX_SEC.finditer(name):
        try:
            dt = datetime.fromtimestamp(int(m["ts"]), tz=timezone.utc).astimezone(tz)
            add(m.span(), "filename:unix", dt)
        except (ValueError, OSError, OverflowError):
            pass

    if not hits:
        return None
    hits.sort(key=lambda t: (t[0], t[1], t[2]))
    best = hits[0]
    return best[3], best[2]


def parse_folder_hint(path: Path, source_root: Path, tz: ZoneInfo) -> datetime | None:
    try:
        rel_parts = path.relative_to(source_root).parent.parts
    except ValueError:
        rel_parts = path.parent.parts
    for part in reversed(rel_parts):
        m = _P_FOLDER_YMD.search(part)
        if m:
            dt = _safe_dt(int(m["y"]), int(m["mo"]), int(m["d"]), 12, 0, tz=tz)
            if dt and _is_valid_date(dt, tz=tz):
                return dt
        m2 = _P_FOLDER_YM.search(part)
        if m2:
            dt = _safe_dt(int(m2["y"]), int(m2["mo"]), 1, 12, 0, tz=tz)
            if dt and _is_valid_date(dt, tz=tz):
                return dt
    return None


def _read_photo_pillow(path: Path, tz: ZoneInfo) -> MediaMetadata:
    ensure_heif_registered()
    meta = MediaMetadata()
    try:
        with Image.open(long_path(path)) as img:
            w, h = img.size
            exif = img.getexif()
            if exif:
                orient = exif.get(_TAG_ORIENTATION, 1)
                if orient in (5, 6, 7, 8):
                    w, h = h, w
                make = exif.get(_TAG_MAKE)
                model = exif.get(_TAG_MODEL)
                meta.camera_make = str(make).strip("\x00 ") if make else None
                meta.camera_model = str(model).strip("\x00 ") if model else None
                sub = exif.get_ifd(0x8769) or {}
                tiff_tz_sub = _parse_tiff_tz_offset(sub.get(_TAG_TZ_OFFSET))
                tiff_tz_root = _parse_tiff_tz_offset(exif.get(_TAG_TZ_OFFSET))
                tiff_tz = tiff_tz_sub or tiff_tz_root
                off_dto = str(sub.get(_TAG_OFFSET_DTO)) if sub.get(_TAG_OFFSET_DTO) else None
                off_dtd = str(sub.get(_TAG_OFFSET_DTD)) if sub.get(_TAG_OFFSET_DTD) else None
                off_dt = str(sub.get(_TAG_OFFSET_TIME)) if sub.get(_TAG_OFFSET_TIME) else None
                for tag, label, off_cand in (
                    (_TAG_DTO, "exif:DateTimeOriginal", off_dto or off_dtd or off_dt or tiff_tz),
                    (_TAG_DTD, "exif:DateTimeDigitized", off_dtd or off_dto or off_dt or tiff_tz),
                ):
                    raw_val = sub.get(tag)
                    if raw_val:
                        dt, tz_off = _parse_exif_dt(str(raw_val), off_cand, tz)
                        if _is_valid_date(dt, tz=tz):
                            meta.date = dt
                            meta.date_source = label
                            meta.tz_offset = tz_off
                            break
                if meta.date is None:
                    raw_cd = exif.get(_TAG_DATETIME)
                    if raw_cd:
                        dt, tz_off = _parse_exif_dt(
                            str(raw_cd), off_dt or off_dto or off_dtd or tiff_tz, tz
                        )
                        if _is_valid_date(dt, tz=tz):
                            meta.date = dt
                            meta.date_source = "exif:CreateDate"
                            meta.tz_offset = tz_off
            meta.width = int(w) if w else None
            meta.height = int(h) if h else None
    except Exception as e:
        log.debug("pillow meta error %s: %s", path, e)
    return meta


def _run_exiftool_args(exiftool: Path, args: list[str], *, timeout: int = 15) -> subprocess.CompletedProcess[str]:
    """Запускает exiftool через UTF-8 argfile (безопасно для кириллицы и эмодзи на Windows)."""
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".args", delete=False
        ) as tf:
            tf.write("\n".join(args) + "\n")
            tmp_path = Path(tf.name)
        cmd = [str(exiftool), "-charset", "filename=utf8", "-@", str(tmp_path)]
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _read_exiftool_fallback(path: Path, tz: ZoneInfo) -> MediaMetadata:
    exiftool = find_binary("exiftool")
    meta = MediaMetadata()
    if exiftool is None:
        return meta
    args = [
        "-j",
        "-n",
        "-G1",
        "-DateTimeOriginal",
        "-OffsetTimeOriginal",
        "-OffsetTimeDigitized",
        "-OffsetTime",
        "-TimeZoneOffset",
        "-TimeZone",
        "-CreateDate",
        "-QuickTime:CreationDate",
        "-QuickTime:CreateDate",
        "-Keys:CreationDate",
        "-Keys:AndroidTimeZone",
        "-UserData:TimeZone",
        "-QuickTime:TimeZone",
        "-Make",
        "-Model",
        "-ImageWidth",
        "-ImageHeight",
        "-Duration",
        "--",
        str(path),
    ]
    try:
        res = _run_exiftool_args(exiftool, args, timeout=15)
        if res.returncode != 0 or not res.stdout.strip():
            return meta
        arr = json.loads(res.stdout)
        if not arr or not isinstance(arr[0], dict):
            return meta
        d: dict[str, Any] = arr[0]

        def _get_tag(*names: str) -> Any:
            for nm in names:
                v = d.get(nm)
                if v not in (None, ""):
                    return v
            return None

        tiff_tz = _parse_tiff_tz_offset(_get_tag("ExifIFD:TimeZoneOffset", "IFD0:TimeZoneOffset", "TimeZoneOffset"))
        off_dto = _get_tag("ExifIFD:OffsetTimeOriginal", "OffsetTimeOriginal")
        off_dtd = _get_tag("ExifIFD:OffsetTimeDigitized", "OffsetTimeDigitized")
        off_dt = _get_tag("ExifIFD:OffsetTime", "OffsetTime")
        tz_android = _get_tag(
            "Keys:AndroidTimeZone",
            "UserData:TimeZone",
            "QuickTime:TimeZone",
            "TimeZone",
        )
        off_dto_s = str(off_dto) if off_dto else None
        off_dtd_s = str(off_dtd) if off_dtd else None
        off_dt_s = str(off_dt) if off_dt else None
        tz_android_s = str(tz_android) if tz_android else None

        exif_dto = _get_tag("ExifIFD:DateTimeOriginal", "DateTimeOriginal")
        qt_creation = _get_tag("Keys:CreationDate", "QuickTime:CreationDate", "CreationDate")
        exif_cd = _get_tag("ExifIFD:CreateDate", "IFD0:CreateDate", "CreateDate")
        qt_cd = _get_tag("QuickTime:CreateDate")

        if exif_dto:
            dt, tz_off = _parse_exif_dt(
                str(exif_dto), off_dto_s or off_dtd_s or off_dt_s or tiff_tz, tz
            )
            if _is_valid_date(dt, tz=tz):
                meta.date = dt
                meta.date_source = "exif:DateTimeOriginal"
                meta.tz_offset = tz_off
        if meta.date is None and qt_creation:
            dt, tz_off = _parse_video_ct(str(qt_creation), tz, explicit_offset=tz_android_s)
            if _is_valid_date(dt, tz=tz):
                meta.date = dt
                meta.date_source = "video:creation_time"
                meta.tz_offset = tz_off
        if meta.date is None and exif_cd:
            dt, tz_off = _parse_exif_dt(
                str(exif_cd), off_dt_s or off_dto_s or off_dtd_s or tiff_tz, tz
            )
            if _is_valid_date(dt, tz=tz):
                meta.date = dt
                meta.date_source = "exif:CreateDate"
                meta.tz_offset = tz_off
        if meta.date is None and qt_cd:
            # QuickTime:CreateDate хранится в UTC БЕЗ 'Z'
            dt, tz_off = _parse_video_ct(str(qt_cd), tz, explicit_offset=tz_android_s)
            if _is_valid_date(dt, tz=tz):
                meta.date = dt
                meta.date_source = "video:creation_time"
                meta.tz_offset = tz_off

        make_v = _get_tag("IFD0:Make", "Make")
        model_v = _get_tag("IFD0:Model", "Model")
        meta.camera_make = str(make_v).strip() if make_v else None
        meta.camera_model = str(model_v).strip() if model_v else None
        w_v = _get_tag("File:ImageWidth", "ExifIFD:ExifImageWidth", "Track1:ImageWidth", "ImageWidth")
        h_v = _get_tag("File:ImageHeight", "ExifIFD:ExifImageHeight", "Track1:ImageHeight", "ImageHeight")
        dur_v = _get_tag("QuickTime:Duration", "Duration")
        if w_v:
            meta.width = int(w_v)
        if h_v:
            meta.height = int(h_v)
        if dur_v is not None:
            meta.duration_sec = float(dur_v)
    except Exception as e:
        log.debug("exiftool fallback error %s: %s", path, e)
    return meta


def _parse_video_ct(
    raw_ct: str | None,
    tz: ZoneInfo,
    *,
    explicit_offset: str | None = None,
) -> tuple[datetime | None, str | None]:
    """Парсит время видео: явный offset (Apple/Samsung/Android) сохраняется, UTC переводится в explicit_offset или tz."""
    if not raw_ct:
        return None, None
    s = str(raw_ct).strip().strip("\x00")
    if not s or s.startswith("0000"):
        return None, None
    # Нормализуем EXIF-подобный формат YYYY:MM:DD -> YYYY-MM-DD
    if len(s) >= 10 and s[4] == ":" and s[7] == ":":
        s = f"{s[:4]}-{s[5:7]}-{s[8:]}"
    # Убираем пробел перед смещением: "2025-04-19 14:30:00 +0300" -> "2025-04-19 14:30:00+0300"
    s = re.sub(r"\s+([+\-]\d{2}:?\d{2}|Z)$", r"\1", s)

    if s.endswith("Z"):
        try:
            parsed_utc = datetime.fromisoformat(s[:-1] + "+00:00")
            exp_tz, _ = _parse_tz_value(explicit_offset, parsed_utc)
            if exp_tz is not None:
                local_dt = parsed_utc.astimezone(exp_tz)
                off = local_dt.utcoffset()
                return local_dt, (format_utc_offset(off) if off is not None else None)
            return parsed_utc.astimezone(tz), None
        except ValueError:
            return None, None

    m_off = re.search(r"([+\-]\d{2}:?\d{2})$", s)
    if m_off:
        try:
            norm = s
            off_raw = m_off.group(1)
            if len(off_raw) == 5 and ":" not in off_raw:
                norm = s[:-5] + off_raw[:3] + ":" + off_raw[3:]
            parsed = datetime.fromisoformat(norm)
            if parsed.tzinfo is not None:
                parsed_off = parsed.utcoffset()
                return parsed, (format_utc_offset(parsed_off) if parsed_off is not None else None)
        except ValueError:
            return None, None
    try:
        parsed = datetime.fromisoformat(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        exp_tz, _ = _parse_tz_value(explicit_offset, parsed)
        if exp_tz is not None:
            local_dt = parsed.astimezone(exp_tz)
            off = local_dt.utcoffset()
            return local_dt, (format_utc_offset(off) if off is not None else None)
        return parsed.astimezone(tz), None
    except ValueError:
        return None, None


def _read_video_ffmpeg(path: Path, tz: ZoneInfo) -> MediaMetadata:
    """Резервное чтение метаданных видео через `ffmpeg -hide_banner -i` (если нет ffprobe)."""
    ffmpeg = find_binary("ffmpeg")
    meta = MediaMetadata()
    if ffmpeg is None:
        return meta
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
            meta.duration_sec = (
                int(m_dur.group(1)) * 3600.0
                + int(m_dur.group(2)) * 60.0
                + float(m_dur.group(3))
            )

        rot = 0
        m_rot = re.search(r"displaymatrix:\s*rotation of\s*(-?\d+(?:\.\d+)?)\s*degrees", txt)
        if m_rot:
            rot = int(abs(round(float(m_rot.group(1)))))
        else:
            m_rot2 = re.search(r"(?m)^\s*rotate\s*:\s*(-?\d+(?:\.\d+)?)", txt)
            if m_rot2:
                rot = int(abs(round(float(m_rot2.group(1)))))

        m_v = re.search(r"Stream #\d+:\d+.*?:\s*Video:.*?\b(\d{2,5})x(\d{2,5})\b", txt)
        if m_v:
            wi, hi = int(m_v.group(1)), int(m_v.group(2))
            if rot in (90, 270):
                wi, hi = hi, wi
            meta.width = wi
            meta.height = hi

        m_tz = re.search(
            r"(?im)^\s*(?:com\.samsung\.android\.utc_offset|com\.android\.timezone)\s*:\s*([^\r\n]+)",
            txt,
        )
        explicit_off = m_tz.group(1).strip() if m_tz else None

        m_qt = re.search(r"(?im)^\s*com\.apple\.quicktime\.creationdate\s*:\s*([^\r\n]+)", txt)
        m_ct = re.search(r"(?im)^\s*creation_time\s*:\s*([^\r\n]+)", txt)
        raw_ct = (
            m_qt.group(1).strip() if m_qt else (m_ct.group(1).strip() if m_ct else None)
        )
        dt, tz_off = _parse_video_ct(raw_ct, tz, explicit_offset=explicit_off)
        if _is_valid_date(dt, tz=tz):
            meta.date = dt
            meta.date_source = "video:creation_time"
            meta.tz_offset = tz_off
    except Exception as e:
        log.debug("ffmpeg metadata error %s: %s", path, e)
    return meta


def _read_video_ffprobe(path: Path, tz: ZoneInfo) -> MediaMetadata:
    ffprobe = find_binary("ffprobe")
    meta = MediaMetadata()
    if ffprobe is None:
        return _read_video_ffmpeg(path, tz)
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
            return meta
        data = json.loads(res.stdout)
        fmt = data.get("format") or {}
        tags = fmt.get("tags") or {}
        if fmt.get("duration") is not None:
            meta.duration_sec = float(fmt["duration"])

        explicit_off = (
            tags.get("com.samsung.android.utc_offset")
            or tags.get("com.android.timezone")
        )
        ct = tags.get("com.apple.quicktime.creationdate") or tags.get("creation_time")
        for st in data.get("streams") or []:
            if st.get("codec_type") == "video":
                w = st.get("width")
                h = st.get("height")
                rot = 0
                for sd in st.get("side_data_list") or []:
                    if "rotation" in sd:
                        with_rot = sd.get("rotation")
                        if with_rot is not None:
                            rot = int(abs(float(with_rot)))
                st_tags = st.get("tags") or {}
                if rot == 0 and st_tags.get("rotate"):
                    rot = int(abs(float(st_tags["rotate"])))
                if w and h:
                    if rot in (90, 270):
                        w, h = h, w
                    meta.width = int(w)
                    meta.height = int(h)
                if not explicit_off:
                    explicit_off = (
                        st_tags.get("com.samsung.android.utc_offset")
                        or st_tags.get("com.android.timezone")
                    )
                if not ct:
                    ct = st_tags.get("com.apple.quicktime.creationdate") or st_tags.get(
                        "creation_time"
                    )
                break

        dt, tz_off = _parse_video_ct(
            str(ct) if ct else None,
            tz,
            explicit_offset=str(explicit_off) if explicit_off else None,
        )
        if _is_valid_date(dt, tz=tz):
            meta.date = dt
            meta.date_source = "video:creation_time"
            meta.tz_offset = tz_off
    except Exception as e:
        log.debug("ffprobe error %s: %s", path, e)
    return meta


def _infer_video_tz_from_filename(
    meta: MediaMetadata, filename: str, home_tz: ZoneInfo
) -> None:
    """Кросс-проверка UTC-видео без тега пояса (например Android 14) по локальному имени YYYYMMDD_HHMMSS."""
    if meta.date is None or meta.date_source != "video:creation_time" or meta.tz_offset is not None:
        return
    fn_hit = parse_filename_date(filename, home_tz)
    if fn_hit is None:
        return
    fn_dt, fn_src = fn_hit
    if fn_src not in ("filename:ymd_hms", "filename:iso_hms"):
        return
    fn_naive = fn_dt.replace(tzinfo=None)
    utc_dt = meta.date.astimezone(timezone.utc)
    dur_sec = float(meta.duration_sec or 0.0)
    # У Android creation_time часто ставится в КОНЦЕ записи — проверяем оба ориентира (конец и начало)
    candidates = [utc_dt]
    if dur_sec > 1.0:
        candidates.insert(0, utc_dt - timedelta(seconds=dur_sec))
    best: tuple[float, int, datetime] | None = None
    for ref_utc in candidates:
        diff_sec = (fn_naive - ref_utc.replace(tzinfo=None)).total_seconds()
        if not (-12 * 3600 - 180 <= diff_sec <= 14 * 3600 + 180):
            continue
        quarter_hours = round(diff_sec / 900.0)
        residual = abs(diff_sec - quarter_hours * 900.0)
        if residual <= 120.0 and -48 <= quarter_hours <= 56 and (best is None or residual < best[0]):
            best = (residual, quarter_hours, ref_utc)
    if best is None:
        return
    _, qh, ref_utc = best
    offset_td = timedelta(minutes=qh * 15)
    home_off = ref_utc.astimezone(home_tz).utcoffset()
    if home_off is not None and offset_td == home_off:
        return
    tz_inferred = timezone(offset_td)
    meta.date = ref_utc.astimezone(tz_inferred)
    meta.tz_offset = format_utc_offset(offset_td)


def read_media_metadata(
    path: Path,
    source_root: Path,
    mtime: float,
    *,
    is_video: bool,
    tz: ZoneInfo,
) -> MediaMetadata:
    """Читает метаданные и выбирает самую надёжную дату (без mtime как 'надёжной')."""
    if is_video:
        meta = _read_video_ffprobe(path, tz)
        if meta.date is None or meta.tz_offset is None:
            fb = _read_exiftool_fallback(path, tz)
            if meta.date is None and fb.date is not None:
                meta.date = fb.date
                meta.date_source = fb.date_source
                meta.tz_offset = fb.tz_offset
            elif meta.tz_offset is None and fb.tz_offset is not None and meta.date is not None:
                # Сохраняем найденный ExifTool часовой пояс (например Keys:AndroidTimeZone)
                exp_tz, exp_str = _parse_tz_value(fb.tz_offset, meta.date.astimezone(timezone.utc))
                if exp_tz is not None and exp_str is not None:
                    meta.date = meta.date.astimezone(exp_tz)
                    meta.tz_offset = exp_str
            if meta.duration_sec is None:
                meta.duration_sec = fb.duration_sec
        _infer_video_tz_from_filename(meta, path.name, tz)
    else:
        meta = _read_photo_pillow(path, tz)
        if is_raw_file(path) or meta.date is None:
            fb = _read_exiftool_fallback(path, tz)
            if meta.date is None and fb.date is not None:
                meta.date = fb.date
                meta.date_source = fb.date_source
                meta.tz_offset = fb.tz_offset
            if meta.width is None:
                meta.width = fb.width
            if meta.height is None:
                meta.height = fb.height
            if meta.camera_make is None:
                meta.camera_make = fb.camera_make
            if meta.camera_model is None:
                meta.camera_model = fb.camera_model

    if meta.date is None:
        fn_hit = parse_filename_date(path.name, tz)
        if fn_hit is not None:
            meta.date, meta.date_source = fn_hit

    if meta.date is None:
        hint = parse_folder_hint(path, source_root, tz)
        if hint is not None:
            meta.date = hint
            meta.date_source = "folder_hint"

    # Не подменяем дату mtime как надёжную — просто фиксируем её как 'mtime'
    # чтобы конвейер отправил файл в bucket='no_date' с отображением ориентира.
    if meta.date is None:
        fallback_dt = datetime.fromtimestamp(mtime, tz=timezone.utc).astimezone(tz)
        if _is_valid_date(fallback_dt, tz=tz):
            meta.date = fallback_dt
            meta.date_source = "mtime"

    return meta

"""Поиск внешних инструментов, моделей, санитайзинг путей и формат архива."""

from __future__ import annotations

import os
import re
import shutil
from datetime import datetime
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[3]

_INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def project_root() -> Path:
    return _PROJECT_ROOT


def _tool_roots() -> list[Path]:
    return [_PROJECT_ROOT / "tools"]


def find_binary(name: str) -> Path | None:
    """Ищет бинарник в PATH, затем в локальной папке tools/."""
    found = shutil.which(name)
    if found:
        return Path(found)

    exe = f"{name}.exe" if os.name == "nt" else name
    sub = "exiftool" if name == "exiftool" else "ffmpeg"
    for root in _tool_roots():
        for cand in (root / sub / exe, root / sub / name, root / exe, root / name):
            if cand.is_file():
                return cand
    return None


def find_model(filename: str) -> Path | None:
    """Ищет модель MediaPipe относительно __file__, никогда не от Path.cwd()."""
    for root in _tool_roots():
        cand = root / "models" / filename
        if cand.is_file():
            return cand
    return None


def sanitize_component(name: str) -> str:
    """Делает имя папки/файла безопасным для Windows и SMB."""
    s = _INVALID_CHARS.sub(" ", name)
    s = re.sub(r"\s+", " ", s).strip(" .")
    if not s:
        return "_"
    stem = s.split(".", 1)[0].upper()
    if stem in _RESERVED_NAMES:
        s = f"_{s}"
    return s


def long_path(path: Path) -> str:
    """Добавляет префикс \\\\?\\ для длинных путей Windows."""
    s = str(path)
    if os.name != "nt" or s.startswith("\\\\?\\") or len(s) < 240:
        return s
    if s.startswith("\\\\"):
        return "\\\\?\\UNC\\" + s[2:]
    return "\\\\?\\" + s


def five_year_bucket(year: int) -> str:
    start = (year // 5) * 5
    return f"{start}-{start + 4}"


def build_month_rel_folder(year: int, month: int, event_name: str | None = None) -> Path:
    base = f"{year:04d}-{month:02d}"
    if event_name and event_name.strip():
        safe = sanitize_component(event_name.strip())
        folder_name = f"{base} {safe}"
    else:
        folder_name = base
    return Path(five_year_bucket(year)) / f"{year:04d}" / folder_name


def format_archive_filename(
    dt: datetime,
    *,
    nnn: int,
    width: int,
    ext: str,
    event_name: str | None = None,
    suffix: str = "",
) -> str:
    date_part = dt.strftime("%Y-%m-%d %H.%M")
    nnn_part = f"{nnn:0{width}d}"
    ext_clean = ext if ext.startswith(".") or not ext else f".{ext}"
    safe_suffix = ""
    if suffix:
        lead = " " if suffix.startswith(" ") else ""
        cleaned = _INVALID_CHARS.sub(" ", suffix)
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
        if cleaned:
            safe_suffix = f"{lead}{cleaned}"
    if event_name and event_name.strip():
        safe = sanitize_component(event_name.strip())
        return f"{nnn_part} {date_part} {safe}{safe_suffix}{ext_clean}"
    return f"{nnn_part} {date_part}{safe_suffix}{ext_clean}"


def plural_ru(n: int, forms: tuple[str, str, str]) -> str:
    """Склонение русских существительных: plural_ru(5, ('клип', 'клипа', 'клипов'))."""
    val = abs(int(n))
    mod100 = val % 100
    mod10 = val % 10
    if 11 <= mod100 <= 14:
        return forms[2]
    if mod10 == 1:
        return forms[0]
    if 2 <= mod10 <= 4:
        return forms[1]
    return forms[2]


def is_path_within(path: Path, roots: list[Path]) -> bool:
    """Проверяет, что resolved-путь лежит строго внутри одного из разрешённых корней."""
    try:
        rp = path.resolve()
    except OSError:
        return False
    for root in roots:
        try:
            rr = root.resolve()
        except OSError:
            continue
        if rp == rr or rr in rp.parents:
            return True
    return False

"""Минимальная конфигурация и пресеты автоотбора."""

from __future__ import annotations

import functools
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

AutoCullMode = Literal["cautious", "balanced", "aggressive"]


@dataclass(frozen=True)
class CullPreset:
    name: str
    label_ru: str
    series_time_window_sec: int
    series_phash_threshold: int
    phash_dup_threshold: int
    blur_sharpness_min: float
    auto_trash_series_losers: bool
    short_burst_window_sec: float = 10.0
    short_burst_phash_max: int = 30
    short_burst_color_min: float = 0.78


CULL_PRESETS: dict[AutoCullMode, CullPreset] = {
    "cautious": CullPreset(
        name="cautious",
        label_ru="Осторожный",
        series_time_window_sec=10,
        series_phash_threshold=12,
        phash_dup_threshold=8,
        blur_sharpness_min=35.0,
        auto_trash_series_losers=False,
        short_burst_window_sec=5.0,
        short_burst_phash_max=24,
        short_burst_color_min=0.84,
    ),
    "balanced": CullPreset(
        name="balanced",
        label_ru="Сбалансированный",
        series_time_window_sec=25,
        series_phash_threshold=15,
        phash_dup_threshold=10,
        blur_sharpness_min=50.0,
        auto_trash_series_losers=False,
        short_burst_window_sec=10.0,
        short_burst_phash_max=30,
        short_burst_color_min=0.78,
    ),
    "aggressive": CullPreset(
        name="aggressive",
        label_ru="Агрессивный",
        series_time_window_sec=45,
        series_phash_threshold=18,
        phash_dup_threshold=12,
        blur_sharpness_min=70.0,
        auto_trash_series_losers=True,
        short_burst_window_sec=15.0,
        short_burst_phash_max=32,
        short_burst_color_min=0.72,
    ),
}


POPULAR_TIMEZONES: tuple[tuple[str, str], ...] = (
    ("Europe/Kaliningrad", "Калининград"),
    ("Europe/Moscow", "Москва"),
    ("Europe/Samara", "Самара"),
    ("Asia/Yekaterinburg", "Екатеринбург"),
    ("Asia/Omsk", "Омск"),
    ("Asia/Novosibirsk", "Новосибирск"),
    ("Asia/Krasnoyarsk", "Красноярск"),
    ("Asia/Irkutsk", "Иркутск"),
    ("Asia/Yakutsk", "Якутск"),
    ("Asia/Vladivostok", "Владивосток"),
    ("Asia/Magadan", "Магадан"),
    ("Asia/Kamchatka", "Камчатка"),
    ("Europe/Minsk", "Минск"),
    ("Asia/Almaty", "Алматы"),
    ("Asia/Tashkent", "Ташкент"),
    ("Asia/Tbilisi", "Тбилиси"),
    ("Asia/Yerevan", "Ереван"),
    ("Asia/Baku", "Баку"),
    ("UTC", "UTC"),
)

_CANONICAL_TZ_REGIONS = frozenset(
    {
        "Africa",
        "America",
        "Antarctica",
        "Arctic",
        "Asia",
        "Atlantic",
        "Australia",
        "Europe",
        "Indian",
        "Pacific",
    }
)


def _format_tz_offset(tz_id: str, now_utc: datetime) -> tuple[int, str] | None:
    try:
        offset_td = now_utc.astimezone(ZoneInfo(tz_id)).utcoffset()
    except (ZoneInfoNotFoundError, ValueError):
        return None
    if offset_td is None:
        return None
    total_min = int(offset_td.total_seconds() // 60)
    sign = "+" if total_min >= 0 else "-"
    abs_min = abs(total_min)
    hh, mm = divmod(abs_min, 60)
    return total_min, f"UTC{sign}{hh:02d}:{mm:02d}"


@functools.lru_cache(maxsize=1)
def list_available_timezones() -> dict[str, list[dict[str, Any]]]:
    """Возвращает популярные и все канонические IANA-часовые пояса с текущим сдвигом UTC."""
    avail = available_timezones()
    now_utc = datetime.now(ZoneInfo("UTC"))

    popular: list[dict[str, Any]] = []
    for tz_id, city_ru in POPULAR_TIMEZONES:
        if tz_id not in avail:
            continue
        info = _format_tz_offset(tz_id, now_utc)
        if info is None:
            continue
        offset_min, offset_str = info
        popular.append(
            {
                "id": tz_id,
                "offset": offset_str,
                "offset_minutes": offset_min,
                "label": f"{offset_str} · {city_ru} ({tz_id})",
            }
        )
    popular.sort(key=lambda item: (item["offset_minutes"], item["id"]))

    all_zones: list[dict[str, Any]] = []
    for tz_id in avail:
        if tz_id != "UTC" and ("/" not in tz_id or tz_id.split("/", 1)[0] not in _CANONICAL_TZ_REGIONS):
            continue
        info = _format_tz_offset(tz_id, now_utc)
        if info is None:
            continue
        offset_min, offset_str = info
        all_zones.append(
            {
                "id": tz_id,
                "offset": offset_str,
                "offset_minutes": offset_min,
                "label": f"{offset_str} · {tz_id}",
            }
        )
    all_zones.sort(key=lambda item: (item["offset_minutes"], item["id"]))
    return {"popular": popular, "all": all_zones}


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sources: list[Path] = Field(min_length=1)
    archive_root: Path
    trash_root: Path
    timezone: str = "Asia/Irkutsk"
    auto_cull_mode: AutoCullMode = "balanced"
    skip_recent_seconds: int = Field(default=300, ge=0)
    data_dir: Path | None = None

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        tz = value.strip()
        if not tz:
            raise ValueError("Неизвестный часовой пояс: ")
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Неизвестный часовой пояс: {tz}") from exc
        return tz

    @model_validator(mode="after")
    def _validate_paths_no_overlap(self) -> AppConfig:
        def _overlaps(a: Path, b: Path) -> bool:
            try:
                ra = a.resolve()
                rb = b.resolve()
            except OSError:
                return False
            return ra == rb or ra in rb.parents or rb in ra.parents

        for src in self.sources:
            if _overlaps(src, self.archive_root):
                raise ValueError(
                    f"Папка входящих и архив не должны совпадать или быть вложены друг в друга: "
                    f"{src} <-> {self.archive_root}"
                )
            if _overlaps(src, self.trash_root):
                raise ValueError(
                    f"Папка входящих и корзина не должны совпадать или быть вложены друг в друга: "
                    f"{src} <-> {self.trash_root}"
                )
        if _overlaps(self.archive_root, self.trash_root):
            raise ValueError(
                f"Архив и корзина не должны совпадать или быть вложены друг в друга: "
                f"{self.archive_root} <-> {self.trash_root}"
            )
        return self

    @property
    def preset(self) -> CullPreset:
        return CULL_PRESETS[self.auto_cull_mode]

    def resolved_data_dir(self) -> Path:
        if self.data_dir is not None:
            return self.data_dir
        import os

        local_appdata = os.environ.get("LOCALAPPDATA")
        if local_appdata:
            return Path(local_appdata) / "media_organizer_v2"
        return Path.home() / ".local" / "share" / "media_organizer_v2"

    def db_path(self) -> Path:
        return self.resolved_data_dir() / "state.sqlite"

    def thumbs_dir(self) -> Path:
        return self.resolved_data_dir() / "thumbs"

    def crops_dir(self) -> Path:
        return self.resolved_data_dir() / "crops"


def load_config(path: Path) -> AppConfig:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Некорректный YAML в {path}: ожидается словарь")
    return AppConfig.model_validate(raw)


def save_config(path: Path, cfg: AppConfig) -> None:
    data = cfg.model_dump(mode="json", exclude_none=True)
    text = yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

# Архитектура Media Organizer v2

Подробная техническая спецификация для разработчиков и ИИ-агентов. Операционные правила, ограничения среды и чек-лист инвариантов см. в [AGENTS.md](AGENTS.md), пользовательское руководство — в [README.md](README.md).

## 1. Структура репозитория

```text
media_organizer_v2/
├── .gitignore                         # Исключения Git (config.yaml, .venv, tools, кеши, .pytest-tmp)
├── Запустить Media Organizer v2.bat   # Windows-лаунчер (строго ASCII + CRLF; копирует config.example.yaml при отсутствии)
├── pyproject.toml                     # Зависимости, ruff, mypy --strict, pytest --basetemp=.pytest-tmp
├── config.example.yaml                # Пример минимальной конфигурации
├── config.yaml                        # Рабочий локальный конфиг (не коммитится)
├── tools/                             # Локальные бинарники и модели (в .gitignore; см. docs/README.md)
│   ├── ffmpeg/ffmpeg.exe              # FFmpeg (ffprobe не обязателен)
│   ├── exiftool/exiftool.exe          # ExifTool + exiftool_files/
│   └── models/                        # Модели MediaPipe (blaze_face_full_range.tflite, face_landmarker.task)
├── docs/
│   ├── AGENTS.md                      # Операционный гайд для разработчиков и ИИ-агентов
│   ├── ARCHITECTURE.md                # Этот документ
│   └── README.md                      # Пользовательская документация и запуск
├── src/media_organizer_v2/
│   ├── __init__.py
│   ├── __main__.py                    # Точка входа python -m media_organizer_v2
│   ├── cli.py                         # Typer CLI: ui, scan, undo
│   ├── config.py                      # AppConfig (Pydantic), CULL_PRESETS, часовые пояса, load/save YAML
│   ├── core/
│   │   ├── paths.py                   # Поиск бинарников/моделей от __file__, sanitize, формат архива, long_path, plural_ru
│   │   ├── db.py                      # Локальная SQLite БД (WAL, RLock), миграции, CRUD сессий/запусков/склеек/правил суффиксов
│   │   ├── image_io.py                # open_upright (EXIF/HEIF), превью, встроенные превью RAW (exiftool), кропы лиц
│   │   ├── dates.py                   # EXIF, TIFF 0x882A, Samsung/Android/QuickTime видео-TZ, exiftool fallback, классификаторы
│   │   ├── quality.py                 # pHash, color_sig (HSV-гистограмма), резкость/смаз/экспозиция/шум, MediaPipe лица
│   │   ├── archive.py                 # Read-only сканер архива, head/tail и SHA-256 хеширование
│   │   ├── video_concat.py            # ffprobe/ffmpeg probe, rotation/fps, pHash+HSV сигнатуры, 1-часовая группировка, concat
│   │   ├── pipeline.py                # 5-этапный отменяемый read-only конвейер сканирования, серии и short-burst
│   │   └── executor.py                # План переноса, суффиксы по диапазону, коллизии, .mo2part move, apply, undo, empty_trash
│   └── web/
│       ├── app.py                     # FastAPI REST API (30 маршрутов), безопасность, _TaskState, подсказки возраста детей
│       └── static/
│           ├── index.html             # 4-экранная SPA + модалки (compare, lightbox, confirm, guide с SVG-схемами)
│           ├── app.css                # Студийная дизайн-система (3 темы: dark / gray / Warm Paper light, Google Sans 14px)
│           ├── app.js                 # Логика SPA, compare A/B, lightbox, массовый выбор, суффиксы, тултипы, localStorage
│           ├── favicon.svg            # Векторная иконка приложения
│           └── fonts/                 # 8 локальных variable .woff2 Google Sans (офлайн, Cyrillic + Latin, 400–700)
└── tests/
    ├── conftest.py                    # Фикстура env_cfg и генераторы тестовых изображений
    ├── test_dates_and_layout.py       # Даты, Samsung/Android/TIFF TZ, exiftool UTF-8 argfile, классификаторы, layout, plural_ru
    ├── test_quality_and_culling.py    # EXIF-поворот, битые фото, экспозиция, боке, скриншоты, кроп лиц
    ├── test_archive_and_dedup.py      # Архив, дедупликация, перекрытие путей, инвалидация TZ, flat-pHash, полночь, RAW-пара, short-burst
    ├── test_executor_apply_undo.py    # Пары, multi-companion, коллизии, .mo2part, cancelled/partial, суффиксы по диапазону, empty_trash
    ├── test_video_concat.py           # Миграция БД, 1-часовая группировка, rotation/fps/TZ, Android neg gap, apply/undo, CRUD API
    └── test_web_api.py                # E2E REST API, TZ-бейджи, возраст детей, статистика runs, CSRF/target_folder/preview-image
```

## 2. Конфигурация (`config.py`)

`AppConfig` использует `ConfigDict(extra="forbid")` и `@model_validator(mode="after")`, запрещающий совпадение и взаимную вложенность `sources`, `archive_root` и `trash_root`:

| Поле | Тип | По умолчанию | Назначение |
|---|---|---|---|
| `sources` | `list[Path]` (`min_length=1`) | — | Папки-источники с новыми фото/видео |
| `archive_root` | `Path` | — | Корень архива (`5-летка \ Год \ YYYY-MM [Название]`) |
| `trash_root` | `Path` | — | Единая корзина (`_Корзина\<run_id>\`) |
| `timezone` | `str` | `"Asia/Irkutsk"` | Домашний IANA-часовой пояс (валидируется через `ZoneInfo`; `list_available_timezones()` отдаёт популярные и все канонические пояса) |
| `auto_cull_mode` | `"cautious" \| "balanced" \| "aggressive"` | `"balanced"` | Режим автоотбора |
| `skip_recent_seconds` | `int` (`>= 0`) | `300` | Пропуск недавно изменённых файлов (защита от недокачанных загрузок) |
| `data_dir` | `Path \| None` | `None` | Переопределение папки локальных данных (иначе `%LOCALAPPDATA%\media_organizer_v2`) |

Пути локальных данных на SSD:
- `resolved_data_dir()` → `%LOCALAPPDATA%\media_organizer_v2` (fallback: `~/.local/share/media_organizer_v2`)
- `db_path()` → `<data_dir>/state.sqlite`
- `thumbs_dir()` → `<data_dir>/thumbs`
- `crops_dir()` → `<data_dir>/crops`

### Пресеты `CULL_PRESETS` (`CullPreset`)

| Пресет | `label_ru` | `series_time_window_sec` | `series_phash_threshold` | `phash_dup_threshold` | `blur_sharpness_min` | `auto_trash_series_losers` | `short_burst_window_sec` | `short_burst_phash_max` | `short_burst_color_min` |
|---|---|---:|---:|---:|---:|---|---:|---:|---:|
| `cautious` | Осторожный | 10 | 12 | 8 | 35.0 | `False` | 5.0 | 24 | 0.84 |
| `balanced` | Сбалансированный | 25 | 15 | 10 | 50.0 | `False` | 10.0 | 30 | 0.78 |
| `aggressive` | Агрессивный | 45 | 18 | 12 | 70.0 | `True` | 15.0 | 32 | 0.72 |

Параметры `short_burst_*` используются в `pipeline.py` для объединения быстрых серий с одной камеры при сильном сдвиге кадра (когда обычный `pHash` расходится), если совпадает цветовая HSV-гистограмма (`color_sig`).

## 3. База данных SQLite (`core/db.py`)

`StateDB` — потокобезопасная обёртка (`threading.RLock`, `check_same_thread=False`). При открытии включаются:
- `PRAGMA journal_mode=WAL`
- `PRAGMA synchronous=NORMAL`
- `PRAGMA foreign_keys=ON`
- `PRAGMA busy_timeout=15000`

### Таблицы (9)

1. **`file_cache`** (PK: `path`, индексы: `size`, `sha256`): постоянный кеш анализа входящих файлов:
   `path`, `size`, `mtime_ns`, `is_video`, `head_tail`, `sha256`, `phash`, `width`, `height`, `duration_sec`, `date_iso`, `date_source`, `tz_offset`, `camera_make`, `camera_model`, `sharpness`, `blur_kind`, `exposure`, `dark_frac`, `bright_frac`, `noise`, `contrast`, `face_count`, `eyes_closed`, `smile`, `face_sharpness`, `face_area_ratio`, `face_bbox`, `is_broken`, `video_codec`, `audio_codec`, `video_fps`, `video_orientation`, `video_rotation`, `video_first_sig`, `video_last_sig`, `meta_ver`, `cached_home_tz`, `color_sig`, `updated_at`.
2. **`archive_cache`** (PK: `path`, индексы: `size`, `head_tail`, `sha256`): read-only индекс существующего архива. Несуществующие файлы удаляются через `prune_archive_cache`.
3. **`sessions`** (PK: `session_id`): метаданные сканов (`created_at`, `status`: `ready|applied`, `summary_json`).
4. **`session_items`** (PK: `item_id AUTOINCREMENT`, FK → `sessions` ON DELETE CASCADE, индексы: `session_id`, `(session_id, bucket)`, `(session_id, group_id)`): элементы сессии (`path`, `source_root`, `is_video`, `size`, `width`, `height`, `duration_sec`, `date_iso`, `date_source`, `tz_offset`, `date_epoch`, `bucket`, `group_id`, `default_action`, `user_action`, `user_date_override`, `reason`, `issues_json`, `quality_score`, `sharpness`, `blur_kind`, `exposure`, `face_count`, `eyes_closed`, `smile`, `face_sharpness`, `face_bbox`, `paired_with`). Колонка `paired_with` хранит путь либо JSON-список путей для нескольких компаньонов (например `JPG + CR3 + DNG`).
5. **`month_targets`** (PK: `(session_id, month_key)`, FK → `sessions` ON DELETE CASCADE): целевая папка (`target_folder`), название события (`event_name`) и JSON-список правил суффиксов по диапазону (`file_suffix_rules_json`).
6. **`runs`** (PK: `run_id`): журнал запусков переноса (`session_id`, `created_at`, `status`: `running|applied|partial|cancelled|undone|purged`, `moved_count`, `trashed_count`, `trashed_bytes`, `trash_dir`).
7. **`run_ops`** (PK: `(run_id, op_id)`, FK → `runs` ON DELETE CASCADE): атомарные операции внутри запуска (`op_type`: `move|trash|concat_merged`, `src`, `dst`, `status`: `done|failed|undone`, `error`).
8. **`concat_groups`** (PK: `(session_id, group_id)`, FK → `sessions` ON DELETE CASCADE): группы склейки видео (`title`, `approved`, `is_manual`, `orientation`, `start_iso`, `total_duration`, `reason`).
9. **`concat_group_clips`** (PK: `(session_id, group_id, item_id)`, FK → `concat_groups` и `session_items` ON DELETE CASCADE): упорядоченные клипы внутри группы (`position`, `included`, `gap_sec`, `similarity`).

### Идемпотентные миграции (`_migrate()`)

Выполняются при каждом `__init__`:
- `_VIDEO_CACHE_MIGRATIONS` → `file_cache`: `video_codec`, `audio_codec`, `video_fps`, `video_orientation`, `video_rotation`, `video_first_sig`, `video_last_sig`, `tz_offset`, `meta_ver`, `cached_home_tz`, `color_sig`.
- `_SESSION_ITEMS_MIGRATIONS` → `session_items`: `tz_offset`, `date_epoch`.
- `_MONTH_TARGETS_MIGRATIONS` → `month_targets`: `file_suffix_rules_json`.

Все новые колонки обязательно добавляются одновременно в `_SCHEMA` и в соответствующий список миграций.

## 4. Метаданные, даты и часовые пояса (`core/dates.py`)

- **Фото (JPEG / HEIC / RAW / TIFF):** читаются `DateTimeOriginal` / `DateTimeDigitized` + `OffsetTimeOriginal` / `OffsetTimeDigitized` / `OffsetTime`, а также TIFF/EP тег `TimeZoneOffset` (`0x882A`).
- **Видео (iPhone MOV, Samsung/Android MP4, экшн-камеры):** читаются `com.apple.quicktime.creationdate`, `creation_time`, а также `com.samsung.android.utc_offset`, `com.android.timezone` (поддержка `±HH:?MM` и IANA `ZoneInfo`) и `Keys:AndroidTimeZone`. Для Android-видео с UTC `creation_time` без явного пояса поддерживается вывод смещения по локальному имени файла (с учётом того, что `creation_time` может фиксировать конец записи).
- **Работа без `ffprobe`:** парсер `ffmpeg -hide_banner -i` обрабатывает даты как с `T`, так и с пробелом (`([^\r\n]+)`), используя `encoding="utf-8", errors="replace"`.
- **ExifTool fallback:** запускается с `-charset filename=utf8`, `-G1`, UTF-8 argfile (`-@`), явно запрашивает `-Keys:AndroidTimeZone` и различает локальный `EXIF:CreateDate` и UTC `QuickTime:CreateDate`.
- **Сохранение оригинального пояса и инвалидация кеша:**
  - `file_cache.tz_offset` содержит **только явно найденное** в файле смещение (`NULL`, если его нет).
  - `META_CACHE_VERSION = 2` в `pipeline.py`: запись перечитывается, если устарел `meta_ver`, `video_orientation == "unknown"` или изменился `cached_home_tz` у файлов без явного `tz_offset`.
  - `compute_tz_info` выставляет `tz_differs=True` только при наличии явного смещения файла, отличного от домашнего пояса в `config.yaml`, предотвращая ложные метки `🌍` при смене домашнего пояса.
- **Сортировка по времени:** для хронологически корректного порядка файлов из разных часовых поясов в `session_items` хранится `date_epoch` (Unix timestamp).

## 5. 5-этапный конвейер сканирования (`core/pipeline.py`)

`run_scan_pipeline(cfg, db, cancel_event=..., progress_cb=..., enable_faces=True)` — полностью отменяемый (`ScanCancelledError`) и **строго read-only** по отношению к `sources` и `archive_root`.

Служебные папки `_IGNORE_DIRS` пропускаются: `@eaDir`, `#recycle`, `$RECYCLE.BIN`, `System Volume Information`, `.media_organizer`, `_Корзина`, `_quarantine`. Дополнительно при обходе `sources` жёстко пропускаются реальные пути `cfg.archive_root` и `cfg.trash_root`.

### Этапы

1. **Поиск файлов и индексация архива:** обход `sources` с фильтром `is_media_file` и `skip_recent_seconds`, плюс `scan_archive(cfg.archive_root, db)`.
2. **Метаданные и хеши (`file_cache`):**
   - `ThreadPoolExecutor(max_workers=6)`: `read_media_metadata` + `head_tail_hash`. Батч-запись каждые 100 файлов.
   - `ThreadPoolExecutor(max_workers=4)`: полный `sha256_hash` считается **только** при совпадении `size` с другим входящим файлом или с `archive_cache`. Батч-запись каждые 50 файлов.
3. **Анализ фото и параметров видео:**
   - Фото (`DISPLAY_IMAGE_EXTS`), `ThreadPoolExecutor(max_workers=4)`: `analyze_photo` (`quality.py`) считает `pHash`, `color_sig` (нормализованная HSV-гистограмма для short-burst), `sharpness`, `blur_kind` (`none`/`soft`/`motion`/`defocus`), `exposure`, `dark_frac`, `bright_frac`, `noise`, `contrast` и (при `enable_faces=True`) лица через MediaPipe (`FaceDetector` + `FaceLandmarker`).
   - Видео (`Этап 3b`), `ThreadPoolExecutor(max_workers=3)`: `probe_video_details` (кодеки, `fps`, реальное разрешение с учётом `rotation_deg`, `orientation`) и `extract_video_signatures` (первый/последний кадр → `pHash` + HSV-гистограмма).
4. **Классификация, дедупликация и серии:**
   - `_link_pairs(entries)`: связывает RAW+JPEG и Live Photo (`HEIC+MOV/MP4`), поддерживая **несколько** компаньонов у одного primary (`paired_with` как JSON-список). Файл с компаньонами получает защиту/приоритет в `_score_entry`, чтобы уникальная RAW-пара не ушла в корзину из-за копии JPEG.
   - Порядок бакетов:
     - `auto_trash`: битые/пустые файлы (`broken`), копии из архива (`archive_dup` по SHA-256), точные дубли внутри входящих (`exact_dup`, победитель остаётся участвовать далее).
     - `series`: визуальные дубли и серии скользящим окном по отсортированному таймлайну (не разрываются на границе полуночи `23:59`–`00:00`). Плоские однородные кадры (`dark_frac > 0.85` или `bright_frac > 0.85`) исключаются из `series`, чтобы чёрные/пересвеченные снимки не склеивались по вырожденному `pHash`. Помимо обычного `series_phash_threshold` и `phash_dup_threshold`, применяется **short-burst эвристика**: кадры одной камеры в окне `short_burst_window_sec` с `dist <= short_burst_phash_max` и сходством HSV-цвета `color_hist_similarity >= short_burst_color_min` объединяются в одну серию даже при заметном сдвиге композиции.
     - `bad`: одиночные кадры с проблемами (скриншоты, короткие видео `< 1.5 с`, смаз, закрытые глаза, темнота/пересвет). Эвристика скриншотов проверяет разрешение экрана **только для PNG/WebP без `camera_make`/`camera_model`**.
     - `no_date`: файлы без надёжной даты (`date_source` отсутствует или равен `"mtime"`).
     - `keep`: чистые фото и видео с надёжной датой.
5. **Сохранение сессии и подбор склеек видео:** запись `sessions` + `session_items`, затем `suggest_concat_groups` по всем видео с `effective_action == "keep"` → `concat_groups` / `concat_group_clips`.

### Оценка качества кадра (`_score_entry`)

Учитываются:
- Разрешение: `log10(mp * 10 + 1) * 1.0`
- Надёжная дата (`exif:*` или `video:creation_time`): `+0.5`
- Наличие компаньонов (`paired_with`): бонус для сохранения уникальных RAW/Live Photo пар
- Не из мессенджера: `+0.6`
- Приоритет формата (`.jpg/.jpeg` 10, `.heic/.heif` 9, `.tif/.tiff` 8, `.png` 6, `.webp` 4, `.bmp` 2): `prio / 10 * 0.4`
- Размер файла: `log10(size / 100_000 + 1) * 0.15`
- Общая резкость: `min(1, sharpness / 500) * 0.5`
- Штрафы: `motion` blur `-0.8`, `defocus` `-0.5`, пересвет/недодержка (`|exposure| > 0.8`) `-0.6`, шум (`noise > 0.8`) `-0.3`
- Лица (`scale = clamp(area * 8, 0.5, 1.0)`): закрытые глаза `-1.2 * scale`, открытые `+0.3 * scale`, улыбка `+0.25 * scale`, групповое фото (`>= 2` лиц) `+0.4`, резкость лица `min(1, face_sharpness / 400) * 2.0 * scale`.

Тайбрейкер `_winner_tiebreak`: `(-score, mtime, path.lower())`.

## 6. Исполнитель, суффиксы по диапазону и склейка видео (`core/executor.py`, `core/video_concat.py`, `core/paths.py`)

### Формат архива и правила суффиксов

- **Структура пути (`core/paths.py`):** `<5-летка>\<Год>\<YYYY-MM [Название]>\NNN YYYY-MM-DD HH.MM [Название][suffix].ext`
  - `five_year_bucket(year)` = `(year // 5) * 5` (например `2025-2029`).
  - Для Live Photo видео-компаньон получает суффикс `_motion`; при нескольких компаньонах переносятся и откатываются все файлы из `paired_with`.
  - `sanitize_component` очищает запрещённые символы Windows/SMB и зарезервированные имена (`CON`, `PRN`, `AUX`, `NUL`, `COM1..9`, `LPT1..9`).
  - `long_path` добавляет `\\?\` (или `\\?\UNC\`) для путей Windows длиной `>= 240`.
  - `plural_ru(n, forms)` используется для корректных русских склонений в UI, склейке и подсказках возраста детей.
- **Суффиксы к файлам по диапазону (`file_suffix_rules`):**
  - Хранятся в `month_targets.file_suffix_rules_json` для каждого `YYYY-MM`.
  - Режимы правила: `mode="nnn"` (с номера `from_nnn` по `to_nnn` или до конца месяца, если `to_nnn` пусто) и `mode="date"` (с даты `from_date` по `to_date` или до конца месяца).
  - При построении плана (`_match_file_suffix` + `_combine_event_and_suffix`) совпадающий текст суффикса добавляется к имени файла только в заданном диапазоне (не меняя остальные файлы папки).

### Перенос, атомарность и Undo (`core/executor.py`)

- **Защита `target_folder`:** `resolve_target()` проверяет `is_path_within(target_folder, [cfg.archive_root])`.
- **Коллизии:** `_resolve_collision` подбирает свободный суффикс `_1.._9999`.
- **`_safe_move`:** сначала атомарный `Path.replace`. При cross-device (`EXDEV` / разные диски) — копирование чанками по **4 МБ** во временный файл `.{name}.mo2part` с живым `sub_cb` (МБ и МБ/с), `flush()` + `os.fsync()`, `shutil.copystat`, полная проверка SHA-256 на `.mo2part`, атомарный `replace` в финальный путь и `unlink` источника. При любом сбое или отмене `.mo2part` удаляется.
- **`apply_session`:** выполняет `ops` (`move` / `trash`), затем утверждённые `concats` (`approved=True`, `>= 2` включённых клипов). Исходники успешно склеенного ролика переносятся в `_Корзина/<run_id>/` до следующей проверки `cancel_event`. В корзину записывается `manifest.json`. Итоговый статус запуска: `applied`, `partial` (`failed > 0`) или `cancelled`; `sessions.status` переводится в `applied` **только** при `status == "applied"`.
- **`undo_run`:** откатывает все операции `status="done"` (`concat_merged` удаляет созданный ролик, `move`/`trash` возвращают `dst -> src`). При `failed == 0` переводит запуск в `undone`, возвращает `sessions.status = "ready"` (если нет других активных `applied`-запусков) и удаляет пустые папки корзины (включая `manifest.json`) и архива.
- **`empty_trash`:** удаляет строго `trash_dir` внутри `cfg.trash_root` (`is_path_within`, иначе `PermissionError`) и переводит запуск в `purged`.

### Склейка видео (`core/video_concat.py`)

Константы автогруппировки:
- `_MAX_GAP_SEC = 3600.0` (1 час между клипами одной темы)
- `_MAX_TOTAL_DURATION_SEC = 7200.0` (лимит длительности группы 2 часа)
- `_MIN_TOPIC_SIMILARITY = 0.52` (минимальное сходство стыка по pHash + HSV-гистограммам)
- При отрицательном `gap_sec` (характерно для Android/Samsung, где `creation_time` записывается по концу ролика) клипы одной съёмки не отбрасываются ошибочно.

Алгоритм `concat_videos`:
1. Собирает параметры всех клипов (`probe_video_details`, включая точный угол `rotation_deg` `0/90/180/270` и `fps`).
2. `_fast_copy_compatible` проверяет совпадение `video_codec`, `width`, `height`, `orientation`, **`rotation_deg`**, `audio_codec` и `fps` (±0.5). При совместимости выполняется быстрая склейка `-f concat -safe 0 -c copy -movflags +faststart+use_metadata_tags` с сохранением локального часового пояса первого клипа (`com.apple.quicktime.creationdate` + `creation_time`).
3. При несовместимости или ошибке (если не отменено) — перекодирование через `-filter_complex` в `libx264` (`-preset fast -crf 20 yuv420p`, `target_fps = clamp(round(first.fps), 24, 60)` для сохранения плавности 60 fps, `scale` + `pad` под первый клип) + `aac 128k` (для немых клипов подмешивается `anullsrc`) с теми же `-movflags +faststart+use_metadata_tags` и тегами времени/пояса первого клипа.
4. Все запуски `ffmpeg` идут через `_run_ffmpeg_with_progress` (`-progress pipe:1 -nostats`), отправляя прогресс в `sub_cb` каждые `0.25 с`.
5. После успеха `mtime` итогового файла выставляется по времени первого клипа (`os.utime`).

## 7. Веб-бэкенд и REST API (`web/app.py`)

`create_app(config_path, *, enable_faces=True)` создаёт FastAPI-приложение с одним объектом состояния задач `_TaskState`.

### Модель фоновых задач (`_TaskState`)

- Одновременно разрешена только **одна** фоновая задача (`scan`, `apply`, `undo`), иначе `_ensure_idle()` возвращает `HTTP 409`.
- `GET /api/task` возвращает: `running`, `kind`, `status` (`idle|running|done|cancelled|failed`), `stage_idx`, `stage_total`, `stage_name`, `done`, `total`, `current`, `sub_pct`, `sub_detail`, `elapsed_sec`, `idle_sec`, `eta_sec`, `error`, `result`, `logs` (последние 80 строк).

### Безопасность и медиа-эндпоинты

- `_local_security_middleware` проверяет локальный `Host`, а для мутирующих запросов (`POST`/`PATCH`/`DELETE`) — локальный `Origin`, `Sec-Fetch-Site` и заголовок `X-MO2-Client: 1` (когда присутствует `Origin`/`Sec-Fetch-Site`).
- `POST /api/session/{sid}/folders` проверяет `is_path_within(target_folder, [cfg.archive_root])` (`HTTP 403`).
- `_check_media_path(raw)` проверяет `is_path_within(path, [*cfg.sources, cfg.archive_root, cfg.trash_root])`, иначе `HTTP 403`.
- `/api/thumb` (до 1200 px), `/api/preview-image` (до 2560 px JPEG для просмотра `.heic`/`.tif`/RAW в `#compare-modal` и `#lightbox`) и `/api/face-crop` (512 px) кешируются на SSD (`thumbs/`, `crops/`) атомарно через `.tmp` + `replace`. Для RAW-файлов извлекается встроенное JPEG-превью через `exiftool`.

### Подсказка возраста детей

`_KIDS_BIRTHDAYS` (`Жене` `2012-08-03`, `Еве` `2018-12-27`) используется в `_compute_kids_age_suggestion()` для формирования поля `kids_age_suggestion` в ответе `/api/session/{sid}/folders` по медианной дате съёмки файлов месяца (с правильными русскими склонениями через `plural_ru`).

### Таблица REST API (30 маршрутов)

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/` | Отдаёт `static/index.html` (статика `/static/*` смонтирована через `StaticFiles`) |
| `GET` | `/api/config` | Текущий `config`, `presets`, `timezones` (`popular` + `all` IANA), `diagnostics` (вкл. проверку папок и утилит), `config_path`, `data_dir` |
| `POST` | `/api/config` | Валидация (`AppConfig`) и сохранение `config.yaml` |
| `GET` | `/api/task` | Снимок состояния фоновой задачи (`_TaskState`) |
| `POST` | `/api/task/cancel` | Установка `cancel_event` для активной задачи |
| `POST` | `/api/scan` | Запуск фонового сканирования (`run_scan_pipeline`) |
| `GET` | `/api/session/latest` | Последняя сессия и актуальная сводка (включая фото/видео количество и байты) |
| `GET` | `/api/session/{sid}/series` | Пагинированный список серий (`offset`, `limit`) |
| `GET` | `/api/session/{sid}/items` | Элементы по `bucket` / `issue` (для `no_date` вычисляет `suggested_date` соседа) |
| `POST` | `/api/session/{sid}/decisions` | Массовое сохранение `user_action` (`keep`/`trash`/`null`) и `user_date_override` |
| `POST` | `/api/session/{sid}/series/accept-all` | Фиксирует `default_action` для всех неразобранных серий |
| `GET` | `/api/session/{sid}/concat` | Группы склейки и список нераспределённых видео (параметр `include_all=true` включает видео со статусом `trash`) |
| `POST` | `/api/session/{sid}/concat/groups` | Создать ручную утверждённую группу (`>= 2` видео, сбрасывая `user_action='keep'`) |
| `PATCH` | `/api/session/{sid}/concat/groups/{gid}` | Обновить `approved`, `title`, состав/порядок/включение `clips`, `add_item_ids` (сбрасывает `user_action='keep'` добавленным клипам) |
| `DELETE` | `/api/session/{sid}/concat/groups/{gid}` | Расформировать группу склейки (клипы остаются в архиве отдельно) |
| `POST` | `/api/session/{sid}/concat/groups/{gid}/trash` | Удалить группу склейки и отправить все её клипы в корзину |
| `POST` | `/api/session/{sid}/concat/groups/{gid}/clips/{item_id}/trash` | Убрать один клип из группы и отправить его в корзину |
| `DELETE` | `/api/session/{sid}/concat/groups/{gid}/clips/{item_id}` | Вывести один клип из группы склейки (пойдёт отдельным видео в архив) |
| `POST` | `/api/session/{sid}/concat/approve-all` | Утвердить все предложенные группы с `>= 2` включёнными клипами |
| `GET` | `/api/session/{sid}/folders` | Сводка по месяцам `YYYY-MM`, превью путей, существующие папки, `suggested_name`, `kids_age_suggestion`, `file_suffix_rules`, `tz_diff_*`, учёт склеек |
| `GET` | `/api/session/{sid}/apply-preview` | Read-only предпросмотр операций `build_apply_plan` (`scope`, `media`, `tz_only`, `month`, `q`, `offset`, `limit`) с `from_series`, `series_reviewed`, `duration_sec`, `tz_differs`/`tz_diff_label` |
| `POST` | `/api/session/{sid}/folders` | Сохранить `target_folder`, `event_name` и `file_suffix_rules` для `month_key` (с проверкой `is_path_within`) |
| `POST` | `/api/session/{sid}/apply` | Запуск фонового применения плана (`apply_session`) |
| `GET` | `/api/runs` | Список запусков с `live_trash_bytes`, разбивкой `moved_photos`/`moved_videos`, `trashed_photos`/`trashed_videos`, `concat_merged_count` и `target_folders` |
| `POST` | `/api/runs/{run_id}/undo` | Запуск фонового отката (`undo_run`) |
| `POST` | `/api/runs/{run_id}/empty-trash` | Синхронная очистка `_Корзина/<run_id>/` |
| `GET` | `/api/thumb?path=&is_video=&size=` | JPEG-превью (`size` 120–1200, по умолчанию 480; атомарный кеш на SSD; RAW fallback через `exiftool`) |
| `GET` | `/api/preview-image?path=&max_size=` | Полноразмерный JPEG (по умолчанию до 2560 px) для `.heic`/`.tif`/RAW в `#compare-modal` и `#lightbox` |
| `GET` | `/api/face-crop?path=&bbox=` | JPEG-кроп лица/глаз (512 px, атомарный кеш на SSD) |
| `GET` | `/api/media?path=` | Оригинальный файл для lightbox / видеоплеера |

## 8. Фронтенд (`web/static/`)

Чистая SPA без фреймворков, сборщиков и внешних CDN (100% офлайн).

- **Статичная верхняя панель (`.topbar`):** CSS Grid (`1fr auto 1fr`) + `tabular-nums` + фиксированные ширины индикаторов (не дрожит при обновлении счётчиков), кнопка **`📖 Инструкция`** (`#btn-open-guide`) под логотипом, переключатель тем (`dark` / `gray` / `light`), `favicon.svg`.
- **4 экрана (степпер в шапке):**
  1. `view-start` — 3 папки, режим автоотбора, сворачиваемый блок доп. настроек (домашний часовой пояс, `skip_recent_seconds`), диагностика инструментов и доступности папок, запуск скана и расширенные карточки сводки (фото/видео количество и объём).
  2. `view-review` — 5 подвкладок:
     - `series` (серии и дубли; загрузка всех страниц без лимита в 200; кнопка «Принять все от программы» вынесена ниже панели хоткеев и защищена диалогом подтверждения);
     - `bad` (сетка брака с фильтрами и `Shift+клик` диапазоном);
     - `no_date` (редактирование дат с подсказкой соседа);
     - `auto_trash` (точные/архивные дубли и битые файлы с возможностью спасти);
     - `concat` (автогруппы склейки видео с порядком `◀`/`▶`, вкл/исключением, выводом клипа из группы `↗`, удалением отдельного клипа `🗑`, ручным конструктором, селектором добавления в существующую группу и переключателем `include_all` для показа удалённых видео).
  3. `view-folders` — 2 подвкладки:
     - «Папки по месяцам» (превью месяца, существующая папка или событие, кнопка `suggested_name` и кнопка возраста детей `kids_age_suggestion`, конструктор правил суффиксов по диапазону `nnn`/`date` + «до конца» с живым превью имён файлов);
     - «Все файлы перед переносом» (крупные некропнутые эскизы `S`/`M`/`L`/`XL`/`2XL` и слайдер `140–680 px` с HD-превью при `> 380 px`, метка `◈ Из серии`, массовые чекбоксы + `Shift+клик`, непрыгающее переключение оставить/в корзину на месте через `applyPreviewDecisionsInPlace`, усиленное затенение/обесцвечивание и красная вуаль + перечёркивание имени у `.preview-tile.trash`).
  4. `view-history` — расширенная таблица запусков (отдельно фото/видео, склейки, список целевых папок, статусы `applied`/`partial`/`cancelled`/`undone`/`purged`/`running`, кнопки `Undo` и безопасной очистки корзины).
- **Сравнение 2 фото (`#compare-modal`, клавиша `Z`):** A/B зум `1×–6×` (колесо мыши до `8×`), синхронное панорамирование, фокус на лицах/глазах (использует `/api/preview-image` для `.heic`/`.tif`/RAW), сохранение масштаба и режима лиц в `localStorage['mo2_cmp_prefs']`, кнопки «Оставить всю серию» (`#cmp-keep-series`, `A`) и «Удалить всю серию» (`Del`), тосты в `top-center` с `pointer-events: none` (не перекрывают нижние кнопки).
- **Полноэкранный просмотр (`#lightbox`):** листание всех файлов списка (`←`/`→`), верхняя/нижняя панель статусных бейджей (`#lb-badges`), переключение оставить/в корзину (`Space`), панель управления клипами склейки (`#lb-concat-actions`: `◀ Левее`, `Включён/Исключён`, `Правее ▶`, `↗ Вывести из группы`, `🗑 В корзину`), а также явное затенение, красная рамка и баннер **`🗑 ФАЙЛ УЙДЁТ В КОРЗИНУ`** (`#lb-trash-banner`, класс `lb-is-trash`) для любого удаляемого файла.
- **Руководство пользователя (`#guide-modal`):** встроенная иллюстрированная инструкция с 2 SVG-схемами (общий поток и дерево архива с суффиксами по диапазону), подробными 4 шагами, легендой значков/цветов, сгруппированной шпаргалкой хоткеев и блоком безопасности.
- **Глобальный баннер задач (`#global-task-banner`) и `#app-tooltip`:** прогресс `scan`/`apply`/`undo` со вторичным баром (`ffmpeg`/копирование/SHA-256), ETA, логом и кнопкой «Стоп»; `#app-tooltip` автоматически скрывается при клике и открытии модалок. `#confirm-modal` корректно закрывается по `Escape` и блокирует глобальные хоткеи.
- **Ключи `localStorage`:** `mo2_theme` (`dark`/`gray`/`light`), `mo2_ui_state` (вкладка, фильтры, `manualVideoPick` и др., привязка к `session_id`), `mo2_preview_thumb_px`, `mo2_cmp_prefs`.
- **Дизайн-система (`app.css`):** 3 темы (`dark`, `gray` нейтрально-серая, смягчённая Warm Paper `light`), локальные variable-шрифты **Google Sans** (`fonts/*.woff2`, Cyrillic + Latin, базовый размер `14px`), `tabular-nums`, поддержка `prefers-reduced-motion`.

## 9. CLI (`cli.py`)

Команды Typer (`media-organizer-v2` / `python -m media_organizer_v2`):
- `ui --config config.yaml --host 127.0.0.1 --port 8010 --open/--no-open`
- `scan --config config.yaml --no-faces`
- `undo <run_id> --config config.yaml --yes`

## 10. Тестирование (`tests/`)

Всего **49 тестовых кейсов** (`pytest -q`, использует `--basetemp=.pytest-tmp`):

| Файл | Кол-во | Покрытие |
|---|---:|---|
| `conftest.py` | — | Фикстура `env_cfg` (изолированные `in/`, `archive/`, `trash/`, `data/`) и генераторы тестовых JPEG |
| `test_dates_and_layout.py` | 17 | Парсинг дат из имён файлов, отклонение невалидных дат, классификаторы, layout/sanitize, EXIF/video TZ, Samsung/Android `utc_offset` и даты с пробелом, Android end-of-recording, TIFF `0x882A`, ExifTool UTF-8 argfile с кириллицей и эмодзи, `plural_ru` |
| `test_quality_and_culling.py` | 6 | EXIF-ориентация, битые изображения, темнота/пересвет, защита портретного боке, защита JPEG 1080×1920 от метки скриншота, `face-crop` |
| `test_archive_and_dedup.py` | 8 | Несколько событий в месяце, дедупликация/серии/кеш, запрет пересечения `sources`/`archive_root`/`trash_root`, инвалидация TZ-кеша, защита от плоского pHash, полуночная серия, защита RAW-пары при `exact_dup`, short-burst (`color_sig`) |
| `test_executor_apply_undo.py` | 7 | Пары и коллизии, cross-device fallback, очистка `.mo2part` при сбое записи, статусы `cancelled`/`partial` и сохранение `sessions.status='ready'`, multi-companion, правила суффиксов по `nnn` и `date`, защита `empty_trash` |
| `test_video_concat.py` | 7 | Миграция БД, 1-часовая группировка, `copy`/`reencode` со временем первого клипа, roundtrip `apply`/`undo`, CRUD REST API, `rotation_deg` + Android negative gap, сохранение локального QuickTime TZ и `60 fps` |
| `test_web_api.py` | 4 | Полный E2E сценарий через `urllib.request` + `uvicorn`, TZ-бейджи, подсказка возраста детей и статистика `runs`, защита CSRF/`target_folder`/повторный apply/`/api/preview-image` |

## 11. Чек-лист расширения

- **Новая метрика качества фото:** вычисление в `quality.py` → колонка в `_SCHEMA`, `_VIDEO_CACHE_MIGRATIONS` (или новом списке в `_migrate()`), `upsert_file_cache_batch` и `session_items` в `db.py` → заполнение в `pipeline.py` → отображение в `app.js`.
- **Изменение логики дат/TZ:** обновить `dates.py`, поднять `META_CACHE_VERSION` в `pipeline.py`, добавить регрессионный тест в `test_dates_and_layout.py` и `test_archive_and_dedup.py`.
- **Новый REST-эндпоинт:** добавить маршрут в `create_app()` (`web/app.py`), вызывать `_check_media_path()` при доступе к файлам и `is_path_within()` для целевых путей, для долгих задач использовать `_ensure_idle()` + `_TaskState`, покрыть тестом через `urllib.request` (с заголовком `X-MO2-Client: 1` для мутирующих запросов с `Origin`).
- **Изменение стилей UI:** править `web/static/app.css` строго через CSS-переменные для всех 3 тем (`dark`, `gray`, `light`), сохраняя селекторы `index.html`/`app.js`.

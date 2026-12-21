# Архитектура Media Organizer v2

Техническая спецификация для разработчиков и ИИ-агентов. Операционные правила и известные особенности среды см. в [../AGENTS.md](../AGENTS.md).

## 1. Структура репозитория

```text
media_organizer_v2/
├── AGENTS.md                        # Операционный гайд для следующего агента
├── README.md                        # Пользовательская документация и запуск
├── Запустить Media Organizer v2.bat # Windows-лаунчер (строго ASCII + CRLF)
├── pyproject.toml                   # Зависимости, ruff, mypy --strict, pytest --basetemp=.pytest-tmp
├── config.example.yaml              # Пример минимальной конфигурации
├── config.yaml                      # Рабочий конфиг (не коммитить при необходимости)
├── docs/
│   └── ARCHITECTURE.md              # Этот документ
├── src/media_organizer_v2/
│   ├── __init__.py
│   ├── __main__.py                  # Точка входа python -m media_organizer_v2
│   ├── cli.py                       # Typer CLI: ui, scan, undo
│   ├── config.py                    # AppConfig (Pydantic), CULL_PRESETS, load/save YAML
│   ├── core/
│   │   ├── paths.py                 # Поиск бинарников/моделей от __file__, sanitize, формат архива, long_path
│   │   ├── db.py                    # Локальная SQLite БД (WAL, RLock), миграции, CRUD сессий/запусков/склеек
│   │   ├── image_io.py              # open_upright (EXIF/HEIF), превью и кропы лиц
│   │   ├── dates.py                 # Извлечение дат (EXIF, video creation_time, имя файла), классификаторы
│   │   ├── quality.py               # pHash, технические метрики (sharpness/blur/exposure/noise), MediaPipe лица
│   │   ├── archive.py               # Read-only сканер архива, head/tail и SHA-256 хеширование
│   │   ├── video_concat.py          # ffprobe, pHash+HSV сигнатуры, 1-часовая группировка, ffmpeg concat с прогрессом
│   │   ├── pipeline.py              # 5-этапный отменяемый конвейер сканирования и автоотбора
│   │   └── executor.py              # План переноса, коллизии, cross-device move, apply, undo, empty_trash
│   └── web/
│       ├── app.py                   # FastAPI REST API, _TaskState, threadpool для превью/кропов
│       └── static/
│           ├── index.html           # 4-экранная SPA-разметка (без сборщиков и CDN)
│           ├── app.css              # Мягкая студийная дизайн-система (3 темы: dark / gray / light, Google Sans 14px)
│           ├── app.js               # Логика SPA, зум-сравнение 2 фото, баннер задач, тултипы
│           └── fonts/               # Локальные variable woff2 шрифты Google Sans (офлайн, Cyrillic + Latin)
└── tests/
    ├── conftest.py                  # Фикстуры env_cfg и генераторы тестовых изображений
    ├── test_dates_and_layout.py     # Парсинг дат, классификаторы, формат архива и санитайзинг
    ├── test_quality_and_culling.py  # EXIF-поворот, битые фото, экспозиция, боке, скриншоты, кроп лиц
    ├── test_archive_and_dedup.py    # Сканер архива, дедупликация, серии и кеш
    ├── test_executor_apply_undo.py  # Пары, коллизии, cross-device move, undo, защита empty_trash
    ├── test_video_concat.py         # Миграция БД, 1-часовая группировка, copy/reencode, apply/undo, CRUD API
    └── test_web_api.py              # Полный E2E сценарий REST API через urllib + uvicorn
```

## 2. Конфигурация (`config.py`)

`AppConfig` использует `ConfigDict(extra="forbid")` и `@model_validator` (запрещает совпадение и взаимную вложенность `sources`, `archive_root` и `trash_root`):

| Поле | Тип | По умолчанию | Назначение |
|---|---|---|---|
| `sources` | `list[Path]` (`min_length=1`) | — | Папки-источники с новыми фото/видео |
| `archive_root` | `Path` | — | Корень архива (`5-летка / Год / YYYY-MM [Название]`) |
| `trash_root` | `Path` | — | Единая корзина (`_Корзина/<run_id>/`) |
| `timezone` | `str` | `"Asia/Irkutsk"` | Существующий IANA-часовой пояс (валидируется через `ZoneInfo`, список отдаёт `list_available_timezones()`) |
| `auto_cull_mode` | `"cautious" \| "balanced" \| "aggressive"` | `"balanced"` | Режим автоотбора |
| `skip_recent_seconds` | `int` (`>= 0`) | `300` | Пропуск недавно изменённых файлов (защита от недокачанных загрузок) |
| `data_dir` | `Path \| None` | `None` | Переопределение папки данных (иначе `%LOCALAPPDATA%\media_organizer_v2`) |

Пути локальных данных на SSD:
- `resolved_data_dir()` → `%LOCALAPPDATA%\media_organizer_v2` (fallback: `~/.local/share/media_organizer_v2`)
- `db_path()` → `<data_dir>/state.sqlite`
- `thumbs_dir()` → `<data_dir>/thumbs`
- `crops_dir()` → `<data_dir>/crops`

### Пресеты `CULL_PRESETS`

| Пресет | `label_ru` | `series_time_window_sec` | `series_phash_threshold` | `phash_dup_threshold` | `blur_sharpness_min` | `auto_trash_series_losers` |
|---|---|---:|---:|---:|---:|---|
| `cautious` | Осторожный | 10 | 12 | 8 | 35.0 | `False` |
| `balanced` | Сбалансированный | 25 | 15 | 10 | 50.0 | `False` |
| `aggressive` | Агрессивный | 45 | 18 | 12 | 70.0 | `True` |

## 3. База данных SQLite (`core/db.py`)

`StateDB` — потокобезопасная обёртка (`threading.RLock`, `check_same_thread=False`). При открытии включаются:
- `PRAGMA journal_mode=WAL`
- `PRAGMA synchronous=NORMAL`
- `PRAGMA foreign_keys=ON`
- `PRAGMA busy_timeout=15000`

### Таблицы (9)

1. **`file_cache`** (PK: `path`, индексы: `size`, `sha256`): постоянный кеш анализа входящих файлов (`size`, `mtime_ns`, `is_video`, `head_tail`, `sha256`, `phash`, `width`, `height`, `duration_sec`, `date_iso`, `date_source`, `tz_offset`, `camera_make`, `camera_model`, `sharpness`, `blur_kind`, `exposure`, `dark_frac`, `bright_frac`, `noise`, `contrast`, `face_count`, `eyes_closed`, `smile`, `face_sharpness`, `face_area_ratio`, `face_bbox`, `is_broken`, `video_codec`, `audio_codec`, `video_fps`, `video_orientation`, `video_rotation`, `video_first_sig`, `video_last_sig`, `meta_ver`, `cached_home_tz`, `updated_at`).
2. **`archive_cache`** (PK: `path`, индексы: `size`, `head_tail`, `sha256`): read-only индекс существующего архива. Несуществующие файлы подчищаются через `prune_archive_cache`.
3. **`sessions`** (PK: `session_id`): метаданные сканов (`created_at`, `status`, `summary_json`).
4. **`session_items`** (PK: `item_id AUTOINCREMENT`, FK → `sessions` ON DELETE CASCADE, индексы: `session_id`, `(session_id, bucket)`, `(session_id, group_id)`): элементы сессии с `bucket`, `group_id`, `default_action`, `user_action`, `user_date_override`, `tz_offset`, `date_epoch`, `reason`, `issues_json`, `quality_score`, метриками, `face_bbox` и `paired_with` (строка пути или JSON-список для нескольких компаньонов).
5. **`month_targets`** (PK: `(session_id, month_key)`, FK → `sessions`): выбранная целевая папка и название события для каждого месяца `YYYY-MM`.
6. **`runs`** (PK: `run_id`): журнал запусков переноса (`session_id`, `created_at`, `status`: `running|applied|partial|cancelled|undone|purged`, `moved_count`, `trashed_count`, `trashed_bytes`, `trash_dir`).
7. **`run_ops`** (PK: `(run_id, op_id)`, FK → `runs`): атомарные операции внутри запуска (`op_type`: `move|trash|concat_merged`, `src`, `dst`, `status`: `done|failed|undone`, `error`).
8. **`concat_groups`** (PK: `(session_id, group_id)`, FK → `sessions`): группы склейки видео (`title`, `approved`, `is_manual`, `orientation`, `start_iso`, `total_duration`, `reason`).
9. **`concat_group_clips`** (PK: `(session_id, group_id, item_id)`, FK → `concat_groups` и `session_items`): упорядоченные клипы внутри группы (`position`, `included`, `gap_sec`, `similarity`).

### Миграции

`_migrate()` выполняется при каждом `__init__` и идемпотентно добавляет отсутствующие колонки в `file_cache` из `_VIDEO_CACHE_MIGRATIONS` (`video_codec`, `audio_codec`, `video_fps`, `video_orientation`, `video_rotation`, `video_first_sig`, `video_last_sig`, `meta_ver`, `cached_home_tz`) и в `session_items` из `_SESSION_ITEMS_MIGRATIONS` (`tz_offset`, `date_epoch`). Все новые колонки необходимо добавлять одновременно в `_SCHEMA` и в `_migrate()`.

## 4. 5-этапный конвейер сканирования (`core/pipeline.py`)

`run_scan_pipeline(cfg, db, cancel_event=..., progress_cb=..., enable_faces=True)` — полностью отменяемый (`ScanCancelledError`) и **строго read-only** по отношению к `sources` и `archive_root`.

Служебные папки из `_IGNORE_DIRS` пропускаются: `@eaDir`, `#recycle`, `$RECYCLE.BIN`, `System Volume Information`, `.media_organizer`, `_Корзина`, `_quarantine`.

### Этапы

1. **Поиск файлов и индексация архива:** обход `sources` с фильтром `is_media_file` и `skip_recent_seconds`, плюс `scan_archive(cfg.archive_root, db)`.
2. **Метаданные и хеши (кешируются в `file_cache`):**
   - `ThreadPoolExecutor(max_workers=6)`: `read_media_metadata` (`dates.py`) + `head_tail_hash` (`archive.py`). Батч-запись каждые 100 файлов.
   - `ThreadPoolExecutor(max_workers=4)`: полный `sha256_hash` считается **только** если `size` совпал с другим входящим файлом или с `archive_cache` (`size_counts[sz] >= 2 or sz in archive_idx.size_set`). Батч-запись каждые 50 файлов.
3. **Анализ фото и параметров видео:**
   - Фото (`DISPLAY_IMAGE_EXTS`), `ThreadPoolExecutor(max_workers=4)`: `analyze_photo` (`quality.py`) за один проход считает `pHash`, `sharpness` (дисперсия лапласиана), `blur_kind` (`none`/`soft`/`motion`/`defocus`), `exposure`, `dark_frac`, `bright_frac`, `noise`, `contrast`, и (при `enable_faces=True`) лица через MediaPipe (`FaceDetector` + `FaceLandmarker`: `face_count`, `eyes_closed`, `smile`, `face_sharpness`, `face_area_ratio`, `face_bbox`).
   - Видео (`Этап 3b`), `ThreadPoolExecutor(max_workers=3)`: `probe_video_details` (`ffprobe`: кодеки, fps, реальное разрешение с учётом rotation, `orientation`) и `extract_video_signatures` (`ffmpeg`: первый/последний кадр → `pHash` + нормализованная HSV-гистограмма).
4. **Классификация, дедупликация и серии:**
   - `_link_pairs(entries)`: связывает RAW+JPEG и Live Photo (`HEIC+MOV/MP4`) через `paired_with` / `is_companion`. Companion-файлы не дублируются карточками в UI, а автоматически следуют за основным файлом при переносе.
   - Порядок классификации по бакетам:
     - `auto_trash`: битые/пустые файлы (`broken`), копии из архива (`archive_dup` по SHA-256), точные дубли внутри входящих (`exact_dup`, победитель остаётся участвовать далее).
     - `series`: визуальные дубли и burst-серии (Union-Find по дням, учитывая `phash_dup_threshold` + сходство пропорций `0.05` либо окно `series_time_window_sec` + `series_phash_threshold`). В режиме `aggressive` явные проигравшие со смазом/закрытыми глазами/именем мессенджера уходят сразу в `auto_trash`.
     - `bad`: одиночные кадры с проблемами (скриншоты, короткие видео `< 1.5 с`, смаз, закрытые глаза, темнота/пересвет). **Эвристика скриншотов** проверяет имя файла или разрешение экрана **только для PNG/WebP без `camera_make`/`camera_model`** — обычные JPEG 1080×1920 не помечаются.
     - `no_date`: файлы без надёжной даты (`date_source` отсутствует или равен `"mtime"`).
     - `keep`: чистые фото и видео с надёжной датой.
5. **Сохранение сессии и подбор склеек видео:** сохраняет `sessions` + `session_items`, затем запускает `suggest_concat_groups` по всем видео с `effective_action == "keep"` и пишет результат в `concat_groups` / `concat_group_clips`.

### Оценка качества кадра (`_score_entry`)

Учитываются:
- Разрешение: `log10(mp * 10 + 1) * 1.0`
- Надёжная дата (`exif:*` или `video:creation_time`): `+0.5`
- Не из мессенджера: `+0.6`
- Приоритет формата (`.jpg/.jpeg` 10, `.heic/.heif` 9, `.tif/.tiff` 8, `.png` 6, `.webp` 4, `.bmp` 2): `prio / 10 * 0.4`
- Размер файла: `log10(size / 100_000 + 1) * 0.15`
- Общая резкость: `min(1, sharpness / 500) * 0.5`
- Штрафы: `motion` blur `-0.8`, `defocus` `-0.5`, пересвет/недодержка (`|exposure| > 0.8`) `-0.6`, шум (`noise > 0.8`) `-0.3`
- Лица (масштабируются долей площади лица `scale = clamp(area * 8, 0.5, 1.0)`): закрытые глаза `-1.2 * scale`, открытые `+0.3 * scale`, улыбка `+0.25 * scale`, групповое фото (`>= 2` лиц) `+0.4`, резкость лица `min(1, face_sharpness / 400) * 2.0 * scale`.

Тайбрейкер `_winner_tiebreak`: `(-score, mtime, path.lower())`.

## 5. Исполнитель и склейка видео (`core/executor.py`, `core/video_concat.py`, `core/paths.py`)

### Построение плана и перенос

- **Формат архива (`core/paths.py`):** `<5-летка>\<Год>\<YYYY-MM [Название]>\NNN YYYY-MM-DD HH.MM [Название][suffix].ext`
  - `five_year_bucket(year)` = `(year // 5) * 5` → например `2025-2029`.
  - Для Live Photo видео-компаньон получает суффикс `_motion`.
  - `sanitize_component` очищает запрещённые символы Windows/SMB и зарезервированные имена (`CON`, `PRN`, `AUX`, `NUL`, `COM1..9`, `LPT1..9`).
  - `long_path` добавляет `\\?\` (или `\\?\UNC\`) для путей Windows длиной `>= 240`.
- **Коллизии:** `_resolve_collision` подбирает свободный суффикс `_1.._9999` относительно уже занятых путей плана и файловой системы.
- **`_safe_move`:** сначала атомарный `Path.replace`. При ошибке cross-device (`EXDEV` / разные диски) — копирование чанками по **4 МБ** во временный файл `.{name}.mo2part` с живым `sub_cb` (МБ и МБ/с), `flush()` + `os.fsync()`, `shutil.copystat`, полная проверка SHA-256 на `.mo2part`, атомарный `replace` в финальный путь и `unlink` источника (при любом сбое `.mo2part` удаляется).
- **`apply_session`:** выполняет `ops` (`move` / `trash`), затем утверждённые `concats` (только группы с `approved=True` и `>= 2` включённых клипов). Исходники успешно склеенных клипов переносятся в `_Корзина/<run_id>/` (до следующей проверки `cancel_event`). В папку корзины записывается `manifest.json`. Итоговый статус запуска: `applied`, `partial` (`failed > 0`) или `cancelled`; `sessions.status` переводится в `applied` только при `status == "applied"`.
- **`undo_run`:** откатывает все операции `status="done"` (для `concat_merged` удаляет созданный склеенный файл, для `move`/`trash` возвращает `dst -> src` через `_safe_move`). При `failed == 0` переводит запуск в `undone`, возвращает `sessions.status = "ready"` (если нет других `applied`-запусков) и удаляет пустые папки корзины (включая `manifest.json`) и архива.
- **`empty_trash`:** удаляет строго `trash_dir` внутри `cfg.trash_root` (при нарушении `is_path_within` бросает `PermissionError`), переводит запуск в `purged`.

### Склейка видео (`core/video_concat.py`)

Константы автогруппировки:
- `_MAX_GAP_SEC = 3600.0` (1 час между клипами одной темы)
- `_MAX_TOTAL_DURATION_SEC = 7200.0` (лимит длительности группы 2 часа)
- `_MIN_TOPIC_SIMILARITY = 0.52` (минимальное сходство по pHash + HSV гистограммам стыка)

Алгоритм `concat_videos`:
1. Собирает параметры всех клипов через `ffprobe` (`probe_video_details`).
2. Если совпадают `video_codec`, `width`, `height`, `orientation`, `audio_codec` и `fps` (±0.5) — пробует быструю склейку `-f concat -safe 0 -c copy -movflags +faststart -metadata creation_time=<first_utc>`.
3. При несовместимости или ошибке (если не отменено) — перекодирование через `-filter_complex` в `libx264` (`-preset fast -crf 20 yuv420p`, `fps=30`, масштабирование и `pad` под первый клип) + `aac 128k` (если хотя бы в одном клипе есть аудио, для немых клипов добавляется `anullsrc`).
4. Все запуски `ffmpeg` идут через `_run_ffmpeg_with_progress` с флагами `-progress pipe:1 -nostats` и раз в `0.25 с` отправляют `(pct, "режим · mm:ss / mm:ss · speed")` в `sub_cb`.
5. После успеха выставляется `mtime` итогового файла по времени первого клипа (`os.utime`).

## 6. Веб-бэкенд и REST API (`web/app.py`)

`create_app(config_path, *, enable_faces=True)` создаёт FastAPI-приложение с одним объектом состояния задач `_TaskState`.

### Модель фоновых задач (`_TaskState`)

- Одновременно разрешена только **одна** фоновая задача (`scan`, `apply`, `undo`), иначе `_ensure_idle()` возвращает `HTTP 409`.
- `GET /api/task` возвращает: `running`, `kind`, `status` (`idle|running|done|cancelled|failed`), `stage_idx`, `stage_total`, `stage_name`, `done`, `total`, `current`, `sub_pct`, `sub_detail`, `elapsed_sec`, `idle_sec`, `eta_sec`, `error`, `result`, `logs` (последние 80 строк).

### Безопасность и медиа-эндпоинты

- `_local_security_middleware` проверяет локальный `Host` и защищает мутирующие запросы (`POST`/`PATCH`/`DELETE`) проверкой локального `Origin`, `Sec-Fetch-Site` и заголовка `X-MO2-Client: 1` (когда присутствует `Origin`/`Sec-Fetch-Site`).
- `POST /api/session/{sid}/folders` проверяет `is_path_within(target_folder, [cfg.archive_root])` (`HTTP 403`).
- `_check_media_path(raw)` проверяет `is_path_within(path, [*cfg.sources, cfg.archive_root, cfg.trash_root])`, иначе `HTTP 403`.
- `/api/thumb` (до 1200 px), `/api/preview-image` (до 2560 px JPEG для просмотра `.heic`/`.tif`/RAW в сравнении и лайтбоксе) и `/api/face-crop` (512 px) кешируются на локальном SSD (`thumbs/`, `crops/`) атомарно через `.tmp` + `replace`.

### Таблица REST API

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/` | Отдаёт `static/index.html` |
| `GET` | `/static/*` | Статические файлы (`app.css`, `app.js`) |
| `GET` | `/api/config` | Текущий `config`, `presets`, `timezones` (`popular` + `all` IANA), `diagnostics`, `config_path`, `data_dir` |
| `POST` | `/api/config` | Валидация (`AppConfig`) и сохранение `config.yaml` |
| `GET` | `/api/task` | Снимок состояния фоновой задачи (`_TaskState`) |
| `POST` | `/api/task/cancel` | Установка `cancel_event` для активной задачи |
| `POST` | `/api/scan` | Запуск фонового сканирования (`run_scan_pipeline`) |
| `GET` | `/api/session/latest` | Последняя сессия и актуальная сводка |
| `GET` | `/api/session/{sid}/series` | Пагинированный список серий (`offset`, `limit`) |
| `GET` | `/api/session/{sid}/items` | Элементы по `bucket` / `issue` (для `no_date` вычисляет `suggested_date` соседа) |
| `POST` | `/api/session/{sid}/decisions` | Массовое сохранение `user_action` (`keep`/`trash`/`null`) и `user_date_override` |
| `POST` | `/api/session/{sid}/series/accept-all` | Фиксирует `default_action` для всех неразобранных серий |
| `GET` | `/api/session/{sid}/concat` | Группы склейки и список нераспределённых видео (`keep`) |
| `POST` | `/api/session/{sid}/concat/groups` | Создать ручную утверждённую группу (`>= 2` видео) |
| `PATCH` | `/api/session/{sid}/concat/groups/{gid}` | Обновить `approved`, `title`, состав/порядок/включение `clips`, `add_item_ids` |
| `DELETE` | `/api/session/{sid}/concat/groups/{gid}` | Расформировать группу склейки (клипы остаются в архиве отдельно) |
| `POST` | `/api/session/{sid}/concat/groups/{gid}/trash` | Удалить группу склейки и отправить все её клипы в корзину |
| `POST` | `/api/session/{sid}/concat/approve-all` | Утвердить все предложенные группы с `>= 2` включёнными клипами |
| `GET` | `/api/session/{sid}/folders` | Сводка по месяцам `YYYY-MM`, превью путей, существующие папки архива, `suggested_name`/`suggested_source`, `tz_diff_total`/`tz_diff_count`/`tz_offsets`, учёт склеек |
| `GET` | `/api/session/{sid}/apply-preview` | Read-only предпросмотр всех операций из `build_apply_plan` (`scope`, `media`, `tz_only`, `month`, `q`, `offset`, `limit`) с новыми именами, папками, `duration_sec` и флагами `tz_differs`/`tz_diff_label` |
| `POST` | `/api/session/{sid}/folders` | Сохранить `target_folder` / `event_name` для `month_key` |
| `POST` | `/api/session/{sid}/apply` | Запуск фонового применения плана (`apply_session`) |
| `GET` | `/api/runs` | Список запусков с живым размером корзины (`live_trash_bytes`) |
| `POST` | `/api/runs/{run_id}/undo` | Запуск фонового отката (`undo_run`) |
| `POST` | `/api/runs/{run_id}/empty-trash` | Синхронная очистка `_Корзина/<run_id>/` |
| `GET` | `/api/thumb?path=&is_video=&size=` | JPEG-превью (`size` 120–1200, по умолчанию 480, кеш на SSD; с fallback на встроенное превью RAW через `exiftool`) |
| `GET` | `/api/preview-image?path=&max_size=` | Полноразмерный JPEG (по умолчанию до 2560 px) для просмотра `.heic`/`.tif`/RAW в `#compare-modal` и `#lightbox` |
| `GET` | `/api/face-crop?path=&bbox=` | JPEG-кроп лица/глаз (с кешем на SSD) |
| `GET` | `/api/media?path=` | Оригинальный файл для lightbox / видеоплеера |

## 7. Фронтенд (`web/static/`)

Чистая SPA без фреймворков, сборщиков и внешних CDN (полностью офлайн).

- **4 экрана (степпер в шапке):**
  1. `view-start` — настройки 3 папок, режим автоотбора, диагностика инструментов, запуск скана, прогресс и карточки сводки.
  2. `view-review` — 5 подвкладок: `series` (серии и дубли), `bad` (сетка брака с фильтрами и Shift+клик диапазоном), `no_date` (даты и подсказка соседа), `auto_trash` (точные/архивные дубли и битые файлы с возможностью спасти), `concat` (автогруппы склейки видео и ручной конструктор).
  3. `view-folders` — две вкладки: «Папки по месяцам» (примеры фото, выбор существующей папки/нового события, предпросмотр пути, кнопка перехода к эскизам месяца) и «Все файлы перед переносом» (крупные некропнутые эскизы с новыми именами/папками, фильтрами `В архив` / `Все` / `В корзину`, по месяцу и поиску, пресетами `S`/`M`/`L`/`XL`/`2XL` и ползунком `140–680 px`, HD-превью при `> 380 px`, сохранением размера в `localStorage['mo2_preview_thumb_px']`).
  4. `view-history` — таблица запусков с кнопками отката (`Undo`) и безопасной очистки корзины.
- **Сравнение 2 фото (`#compare-modal`, клавиша `Z`):** разделённый экран (A/B) с синхронным панорамированием/зумом (`1×–6×` + колесо), переключением режима «Фокус на лицах/глазах» / общие координаты, лентой превью серии, счётчиком оставшихся серий, удалением всей серии (`Del`) и быстрыми действиями (`1`, `2`, `X`, `B`, `Enter`).
- **Глобальный баннер задач (`#global-task-banner`):** виден на всех экранах во время выполнения `scan`/`apply`/`undo`, показывает этап, общий прогресс-бар, вторичный прогресс-бар (`sub_pct` для `ffmpeg` / копирования / SHA-256), прошедшее время, ETA, сворачиваемый живой лог и кнопку «Стоп».
- **Плавающие подсказки:** единый `#app-tooltip`, автоматически читающий атрибут `data-tip`.
- **Контроль прохождения и сохранение состояния:** индикаторы просмотренных/непросмотренных вкладок разбора (`tab-done`/`tab-pending`, кнопка следующего раздела, подтверждение при пропуске разделов), автосохранение UI-состояния в `localStorage['mo2_ui_state']` (привязано к `session_id`), debounced-сохранение названий событий с `keepalive` flush на `pagehide`/`beforeunload` и предупреждение при закрытии во время активной фоновой задачи.
- **Явная маркировка видео:** оверлей `▶` и бейдж `ВИДЕО · mm:ss` / `СКЛЕЙКА (N кл.)` во всех сетках, списках и «Итоге перед переносом», фильтр `Фото / Видео`.
- **Часовые пояса съёмки (EXIF / QuickTime):** при наличии явного смещения съёмки (`OffsetTimeOriginal` / `com.apple.quicktime.creationdate` / ISO offset) дата и переименование сохраняют местное время места съёмки (без сдвига в домашний `timezone`); если пояс отличается от текущего `config.yaml`, файл помечается меткой `🌍 UTC±HH:MM (±Xч)` на всех экранах и доступен фильтр `🌍 Другой пояс` (`tz_only=true`). Колонка `tz_offset` кешируется в `file_cache`.
- **Дизайн-система (`app.css`):**
  - 3 темы через `document.documentElement.dataset.theme` (`dark`, `gray` нейтрально-серая для цветооценки, `light`), сохранение в `localStorage['mo2_theme']`.
  - Мягкие приглушённые палитры без неоновых контрастов, локально встроенный variable-шрифт **Google Sans** (`web/static/fonts/*.woff2`, Cyrillic + Latin, базовый размер `14px`, полностью офлайн без CDN), `tabular-nums` для счётчиков/таймеров/таблиц, матовые бейджи с `backdrop-filter`, тонкие тематические скроллбары, поддержка `prefers-reduced-motion`.

## 8. CLI (`cli.py`)

Минимальный набор команд Typer (`media-organizer-v2` / `python -m media_organizer_v2`):
- `ui --config config.yaml --host 127.0.0.1 --port 8010 --open/--no-open`
- `scan --config config.yaml --no-faces`
- `undo <run_id> --config config.yaml --yes`

## 9. Тестирование (`tests/`)

Всего **46 тестовых кейсов** (`pytest -q`, использует `--basetemp=.pytest-tmp`):

| Файл | Покрытие |
|---|---|
| `conftest.py` | Фикстура `env_cfg` (изолированные `in/`, `archive/`, `trash/`, `data/`) и генераторы тестовых JPEG |
| `test_dates_and_layout.py` | Параметризованный парсинг дат из имён файлов, отклонение невалидных дат, allowlist/классификаторы, формат архива и санитайзинг |
| `test_quality_and_culling.py` | EXIF-ориентация, битые изображения, темнота/пересвет, защита портретного боке от метки смаза, защита JPEG 1080×1920 от метки скриншота, `face-crop` |
| `test_archive_and_dedup.py` | Несколько папок-событий в одном месяце, полный цикл дедупликации (архив + точные + серии) и кеширование |
| `test_executor_apply_undo.py` | Пары RAW/Motion, коллизии имён, `undo`, `empty_trash`, cross-device fallback с SHA-256, отказ `empty_trash` вне `trash_root` |
| `test_video_concat.py` | Идемпотентная миграция БД со старой схемы, `ffprobe`/сигнатуры/1-часовая группировка, `copy`/`reencode` с сохранением времени первого клипа, полный roundtrip `apply`+`undo`, CRUD REST API для групп склейки |
| `test_web_api.py` | E2E сценарий веб-приложения (`GET /`, конфиг, скан, серии, решения, папки, `apply`, `runs`, `undo`, `empty-trash`, превью) через `urllib.request` + фоновый `uvicorn` |

## 10. Чек-лист расширения

- **Новая метрика качества фото:** добавить вычисление в `quality.py` → колонку в `_SCHEMA`, `_VIDEO_CACHE_MIGRATIONS` (или новый список миграций в `_migrate()`), `upsert_file_cache_batch` и `session_items` в `db.py` → заполнение в `pipeline.py` (`_score_entry` / `_detect_issues`) → отображение в `app.js`.
- **Новый REST-эндпоинт:** добавить маршрут в `create_app()` (`web/app.py`), при доступе к файлам обязательно вызывать `_check_media_path()`, для долгих операций использовать `_ensure_idle()` + фоновый поток и `_TaskState`, покрыть тестом в `test_web_api.py` или отдельном модуле через `urllib.request`.
- **Изменение стилей UI:** править только `web/static/app.css`, используя CSS-переменные для всех 3 тем (`dark`, `gray`, `light`), сохраняя существующие селекторы `index.html`/`app.js`.

# AGENTS.md — Media Organizer v2

Операционный справочник для ИИ-агентов и разработчиков, продолжающих работу над проектом.
Полная техническая спецификация (модули, схема БД, конвейер, склейка видео, REST API, SPA и тесты) находится в [ARCHITECTURE.md](ARCHITECTURE.md), пользовательская документация — в [README.md](README.md).

## Назначение и границы репозитория

- **Рабочий проект (v2):** `c:\Users\makswer\projects\media_organizer_v2` — полностью автономная пересборка сервиса со своим `.venv\` и `tools\` (`ffmpeg\ffmpeg.exe`, `exiftool\exiftool.exe`, модели MediaPipe в `models\`). Папка v1 (`media_organaizer`) удалена — не ссылайтесь на неё как на зависимость.
- **Документация** хранится в каталоге `docs/`: `docs/AGENTS.md`, `docs/ARCHITECTURE.md`, `docs/README.md`.
- **Локальный `exiftool`:** находится в `tools\exiftool\exiftool.exe` (при отсутствии там также ищется в `PATH`); `ffprobe` может отсутствовать — `core/dates.py` и `core/video_concat.py` автоматически работают через `ffmpeg -hide_banner -i`. Папка `tools\` в `.gitignore` — ссылки и инструкция по скачиванию см. в [README.md](README.md).
- **Реальные данные пользователя строго неприкосновенны:** при отладке, аудите и тестировании **запрещено** изменять, удалять, переименовывать или перемещать файлы из `sources`/`archive_root`/`trash_root` (`config.yaml`) и боевую БД `%LOCALAPPDATA%\media_organizer_v2\state.sqlite`. Для экспериментов и живых проверок UI/API создавайте изолированную временную песочницу.

## Быстрые команды (PowerShell, из корня `media_organizer_v2`)

```powershell
$py = ".\.venv\Scripts\python.exe"
$env:PYTHONPATH = "src"

# Автотесты (ожидается: 49 passed)
& $py -m pytest -q

# Линтер
& .\.venv\Scripts\ruff.exe check src tests

# Проверка типов (mypy --strict)
$env:MYPYPATH = "src"
& .\.venv\Scripts\mypy.exe src

# Запуск веб-интерфейса
& $py -m media_organizer_v2 ui --config config.yaml --port 8010
```

## Критичные особенности среды и известные ловушки (Pitfalls)

1. **Поиск бинарников и моделей — только от `__file__`:**
   `src/media_organizer_v2/core/paths.py` ищет `ffmpeg`, `ffprobe`, `exiftool` (в `PATH`, затем в локальной `tools/`) и модели MediaPipe (`blaze_face_full_range.tflite`, `face_landmarker.task`). **Никогда** не завязывайте поиск на `Path.cwd()`.
2. **Лаунчер `Запустить Media Organizer v2.bat` — строго ASCII + CRLF:**
   `cmd.exe` ломается на UTF-8 кириллице, `chcp 65001` и LF-переводах строк, а также на `findstr` с дефисом. При любых правках сохраняйте чистый ASCII и переводы строк CRLF (проверка аргументов через `%FIRST:~0,1%`).
3. **Временная папка pytest (`--basetemp=.pytest-tmp`):**
   В `pyproject.toml` задан `addopts = "-ra --strict-markers --strict-config --basetemp=.pytest-tmp"` для обхода Windows ACL (`WinError 5` на системном `%TEMP%`). Не удаляйте этот параметр.
4. **Loopback и запуск `.venv\Scripts\*.exe` в песочнице:**
   На Windows песочница может блокировать запуск `.venv\Scripts\*.exe` и loopback-соединения (`127.0.0.1`), из-за чего падают HTTP-тесты (`tests/test_web_api.py::test_full_web_api_flow`, `tests/test_video_concat.py::test_concat_web_api_crud`) и живые проверки uvicorn. Запускайте проверки вне сетевой блокировки песочницы.
5. **В `.venv` нет `httpx`:**
   API-тесты намеренно используют стандартный `urllib.request` + `uvicorn.Server` в фоновом потоке (не переводите их на `fastapi.testclient.TestClient`). При отправке мутирующих запросов с `Origin`/`Sec-Fetch-Site` передавайте заголовок `X-MO2-Client: 1`.
6. **Строгие `mypy` и `ruff`:**
   - `mypy`: `strict = true` для `src/media_organizer_v2` (единственное послабление: `disallow_untyped_decorators = false` для `media_organizer_v2.web.*`).
   - `ruff`: правила `E, F, W, I, N, UP, B, C4, SIM, RUF, PTH, ARG` (игнор: `E501, RUF001, RUF002, RUF003, UP017`; в `tests/**` игнор `ARG001/002/005`). Используйте `pathlib.Path` вместо `os.path` (правило `PTH`). Запускайте `ruff` из корня репозитория (конфигурация `per-file-ignores` привязана к относительному пути `tests/**`).
7. **БД и кеши только на локальном SSD:**
   По умолчанию `StateDB` хранится в `%LOCALAPPDATA%\media_organizer_v2\state.sqlite` (режим `WAL`). Не переносите SQLite БД и кеши превью (`thumbs/`, `crops/`) на сетевой NAS/SMB.
8. **Инвалидация `file_cache` при изменении парсера метаданных/TZ:**
   В `core/pipeline.py` используется `META_CACHE_VERSION = 2`. Если меняется логика извлечения дат, часовых поясов или сигнатур, обязательно увеличивайте `META_CACHE_VERSION` (либо добавляйте явную проверку отсутствия новой колонки, как для `color_sig`). В `file_cache.tz_offset` храните **только явно найденное** в файле смещение (`NULL`, если в файле его нет — никогда не пишите `""`).
9. **Кодировка внешних утилит на Windows:**
   Все вызовы `subprocess.run(..., text=True)` для `ffmpeg`/`ffprobe`/`exiftool` обязаны задавать `encoding="utf-8", errors="replace"`. Для `exiftool` передавайте `-charset filename=utf8` и список путей через UTF-8 argfile (`-@`), чтобы не ломать кириллицу и эмодзи.

## Ключевые инварианты проекта

- **3-папочная модель без пересечений:** `sources` → `archive_root` + единая корзина `_Корзина/<run_id>/`. `AppConfig` (`@model_validator`) запрещает совпадение и взаимную вложенность этих трёх корней; `pipeline.py` дополнительно пропускает `archive_root` и `trash_root` при обходе `sources`. Безвозвратное удаление разрешено строго в `empty_trash`, который проверяет `is_path_within(trash_dir, [trash_root])`.
- **Локальная защита Web API (`web/app.py`):** `_local_security_middleware` отклоняет не-локальные `Host` и мутирующие запросы (`POST`/`PATCH`/`DELETE`) с чужим `Origin` или без `X-MO2-Client: 1` (когда присутствует `Origin`/`Sec-Fetch-Site`). `POST /api/session/{sid}/folders` и `resolve_target()` проверяют `is_path_within(target_folder, [cfg.archive_root])`. Любой файловый эндпоинт обязан вызывать `_check_media_path()`.
- **Сканирование строго read-only:** `run_scan_pipeline` только читает `sources` и `archive_root` и пишет исключительно в локальную БД.
- **Атомарность и статусы переноса:** `_safe_move` при cross-device переносе пишет во временный файл `.{name}.mo2part` с `fsync()`, проверкой SHA-256 и атомарным `replace`; при любом сбое `.mo2part` удаляется. `apply_session` фиксирует статус `applied`, `partial` (`failed > 0`) или `cancelled`; `sessions.status` переводится в `applied` только при чистом `applied`, а `undo_run` возвращает `sessions.status = "ready"` (если нет других активных `applied`-запусков).
- **Формат архива не ломать:** `<5-летка>\<Год>\<YYYY-MM [Название]>\NNN YYYY-MM-DD HH.MM [Название][suffix].ext` (см. `core/paths.py` и правила `file_suffix_rules` в `core/executor.py`).
- **Идемпотентные миграции БД (`core/db.py`):** все новые колонки добавляйте одновременно в `_SCHEMA` и в соответствующий список в `_migrate()`:
  - `_VIDEO_CACHE_MIGRATIONS`: `video_codec`, `audio_codec`, `video_fps`, `video_orientation`, `video_rotation`, `video_first_sig`, `video_last_sig`, `tz_offset`, `meta_ver`, `cached_home_tz`, `color_sig`;
  - `_SESSION_ITEMS_MIGRATIONS`: `tz_offset`, `date_epoch`;
  - `_MONTH_TARGETS_MIGRATIONS`: `file_suffix_rules_json`.
- **Фронтенд полностью офлайн, без сборщиков и CDN:**
  - `src/media_organizer_v2/web/static/{index.html,app.css,app.js,favicon.svg}` + `fonts/*.woff2` (локальные variable-шрифты Google Sans, Cyrillic + Latin, базовый размер `14px`).
  - Ключи `localStorage`: `mo2_theme` (`dark`/`gray`/`light`), `mo2_ui_state` (привязан к `session_id`), `mo2_preview_thumb_px` (`140..680`), `mo2_cmp_prefs` (`zoom`, `faceMode`).
  - При правке стилей и разметки сохраняйте все `id`, `data-*` атрибуты и CSS-классы, на которые ссылается `app.js`, и поддерживайте все 3 темы (`dark`, `gray`, мягкая Warm Paper `light`).
  - После изменений в `web/static/*` напоминайте пользователю обновить страницу через **`Ctrl+F5`** (сервер перезапускать не нужно).
- **Один фоновый воркер за раз:** `_TaskState` в `web/app.py` возвращает `HTTP 409`, если уже запущена задача (`scan`, `apply`, `undo`).

## Связанная документация

- [ARCHITECTURE.md](ARCHITECTURE.md) — подробная архитектура, схема SQLite, конвейер, TZ, склейка видео, REST API (30 маршрутов), SPA и 49 тестов.
- [README.md](README.md) — пользовательское руководство, возможности, сценарии работы, горячие клавиши и команды разработки.

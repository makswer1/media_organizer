# AGENTS.md — Media Organizer v2

Операционный справочник для ИИ-агентов и разработчиков, продолжающих работу над проектом.
Подробная архитектура, схема БД, REST API и устройство фронтенда описаны в [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Назначение и границы репозитория

- **Рабочий проект (v2):** `c:\Users\makswer\projects\media_organizer_v2` — полностью автономная пересборка сервиса со своим `.venv\` и `tools\` (`ffmpeg`, `ffprobe`, модели MediaPipe). Папка v1 (`media_organaizer`) удалена пользователем — не ссылайтесь на неё как на зависимость.
- **Системный `exiftool`:** используется из `PATH` (`C:\Tools\exiftool\exiftool-13.59_64\exiftool.exe`).

## Быстрые команды (PowerShell, из корня `media_organizer_v2`)

```powershell
$py = ".\.venv\Scripts\python.exe"
$env:PYTHONPATH = "src"

# Тесты (ожидается: 46 passed)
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
   `cmd.exe` ломается на UTF-8 кириллице, `chcp 65001` и LF-переводах строк, а также на `findstr` с дефисом. Меняйте `.bat` осторожно, сохраняя чистый ASCII и CRLF (проверка аргументов через `%FIRST:~0,1%`).
3. **Временная папка pytest (`--basetemp=.pytest-tmp`):**
   В `pyproject.toml` задан `addopts = "-ra --strict-markers --strict-config --basetemp=.pytest-tmp"` для обхода Windows ACL (`WinError 5` на системном `%TEMP%`). Не удаляйте этот параметр.
4. **Loopback-ограничения в песочнице:**
   Если команда запускается в песочнице с заблокированным loopback (`127.0.0.1` → `Direct IP access is not allowed`), два HTTP-теста (`tests/test_web_api.py::test_full_web_api_flow` и `tests/test_video_concat.py::test_concat_web_api_crud`) и живые smoke-тесты uvicorn падают. Для их прогона нужен запуск без сетевой блокировки песочницы.
5. **В `.venv` нет `httpx`:**
   API-тесты намеренно используют стандартный `urllib.request` + `uvicorn.Server` в фоновом потоке (не переводите их на `fastapi.testclient.TestClient`).
6. **Строгие `mypy` и `ruff`:**
   - `mypy`: `strict = true` для `src/media_organizer_v2` (единственное послабление: `disallow_untyped_decorators = false` для `media_organizer_v2.web.*`).
   - `ruff`: правила `E, F, W, I, N, UP, B, C4, SIM, RUF, PTH, ARG` (игнор: `E501, RUF001, RUF002, RUF003, UP017`; в `tests/**` игнор `ARG001/002/005`). Используйте `pathlib.Path` вместо `os.path` (правило `PTH`).
7. **БД только на локальном SSD:**
   По умолчанию `StateDB` хранится в `%LOCALAPPDATA%\media_organizer_v2\state.sqlite` (режим `WAL`). Не переносите SQLite БД и кеши превью (`thumbs/`, `crops/`) на сетевой NAS/SMB.

## Ключевые инварианты проекта

- **3-папочная модель без пересечений:** `sources` → `archive_root` + единая корзина `_Корзина/<run_id>/`. `AppConfig` запрещает совпадение и взаимную вложенность этих трёх корней; `pipeline.py` дополнительно пропускает `archive_root` и `trash_root` при обходе `sources`. Никаких безвозвратных удалений вне `empty_trash` (который проверяет `is_path_within(trash_dir, [trash_root])`), а `target_folder` проверяется на принадлежность `archive_root`.
- **Локальная защита Web API:** middleware отклоняет не-локальные `Host` и мутирующие запросы (`POST`/`PATCH`/`DELETE`) с чужим `Origin` или без заголовка `X-MO2-Client: 1` (когда присутствует `Origin`/`Sec-Fetch-Site`).
- **Сканирование строго read-only:** `run_scan_pipeline` только читает `sources` и `archive_root` и пишет исключительно в локальную БД.
- **Формат архива не ломать:** `<5-летка>\<Год>\<YYYY-MM [Название]>\NNN YYYY-MM-DD HH.MM [Название].ext` (см. `core/paths.py`).
- **Идемпотентные миграции БД:** при добавлении новых колонок в `StateDB` добавляйте их одновременно в `_SCHEMA` и в `_migrate()` (по аналогии с `_VIDEO_CACHE_MIGRATIONS`).
- **Фронтенд без сборщиков и CDN:** `src/media_organizer_v2/web/static/{index.html,app.css,app.js}` — чистые статические файлы (ES6 + CSS-переменные), полностью работают офлайн. При правке стилей сохраняйте все `id`, `data-*` атрибуты и CSS-классы, на которые ссылаются `index.html` и `app.js`. После изменений `app.css`/`app.js` напоминайте пользователю обновить страницу через `Ctrl+F5`.
- **Один фоновый воркер за раз:** `_TaskState` в `web/app.py` возвращает `HTTP 409`, если уже запущена задача (`scan`, `apply`, `undo`).

## Связанная документация

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — подробная архитектура, схема SQLite, конвейер, склейка видео, REST API, SPA и тесты.
- [README.md](README.md) — пользовательская инструкция по запуску, горячим клавишам и разработке.

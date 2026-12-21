"""Минимальный CLI Media Organizer v2: только ui, scan и undo."""

from __future__ import annotations

import logging
import socket
import threading
import time
import webbrowser
from pathlib import Path
from typing import Annotated

import typer

from .config import load_config
from .core.db import StateDB
from .core.executor import undo_run
from .core.pipeline import run_scan_pipeline

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Media Organizer v2")


@app.command()
def ui(
    config: Annotated[Path, typer.Option("--config", "-c", exists=True, dir_okay=False)] = Path(
        "config.yaml"
    ),
    host: Annotated[str, typer.Option("--host")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port")] = 8010,
    open_browser: Annotated[bool, typer.Option("--open/--no-open")] = True,
) -> None:
    """Запустить веб-интерфейс быстрого разбора фото и видео."""
    import uvicorn

    from .web.app import create_app

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    app_obj = create_app(config)
    url = f"http://{host}:{port}"
    typer.echo(f"Media Organizer v2: {url}")
    if open_browser:
        def _open_when_ready() -> None:
            probe_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                try:
                    with socket.create_connection((probe_host, port), timeout=0.25):
                        webbrowser.open(url)
                        return
                except OSError:
                    time.sleep(0.15)

        threading.Thread(target=_open_when_ready, daemon=True).start()
    uvicorn.run(app_obj, host=host, port=port, log_level="info")


@app.command()
def scan(
    config: Annotated[Path, typer.Option("--config", "-c", exists=True, dir_okay=False)] = Path(
        "config.yaml"
    ),
    no_faces: Annotated[bool, typer.Option("--no-faces", help="Отключить анализ лиц")] = False,
) -> None:
    """Просканировать входящие и подготовить сессию разбора (ничего не меняет на диске)."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config(config)
    db = StateDB(cfg.db_path())
    last_stage = {"s": ""}

    def on_progress(st: int, total_st: int, name: str, done: int, total: int, _cur: str) -> None:
        key = f"[{st}/{total_st}] {name}"
        if key != last_stage["s"]:
            last_stage["s"] = key
            typer.echo(f"{key} ({done}/{total})")

    try:
        res = run_scan_pipeline(cfg, db, progress_cb=on_progress, enable_faces=not no_faces)
    finally:
        db.close()

    c = res["summary"]["counts"]
    typer.echo(
        f"Готово! session_id={res['session_id']} | "
        f"всего={c['total']} в_архив={c['keep']} серий={c['series_groups']} "
        f"брак={c['bad']} без_даты={c['no_date']} автоудаление={c['auto_trash']}"
    )


@app.command()
def undo(
    run_id: Annotated[str, typer.Argument()],
    config: Annotated[Path, typer.Option("--config", "-c", exists=True, dir_okay=False)] = Path(
        "config.yaml"
    ),
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
) -> None:
    """Откатить запуск по его run_id."""
    if not yes:
        typer.echo("Для отката добавьте флаг --yes")
        raise typer.Exit(1)
    cfg = load_config(config)
    db = StateDB(cfg.db_path())
    try:
        stats = undo_run(run_id, db, archive_root=cfg.archive_root)
    finally:
        db.close()
    typer.echo(
        f"Откат {run_id}: возвращено={stats['reverted']} "
        f"пропущено={stats['skipped']} ошибок={stats['failed']}"
    )


if __name__ == "__main__":
    app()

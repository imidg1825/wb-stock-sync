import argparse
import asyncio
import sqlite3
import sys

import uvicorn

from wb_stock_sync.config import get_settings
from wb_stock_sync.runtime import open_engine
from wb_stock_sync.utils.logging import redact
from wb_stock_sync.web import routes


async def _run_once() -> int:
    async with open_engine() as engine:
        result = await engine.run_cycle()
    print(
        f"Цикл: {result.status}; принято WB: {result.rows_updated}; "
        f"подтверждено: {result.rows_verified}; пропущено строк: {result.rows_skipped}; "
        f"ошибок отправки: {result.rows_failed}; ошибок проверки: {result.rows_verify_failed}; "
        f"расхождений: {len(result.mismatches)}"
    )
    if result.status == "failed":
        if result.errors:
            print(result.errors[0].details, file=sys.stderr)
        return 1
    return 0 if result.rows_targeted == result.rows_verified else 2


def main(argv: list[str] | None = None) -> int:
    """Entry point: run FastAPI server + background sync loop."""
    parser = argparse.ArgumentParser(
        description="Синхронизация остатков WB (тестовый/учебный контур)"
    )
    parser.add_argument("--once", action="store_true", help="Один проход без веб-сервера")
    parser.add_argument(
        "--dashboard-only",
        action="store_true",
        help="Только панель мониторинга по сохранённой БД, без синхронизации и API",
    )
    args = parser.parse_args(argv)
    config = None
    try:
        if args.once and args.dashboard_only:
            print(
                "Нельзя совмещать --once и --dashboard-only",
                file=sys.stderr,
            )
            return 1
        config = get_settings()
        if args.dashboard_only:
            config.validate_dashboard()
            routes.DASHBOARD_ONLY = True
            try:
                uvicorn.run(
                    "wb_stock_sync.web.routes:app",
                    host=config.status_host,
                    port=config.status_port,
                    log_level=config.log_level.lower(),
                    reload=False,
                    workers=1,
                )
            finally:
                routes.DASHBOARD_ONLY = False
            return 0
        config.validate_required()
        if args.once:
            return asyncio.run(_run_once())
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as e:
        secrets = (config.wb_api_token,) if config is not None else ()
        print(f"Не удалось запустить WB Stock Sync: {redact(str(e), secrets)}", file=sys.stderr)
        return 1

    uvicorn.run(
        "wb_stock_sync.web.routes:app",
        host=config.status_host,
        port=config.status_port,
        log_level=config.log_level.lower(),
        reload=False,
        workers=1,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

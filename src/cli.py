"""Клиенты служебных токенов из командной строки.

    python -m src.cli sync                    применить реестр service_clients.toml
    python -m src.cli client <имя> [--rotate] выдать секрет клиенту, вывести фрагмент config.toml

Запускается Job'ом миграций (`sync`) и через `make client name=<имя>` в поде auth.
"""

import argparse
import asyncio
import sys

from dishka import Provider, Scope, make_async_container

from src.core.db.db import engine
from src.core.di.db import DbProvider
from src.core.errors import CoreError
from src.core.service_clients.registry import load_registry
from src.core.service_clients.service import ServiceClients


async def run(client_id: str | None, rotate: bool) -> str | None:
    """Без `client_id` — только применяет реестр; с ним — ещё и выдаёт секрет."""
    registry = load_registry()
    provider = Provider(scope=Scope.REQUEST)
    provider.provide(ServiceClients)
    container = make_async_container(DbProvider(), provider)
    try:
        async with container() as scope:
            clients = await scope.get(ServiceClients)
            if client_id is None:
                await clients.sync(registry)
                return None
            return await clients.issue_secret(client_id, registry, rotate=rotate)
    finally:
        await container.close()
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m src.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("sync", help="применить реестр service_clients.toml")
    client = commands.add_parser("client", help="выдать секрет клиенту")
    client.add_argument("name")
    client.add_argument("--rotate", action="store_true", help="заменить уже выданный секрет")
    args = parser.parse_args()

    client_id = args.name if args.command == "client" else None
    try:
        secret = asyncio.run(run(client_id, getattr(args, "rotate", False)))
    except CoreError as exc:
        sys.stderr.write(f"{exc.message}: {exc.context}\n")
        sys.exit(1)
    if secret is not None:
        # фрагмент для config.toml сервиса; секрет больше нигде не показывается
        sys.stdout.write(f'\n[auth]\nclient_id = "{args.name}"\nclient_secret = "{secret}"\n')


if __name__ == "__main__":
    main()

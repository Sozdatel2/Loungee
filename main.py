import argparse
import asyncio
import os
from pathlib import Path

from dotenv import load_dotenv


def main():
    parser = argparse.ArgumentParser(description="Lounge")
    parser.add_argument("--init-db", action="store_true", help="Подготовить базу и выйти")
    args = parser.parse_args()
    load_dotenv(Path(__file__).resolve().with_name(".env"))
    if args.init_db:
        from lounge.storage.db import init_db
        asyncio.run(init_db(create=True))
        return
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise SystemExit("DISCORD_TOKEN не найден в .env")
    from lounge.app import bot
    bot.run(token)


if __name__ == "__main__":
    main()

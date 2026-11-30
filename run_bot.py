import asyncio, fcntl, logging, os, sys
from pathlib import Path
sys.path.insert(0, os.path.dirname(__file__))

from aiogram import Bot, Dispatcher
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.methods import GetUpdates
from aiogram.types import ErrorEvent
from dotenv import load_dotenv

load_dotenv()

from database.db import DB_PATH
from database.migrations import require_schema
from bot.handlers import checklists, comments, effort, notifications, start, tasks
from bot.navigation import track_sent_messages
from bot.scheduler import notification_worker
from settings import HEARTBEAT, web_origin

def create_dispatcher() -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage(), events_isolation=SimpleEventIsolation())
    dp.message.outer_middleware(start.registration_gate)
    dp.callback_query.outer_middleware(start.registration_gate)
    dp.errors.register(report_update_failure)
    dp.include_router(start.router)
    dp.include_router(notifications.router)
    dp.include_router(comments.router)
    dp.include_router(checklists.router)
    dp.include_router(effort.router)
    dp.include_router(tasks.router)
    return dp


async def report_update_failure(event: ErrorEvent):
    logging.error("bot_update status=failed error_type=%s", type(event.exception).__name__)


async def main():
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise RuntimeError("BOT_TOKEN не задан в .env")
    logging.basicConfig(level=logging.INFO, stream=sys.stdout)
    logging.getLogger("aiogram").setLevel(logging.CRITICAL)
    require_schema()
    web_origin()
    with Path(f"{DB_PATH}.poll.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another poller already owns this database") from None
        await poll(token)


async def poll(token: str):
    HEARTBEAT.unlink(missing_ok=True)
    bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    bot.session.middleware(track_sent_messages)

    @bot.session.middleware()
    async def mark_poll(make_request, client, method):
        if not isinstance(method, GetUpdates):
            return await make_request(client, method)
        try:
            result = await make_request(client, method)
            HEARTBEAT.touch()
            return result
        except Exception as exc:
            logging.warning("bot_poll status=failed error_type=%s", type(exc).__name__)
            raise

    dp = create_dispatcher()

    sender = Bot(token=token)
    worker = asyncio.create_task(notification_worker(sender))

    try:
        await dp.start_polling(bot, close_bot_session=False)
    except asyncio.CancelledError:
        pass
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await sender.session.close()
        await bot.session.close()
        HEARTBEAT.unlink(missing_ok=True)
        logging.info("Bot stopped gracefully")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        logging.error("bot_startup status=failed error_type=%s", type(exc).__name__)
        sys.exit(1)

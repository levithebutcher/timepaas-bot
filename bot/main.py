import asyncio
import importlib.metadata
import logging
from logging.handlers import RotatingFileHandler
import sys
import argparse

# High-speed event loop for Linux / macOS / Colab environments
if sys.platform != "win32":
    try:
        import uvloop
        uvloop.install()
    except Exception:
        pass

from pyrogram import Client, enums
from bot.config import (
    API_ID, API_HASH, BOT_TOKEN, SESSION_STRING, TELEGRAM_DC_ID,
    STREAMTAPE_LOGIN, STREAMTAPE_KEY, ADMIN_IDS, ROOT_DIR
)
from bot.core.cleaner import clean_temp_directories
from bot.core.aria2_manager import aria2_manager
from bot.core.engine import butcher_engine
from bot.core.telegram_manager import TelegramManager, _filter_supported_client_kwargs, _disabled_link_preview
from bot.core.queue_manager import queue_manager, cancel_background_tasks
from bot.database import init_db, set_dump_channel, get_dump_channel

# Configure structured logging (console + rotating UTF-8 file)
_LOG_DIR = ROOT_DIR / "logs"
_LOG_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        RotatingFileHandler(_LOG_DIR / "bot.log", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"),
    ]
)
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)
logger = logging.getLogger("ButcherStudio")


def _log_startup_environment_warnings():
    """Warns on misconfigured admin auth or conflicting pyrogram-family packages."""
    if not ADMIN_IDS:
        logger.warning(
            "ADMIN_IDS is empty! Bot is running in FAIL-CLOSED mode (all commands denied). "
            "Set ADMIN_IDS=<your_telegram_user_id> in .env."
        )
    installed_forks = []
    for pkg in ("kurigram", "wzgram", "pyrogram", "pyrofork"):
        try:
            ver = importlib.metadata.version(pkg)
            installed_forks.append(f"{pkg}=={ver}")
        except importlib.metadata.PackageNotFoundError:
            pass
    if len(installed_forks) > 1:
        logger.warning(
            f"Conflicting pyrogram-namespace packages detected in same venv: {', '.join(installed_forks)}. "
            "Keep only one (e.g. uninstall legacy 'pyrogram') to prevent import shadowing."
        )

# Production Telegram DC IP Addresses
DC_ADDRESSES = {
    1: "149.154.175.53",
    2: "149.154.167.51",
    3: "149.154.175.100",
    4: "149.154.167.91",
    5: "91.108.56.165"
}


def patch_pyrogram_initial_dc(app: Client, target_dc: int = 5):
    """
    Telegram DC2 currently has an internal server glitch returning [500 RPC_CALL_FAIL]
    when importing bot authorization for bots hosted on DC5 / DC4.
    Patches load_session for fresh sessions to initialize directly on the bot's home DC (default DC5).
    """
    orig_load_session = app.load_session

    async def custom_load_session():
        await app.storage.open()
        session_empty = any(
            [
                await app.storage.test_mode() is None,
                await app.storage.auth_key() is None,
                await app.storage.user_id() is None,
                await app.storage.is_bot() is None,
            ]
        )
        if session_empty:
            dc_ip = DC_ADDRESSES.get(target_dc, "91.108.56.165")
            logger.info(f"Initializing fresh MTProto session directly on DC{target_dc} ({dc_ip})...")
            from pyrogram.session.auth import Auth
            await app.storage.api_id(app.api_id)
            await app.storage.dc_id(target_dc)
            await app.storage.server_address(dc_ip)
            await app.storage.port(443)
            await app.storage.date(0)
            await app.storage.test_mode(False)
            auth_key = await Auth(app, target_dc, dc_ip, 443, False).create()
            await app.storage.auth_key(auth_key)
            await app.storage.user_id(None)
            await app.storage.is_bot(None)
        else:
            await orig_load_session()

    app.load_session = custom_load_session


def create_bot_client() -> Client:
    """Instantiates and registers handlers with Pyrogram Client."""
    if not API_ID or not API_HASH:
        logger.critical("Missing API_ID or API_HASH in .env configuration!")
        sys.exit(1)

    if not SESSION_STRING and not BOT_TOKEN:
        logger.critical("Missing both SESSION_STRING and BOT_TOKEN in .env configuration!")
        sys.exit(1)

    client_kwargs = dict(
        name="timepass_bot_session",
        api_id=API_ID,
        api_hash=API_HASH,
        workers=32,
        max_concurrent_transmissions=10,
        max_message_cache_size=15000,
        max_topic_cache_size=15000,
        sleep_threshold=15,
        parse_mode=enums.ParseMode.HTML,
        plugins=dict(root="bot/handlers")
    )
    lp = _disabled_link_preview()
    if lp is not None:
        client_kwargs["link_preview_options"] = lp

    if SESSION_STRING:
        logger.info("Starting bot using pre-authenticated SESSION_STRING (bypasses ImportBotAuthorization).")
        client_kwargs["session_string"] = SESSION_STRING
    else:
        root_session = ROOT_DIR / "timepass_bot_session.session"
        bot_session = ROOT_DIR / "bot" / "timepass_bot_session.session"
        # Prefer active non-empty session in bot/ if root session is absent or empty
        if bot_session.exists() and bot_session.stat().st_size > 0 and (not root_session.exists() or root_session.stat().st_size == 0):
            client_kwargs["name"] = str(ROOT_DIR / "bot" / "timepass_bot_session")
        else:
            client_kwargs["name"] = str(ROOT_DIR / "timepass_bot_session")
        client_kwargs["bot_token"] = BOT_TOKEN

    app = Client(**_filter_supported_client_kwargs(client_kwargs))
    if not SESSION_STRING:
        patch_pyrogram_initial_dc(app, TELEGRAM_DC_ID)
    return app


async def setup_bot_menu(app: Client):
    """Registers Telegram slash commands and enables the native Menu button."""
    try:
        from pyrogram.types import BotCommand, MenuButtonCommands
        commands = [
            BotCommand("hub", "Open Butcher Command Center Hub"),
            BotCommand("radar", "Live Transfer Radar & Active Jobs"),
            BotCommand("deck", "Interactive Control Deck"),
            BotCommand("pulse", "System Diagnostics & FloodWait Shield"),
            BotCommand("engine", "Switch Engine Profile (Turbo/Balanced/Stealth)"),
            BotCommand("pack", "Force Media Pack Mode (up to 10/pack)"),
            BotCommand("audio", "Extract Studio MP3 with Cover & Tags"),
            BotCommand("abort", "Abort all your active/queued jobs"),
            BotCommand("cover", "Reply to image to set custom cover"),
            BotCommand("uncover", "Reset custom cover"),
            BotCommand("tag", "Set custom caption tag"),
            BotCommand("autoclean", "Toggle auto-cleaning of link messages"),
            BotCommand("vault", "Configure or view Vault Relay (Option B)"),
            BotCommand("unvault", "Disconnect Vault Relay"),
            BotCommand("guide", "Open expandable Command Matrix"),
        ]
        await app.set_bot_commands(commands)
        await app.set_chat_menu_button(menu_button=MenuButtonCommands())
        logger.info(f"Registered {len(commands)} Telegram Menu commands & MenuButtonCommands.")
    except Exception as e:
        logger.warning(f"Could not register Telegram Menu button: {e}")


async def run_app(dump_cli=None):
    """Main async application loop."""
    logger.info("Initializing database...")
    await init_db()
    _log_startup_environment_warnings()

    if dump_cli:
        logger.info(f"Setting Dump Channel from command line argument: {dump_cli}")
        await set_dump_channel(dump_cli)

    dump_channel = await get_dump_channel()
    if dump_channel:
        logger.info(f"Dump Channel active: {dump_channel} (Option B Relay Enabled)")
    else:
        logger.info("No Dump Channel configured. Direct Local Pipeline active (Option A)")

    logger.info("Cleaning leftover temporary files...")
    clean_temp_directories()

    # Start persistent aria2c RPC daemon (aioaria2) if aria2c is installed
    await aria2_manager.ensure_started()

    # Create client while event loop is active
    app = create_bot_client()
    TelegramManager.bot = app

    try:
        async with app:
            logger.info("Bot started successfully on MTProto client.")
            await setup_bot_menu(app)
            await TelegramManager.start_user()
            if STREAMTAPE_LOGIN and STREAMTAPE_KEY:
                logger.info(f"Streamtape Official API: ENABLED (User: {STREAMTAPE_LOGIN[:4]}***)")
            else:
                logger.warning("Streamtape Official API: NOT DETECTED (Using fallback scraper)")

            # Start background queue workers
            await queue_manager.start_workers(app)
            logger.info("All queue workers active and waiting for tasks.")
            # Keep bot running
            await asyncio.Event().wait()
    except TimeoutError as te:
        if "ImportBotAuthorization" in str(te):
            logger.critical(
                "Telegram MTProto auth server returned [500 RPC_CALL_FAIL]. "
                "Telegram servers are experiencing temporary glitches on fresh bot token authorizations. "
                "To connect instantly without hitting Telegram auth servers, set SESSION_STRING in your configuration."
            )
        raise
    finally:
        await cancel_background_tasks()
        await TelegramManager.stop_user()
        await aria2_manager.close()
        await butcher_engine.close()


def main():
    parser = argparse.ArgumentParser(description="BUTCHER MEDIA STUDIO Bot")
    parser.add_argument(
        "--dump", "--dump-channel", "--channel",
        dest="dump_channel",
        help="Dump Channel or Group ID/Username for Option B Relay",
        default=None
    )
    args, _ = parser.parse_known_args()

    logger.info("==========================================")
    logger.info("⚡ Starting BUTCHER MEDIA STUDIO (Engine v2.0)...")
    logger.info("==========================================")

    try:
        asyncio.run(run_app(dump_cli=args.dump_channel))
    except (KeyboardInterrupt, SystemExit):
        logger.info("Bot shutdown requested. Goodbye!")


if __name__ == "__main__":
    main()

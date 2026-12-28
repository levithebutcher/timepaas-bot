import html
import re
import shutil
import time
import logging
try:
    from pyrogram import Client, filters
    from pyrogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton
except ImportError:
    class _MockFilter:
        def __and__(self, other): return self
        def __invert__(self): return self
    class _MockClient:
        @staticmethod
        def on_message(*args, **kwargs):
            return lambda f: f
    Client = _MockClient
    filters = type("filters", (), {
        "text": _MockFilter(),
        "private": _MockFilter(),
        "command": lambda *args: _MockFilter()
    })
    Message = object
    InlineKeyboardMarkup = None
    InlineKeyboardButton = None
from bot.config import ADMIN_IDS, THUMBNAIL_DIR, VERIFY_SSL
from bot.database import (
    set_user_thumb,
    clear_user_thumb,
    set_user_caption,
    get_user_settings,
    set_user_auto_delete_link,
    get_dump_channel,
    set_dump_channel
)
from bot.core.cleaner import get_free_disk_gb
from bot.core.engine import butcher_engine, ENGINE_PROFILES
from bot.core.queue_manager import queue_manager, get_background_task_count
from bot.core.aria2_manager import aria2_manager
from bot.core.telegram_manager import TelegramManager
from bot.core.progress import render_global_status_text, get_flood_status, format_size, format_time

logger = logging.getLogger(__name__)
_BOT_START_TIME = time.monotonic()


def is_authorized(user_id: int) -> bool:
    """Checks if user is in ADMIN_IDS. Fails closed if ADMIN_IDS is unset."""
    if not ADMIN_IDS:
        return False
    return user_id in ADMIN_IDS


async def render_settings_panel(user_id: int) -> tuple[str, object]:
    """Builds the unified /deck (/settings) inline Control Deck text + markup."""
    s = await get_user_settings(user_id)
    dump_id = await get_dump_channel()
    ad = s.get("auto_delete_link", True)
    az = s.get("auto_extract_zip", True)
    has_thumb = bool(s.get("custom_thumb"))
    has_cap = bool(s.get("custom_caption"))

    dump_line = (
        f"├─ 🗄️ <b>Vault Relay:</b> <code>{html.escape(str(dump_id))}</code>\n"
        if dump_id
        else "├─ 🗄️ <b>Vault Relay:</b> ⚪ Direct Mode (Option A)\n"
    )
    text = (
        "<blockquote>"
        "╭─ 🎛️ <b>BUTCHER CONTROL DECK</b>\n"
        "├─ Configure pipeline automation &amp; branding\n\n"
        f"├─ 🧹 <b>Auto-Clean Links:</b> {'🟢 ON' if ad else '🔴 OFF'}\n"
        f"├─ 📦 <b>Auto-Unpack Archives:</b> {'🟢 ON' if az else '🔴 OFF'}\n"
        f"├─ 🖼️ <b>Custom Cover:</b> {'✅ Armed' if has_thumb else '⚪ Default'}\n"
        f"├─ 🏷️ <b>Custom Tag:</b> {'✅ Armed' if has_cap else '⚪ Default'}\n"
        f"{dump_line}"
        f"╰─ 🔒 <b>TLS Verify (SSL):</b> {'🟢 ON' if VERIFY_SSL else '🟡 OFF'}"
        "</blockquote>"
    )

    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"🧹 Auto-Clean: {'ON' if ad else 'OFF'}", callback_data="cfg:autodel"),
            InlineKeyboardButton(f"📦 Auto-Unpack: {'ON' if az else 'OFF'}", callback_data="cfg:autozip"),
        ],
        [
            InlineKeyboardButton("🖼️ Clear Cover", callback_data="cfg:clearthumb"),
            InlineKeyboardButton("🏷️ Clear Tag", callback_data="cfg:clearcap"),
        ],
        [
            InlineKeyboardButton("♻️ Flush Cache", callback_data="cfg:clearcache"),
            InlineKeyboardButton("⬅️ Hub", callback_data="nav:hub"),
            InlineKeyboardButton("✖️ Close", callback_data="cfg:close"),
        ],
    ]) if InlineKeyboardMarkup and InlineKeyboardButton else None
    return text, markup


async def render_hub_panel(user_id: int) -> tuple[str, object]:
    """Builds the main BUTCHER Command Center Hub text + inline navigation markup."""
    active_count = len(queue_manager.get_status_snapshot())
    dump_id = await get_dump_channel()
    mode_str = "⚡ Option B (Vault Relay)" if dump_id else "📡 Option A (Direct)"
    tier_str = "💎 Hybrid 4GB" if TelegramManager.is_premium_user else "📦 Standard 2GB"

    text = (
        "<blockquote>"
        "╭─ ⚡ <b>BUTCHER MEDIA STUDIO</b>\n"
        "├─ <i>Next-Gen Async Leech &amp; Pack Engine</i>\n\n"
        f"├─ 📡 <b>Active Jobs:</b> <code>{active_count}</code>\n"
        f"├─ 🗄️ <b>Relay Mode:</b> {mode_str}\n"
        f"╰─ 🚀 <b>Upload Tier:</b> {tier_str}\n\n"
        "▸ <b>Drop any link</b> for instant stream delivery\n"
        "▸ <b>Send multiple links</b> for auto-grouped Media Packs\n"
        "▸ <b>Use /audio &lt;link&gt;</b> for studio MP3 extraction"
        "</blockquote>"
    )

    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📡 Radar", callback_data="nav:radar"),
            InlineKeyboardButton("🎛️ Control Deck", callback_data="nav:deck"),
        ],
        [
            InlineKeyboardButton("🩺 Pulse", callback_data="nav:pulse"),
            InlineKeyboardButton("🗄️ Vault", callback_data="nav:vault"),
        ],
        [
            InlineKeyboardButton("🎵 Audio Lab", callback_data="nav:audio"),
            InlineKeyboardButton("⚙️ Engine", callback_data="nav:engine"),
            InlineKeyboardButton("📖 Guide", callback_data="nav:guide"),
        ],
    ]) if InlineKeyboardMarkup and InlineKeyboardButton else None
    return text, markup


async def render_health_panel() -> tuple[str, object]:
    """Builds the BUTCHER Pulse diagnostics panel + markup."""
    uptime_s = time.monotonic() - _BOT_START_TIME
    free_gb = get_free_disk_gb()
    aria2_sp = await aria2_manager.get_global_speed()
    active_snap = queue_manager.get_status_snapshot()
    flood_info = get_flood_status()
    eng = butcher_engine.get_telemetry()
    bins = {b: bool(shutil.which(b)) for b in ("ffmpeg", "ffprobe", "aria2c", "7z", "deno", "node")}
    bin_str = " | ".join(f"{k}: {'✅' if v else '❌'}" for k, v in bins.items())

    sys_line = ""
    try:
        import psutil
        sys_line = f"├─ ⚙️ <b>CPU / RAM:</b> <code>{psutil.cpu_percent(interval=None)}%</code> / <code>{psutil.virtual_memory().percent}%</code>\n"
    except Exception:
        pass

    text = (
        "<blockquote>"
        "╭─ 🩺 <b>BUTCHER PULSE</b> • System Diagnostics\n\n"
        f"├─ 🚀 <b>Engine:</b> <code>{eng['version']}</code> ({eng['profile_label']})\n"
        f"├─ 🌐 <b>HTTP Pool:</b> {'🟢 Keep-Alive' if eng['http_pool_active'] else '⚪ Standby'}\n"
        f"├─ ⏱ <b>Uptime:</b> <code>{format_time(uptime_s)}</code>\n"
        f"{sys_line}"
        f"├─ 💾 <b>Free Disk:</b> <code>{free_gb:.1f} GB</code>\n"
        f"├─ 📡 <b>Active / BG:</b> <code>{len(active_snap)}</code> / <code>{get_background_task_count()}</code>\n"
        f"├─ ⚡ <b>Aria2 RPC:</b> {'🟢 Online' if aria2_manager.is_available else '⚪ Off'} ({format_size(aria2_sp)}/s)\n"
        f"├─ 💎 <b>Upload Tier:</b> {'🟢 Hybrid 4GB' if TelegramManager.is_premium_user else '⚪ Standard (2GB)'}\n"
        f"├─ 🛡️ <b>FloodWait Shield:</b> <code>{len(flood_info['cooldown_chats'])}</code> cooldown | <code>{len(flood_info['recovery_chats'])}</code> recovery\n"
        f"╰─ 🔒 <b>TLS Verify:</b> {'🟢 ON' if VERIFY_SSL else '🟡 OFF'}\n\n"
        f"<b>Binaries:</b>\n<code>{bin_str}</code>"
        "</blockquote>"
    )
    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 Refresh", callback_data="nav:pulse"),
            InlineKeyboardButton("⬅️ Hub", callback_data="nav:hub"),
        ]
    ]) if InlineKeyboardMarkup and InlineKeyboardButton else None
    return text, markup


def render_help_panel() -> tuple[str, object]:
    """Builds the BUTCHER Command Matrix guide with expandable command list."""
    text = (
        "<blockquote>"
        "╭─ 📖 <b>BUTCHER COMMAND MATRIX</b>\n"
        "╰─ Tap below to expand full command &amp; alias list"
        "</blockquote>"
        "<blockquote expandable>"
        "<b>🎬 Media &amp; Pipelines</b>\n"
        "• <code>&lt;link&gt;</code> — Direct stream download &amp; upload\n"
        "• <code>&lt;links...&gt;</code> — Auto-grouped Media Pack (up to 10/pack)\n"
        "• <code>/pack &lt;links&gt;</code> <i>(alias /album)</i> — Force Media Pack mode\n"
        "• <code>/audio &lt;link&gt;</code> <i>(alias /mp3)</i> — Studio MP3 extraction\n\n"
        "<b>🎛️ Studio Controls</b>\n"
        "• <code>/hub</code> <i>(alias /start, /menu)</i> — Open Command Center\n"
        "• <code>/radar</code> <i>(alias /status)</i> — Live Transfer Radar\n"
        "• <code>/deck</code> <i>(alias /settings)</i> — Interactive Control Deck\n"
        "• <code>/pulse</code> <i>(alias /health)</i> — System Diagnostics\n"
        "• <code>/engine</code> — Switch Engine Profile (Turbo/Balanced/Stealth)\n"
        "• <code>/abort</code> <i>(alias /cancelall)</i> — Abort all your jobs\n\n"
        "<b>🎨 Branding &amp; Vault</b>\n"
        "• <code>/cover</code> <i>(alias /setthumb)</i> — Reply to image for custom cover\n"
        "• <code>/uncover</code> <i>(alias /clearthumb)</i> — Reset cover\n"
        "• <code>/tag &lt;text&gt;</code> <i>(alias /setcaption)</i> — Set custom caption tag\n"
        "• <code>/autoclean [on/off]</code> <i>(alias /autodelete)</i> — Auto-clean link msgs\n"
        "• <code>/vault &lt;target&gt;</code> <i>(alias /setdump, /dump)</i> — Vault Relay\n"
        "• <code>/unvault</code> <i>(alias /cleardump)</i> — Disable Vault Relay"
        "</blockquote>"
    )
    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🎛️ Open Hub", callback_data="nav:hub"),
            InlineKeyboardButton("🎛️ Control Deck", callback_data="nav:deck"),
        ]
    ]) if InlineKeyboardMarkup and InlineKeyboardButton else None
    return text, markup


async def render_vault_panel(client) -> tuple[str, object]:
    """Builds the BUTCHER Vault (Dump Channel Relay) status card."""
    dump_id = await get_dump_channel()
    if not dump_id:
        text = (
            "<blockquote>"
            "╭─ 🗄️ <b>BUTCHER VAULT</b>\n"
            "├─ ⚪ <b>Status:</b> Not Configured\n"
            "╰─ 📡 <b>Active Mode:</b> Direct Pipeline (Option A)\n\n"
            "💡 <i>Run <code>/vault -100xxxxxxxxxx</code> (or type <code>/vault</code> inside your channel) to enable zero-disk Server Relay!</i>"
            "</blockquote>"
        )
    else:
        try:
            chat = await client.get_chat(dump_id)
            title = chat.title
        except Exception:
            title = "Connected"
        text = (
            f"<blockquote>"
            f"╭─ 🗄️ <b>BUTCHER VAULT</b>\n"
            f"├─ 🏷️ <b>Title:</b> {html.escape(str(title))}\n"
            f"├─ 🆔 <b>ID:</b> <code>{html.escape(str(dump_id))}</code>\n"
            f"╰─ ⚡ <b>Mode:</b> Server-to-Server Relay (Option B)\n\n"
            f"<i>Send <code>/unvault</code> anytime to switch back to Direct mode.</i>"
            f"</blockquote>"
        )
    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⬅️ Hub", callback_data="nav:hub"),
            InlineKeyboardButton("🎛️ Control Deck", callback_data="nav:deck"),
        ]
    ]) if InlineKeyboardMarkup and InlineKeyboardButton else None
    return text, markup


async def render_engine_panel() -> tuple[str, object]:
    """Builds the BUTCHER Engine v2.0 live profile switcher + telemetry panel."""
    eng = butcher_engine.get_telemetry()
    aria2_sp = await aria2_manager.get_global_speed()
    cur = eng["profile"]

    text = (
        "<blockquote>"
        "╭─ 🚀 <b>BUTCHER TURBO ENGINE v2.0</b>\n"
        "├─ <i>Kurigram MTProto + aioaria2 RPC + Keep-Alive HTTP Pool + 5s EMA</i>\n\n"
        f"├─ ⚡ <b>Active Profile:</b> {eng['profile_label']}\n"
        f"├─ 🔀 <b>Aria2 Splits:</b> <code>{eng['aria2_splits']}</code> | <b>HTTP/Host:</b> <code>{eng['http_per_host']}</code>\n"
        f"├─ 🌐 <b>HTTP Pool:</b> {'🟢 Active' if eng['http_pool_active'] else '⚪ Standby'} | <b>Streams:</b> <code>{eng['tracked_streams']}</code>\n"
        f"╰─ 📡 <b>Aria2 RPC:</b> {'🟢 Online' if aria2_manager.is_available else '⚪ Off'} ({format_size(aria2_sp)}/s)\n\n"
        "<i>Select a concurrency profile below (live-tunes Aria2 RPC):</i>"
        "</blockquote>"
    )

    def _lbl(key: str, text_lbl: str) -> str:
        return f"✅ {text_lbl}" if cur == key else text_lbl

    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(_lbl("turbo", "⚡ Turbo"), callback_data="eng:turbo"),
            InlineKeyboardButton(_lbl("balanced", "⚖️ Balanced"), callback_data="eng:balanced"),
            InlineKeyboardButton(_lbl("stealth", "🛡️ Stealth"), callback_data="eng:stealth"),
        ],
        [
            InlineKeyboardButton("🔄 Refresh", callback_data="nav:engine"),
            InlineKeyboardButton("⬅️ Hub", callback_data="nav:hub"),
        ],
    ]) if InlineKeyboardMarkup and InlineKeyboardButton else None
    return text, markup


@Client.on_message(filters.command("engine") & filters.private)
async def engine_handler(client: Client, message: Message):
    user_id = message.from_user.id if getattr(message, "from_user", None) else 0
    if not is_authorized(user_id):
        return

    text, markup = await render_engine_panel()
    await message.reply_text(text, reply_markup=markup)


@Client.on_message(filters.command(["start", "hub", "menu"]) & filters.private)
async def start_handler(client: Client, message: Message):
    user_id = message.from_user.id if getattr(message, "from_user", None) else 0
    if not is_authorized(user_id):
        await message.reply_text("⛔ <b>Access Denied.</b> You are not authorized to use this studio.")
        return

    text, markup = await render_hub_panel(user_id)
    await message.reply_text(text, reply_markup=markup)


@Client.on_message(filters.command(["help", "guide"]) & filters.private)
async def help_handler(client: Client, message: Message):
    user_id = message.from_user.id if getattr(message, "from_user", None) else 0
    if not is_authorized(user_id):
        return

    text, markup = render_help_panel()
    await message.reply_text(text, reply_markup=markup)


@Client.on_message(filters.command(["status", "radar"]) & filters.private)
async def status_handler(client: Client, message: Message):
    user_id = message.from_user.id if getattr(message, "from_user", None) else 0
    if not is_authorized(user_id):
        return

    active_tasks = queue_manager.get_status_snapshot()
    aria2_speed = await aria2_manager.get_global_speed()
    text, markup = render_global_status_text(active_tasks, aria2_speed_bps=aria2_speed, page=0)
    await message.reply_text(text, reply_markup=markup)


@Client.on_message(filters.command(["settings", "deck"]) & filters.private)
async def settings_handler(client: Client, message: Message):
    user_id = message.from_user.id if getattr(message, "from_user", None) else 0
    if not is_authorized(user_id):
        return

    text, markup = await render_settings_panel(user_id)
    await message.reply_text(text, reply_markup=markup)


@Client.on_message(filters.command(["health", "pulse"]) & filters.private)
async def health_handler(client: Client, message: Message):
    user_id = message.from_user.id if getattr(message, "from_user", None) else 0
    if not is_authorized(user_id):
        return

    text, markup = await render_health_panel()
    await message.reply_text(text, reply_markup=markup)


@Client.on_message(filters.command(["cancelall", "abort"]) & filters.private)
async def cancelall_handler(client: Client, message: Message):
    user_id = message.from_user.id if getattr(message, "from_user", None) else 0
    if not is_authorized(user_id):
        return

    cancelled = queue_manager.cancel_all_for_user(user_id)
    if cancelled > 0:
        await message.reply_text(f"🛑 <b>Aborted {cancelled} active/queued job(s).</b>")
    else:
        await message.reply_text("ℹ️ <i>No active or queued jobs to abort.</i>")


@Client.on_message(filters.command(["setthumb", "cover"]) & filters.private)
async def setthumb_handler(client: Client, message: Message):
    user_id = message.from_user.id if getattr(message, "from_user", None) else 0
    if not is_authorized(user_id):
        return

    replied = message.reply_to_message
    target_msg = None
    if replied and (replied.photo or (replied.document and getattr(replied.document, "mime_type", "").startswith("image/"))):
        target_msg = replied
    elif message.photo or (message.document and getattr(message.document, "mime_type", "").startswith("image/")):
        target_msg = message

    if not target_msg:
        await message.reply_text("⚠️ Please <b>reply to an image</b> or send an image with <code>/cover</code> (or <code>/setthumb</code>).")
        return

    THUMBNAIL_DIR.mkdir(parents=True, exist_ok=True)
    thumb_path = THUMBNAIL_DIR / f"thumb_{user_id}.jpg"

    msg = await message.reply_text("⏳ <i>Arming custom cover...</i>")
    try:
        await client.download_media(target_msg, file_name=str(thumb_path))
        await set_user_thumb(user_id, str(thumb_path))
        await msg.edit_text("✅ <b>Custom cover armed successfully!</b>")
    except Exception as e:
        logger.error(f"Failed to save thumbnail: {e}")
        await msg.edit_text(f"❌ Failed to save cover: <code>{html.escape(str(e))}</code>")


@Client.on_message(filters.command(["clearthumb", "uncover"]) & filters.private)
async def clearthumb_handler(client: Client, message: Message):
    user_id = message.from_user.id if getattr(message, "from_user", None) else 0
    if not is_authorized(user_id):
        return

    await clear_user_thumb(user_id)
    await message.reply_text("🗑️ <b>Custom cover cleared.</b> Auto-generated video frames will be used.")


@Client.on_message(filters.command(["setcaption", "tag"]) & filters.private)
async def setcaption_handler(client: Client, message: Message):
    user_id = message.from_user.id if getattr(message, "from_user", None) else 0
    if not is_authorized(user_id):
        return

    raw_text = message.text or message.caption or ""
    parts = raw_text.split(maxsplit=1)
    if len(parts) < 2:
        await message.reply_text("⚠️ Usage: <code>/tag Your Custom Caption Here</code>")
        return

    caption = parts[1].strip()
    await set_user_caption(user_id, caption)
    await message.reply_text(f"✅ <b>Custom tag armed:</b>\n<code>{html.escape(caption)}</code>")


@Client.on_message(filters.command(["autoclean", "autodelete", "dellink", "autodel"]) & filters.private)
async def autodelete_handler(client: Client, message: Message):
    user_id = message.from_user.id if getattr(message, "from_user", None) else 0
    if not is_authorized(user_id):
        return

    raw_text = message.text or message.caption or ""
    parts = raw_text.split(maxsplit=1)
    user_settings = await get_user_settings(user_id)
    current = user_settings.get("auto_delete_link", True)

    if len(parts) > 1:
        arg = parts[1].strip().lower()
        if arg in ("on", "true", "enable", "yes", "1"):
            new_val = True
        elif arg in ("off", "false", "disable", "no", "0"):
            new_val = False
        else:
            await message.reply_text("⚠️ Usage: <code>/autoclean on</code> or <code>/autoclean off</code> or <code>/autoclean</code> (toggle).")
            return
    else:
        new_val = not current

    await set_user_auto_delete_link(user_id, new_val)
    status_str = (
        "🟢 <b>ENABLED (Default)</b>\n"
        "<i>Link messages are automatically cleaned after successful delivery.</i>"
    ) if new_val else (
        "🔴 <b>DISABLED</b>\n"
        "<i>Link messages will remain in chat.</i>"
    )
    await message.reply_text(
        f"<blockquote>"
        f"╭─ 🧹 <b>BUTCHER AUTO-CLEAN</b>\n\n"
        f"├─ <b>Status:</b> {status_str}\n\n"
        f"╰─ <i>Failed links are never deleted so you can retry anytime.</i>"
        f"</blockquote>"
    )


async def resolve_dump_chat(client: Client, raw_input: str = "", reply_to: Message = None):
    """
    Automatically resolves and fetches any channel target:
    - Forwarded message from the channel (reply_to.forward_from_chat)
    - Private channel message link (https://t.me/c/1234567890/45 -> -1001234567890)
    - Private invite link (https://t.me/+AbcDef or https://t.me/joinchat/AbcDef)
    - Public channel username or link (https://t.me/mychannel/45 or @mychannel)
    - Numeric channel ID (-1001234567890 or 1234567890)
    """
    # 1. Forwarded message check
    if reply_to:
        if getattr(reply_to, "forward_from_chat", None):
            f_chat = reply_to.forward_from_chat
            try:
                return await client.get_chat(f_chat.id)
            except Exception:
                return f_chat
        if not raw_input:
            if getattr(reply_to, "text", None):
                raw_input = reply_to.text.strip()
            elif getattr(reply_to, "caption", None):
                raw_input = reply_to.caption.strip()

    if not raw_input:
        return None

    target = raw_input.strip().strip("'\"")

    # 2. Private channel message link: https://t.me/c/1234567890/123 or t.me/c/1234567890
    c_match = re.search(r"(?:https?://)?(?:www\.)?t(?:elegram)?\.me/c/(\d+)(?:/\d+)?", target)
    if c_match:
        raw_num = c_match.group(1)
        full_id = int(f"-100{raw_num}")
        logger.info(f"Resolved private channel message link to ID: {full_id}")
        return await client.get_chat(full_id)

    # 3. Private invite link: https://t.me/+AbcDef or https://t.me/joinchat/AbcDef or +AbcDef
    invite_match = re.search(r"(?:https?://)?(?:www\.)?t(?:elegram)?\.me/(?:\+|joinchat/)([a-zA-Z0-9_\-]+)", target)
    if not invite_match and target.startswith("+") and len(target) > 5:
        invite_match = re.search(r"\+([a-zA-Z0-9_\-]+)", target)

    if invite_match:
        invite_hash = invite_match.group(1)
        full_invite = f"https://t.me/+{invite_hash}"
        logger.info(f"Attempting to resolve private invite link: {full_invite}")

        # Check if client is a bot or user account
        is_bot = True
        try:
            me = await client.get_me()
            is_bot = getattr(me, "is_bot", True)
        except Exception:
            pass

        if not is_bot:
            # Userbot / user account can join directly via invite link
            try:
                chat = await client.join_chat(full_invite)
                if chat:
                    return chat
            except Exception as join_err:
                logger.debug(f"User join_chat failed on invite {full_invite}: {join_err}")

        # For Telegram Bots: Bots cannot use join_chat (ImportChatInvite).
        # We query CheckChatInvite to resolve peer or identify membership.
        try:
            from pyrogram.raw.functions.messages import CheckChatInvite
            from pyrogram.raw.types import ChatInvite, ChatInviteAlready
            from pyrogram.utils import get_channel_id

            res = await client.invoke(CheckChatInvite(hash=invite_hash))
            if isinstance(res, ChatInviteAlready):
                # Bot is already added to this channel!
                target_id = get_channel_id(res.chat.id)
                logger.info(f"Resolved invite link to already joined channel ID: {target_id}")
                return await client.get_chat(target_id)
            elif isinstance(res, ChatInvite):
                # Bot is not added to the channel yet
                ch_title = getattr(res, "title", None) or "Private Channel"
                raise RuntimeError(
                    f"Bot channel '<b>{ch_title}</b>' me added nahi hai!\n\n"
                    f"⚠️ Telegram security policy ke mutabiq Bot private invite link se khud join nahi ho sakta.\n\n"
                    f"<b>Bas ye 1 step karein:</b>\n"
                    f"1. Apne channel me jayein ➔ <b>Channel Settings</b> ➔ <b>Administrators</b> ➔ <b>Add Admin</b>.\n"
                    f"2. Is Bot ko search karke Administrator banayein (with <i>'Post Messages'</i> permission).\n"
                    f"3. Bot add hote hi ya to link dobara bhej dein, ya channel me direct <code>/setdump</code> likh dein!"
                )
        except Exception as check_err:
            if "Bot channel" in str(check_err):
                raise
            logger.debug(f"CheckChatInvite failed for {invite_hash}: {check_err}")
            raise RuntimeError(
                f"Invite link resolve nahi ho paya ({check_err}).\n\n"
                f"💡 <b>Sabse asaan tareeqa:</b>\n"
                f"1. Bot ko apne channel me <b>Admin</b> banayein.\n"
                f"2. Channel me jakar seedha <code>/setdump</code> likhein (bot khud connect ho jayega)!\n"
                f"<b>YA</b> channel ka koi post yahan forward karke <code>/setdump</code> reply karein."
            )

    # 4. Public channel link or message link: https://t.me/channel_name/123 or https://t.me/channel_name
    pub_match = re.search(r"(?:https?://)?(?:www\.)?t(?:elegram)?\.me/([a-zA-Z0-9_]{4,})(?:/\d+)?", target)
    if pub_match:
        uname = pub_match.group(1)
        if uname.lower() not in ("c", "joinchat", "share", "addstickers", "setlanguage"):
            logger.info(f"Resolved public link to username: @{uname}")
            return await client.get_chat(f"@{uname}")

    # 5. Username format: @mychannel
    if target.startswith("@"):
        return await client.get_chat(target)

    # 6. Integer channel ID: -100..., -..., or raw digits
    clean_num = target.replace(" ", "")
    if clean_num.startswith("-100") and clean_num[4:].isdigit():
        return await client.get_chat(int(clean_num))
    elif clean_num.startswith("-") and clean_num[1:].isdigit():
        try:
            return await client.get_chat(int(clean_num))
        except Exception:
            return await client.get_chat(int(f"-100{clean_num[1:]}"))
    elif clean_num.isdigit():
        try:
            return await client.get_chat(int(f"-100{clean_num}"))
        except Exception:
            return await client.get_chat(int(clean_num))

    # 7. Fallback direct resolution
    return await client.get_chat(target)


@Client.on_message(filters.command(["vault", "setdump", "setchannel"]))
async def setdump_handler(client: Client, message: Message):
    # 1. If executed DIRECTLY inside a Channel, Supergroup, or Group:
    chat_type_str = str(getattr(getattr(message, "chat", None), "type", "")).lower()
    is_channel_or_group = any(t in chat_type_str for t in ("channel", "supergroup", "group"))

    if is_channel_or_group:
        user_id = message.from_user.id if getattr(message, "from_user", None) else 0
        if user_id and not is_authorized(user_id):
            return

        try:
            await set_dump_channel(message.chat.id)
            title = message.chat.title or "Vault Channel"
            uname = f"@{message.chat.username}" if getattr(message.chat, "username", None) else "Private Channel"

            await message.reply_text(
                f"<blockquote>"
                f"╭─ ✅ <b>BUTCHER VAULT CONNECTED!</b>\n\n"
                f"├─ 🏷️ <b>Title:</b> {html.escape(str(title))}\n"
                f"├─ 🆔 <b>ID:</b> <code>{message.chat.id}</code>\n"
                f"├─ 📡 <b>Type:</b> {html.escape(uname)}\n"
                f"╰─ ⚡ <b>Mode:</b> Server-to-Server High Speed Relay (Option B)\n\n"
                f"<i>All Media Packs will now be uploaded here and relayed to your chat with zero local disk bloat!</i>"
                f"</blockquote>"
            )
            return
        except Exception as e:
            logger.error(f"Failed to set dump channel directly from chat {message.chat.id}: {e}")
            await message.reply_text(f"❌ Failed to configure Vault: <code>{html.escape(str(e))}</code>")
            return

    # 2. If executed in PRIVATE chat:
    user_id = message.from_user.id if getattr(message, "from_user", None) else 0
    if not is_authorized(user_id):
        return

    raw_text = message.text or message.caption or ""
    parts = raw_text.split(maxsplit=1)
    raw_input = parts[1].strip() if len(parts) > 1 else ""
    reply_to = message.reply_to_message

    if not raw_input and not reply_to:
        # If invoked as bare /vault, show current status + setup guide
        if parts[0].lower().startswith("/vault"):
            text, markup = await render_vault_panel(client)
            await message.reply_text(text, reply_markup=markup)
            return
        await message.reply_text(
            "<blockquote>"
            "╭─ 🗄️ <b>BUTCHER VAULT SETUP</b>\n"
            "├─ <b>Usage:</b> <code>/vault &lt;link / username / ID&gt;</code>\n\n"
            "<b>Auto-Fetch supports all formats:</b>\n"
            "▸ <b>Inside Channel:</b> Type <code>/vault</code> directly in the channel\n"
            "▸ <b>Private Msg Link:</b> <code>https://t.me/c/1234567890/45</code>\n"
            "▸ <b>Invite Link:</b> <code>https://t.me/+AbCdEfGh...</code>\n"
            "▸ <b>Public Channel:</b> <code>@mychannel</code>\n"
            "▸ <b>Channel ID:</b> <code>-1001234567890</code>\n"
            "▸ <b>Forward &amp; Reply:</b> Forward any post here and reply <code>/vault</code>"
            "</blockquote>"
        )
        return

    status_msg = await message.reply_text("🔍 <i>Fetching Vault details &amp; verifying permissions...</i>")

    try:
        chat = await resolve_dump_chat(client, raw_input=raw_input, reply_to=reply_to)
        if not chat:
            raise ValueError("No valid channel target could be identified from your input.")

        # Verify bot permissions in the channel
        perm_info = "Connected ✅"
        try:
            me = await client.get_me()
            member = await client.get_chat_member(chat.id, me.id)
            st = str(getattr(member, "status", "")).lower()
            if "admin" in st or "owner" in st or "creator" in st:
                perm_info = "Administrator (Post Messages allowed) ✅"
            else:
                perm_info = f"Member ({st}) ⚠️ (Ensure Bot has Post permission!)"
        except Exception as p_err:
            logger.debug(f"Could not verify chat member permissions: {p_err}")

        await set_dump_channel(chat.id)

        title = getattr(chat, "title", None) or "Dump Channel"
        uname = f"@{chat.username}" if getattr(chat, "username", None) else "Private Channel"

        await status_msg.edit_text(
            f"<blockquote>"
            f"╭─ ✅ <b>BUTCHER VAULT ARMED!</b>\n\n"
            f"├─ 🏷️ <b>Title:</b> {html.escape(str(title))}\n"
            f"├─ 🆔 <b>ID:</b> <code>{chat.id}</code>\n"
            f"├─ 📡 <b>Type:</b> {html.escape(uname)}\n"
            f"├─ 🔐 <b>Permission:</b> {html.escape(perm_info)}\n"
            f"╰─ ⚡ <b>Active Mode:</b> Server-to-Server High Speed Relay (Option B)\n\n"
            f"<i>Media Packs will now upload here and relay to your chat instantly!</i>"
            f"</blockquote>"
        )
    except Exception as e:
        logger.error(f"Failed to configure dump channel from '{raw_input}': {e}")
        await status_msg.edit_text(
            f"<blockquote>"
            f"╭─ ❌ <b>VAULT CONNECTION FAILED</b>\n\n"
            f"├─ <b>Reason:</b> <code>{html.escape(str(e))}</code>\n\n"
            f"<b>Troubleshooting:</b>\n"
            f"1. Add the Bot to the channel/group as an <b>Administrator</b>.\n"
            f"2. Enable <b>'Post Messages'</b> permission.\n"
            f"3. Forward any message from the channel here and reply <code>/vault</code>."
            f"</blockquote>"
        )


@Client.on_message(filters.command(["dump", "getdump"]) & filters.private)
async def getdump_handler(client: Client, message: Message):
    user_id = message.from_user.id if getattr(message, "from_user", None) else 0
    if not is_authorized(user_id):
        return

    text, markup = await render_vault_panel(client)
    await message.reply_text(text, reply_markup=markup)


@Client.on_message(filters.command(["cleardump", "unvault"]) & filters.private)
async def cleardump_handler(client: Client, message: Message):
    user_id = message.from_user.id if getattr(message, "from_user", None) else 0
    if not is_authorized(user_id):
        return

    await set_dump_channel(None)
    await message.reply_text(
        "<blockquote>"
        "╭─ 🗑️ <b>BUTCHER VAULT DISCONNECTED</b>\n\n"
        "╰─ Reverted to <b>Direct Local Pipeline (Option A)</b>."
        "</blockquote>"
    )

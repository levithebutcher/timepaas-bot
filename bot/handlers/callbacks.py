import html
import logging
try:
    from pyrogram import Client
    from pyrogram.types import CallbackQuery
except ImportError:
    class _MockClient:
        @staticmethod
        def on_callback_query(*args, **kwargs):
            return lambda f: f
    Client = _MockClient
    CallbackQuery = object
from bot.core.queue_manager import queue_manager
from bot.core.aria2_manager import aria2_manager
from bot.core.engine import butcher_engine, ENGINE_PROFILES
from bot.core.progress import render_global_status_text
from bot.database import (
    clear_url_cache,
    clear_user_thumb,
    get_user_settings,
    set_user_auto_delete_link,
    set_user_auto_extract_zip,
    set_user_caption,
)
from bot.handlers.commands import (
    is_authorized,
    render_settings_panel,
    render_hub_panel,
    render_health_panel,
    render_help_panel,
    render_vault_panel,
    render_engine_panel,
)

logger = logging.getLogger(__name__)


@Client.on_callback_query()
async def callback_handler(client: Client, callback: CallbackQuery):
    data = callback.data
    user_id = callback.from_user.id if getattr(callback, "from_user", None) else 0

    if not is_authorized(user_id):
        await callback.answer("⛔ Access denied.", show_alert=True)
        return

    if data.startswith("nav:"):
        target = data.split(":", 1)[1]
        if target == "hub":
            text, markup = await render_hub_panel(user_id)
            try:
                await callback.message.edit_text(text, reply_markup=markup)
            except Exception:
                pass
            await callback.answer("🎛️ Command Center", show_alert=False)
            return
        if target == "radar":
            active_tasks = queue_manager.get_status_snapshot()
            aria2_speed = await aria2_manager.get_global_speed()
            text, markup = render_global_status_text(active_tasks, aria2_speed_bps=aria2_speed, page=0)
            try:
                await callback.message.edit_text(text, reply_markup=markup)
            except Exception:
                pass
            await callback.answer("📡 Transfer Radar", show_alert=False)
            return
        if target == "deck":
            text, markup = await render_settings_panel(user_id)
            try:
                await callback.message.edit_text(text, reply_markup=markup)
            except Exception:
                pass
            await callback.answer("🎛️ Control Deck", show_alert=False)
            return
        if target == "pulse":
            text, markup = await render_health_panel()
            try:
                await callback.message.edit_text(text, reply_markup=markup)
            except Exception:
                pass
            await callback.answer("🩺 System Pulse", show_alert=False)
            return
        if target == "engine":
            text, markup = await render_engine_panel()
            try:
                await callback.message.edit_text(text, reply_markup=markup)
            except Exception:
                pass
            await callback.answer("🚀 Engine Control", show_alert=False)
            return
        if target == "vault":
            text, markup = await render_vault_panel(client)
            try:
                await callback.message.edit_text(text, reply_markup=markup)
            except Exception:
                pass
            await callback.answer("🗄️ Vault Relay", show_alert=False)
            return
        if target == "guide":
            text, markup = render_help_panel()
            try:
                await callback.message.edit_text(text, reply_markup=markup)
            except Exception:
                pass
            await callback.answer("📖 Command Matrix", show_alert=False)
            return
        if target == "audio":
            try:
                from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
                markup = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Hub", callback_data="nav:hub")]])
            except Exception:
                markup = None
            try:
                await callback.message.edit_text(
                    "<blockquote>"
                    "╭─ 🎵 <b>BUTCHER AUDIO LAB</b>\n"
                    "├─ Extract high-bitrate MP3 with cover &amp; ID3 tags\n\n"
                    "├─ <b>Usage:</b> <code>/audio &lt;link&gt;</code>\n"
                    "╰─ <b>Alias:</b> <code>/mp3 &lt;link&gt;</code>"
                    "</blockquote>",
                    reply_markup=markup,
                )
            except Exception:
                pass
            await callback.answer("🎵 Audio Lab", show_alert=False)
            return
        if target == "abortall":
            cancelled = queue_manager.cancel_all_for_user(user_id)
            await callback.answer(f"🛑 Aborted {cancelled} job(s)!" if cancelled else "ℹ️ No active jobs.", show_alert=False)
            active_tasks = queue_manager.get_status_snapshot()
            aria2_speed = await aria2_manager.get_global_speed()
            text, markup = render_global_status_text(active_tasks, aria2_speed_bps=aria2_speed, page=0)
            try:
                await callback.message.edit_text(text, reply_markup=markup)
            except Exception:
                pass
            return
        await callback.answer("Unknown view.", show_alert=False)
        return

    if data.startswith("eng:"):
        prof_key = data.split(":", 1)[1]
        if prof_key not in ENGINE_PROFILES:
            await callback.answer("Unknown engine profile.", show_alert=False)
            return
        prof = butcher_engine.set_profile(prof_key)
        await aria2_manager.set_global_concurrency(prof.aria2_splits)
        text, markup = await render_engine_panel()
        try:
            await callback.message.edit_text(text, reply_markup=markup)
        except Exception:
            pass
        await callback.answer(f"🚀 Engine: {prof.label}", show_alert=False)
        return

    if data.startswith("status:"):
        parts = data.split(":")
        page = 0
        if len(parts) >= 3 and parts[2].isdigit():
            page = int(parts[2])
        active_tasks = queue_manager.get_status_snapshot()
        aria2_speed = await aria2_manager.get_global_speed()
        text, markup = render_global_status_text(active_tasks, aria2_speed_bps=aria2_speed, page=page)
        try:
            await callback.message.edit_text(text, reply_markup=markup)
        except Exception:
            pass
        await callback.answer("🔄 Status updated!", show_alert=False)
        return

    if data.startswith("hud:"):
        # Interactive telemetry toast responses (Telegram Bot Widget HUD)
        if data.startswith("hud:speed:"):
            await callback.answer("⚡ Multi-stream acceleration & live transfer rate active.", show_alert=False)
        elif data.startswith("hud:eta:"):
            await callback.answer("⏱ Estimated time remaining based on current throughput.", show_alert=False)
        elif data.startswith("hud:size:"):
            await callback.answer("💾 Downloaded payload size / Total stream file size.", show_alert=False)
        elif data.startswith("hud:batch_prog:"):
            await callback.answer("📊 Pipeline completion progress across all queued album items.", show_alert=False)
        elif data.startswith("hud:batch_disk:"):
            await callback.answer("💾 Free host disk buffer space remaining for active pipeline.", show_alert=False)
        elif data.startswith("hud:batch_albs:"):
            await callback.answer("🎞 Telegram Media Group video packs delivered to chat.", show_alert=False)
        else:
            await callback.answer("ℹ️ Telemetry Widget active.", show_alert=False)
        return

    if data.startswith("cancel:"):
        task_id = data.split(":", 1)[1]
        success = queue_manager.cancel_task(task_id)
        if success:
            await callback.answer("🛑 Job aborted.", show_alert=False)
            try:
                await callback.message.edit_text(
                    f"<blockquote>"
                    f"╭─ 🛑 <b>JOB ABORTED</b>\n"
                    f"╰─ <b>Task ID:</b> <code>{html.escape(task_id[:8])}</code>"
                    f"</blockquote>"
                )
            except Exception:
                pass
        else:
            await callback.answer("Job already finished or cannot be aborted.", show_alert=True)
        return

    if data.startswith("cancel_batch:"):
        batch_id = data.split(":", 1)[1]
        success = queue_manager.cancel_batch(batch_id)
        if success:
            await callback.answer("🛑 Media Pack aborted.", show_alert=False)
            try:
                await callback.message.edit_text(
                    f"<blockquote>"
                    f"╭─ 🛑 <b>MEDIA PACK ABORTED</b>\n"
                    f"╰─ <b>Pack ID:</b> <code>{html.escape(batch_id[:8])}</code>"
                    f"</blockquote>"
                )
            except Exception:
                pass
        else:
            await callback.answer("Media Pack already finished or cannot be aborted.", show_alert=True)
        return

    if data.startswith("retry:"):
        retry_id = data.split(":", 1)[1]
        entry = queue_manager.pop_retry_urls(retry_id)
        if not entry:
            await callback.answer("Retry link expire ho gaya ya pehle hi queue ho chuka hai.", show_alert=True)
            return
        owner_id, retry_urls, is_album = entry
        if owner_id and owner_id != user_id:
            await callback.answer("⛔ Ye retry batch aapka nahi hai.", show_alert=True)
            return
        from bot.handlers.message_parser import process_submitted_urls
        await callback.answer(f"🔁 Retrying {len(retry_urls)} failed link(s)...", show_alert=False)
        await process_submitted_urls(client, callback.message, "\n".join(retry_urls), is_album=is_album)
        return

    if data.startswith("cfg:"):
        action = data.split(":", 1)[1]
        if action == "close":
            try:
                await callback.message.delete()
            except Exception:
                pass
            await callback.answer("Closed", show_alert=False)
            return

        cur = await get_user_settings(user_id)
        if action == "autodel":
            await set_user_auto_delete_link(user_id, not cur.get("auto_delete_link", True))
            await callback.answer("Auto-Delete toggled!")
        elif action == "autozip":
            await set_user_auto_extract_zip(user_id, not cur.get("auto_extract_zip", True))
            await callback.answer("Auto-Extract toggled!")
        elif action == "clearthumb":
            await clear_user_thumb(user_id)
            await callback.answer("Custom thumbnail cleared!")
        elif action == "clearcap":
            await set_user_caption(user_id, None)
            await callback.answer("Custom caption cleared!")
        elif action == "clearcache":
            await clear_url_cache()
            await callback.answer("URL duplicate cache cleared!")
        else:
            await callback.answer("Unknown setting.", show_alert=False)
            return

        text, markup = await render_settings_panel(user_id)
        try:
            await callback.message.edit_text(text, reply_markup=markup)
        except Exception:
            pass
        return

    if data.startswith("zipchoice:"):
        parts = data.split(":")
        if len(parts) == 3:
            task_id = parts[1]
            choice = parts[2]
            fut = queue_manager.decision_futures.get(task_id)
            if fut and not fut.done():
                fut.set_result(choice)
                choice_labels = {
                    "images": "🖼️ Only Images (Chat me)",
                    "zip": "📦 Only ZIP File",
                    "both": "✨ Both (ZIP + Images)"
                }
                label = choice_labels.get(choice, choice)
                await callback.answer(f"Option selected: {label}")
                try:
                    await callback.message.edit_text(
                        f"✅ <b>Aapne select kiya:</b> {html.escape(label)}\nUploading shuru ho rahi hai..."
                    )
                except Exception:
                    pass
            else:
                await callback.answer("Option expire ho gaya ya pehle hi process ho chuka hai.", show_alert=True)
        return

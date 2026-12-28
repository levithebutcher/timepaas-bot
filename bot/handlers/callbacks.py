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
from bot.core.progress import render_global_status_text
from bot.database import (
    clear_url_cache,
    clear_user_thumb,
    get_user_settings,
    set_user_auto_delete_link,
    set_user_auto_extract_zip,
    set_user_caption,
)
from bot.handlers.commands import is_authorized, render_settings_panel

logger = logging.getLogger(__name__)


@Client.on_callback_query()
async def callback_handler(client: Client, callback: CallbackQuery):
    data = callback.data
    user_id = callback.from_user.id if getattr(callback, "from_user", None) else 0

    if not is_authorized(user_id):
        await callback.answer("⛔ Access denied.", show_alert=True)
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
            await callback.answer("🛑 Task cancelled.", show_alert=False)
            try:
                await callback.message.edit_text(
                    f"🚫 <b>Task Cancelled by user.</b>\nTask ID: <code>{html.escape(task_id[:8])}</code>"
                )
            except Exception:
                pass
        else:
            await callback.answer("Task is already finished or cannot be cancelled.", show_alert=True)
        return

    if data.startswith("cancel_batch:"):
        batch_id = data.split(":", 1)[1]
        success = queue_manager.cancel_batch(batch_id)
        if success:
            await callback.answer("🛑 Album batch cancelled.", show_alert=False)
            try:
                await callback.message.edit_text(
                    f"🚫 <b>Album Batch Cancelled by user.</b>\nBatch ID: <code>{html.escape(batch_id[:8])}</code>"
                )
            except Exception:
                pass
        else:
            await callback.answer("Album batch is already finished or cannot be cancelled.", show_alert=True)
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

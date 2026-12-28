import re
import time
import uuid
import weakref
import shutil
import asyncio
import logging
import html
from urllib.parse import urlparse
from dataclasses import dataclass, field
from pathlib import Path
try:
    from pyrogram import enums
    from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    from pyrogram.errors import FloodWait, MessageNotModified
    try:
        from pyrogram.errors import FloodPremiumWait
    except ImportError:
        class FloodPremiumWait(FloodWait):
            pass
    HTML_PARSE_MODE = enums.ParseMode.HTML
except ImportError:
    HTML_PARSE_MODE = None
    InlineKeyboardMarkup = None
    InlineKeyboardButton = None
    class FloodWait(Exception):
        value = 0
    class FloodPremiumWait(FloodWait):
        pass
    class MessageNotModified(Exception):
        pass
from bot.config import (
    MAX_CONCURRENT_TASKS,
    DOWNLOAD_DIR,
    MAX_SPLIT_SIZE_BYTES,
    ALBUM_CONCURRENT_DOWNLOADS
)
from bot.core.cleaner import async_remove_path, get_free_disk_gb
from bot.core.progress import (
    update_status_message,
    update_album_pipeline_dashboard,
    safe_delete_messages,
    clear_message_tracking,
    register_chat_flood_wait,
    wait_for_chat_flood_cooldown,
    format_size,
    format_time
)
from bot.core.downloader import (
    download_direct_stream,
    download_m3u8_stream,
    download_ytdlp_media,
    download_gallery_dl,
    download_audio_mp3,
    derive_filename
)
from bot.core.splitter import split_video_file
from bot.core.archive_manager import is_archive_file, async_extract_archive
from bot.core.uploader import (
    upload_file,
    upload_audio_file,
    upload_photo_albums,
    upload_video_albums,
    upload_single_to_dump,
    deliver_dumped_album,
)
from bot.core.telegram_manager import TelegramManager
from bot.extractors.manager import extract_media_link
from bot.database import (
    get_user_settings,
    get_dump_channel,
    get_cached_media,
    save_cached_media,
    delete_cached_media,
)
from bot.core.sorter import split_into_album_chunks

logger = logging.getLogger(__name__)

# Strong registry for background asyncio tasks so Python never GCs them mid-run
_BG_TASKS: set[asyncio.Task] = set()
_LOOP_HOST_SEMS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Semaphore]] = (
    weakref.WeakKeyDictionary()
)

# Per-host extraction concurrency caps to avoid rate-limit storms (e.g., Streamtape timeouts)
_HOST_CONCURRENCY_LIMITS: dict[str, int] = {
    "streamtape": 2,
    "strtape": 2,
    "lulustream": 3,
    "luluvdo": 3,
    "luluvid": 3,
    "lplaygo": 3,
    "streamfiles": 3,
    "streamfile": 3,
    "vidara": 6,
    "gasobni": 6,
}


def spawn_task(coro, *, name: str | None = None) -> asyncio.Task:
    """Creates and tracks a background task with automatic exception logging."""
    task = asyncio.create_task(coro, name=name)
    _BG_TASKS.add(task)

    def _on_done(t: asyncio.Task) -> None:
        _BG_TASKS.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            logger.error("Background task %s failed: %s", t.get_name(), exc, exc_info=exc)

    task.add_done_callback(_on_done)
    return task


async def cancel_background_tasks() -> None:
    """Cancels and awaits all tracked background tasks during graceful shutdown."""
    pending = list(_BG_TASKS)
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    _BG_TASKS.clear()


def get_background_task_count() -> int:
    return len(_BG_TASKS)


def get_host_semaphore(url: str) -> asyncio.Semaphore:
    """Returns a per-host extraction semaphore scoped to the running event loop."""
    host = (urlparse(url).hostname or "").lower()
    bucket = "default"
    limit = MAX_CONCURRENT_TASKS
    for token, cap in _HOST_CONCURRENCY_LIMITS.items():
        if token in host:
            bucket = token
            limit = cap
            break
    loop = asyncio.get_running_loop()
    loop_map = _LOOP_HOST_SEMS.setdefault(loop, {})
    if bucket not in loop_map:
        loop_map[bucket] = asyncio.Semaphore(limit)
    return loop_map[bucket]


@dataclass
class DownloadTask:
    id: str
    user_id: int
    chat_id: int
    url: str
    status_msg_id: int
    batch_id: str
    status: str = "Queued"
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    error_msg: str = ""
    start_time: float = field(default_factory=time.time)
    file_name: str = ""
    current_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    archive_password: str | None = None
    audio_only: bool = False


def _split_url_and_password(raw_url: str) -> tuple[str, str | None]:
    """
    Parses optional trailing '::password' on direct archive URLs while keeping
    host-managed '::password' intact for MediaFire / 1Fichier / SwissTransfer.
    """
    u = raw_url.strip()
    if "::" not in u:
        return u, None
    scheme_end = u.find("://")
    search_from = scheme_end + 3 if scheme_end != -1 else 0
    idx = u.rfind("::", search_from)
    if idx == -1:
        return u, None
    host = (urlparse(u[:idx]).hostname or "").lower()
    if any(h in host for h in ("mediafire.com", "1fichier.com", "swisstransfer.com")):
        return u, u[idx + 2:]
    return u[:idx], u[idx + 2:]


@dataclass
class BatchInfo:
    batch_id: str
    chat_id: int
    user_id: int
    total_count: int
    is_album: bool = False
    is_delivering: bool = False
    task_ids: list[str] = field(default_factory=list)
    done_count: int = 0
    failed_count: int = 0
    cancelled_count: int = 0
    failed_urls: list[tuple[str, str]] = field(default_factory=list)
    album_ready_items: list[tuple[Path, str, int]] = field(default_factory=list)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    status_msg_id: int = 0
    user_msg_id: int = 0


def resolve_clean_title(media_info: dict, url: str) -> str:
    """Derives a clean, non-generic filename from media info or URL slug."""
    stream_url = media_info.get("url", "")
    title = media_info.get("title") or derive_filename(stream_url)
    generic_names = (
        "master.mp4", "extracted_media.mp4", "download.mp4", "video.mp4",
        "browser_media.mp4", "stream_video.mp4", "playlist.m3u8",
        "media_download.mp4", "general_video.mp4", "media_stream.mp4"
    )
    if title.lower() in generic_names:
        url_slug = [p for p in urlparse(url).path.split("/") if p and p not in ("v", "e", "d", "f", "watch", "file", "embed")]
        if url_slug:
            clean_slug = re.sub(r"[^\w\s\.\-]", "", url_slug[-1]).strip()
            if clean_slug:
                title = f"{clean_slug}.mp4"
    return derive_filename(title)


class QueueManager:
    def __init__(self):
        self.semaphore = asyncio.Semaphore(MAX_CONCURRENT_TASKS)
        self.queue = asyncio.Queue()
        self.tasks: dict[str, DownloadTask] = {}
        self.batches: dict[str, BatchInfo] = {}
        self.decision_futures: dict[str, asyncio.Future] = {}
        self._user_task_counts: dict[int, int] = {}
        self._active_chat_batches: dict[int, str] = {}
        self._chat_active_album_batches: dict[int, dict[str, BatchInfo]] = {}
        self._retry_store: dict[str, tuple[int, list[str], bool]] = {}
        self._workers: list[asyncio.Task] = []

    def store_retry_urls(self, user_id: int, urls: list[str], is_album: bool = False) -> str:
        """Stores failed URLs under a compact 8-char ID so callback_data stays well under 64 bytes."""
        if len(self._retry_store) >= 100:
            oldest_key = next(iter(self._retry_store), None)
            if oldest_key:
                self._retry_store.pop(oldest_key, None)
        rid = uuid.uuid4().hex[:8]
        self._retry_store[rid] = (user_id, list(urls), is_album)
        return rid

    def pop_retry_urls(self, retry_id: str) -> tuple[int, list[str], bool] | None:
        return self._retry_store.pop(retry_id, None)

    def get_status_snapshot(self) -> list:
        """Returns unified active DownloadTask list + active album pipeline snapshots for /status."""
        items = [t for t in self.tasks.values() if t.status not in ("Done", "Failed", "Cancelled")]
        for chat_map in self._chat_active_album_batches.values():
            for b in chat_map.values():
                live_dl = getattr(b, "_live_active_dls", None) or {}
                if live_dl:
                    for dl_item in live_dl.values():
                        items.append(DownloadTask(
                            id=b.batch_id,
                            user_id=b.user_id,
                            chat_id=b.chat_id,
                            url=dl_item.get("file_name", "Album Item"),
                            status_msg_id=b.status_msg_id,
                            batch_id=b.batch_id,
                            status=f"Album ({b.done_count}/{b.total_count})",
                            file_name=dl_item.get("file_name", "Media"),
                            current_bytes=dl_item.get("current", 0) or 0,
                            total_bytes=dl_item.get("total", 0) or 0,
                            speed_bps=0.0,
                        ))
                else:
                    items.append(DownloadTask(
                        id=b.batch_id,
                        user_id=b.user_id,
                        chat_id=b.chat_id,
                        url=f"Album ({b.done_count}/{b.total_count} Done)",
                        status_msg_id=b.status_msg_id,
                        batch_id=b.batch_id,
                        status="Album Pipeline",
                        file_name=f"Album Pack ({b.total_count} links)",
                        current_bytes=b.done_count,
                        total_bytes=b.total_count,
                    ))
        return items

    def _prune_completed_tasks(self, max_keep: int = 200):
        """Bounds RAM growth by pruning finished task entries beyond max_keep."""
        finished = [tid for tid, t in self.tasks.items() if t.status in ("Done", "Failed", "Cancelled")]
        excess = len(finished) - max_keep
        if excess > 0:
            for tid in finished[:excess]:
                self.tasks.pop(tid, None)

    async def _wait_for_active_chat_batch(self, chat_id: int, current_batch_id: str = None, cancel_event: asyncio.Event = None):
        """
        Delays delivery of single tasks if an album batch with >10 items is currently releasing chunks
        in this chat to prevent chunk interleaving. If an album has <=10 items, it delivers as a single
        atomic media group so no delay is ever applied.
        """
        active_batch_id = self._active_chat_batches.get(chat_id)
        if not active_batch_id or active_batch_id == current_batch_id:
            return

        active_batch = self.batches.get(active_batch_id)
        # If album has <= 10 items, it delivers as a single atomic media group - zero interleaving possible
        if active_batch and active_batch.total_count <= 10:
            return

        # While album is merely downloading, do not block single tasks from delivering
        if active_batch and not getattr(active_batch, "is_delivering", False):
            return

        logger.info(f"Chat {chat_id} has multi-chunk album batch {active_batch_id} currently delivering. Delaying delivery briefly to prevent interleaving.")
        wait_start = time.time()
        while self._active_chat_batches.get(chat_id) == active_batch_id and active_batch and getattr(active_batch, "is_delivering", False):
            # Short buffer: max 12 seconds instead of 300s
            if (cancel_event and cancel_event.is_set()) or (time.time() - wait_start > 12.0):
                break
            await asyncio.sleep(1.5)

    def get_user_active_count(self, user_id: int) -> int:
        return self._user_task_counts.get(user_id, 0)

    def register_batch(
        self,
        batch_id: str,
        chat_id: int,
        user_id: int,
        total_count: int,
        is_album: bool = False,
        status_msg_id: int = 0,
        user_msg_id: int = 0
    ) -> BatchInfo:
        batch = BatchInfo(
            batch_id=batch_id,
            chat_id=chat_id,
            user_id=user_id,
            total_count=total_count,
            is_album=is_album,
            status_msg_id=status_msg_id,
            user_msg_id=user_msg_id
        )
        self.batches[batch_id] = batch
        return batch

    def cancel_batch(self, batch_id: str) -> bool:
        batch = self.batches.get(batch_id)
        if batch and not batch.cancel_event.is_set():
            batch.cancel_event.set()
            for t_id in batch.task_ids:
                self.cancel_task(t_id)
            logger.info(f"Batch {batch_id} marked as cancelled.")
            return True
        return False

    async def enqueue_task(self, task: DownloadTask):
        self.tasks[task.id] = task
        self._user_task_counts[task.user_id] = self._user_task_counts.get(task.user_id, 0) + 1
        
        batch = self.batches.get(task.batch_id)
        if batch:
            batch.task_ids.append(task.id)

        await self.queue.put(task)
        logger.info(f"Task {task.id} enqueued for user {task.user_id}")

    async def _prompt_zip_choice(self, client, task: DownloadTask, filename: str, count: int) -> str:
        """Prompts user with inline buttons when a ZIP contains > 50 images."""
        fut = asyncio.get_running_loop().create_future()
        self.decision_futures[task.id] = fut

        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(f"🖼️ Images Only ({count})", callback_data=f"zipchoice:{task.id}:images"),
                InlineKeyboardButton("📦 ZIP File Only", callback_data=f"zipchoice:{task.id}:zip")
            ],
            [
                InlineKeyboardButton("✨ Send Both (ZIP + Images)", callback_data=f"zipchoice:{task.id}:both")
            ]
        ])

        try:
            await wait_for_chat_flood_cooldown(task.chat_id, min_gap=0.5)
            prompt_msg = await client.send_message(
                chat_id=task.chat_id,
                text=(
                    f"<blockquote>"
                    f"╭─ 📦 <b>BUTCHER ARCHIVE INSPECTOR</b>\n"
                    f"├─ 📁 <code>{html.escape(filename)}</code>\n"
                    f"├─ 🖼️ <b>Detected:</b> {count} images\n"
                    f"╰─ ⏱ <i>Select delivery format (60s auto-select):</i>"
                    f"</blockquote>"
                ),
                reply_markup=keyboard
            )
        except Exception as e:
            logger.warning(f"Failed to send zip choice prompt: {e}")
            self.decision_futures.pop(task.id, None)
            return "both"

        choice = "both"
        try:
            choice = await asyncio.wait_for(fut, timeout=60.0)
        except asyncio.TimeoutError:
            try:
                await wait_for_chat_flood_cooldown(task.chat_id, min_gap=0.35)
                await prompt_msg.edit_text(
                    f"⏰ <b>Timeout (60s):</b> Auto-selected <b>Both (ZIP + Images)</b> for <code>{html.escape(filename)}</code>."
                )
            except Exception:
                pass
        finally:
            self.decision_futures.pop(task.id, None)

        return choice

    def cancel_task(self, task_id: str) -> bool:
        task = self.tasks.get(task_id)
        if task and task.status not in ("Done", "Failed", "Cancelled"):
            task.status = "Cancelled"
            task.cancel_event.set()
            fut = self.decision_futures.pop(task_id, None)
            if fut and not fut.done():
                fut.cancel()
            logger.info(f"Task {task_id} marked as cancelled.")
            return True
        return False

    def cancel_all_for_user(self, user_id: int) -> int:
        cancelled_count = 0
        for task in self.tasks.values():
            if task.user_id == user_id and task.status not in ("Done", "Failed", "Cancelled"):
                task.status = "Cancelled"
                task.cancel_event.set()
                fut = self.decision_futures.pop(task.id, None)
                if fut and not fut.done():
                    fut.cancel()
                cancelled_count += 1
        for batch in self.batches.values():
            if batch.user_id == user_id and not batch.cancel_event.is_set():
                batch.cancel_event.set()
                cancelled_count += 1
        return cancelled_count

    async def start_workers(self, client, num_workers: int = MAX_CONCURRENT_TASKS):
        for i in range(num_workers):
            worker = asyncio.create_task(self._worker_loop(client, i + 1))
            self._workers.append(worker)
        logger.info(f"Started {num_workers} background queue workers.")

    async def _worker_loop(self, client, worker_id: int):
        while True:
            task: DownloadTask = await self.queue.get()
            try:
                if task.cancel_event.is_set():
                    task.status = "Cancelled"
                    await self._handle_task_completion(client, task, "Cancelled")
                    continue

                async with self.semaphore:
                    await self._process_task(client, task)

            except Exception as e:
                logger.error(f"Worker {worker_id} unhandled exception on task {task.id}: {e}", exc_info=True)
            finally:
                self.queue.task_done()

    async def _process_task(self, client, task: DownloadTask):
        task_dir = DOWNLOAD_DIR / task.id
        task_dir.mkdir(parents=True, exist_ok=True)
        downloaded_file = None
        user_settings = await get_user_settings(task.user_id)
        batch = self.batches.get(task.batch_id)
        is_album_mode = bool(batch and batch.is_album)

        try:
            # Step 1: Extraction
            task.status = "Extracting"
            await update_status_message(
                client=client,
                chat_id=task.chat_id,
                message_id=task.status_msg_id,
                task_id=task.id,
                action="🔍 Resolving media stream...",
                file_name=task.url.split("/")[-1] or "Media Stream",
                is_album=is_album_mode,
                force=True
            )

            clean_url, archive_password = _split_url_and_password(task.url)
            if archive_password:
                task.archive_password = archive_password

            # URL Duplicate Cache check (single non-audio video URLs)
            cache_key = ""
            if not task.audio_only and not archive_password and not is_album_mode:
                try:
                    from bot.handlers.message_parser import get_canonical_url_key
                    cache_key = get_canonical_url_key(clean_url)
                    cached = await get_cached_media(cache_key)
                    if cached and cached.get("file_id") and cached.get("media_type") == "video":
                        try:
                            cap = user_settings.get("custom_caption") or f"🎬 <code>{html.escape(cached['title'] or 'Cached Video')}</code>"
                            await wait_for_chat_flood_cooldown(task.chat_id, min_gap=0.8)
                            await client.send_video(
                                chat_id=task.chat_id,
                                video=cached["file_id"],
                                caption=cap,
                                supports_streaming=True,
                            )
                            logger.info(f"Served cached Telegram file_id instantly for {cache_key}")
                            task.status = "Done"
                            await self._handle_task_completion(client, task, "Done")
                            return
                        except Exception as cache_err:
                            logger.debug(f"Cached file_id rejected for {cache_key} ({cache_err}); re-downloading.")
                            await delete_cached_media(cache_key)
                except Exception as ce:
                    logger.debug(f"URL cache lookup skipped: {ce}")

            # Dedicated /mp3 Audio Extraction Mode
            if task.audio_only:
                task.status = "Downloading Audio"
                start_dl_time = time.time()

                async def audio_dl_progress(current, total):
                    if task.cancel_event.is_set():
                        raise asyncio.CancelledError()
                    elapsed = max(0.01, time.time() - start_dl_time)
                    task.current_bytes = current
                    task.total_bytes = total
                    task.speed_bps = current / elapsed if current > 0 else 0.0
                    await update_status_message(
                        client=client,
                        chat_id=task.chat_id,
                        message_id=task.status_msg_id,
                        task_id=task.id,
                        action="🎵 Extracting & converting MP3 audio...",
                        current=current,
                        total=total,
                        start_time=start_dl_time,
                        file_name=clean_url.split("/")[-1][:30] or "Audio Track",
                        is_album=False,
                    )

                mp3_path, audio_meta = await download_audio_mp3(
                    url=clean_url,
                    target_dir=task_dir / "audio",
                    progress_callback=audio_dl_progress,
                    cancel_event=task.cancel_event,
                )
                task.status = "Uploading Audio"
                cap = user_settings.get("custom_caption") or f"🎵 <code>{html.escape(mp3_path.name)}</code>"
                await upload_audio_file(
                    client=client,
                    chat_id=task.chat_id,
                    file_path=mp3_path,
                    caption=cap,
                    title=audio_meta.get("title", ""),
                    performer=audio_meta.get("performer", ""),
                    duration=audio_meta.get("duration", 0),
                    custom_thumb=user_settings.get("custom_thumb"),
                )
                task.status = "Done"
                await self._handle_task_completion(client, task, "Done")
                return

            try:
                async with get_host_semaphore(clean_url):
                    media_info = await asyncio.wait_for(extract_media_link(clean_url), timeout=60.0)
            except asyncio.TimeoutError:
                raise RuntimeError("Extraction timed out after 60s (host unresponsive).")

            if not media_info or not media_info.get("url"):
                raise RuntimeError("No downloadable video or media stream could be extracted from page.")

            if task.cancel_event.is_set():
                raise asyncio.CancelledError()

            stream_url = media_info["url"]
            stream_type = media_info.get("type", "direct")
            title = resolve_clean_title(media_info, clean_url)
            task.file_name = title
            headers = media_info.get("headers", {})

            # Step 2: Download
            task.status = "Downloading"
            target_path = task_dir / title
            start_dl_time = time.time()

            async def dl_progress(current, total):
                if task.cancel_event.is_set():
                    raise asyncio.CancelledError()
                elapsed = max(0.01, time.time() - start_dl_time)
                task.current_bytes = current
                task.total_bytes = total
                task.speed_bps = current / elapsed if current > 0 else 0.0
                action_text = "📥 Downloading video for album..." if is_album_mode else "📥 Downloading media stream..."
                await update_status_message(
                    client=client,
                    chat_id=task.chat_id,
                    message_id=task.status_msg_id,
                    task_id=task.id,
                    action=action_text,
                    current=current,
                    total=total,
                    start_time=start_dl_time,
                    file_name=title,
                    is_album=is_album_mode
                )

            if stream_type == "gallery":
                gallery_res = await download_gallery_dl(
                    url=stream_url,
                    target_dir=task_dir / "gallery",
                    progress_callback=dl_progress,
                    cancel_event=task.cancel_event
                )
                if not gallery_res.get("success"):
                    raise RuntimeError("Gallery download completed with no media files.")

                await self._wait_for_active_chat_batch(task.chat_id, task.batch_id, task.cancel_event)
                task.status = "Uploading Gallery"
                if gallery_res["images"]:
                    await upload_photo_albums(client, task.chat_id, gallery_res["images"])
                for vid in gallery_res["videos"]:
                    if task.cancel_event.is_set():
                        raise asyncio.CancelledError()
                    await upload_file(
                        client=client,
                        chat_id=task.chat_id,
                        file_path=vid,
                        caption=f"🎬 <code>{html.escape(vid.name)}</code>",
                        custom_thumb=user_settings.get("custom_thumb")
                    )
                for other_f in gallery_res["others"]:
                    if task.cancel_event.is_set():
                        raise asyncio.CancelledError()
                    await upload_file(
                        client=client,
                        chat_id=task.chat_id,
                        file_path=other_f,
                        caption=f"📎 <code>{html.escape(other_f.name)}</code>",
                        as_document=True
                    )
                task.status = "Done"
                await self._handle_task_completion(client, task, "Done")
                return
            elif stream_type == "ytdlp":
                downloaded_file = await download_ytdlp_media(
                    url=stream_url,
                    target_path=target_path.with_suffix(".mp4"),
                    headers=headers,
                    progress_callback=dl_progress,
                    cancel_event=task.cancel_event
                )
            elif stream_type == "m3u8":
                downloaded_file = await download_m3u8_stream(
                    m3u8_url=stream_url,
                    target_path=target_path.with_suffix(".mp4"),
                    headers=headers,
                    progress_callback=dl_progress,
                    cancel_event=task.cancel_event
                )
            else:
                downloaded_file = await download_direct_stream(
                    url=stream_url,
                    target_path=target_path,
                    headers=headers,
                    progress_callback=dl_progress,
                    cancel_event=task.cancel_event
                )

            if task.cancel_event.is_set():
                raise asyncio.CancelledError()

            # Step 3: Handle Archive files (.zip, .rar, .7z, split & password archives)
            if user_settings.get("auto_extract_zip", True) and is_archive_file(downloaded_file):
                task.status = "Extracting Archive"
                await update_status_message(
                    client=client,
                    chat_id=task.chat_id,
                    message_id=task.status_msg_id,
                    task_id=task.id,
                    action="📦 Extracting media from archive...",
                    force=True
                )

                archive_result = await async_extract_archive(
                    downloaded_file, task.id, password=task.archive_password
                )

                if archive_result["is_encrypted"]:
                    await wait_for_chat_flood_cooldown(task.chat_id, min_gap=0.5)
                    await client.send_message(
                        chat_id=task.chat_id,
                        text=f"⚠️ <b>Note:</b> <code>{html.escape(downloaded_file.name)}</code> is password-protected. Uploading as raw archive document (Tip: append <code>::password</code> to link to auto-extract)."
                    )
                    await async_remove_path(archive_result["extract_path"])
                elif archive_result["success"] and (archive_result["videos"] or archive_result["images"]):
                    img_count = len(archive_result["images"])
                    choice = "images"  # default for <= 50 images

                    if img_count > 50:
                        choice = await self._prompt_zip_choice(
                            client, task, downloaded_file.name, img_count
                        )

                    await self._wait_for_active_chat_batch(task.chat_id, task.batch_id, task.cancel_event)
                    task.status = "Uploading Media"

                    try:
                        # 1. Send raw Archive file if user chose 'zip' or 'both'
                        if choice in ("zip", "both"):
                            await upload_file(
                                client=client,
                                chat_id=task.chat_id,
                                file_path=downloaded_file,
                                caption=f"📦 <code>{html.escape(downloaded_file.name)}</code>",
                                as_document=True
                            )

                        # 2. Send Extracted Images as Albums if user chose 'images' or 'both'
                        if choice in ("images", "both") and archive_result["images"]:
                            await upload_photo_albums(client, task.chat_id, archive_result["images"])

                        # 3. Always send any videos found in archive
                        for vid in archive_result["videos"]:
                            if task.cancel_event.is_set():
                                raise asyncio.CancelledError()
                            await upload_file(
                                client=client,
                                chat_id=task.chat_id,
                                file_path=vid,
                                caption=f"🎥 <code>{html.escape(vid.name)}</code>",
                                custom_thumb=user_settings.get("custom_thumb")
                            )
                    finally:
                        await async_remove_path(archive_result["extract_path"])

                    task.status = "Done"
                    await self._handle_task_completion(client, task, "Done")
                    return
                else:
                    await async_remove_path(archive_result["extract_path"])

            # Step 4: Video Splitting Check (1.95 GiB standard / 3.90 GiB with Premium Hybrid User session)
            if not downloaded_file.exists():
                raise FileNotFoundError(f"Downloaded media file not found: {downloaded_file.name}")

            dump_channel = await get_dump_channel()
            split_limit = TelegramManager.get_effective_split_limit(task.chat_id, dump_channel)
            parts_to_upload = [downloaded_file]
            if downloaded_file.stat().st_size > split_limit:
                limit_gb = split_limit / (1024 ** 3)
                task.status = "Splitting"
                await update_status_message(
                    client=client,
                    chat_id=task.chat_id,
                    message_id=task.status_msg_id,
                    task_id=task.id,
                    action=f"✂ File > {limit_gb:.2f}GB. Splitting into parts...",
                    force=True
                )
                parts_to_upload = await split_video_file(downloaded_file, split_limit)
                # Free disk space immediately by removing original oversized file if split succeeded
                if len(parts_to_upload) > 1 and downloaded_file not in parts_to_upload:
                    try:
                        downloaded_file.unlink(missing_ok=True)
                        logger.info(f"Unlinked original oversized file {downloaded_file.name} to free disk space.")
                    except Exception as e:
                        logger.debug(f"Could not unlink original file {downloaded_file}: {e}")

            batch = self.batches.get(task.batch_id)
            if batch and batch.is_album:
                task.status = "Ready for Album"
                file_size = downloaded_file.stat().st_size if downloaded_file.exists() else 0
                file_name = downloaded_file.name
                caption = user_settings.get("custom_caption") or f"🎬 <code>{html.escape(file_name)}</code>"
                album_dir = DOWNLOAD_DIR / f"album_{batch.batch_id}"
                album_dir.mkdir(parents=True, exist_ok=True)
                for part in parts_to_upload:
                    dest_path = album_dir / part.name
                    if dest_path.exists():
                        dest_path = album_dir / f"{task.id[:6]}_{part.name}"
                    if part.exists():
                        await asyncio.to_thread(shutil.move, str(part), str(dest_path))
                        batch.album_ready_items.append((dest_path, caption, task.status_msg_id))
                await update_status_message(
                    client=client,
                    chat_id=task.chat_id,
                    message_id=task.status_msg_id,
                    task_id=task.id,
                    action="✅ Download Complete! ⏳ Bundling into Video Album...",
                    current=file_size,
                    total=file_size,
                    file_name=file_name,
                    is_album=True,
                    force=True
                )
                await self._handle_task_completion(client, task, "Done")
                return

            # Step 5: Uploading
            await self._wait_for_active_chat_batch(task.chat_id, task.batch_id, task.cancel_event)
            task.status = "Uploading"
            for part in parts_to_upload:
                if task.cancel_event.is_set():
                    raise asyncio.CancelledError()

                part_size = part.stat().st_size
                start_up_time = time.time()

                async def up_progress(current, total):
                    if task.cancel_event.is_set():
                        raise asyncio.CancelledError()
                    elapsed = max(0.01, time.time() - start_up_time)
                    task.file_name = part.name
                    task.current_bytes = current
                    task.total_bytes = total or part_size
                    task.speed_bps = current / elapsed if current > 0 else 0.0
                    await update_status_message(
                        client=client,
                        chat_id=task.chat_id,
                        message_id=task.status_msg_id,
                        task_id=task.id,
                        action="📤 Uploading Video Player to Telegram...",
                        current=current,
                        total=total or part_size,
                        start_time=start_up_time,
                        file_name=part.name,
                        is_album=False
                    )

                caption = user_settings.get("custom_caption") or f"🎬 <code>{html.escape(part.name)}</code>"
                if (
                    part_size > MAX_SPLIT_SIZE_BYTES
                    and dump_channel
                    and TelegramManager.is_premium_user
                    and task.chat_id > 0
                ):
                    # Upload 2GB-4GB file via Premium User session to Dump Channel, then relay to private chat
                    dumped = await upload_single_to_dump(
                        client=client,
                        dump_chat_id=dump_channel,
                        file_path=part,
                        caption=caption,
                        custom_thumb=user_settings.get("custom_thumb"),
                        progress_callback=up_progress
                    )
                    await deliver_dumped_album(
                        client=client,
                        target_chat_id=task.chat_id,
                        dump_chat_id=dump_channel,
                        dumped_items=[dumped]
                    )
                else:
                    sent = await upload_file(
                        client=client,
                        chat_id=task.chat_id,
                        file_path=part,
                        caption=caption,
                        custom_thumb=user_settings.get("custom_thumb"),
                        progress_callback=up_progress
                    )
                    if cache_key and len(parts_to_upload) == 1 and sent is not None:
                        fid = (
                            getattr(getattr(sent, "video", None), "file_id", None)
                            or getattr(getattr(sent, "document", None), "file_id", None)
                        )
                        if fid and getattr(sent, "video", None):
                            try:
                                await save_cached_media(cache_key, fid, part.name, "video")
                            except Exception:
                                pass

            task.status = "Done"
            await self._handle_task_completion(client, task, "Done")

        except asyncio.CancelledError:
            task.status = "Cancelled"
            await self._handle_task_completion(client, task, "Cancelled")

        except Exception as e:
            logger.error(f"Task {task.id} failed: {e}")
            task.status = "Failed"
            task.error_msg = str(e)
            await self._handle_task_completion(client, task, "Failed")

        finally:
            await async_remove_path(task_dir)

    async def _handle_task_completion(self, client, task: DownloadTask, outcome: str):
        # Decrement user task count
        curr = self._user_task_counts.get(task.user_id, 1)
        self._user_task_counts[task.user_id] = max(0, curr - 1)

        batch = self.batches.get(task.batch_id)

        # Update individual task status message: Delete upon success so chat stays clean
        if task.status_msg_id:
            if outcome == "Done":
                if not (batch and batch.is_album):
                    await safe_delete_messages(client, task.chat_id, task.status_msg_id)
                else:
                    clear_message_tracking(task.chat_id, task.status_msg_id)
            else:
                clear_message_tracking(task.chat_id, task.status_msg_id)
                msg_html = (
                    f"<blockquote>🚫 <b>Task Cancelled</b>\n🔗 <code>{html.escape(task.url)}</code></blockquote>"
                    if outcome == "Cancelled"
                    else f"<blockquote>❌ <b>Task Failed</b>\n🔗 <code>{html.escape(task.url)}</code>\n<b>Reason:</b> <code>{html.escape(str(task.error_msg))}</code></blockquote>"
                )
                for attempt in range(3):
                    try:
                        await wait_for_chat_flood_cooldown(task.chat_id, min_gap=0.35)
                        await client.edit_message_text(
                            chat_id=task.chat_id,
                            message_id=task.status_msg_id,
                            text=msg_html
                        )
                        break  # Success
                    except (FloodWait, FloodPremiumWait) as fw:
                        raw_wait = float(getattr(fw, "value", 5) or 5)
                        total_wait = register_chat_flood_wait(task.chat_id, raw_wait)
                        logger.warning(f"FloodWait updating task status ({task.id}): cooling down {total_wait:.1f}s")
                    except (MessageNotModified, Exception) as e:
                        logger.debug(f"Could not update final task status for {task.id}: {e}")
                        break

        # Batch progress check
        if not batch:
            self._prune_completed_tasks()
            return

        if outcome == "Done":
            batch.done_count += 1
        elif outcome == "Cancelled":
            batch.cancelled_count += 1
        else:
            batch.failed_count += 1
            batch.failed_urls.append((task.url, task.error_msg))

        # Check if entire batch is complete
        total_processed = batch.done_count + batch.failed_count + batch.cancelled_count
        if total_processed >= batch.total_count:
            if batch.is_album and batch.album_ready_items:
                user_settings = await get_user_settings(batch.user_id)
                album_videos = [(item[0], item[1]) for item in batch.album_ready_items]
                try:
                    await upload_video_albums(
                        client=client,
                        chat_id=batch.chat_id,
                        video_items=album_videos,
                        custom_thumb=user_settings.get("custom_thumb")
                    )
                except Exception as e:
                    logger.error(f"Failed to upload album batch {batch.batch_id}: {e}")
                finally:
                    # Clean up album status messages and folder
                    for _, _, s_id in batch.album_ready_items:
                        if s_id:
                            await safe_delete_messages(client, batch.chat_id, s_id)
                    album_dir = DOWNLOAD_DIR / f"album_{batch.batch_id}"
                    await async_remove_path(album_dir)
                    batch.album_ready_items.clear()

            # Auto-delete source link message for single/batch downloads upon 100% success
            if not batch.is_album:
                if batch.done_count > 0 and batch.failed_count == 0 and batch.cancelled_count == 0 and batch.user_msg_id:
                    try:
                        u_set = await get_user_settings(batch.user_id)
                        if u_set.get("auto_delete_link", True):
                            await safe_delete_messages(client, batch.chat_id, batch.user_msg_id)
                            batch.user_msg_id = 0
                    except Exception as de:
                        logger.debug(f"Could not delete user source message: {de}")

            await self._send_batch_summary(client, batch)
        self._prune_completed_tasks()

    async def process_album_pipeline(self, client, batch: BatchInfo, urls: list[str], status_msg_id: int):
        """
        Executes an album job using Double-Buffered Pipelining (Producer-Consumer):
        - Chunks links into packs of up to 10 (Telegram max media group).
        - Chunk N downloads while Chunk N-1 uploads concurrently, doubling throughput.
        - Wipes uploaded video files immediately after upload to conserve disk.
        - Dynamic disk guard: pauses next download if disk space < 5GB until upload clears.
        - Single unified dashboard message with throttled updates.
        - Safe pagination of completion summary.
        """
        batch.status_msg_id = status_msg_id
        total_files = len(urls)
        # Option A: Smart mathematically balanced album chunks (no orphan 1-file chunk)
        chunks = split_into_album_chunks(urls, max_size=10, min_size=2)
        total_albums = len(chunks)
        user_settings = await get_user_settings(batch.user_id)
        # Option B: Check if high-speed Dump Channel relay is configured
        dump_channel = await get_dump_channel()

        # Track user task load and register batch for /status snapshot visibility
        curr_load = self._user_task_counts.get(batch.user_id, 0)
        self._user_task_counts[batch.user_id] = curr_load + total_files
        self._chat_active_album_batches.setdefault(batch.chat_id, {})[batch.batch_id] = batch
        # Note: Do not reserve chat during download phase. Multi-chunk (>10 links) albums only reserve
        # briefly during chunk delivery so downloads never block single tasks or other batches.

        completed_files = 0
        uploaded_albums = 0
        current_dl_info = None
        current_up_info = None

        async def refresh_dashboard(force: bool = False):
            try:
                await update_album_pipeline_dashboard(
                    client=client,
                    chat_id=batch.chat_id,
                    message_id=status_msg_id,
                    batch_id=batch.batch_id,
                    total_files=total_files,
                    completed_files=completed_files,
                    total_albums=total_albums,
                    uploaded_albums=uploaded_albums,
                    current_dl=current_dl_info,
                    current_up=current_up_info,
                    force=force
                )
            except Exception as e:
                logger.debug(f"Failed to refresh album dashboard: {e}")

        current_upload_task = None
        prev_chunk_dir = None

        try:
            for chunk_idx, chunk_urls in enumerate(chunks):
                if batch.cancel_event.is_set():
                    logger.info(f"Album pipeline {batch.batch_id} cancelled.")
                    break

                # 1. Dynamic Disk Guard: If free disk < 5GB and an upload is active, wait for it
                if get_free_disk_gb() < 5.0 and current_upload_task and not current_upload_task.done():
                    logger.info("Free disk < 5GB. Pausing next chunk download until current upload clears disk.")
                    await current_upload_task
                    if prev_chunk_dir:
                        await async_remove_path(prev_chunk_dir)
                        prev_chunk_dir = None

                # 2. Download Chunk chunk_idx (with controlled concurrency)
                chunk_dir = DOWNLOAD_DIR / f"album_{batch.batch_id}_chunk_{chunk_idx}"
                chunk_dir.mkdir(parents=True, exist_ok=True)
                downloaded_items = []
                active_dls = {}
                active_ups = {}
                batch._live_active_dls = active_dls
                dl_semaphore = asyncio.Semaphore(ALBUM_CONCURRENT_DOWNLOADS)
                dl_lock = asyncio.Lock()

                async def process_item(item_idx: int, url: str):
                    nonlocal completed_files, current_dl_info
                    if batch.cancel_event.is_set():
                        return

                    album_parts = []
                    try:
                        async with dl_semaphore:
                            if batch.cancel_event.is_set():
                                return

                            # Minimal micro-stagger (0.05s) just to prevent exact millisecond socket collisions
                            stagger = 0.05 * (item_idx % ALBUM_CONCURRENT_DOWNLOADS)
                            if stagger > 0:
                                await asyncio.sleep(stagger)
                                if batch.cancel_event.is_set():
                                    return

                            async with dl_lock:
                                active_dls[item_idx] = {
                                    "file_name": "Resolving stream...",
                                    "current": 0,
                                    "total": 0,
                                    "speed_str": "N/A",
                                    "eta_str": "00:00",
                                    "item_num": item_idx + 1,
                                    "chunk_total": len(chunk_urls)
                                }
                                current_dl_info = {
                                    "active_list": list(active_dls.values()),
                                    "completed_in_pack": len(downloaded_items),
                                    "chunk_total": len(chunk_urls)
                                }
                            await refresh_dashboard(force=True)

                            # Fast-Fail 45s extraction timeout guarded by per-host concurrency limiter
                            try:
                                async with get_host_semaphore(url):
                                    media_info = await asyncio.wait_for(extract_media_link(url), timeout=45.0)
                            except asyncio.TimeoutError:
                                raise RuntimeError("Extraction timed out after 45s (host unresponsive).")

                            if not media_info or not media_info.get("url"):
                                raise RuntimeError("Could not resolve video stream from page.")

                            if batch.cancel_event.is_set():
                                raise asyncio.CancelledError()

                            stream_url = media_info["url"]
                            stream_type = media_info.get("type", "direct")
                            title = resolve_clean_title(media_info, url)
                            headers = media_info.get("headers", {})
                            target_path = chunk_dir / f"{item_idx + 1:02d}_{title}"
                            start_dl_time = time.time()

                            async def dl_progress(current, total):
                                if batch.cancel_event.is_set():
                                    raise asyncio.CancelledError()
                                nonlocal current_dl_info
                                now = time.time()
                                elapsed = now - start_dl_time
                                sp_str = "N/A"
                                et_str = "00:00"
                                if elapsed > 0 and current > 0:
                                    sp = current / elapsed
                                    sp_str = f"{format_size(int(sp))}/s"
                                    if total > current:
                                        et_str = format_time((total - current) / sp)
                                async with dl_lock:
                                    active_dls[item_idx] = {
                                        "file_name": title,
                                        "current": current,
                                        "total": total,
                                        "speed_str": sp_str,
                                        "eta_str": et_str,
                                        "item_num": item_idx + 1,
                                        "chunk_total": len(chunk_urls)
                                    }
                                    current_dl_info = {
                                        "active_list": list(active_dls.values()),
                                        "completed_in_pack": len(downloaded_items),
                                        "chunk_total": len(chunk_urls)
                                    }
                                await refresh_dashboard()

                            if stream_type == "ytdlp":
                                dl_file = await download_ytdlp_media(
                                    url=stream_url,
                                    target_path=target_path.with_suffix(".mp4"),
                                    headers=headers,
                                    progress_callback=dl_progress,
                                    cancel_event=batch.cancel_event
                                )
                            elif stream_type == "m3u8":
                                dl_file = await download_m3u8_stream(
                                    m3u8_url=stream_url,
                                    target_path=target_path.with_suffix(".mp4"),
                                    headers=headers,
                                    progress_callback=dl_progress,
                                    cancel_event=batch.cancel_event
                                )
                            else:
                                dl_file = await download_direct_stream(
                                    url=stream_url,
                                    target_path=target_path,
                                    headers=headers,
                                    progress_callback=dl_progress,
                                    cancel_event=batch.cancel_event
                                )

                            # Ensure album items exceeding effective Telegram limit are split safely
                            album_split_limit = TelegramManager.get_effective_split_limit(batch.chat_id, dump_channel)
                            album_parts = [dl_file]
                            if dl_file.exists() and dl_file.stat().st_size > album_split_limit:
                                logger.info(f"Album item {dl_file.name} exceeds {album_split_limit} bytes. Splitting...")
                                split_parts = await split_video_file(dl_file, album_split_limit)
                                if len(split_parts) > 1 and dl_file not in split_parts:
                                    dl_file.unlink(missing_ok=True)
                                album_parts = split_parts

                            async with dl_lock:
                                active_dls.pop(item_idx, None)
                                current_dl_info = {
                                    "active_list": list(active_dls.values()),
                                    "completed_in_pack": len(downloaded_items),
                                    "chunk_total": len(chunk_urls)
                                }
                            await refresh_dashboard(force=True)

                        # --- dl_semaphore is released here! Next download begins immediately ---

                        chunk_start = sum(len(c) for c in chunks[:chunk_idx])
                        global_idx = chunk_start + item_idx + 1

                        for part_idx, sub_part in enumerate(album_parts, 1):
                            if len(album_parts) > 1:
                                badge = f"[{global_idx:02d}/{total_files:02d} Part {part_idx}/{len(album_parts)}]"
                            else:
                                badge = f"[{global_idx:02d}/{total_files:02d}]"

                            custom_cap = user_settings.get("custom_caption")
                            if custom_cap:
                                part_caption = f"🎬 <code>{html.escape(badge)}</code> {custom_cap}"
                            else:
                                part_caption = f"🎬 <code>{html.escape(badge)}</code> <code>{html.escape(sub_part.name)}</code>"

                            # Option B (Dump Relay Mode): Upload immediately and clear local disk
                            if dump_channel:
                                try:
                                    start_up_time = time.time()
                                    async def dump_progress(curr, tot):
                                        if batch.cancel_event.is_set():
                                            raise asyncio.CancelledError()
                                        nonlocal current_up_info
                                        now = time.time()
                                        elapsed = now - start_up_time
                                        sp_str = "N/A"
                                        if elapsed > 0 and curr > 0:
                                            sp = curr / elapsed
                                            sp_str = f"{format_size(int(sp))}/s"
                                        up_entry = {
                                            "file_name": sub_part.name,
                                            "current": curr,
                                            "total": tot,
                                            "speed_str": sp_str,
                                            "album_num": chunk_idx + 1,
                                            "count": len(chunk_urls),
                                            "status": f"Relaying to Dump [{global_idx}/{total_files}]"
                                        }
                                        active_ups[sub_part.name] = up_entry
                                        current_up_info = next(iter(active_ups.values()), up_entry)
                                        await refresh_dashboard()

                                    dump_info = await upload_single_to_dump(
                                        client=client,
                                        dump_chat_id=dump_channel,
                                        file_path=sub_part,
                                        caption=part_caption,
                                        custom_thumb=user_settings.get("custom_thumb"),
                                        progress_callback=dump_progress
                                    )
                                    async with dl_lock:
                                        downloaded_items.append((dump_info, part_caption, item_idx, url))
                                except Exception as dump_err:
                                    logger.warning(f"Dump relay failed for {sub_part.name} ({dump_err}), keeping local file...")
                                    async with dl_lock:
                                        downloaded_items.append((sub_part, part_caption, item_idx, url))
                                finally:
                                    active_ups.pop(sub_part.name, None)
                                    current_up_info = next(iter(active_ups.values()), None)
                            else:
                                # Option A: Keep local file for double-buffered album batching
                                async with dl_lock:
                                    downloaded_items.append((sub_part, part_caption, item_idx, url))

                    except asyncio.CancelledError:
                        batch.cancelled_count += 1
                    except Exception as e:
                        logger.error(f"Failed to process {url} in album batch: {e}")
                        batch.failed_count += 1
                        batch.failed_urls.append((url, str(e)))
                    finally:
                        async with dl_lock:
                            active_dls.pop(item_idx, None)
                            completed_files += 1
                            current_dl_info = {
                                "active_list": list(active_dls.values()),
                                "completed_in_pack": len(downloaded_items),
                                "chunk_total": len(chunk_urls)
                            }
                        await refresh_dashboard(force=True)

                await asyncio.gather(*(process_item(i, u) for i, u in enumerate(chunk_urls)))

                current_dl_info = None
                await refresh_dashboard(force=True)

                if batch.cancel_event.is_set():
                    break

                # Sort downloaded items back to exact natural sequence order
                downloaded_items.sort(key=lambda x: x[2])
                chunk_ready_items = [(f, cap, src_url) for f, cap, _, src_url in downloaded_items]

                # 3. If previous upload is still running, wait for it before launching next upload
                if current_upload_task:
                    await current_upload_task
                    if prev_chunk_dir:
                        await async_remove_path(prev_chunk_dir)
                        prev_chunk_dir = None

                # 4. Launch concurrent upload of this chunk (pipelined)
                if chunk_ready_items:
                    async def run_chunk_upload(items, alb_idx, c_dir):
                        nonlocal current_up_info, uploaded_albums
                        # For multi-chunk albums (>10 links), briefly mark delivery in progress so single tasks wait a moment
                        if total_files > 10:
                            self._active_chat_batches[batch.chat_id] = batch.batch_id
                            batch.is_delivering = True

                        current_up_info = {
                            "album_num": alb_idx + 1,
                            "count": len(items),
                            "status": "Transmitting video album to Telegram..."
                        }
                        await refresh_dashboard(force=True)
                        chunk_unique_urls = list(dict.fromkeys(item[2] for item in items))
                        try:
                            # Partition items: Option B (server dumped dicts) and Option A (local Path files)
                            dumped_list = [item[0] for item in items if isinstance(item[0], dict)]
                            local_files = [(item[0], item[1]) for item in items if isinstance(item[0], Path) and item[0].exists()]

                            if dump_channel and dumped_list:
                                await deliver_dumped_album(
                                    client=client,
                                    target_chat_id=batch.chat_id,
                                    dump_chat_id=dump_channel,
                                    dumped_items=dumped_list
                                )

                            if local_files:
                                await upload_video_albums(
                                    client=client,
                                    chat_id=batch.chat_id,
                                    video_items=local_files,
                                    custom_thumb=user_settings.get("custom_thumb"),
                                    chunk_size=10
                                )

                            uploaded_albums += 1
                            batch.done_count += len(chunk_unique_urls)
                        except Exception as ex:
                            logger.error(f"Error uploading video album {alb_idx + 1}: {ex}")
                            batch.failed_count += len(chunk_unique_urls)
                            for u_fail in chunk_unique_urls:
                                batch.failed_urls.append((u_fail, f"Upload failed: {ex}"))
                        finally:
                            if total_files > 10:
                                batch.is_delivering = False
                            current_up_info = None
                            await async_remove_path(c_dir)
                            await refresh_dashboard(force=True)

                    prev_chunk_dir = chunk_dir
                    current_upload_task = asyncio.create_task(
                        run_chunk_upload(chunk_ready_items, chunk_idx, chunk_dir)
                    )
                else:
                    await async_remove_path(chunk_dir)

            # Wait for final upload to complete
            if current_upload_task:
                await current_upload_task
                if prev_chunk_dir:
                    await async_remove_path(prev_chunk_dir)
                    prev_chunk_dir = None

        finally:
            chat_alb_map = self._chat_active_album_batches.get(batch.chat_id)
            if chat_alb_map is not None:
                chat_alb_map.pop(batch.batch_id, None)
                if not chat_alb_map:
                    self._chat_active_album_batches.pop(batch.chat_id, None)
            # Release chat-level active batch reservation and reset delivery status
            if self._active_chat_batches.get(batch.chat_id) == batch.batch_id:
                self._active_chat_batches.pop(batch.chat_id, None)
            batch.is_delivering = False

            # Decrement user task load
            curr_load = self._user_task_counts.get(batch.user_id, 0)
            self._user_task_counts[batch.user_id] = max(0, curr_load - total_files)

            # Clean any remaining temp directories for this batch
            for p in DOWNLOAD_DIR.glob(f"album_{batch.batch_id}_*"):
                await async_remove_path(p)

            # Finish dashboard message
            if status_msg_id:
                clear_message_tracking(batch.chat_id, status_msg_id)
                if batch.cancel_event.is_set():
                    for attempt in range(3):
                        try:
                            await wait_for_chat_flood_cooldown(batch.chat_id, min_gap=0.35)
                            await client.edit_message_text(
                                chat_id=batch.chat_id,
                                message_id=status_msg_id,
                                text=f"<blockquote>🚫 <b>Album Batch Cancelled</b>\n🆔 <code>{batch.batch_id[:8]}</code></blockquote>"
                            )
                            break
                        except (FloodWait, FloodPremiumWait) as fw:
                            raw_wait = float(getattr(fw, "value", 5) or 5)
                            register_chat_flood_wait(batch.chat_id, raw_wait)
                        except Exception:
                            break
                else:
                    await safe_delete_messages(client, batch.chat_id, status_msg_id)

            if not batch.cancel_event.is_set():
                # Auto-delete user link message for album upon 100% success
                if batch.done_count > 0 and batch.failed_count == 0 and batch.cancelled_count == 0 and batch.user_msg_id:
                    try:
                        u_set = await get_user_settings(batch.user_id)
                        if u_set.get("auto_delete_link", True):
                            await safe_delete_messages(client, batch.chat_id, batch.user_msg_id)
                            batch.user_msg_id = 0
                    except Exception as de:
                        logger.debug(f"Could not delete user album source message: {de}")

            await self._send_batch_summary(client, batch)

    async def _send_batch_summary(self, client, batch: BatchInfo):
        # If everything finished cleanly with no failures, keep chat clean (no summary spam)
        if batch.failed_count == 0 and batch.cancelled_count == 0:
            self.batches.pop(batch.batch_id, None)
            return

        header = [
            "<blockquote>╭─ 🏁 <b>BUTCHER MISSION REPORT</b>",
            f"├─ ✅ <b>Delivered:</b> {batch.done_count}",
            f"├─ ❌ <b>Failed:</b> {batch.failed_count}",
            f"╰─ 🚫 <b>Aborted:</b> {batch.cancelled_count}</blockquote>"
        ]

        messages_to_send = []
        current_chunk = list(header)
        current_length = sum(len(line) + 1 for line in current_chunk)

        if batch.failed_urls:
            current_chunk.append("<blockquote expandable><b>Failed Targets (tap to expand):</b>")
            current_length += 55
            for url, err in batch.failed_urls:
                safe_url = html.escape(str(url))
                safe_err = html.escape(str(err).replace("\n", " ")[:60])
                line = f"▸ <code>{safe_url}</code> — <i>{safe_err}</i>"
                if current_length + len(line) + 1 > 3500:
                    current_chunk.append("</blockquote>")
                    messages_to_send.append("\n".join(current_chunk))
                    current_chunk = [f"<blockquote expandable><b>Failed Targets (Continued):</b>\n{line}"]
                    current_length = len(current_chunk[0])
                else:
                    current_chunk.append(line)
                    current_length += len(line) + 1
            if not current_chunk[-1].endswith("</blockquote>"):
                current_chunk.append("</blockquote>")

        if current_chunk:
            messages_to_send.append("\n".join(current_chunk))

        retry_markup = None
        if InlineKeyboardMarkup and InlineKeyboardButton:
            btn_rows = []
            if batch.failed_urls:
                failed_only = [str(u) for u, _ in batch.failed_urls if u]
                if failed_only:
                    rid = self.store_retry_urls(batch.user_id, failed_only, is_album=batch.is_album)
                    btn_rows.append([
                        InlineKeyboardButton(f"🔁 Retry Failed ({len(failed_only)})", callback_data=f"retry:{rid}"),
                        InlineKeyboardButton("🎛️ Hub", callback_data="nav:hub"),
                    ])
            if not btn_rows:
                btn_rows.append([InlineKeyboardButton("🎛️ Hub", callback_data="nav:hub")])
            retry_markup = InlineKeyboardMarkup(btn_rows)

        for idx_msg, msg_text in enumerate(messages_to_send):
            for attempt in range(3):
                try:
                    await wait_for_chat_flood_cooldown(batch.chat_id, min_gap=0.5)
                    send_kwargs = dict(chat_id=batch.chat_id, text=msg_text)
                    if HTML_PARSE_MODE:
                        send_kwargs["parse_mode"] = HTML_PARSE_MODE
                    if retry_markup is not None and idx_msg == len(messages_to_send) - 1:
                        send_kwargs["reply_markup"] = retry_markup
                    await client.send_message(**send_kwargs)
                    break
                except (FloodWait, FloodPremiumWait) as fw:
                    raw_wait = float(getattr(fw, "value", 5) or 5)
                    total_wait = register_chat_flood_wait(batch.chat_id, raw_wait)
                    logger.warning(f"FloodWait in batch summary send: cooling down {total_wait:.1f}s")
                except Exception as e:
                    logger.error(f"Failed to send batch summary chunk for {batch.batch_id}: {e}")
                    break

        self.batches.pop(batch.batch_id, None)


# Global singleton instance
queue_manager = QueueManager()

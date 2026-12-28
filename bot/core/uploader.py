import os
import re
import json
import uuid
import asyncio
import logging
import weakref
from pathlib import Path

try:
    import orjson
    def fast_json_loads(data):
        return orjson.loads(data)
except ImportError:
    def fast_json_loads(data):
        return json.loads(data.decode() if isinstance(data, (bytes, bytearray)) else data)
try:
    from pyrogram.types import InputMediaPhoto, InputMediaVideo
    from pyrogram.errors import FloodWait, BadRequest
    try:
        from pyrogram.errors import FloodPremiumWait
    except ImportError:
        class FloodPremiumWait(FloodWait):
            pass
except ImportError:
    class FloodWait(Exception):
        value = 0

    class FloodPremiumWait(FloodWait):
        pass

    class BadRequest(Exception):
        pass

    class InputMediaPhoto:
        def __init__(self, media=None, caption=None):
            self.media = media
            self.caption = caption
    class InputMediaVideo:
        def __init__(
            self,
            media=None,
            thumb=None,
            caption=None,
            duration=0,
            width=0,
            height=0,
            supports_streaming=True
        ):
            self.media = media
            self.thumb = thumb
            self.caption = caption
            self.duration = duration
            self.width = width
            self.height = height
            self.supports_streaming = supports_streaming

from bot.core.cleaner import async_remove_path, terminate_proc
from bot.core.progress import register_chat_flood_wait, wait_for_chat_flood_cooldown, truncate_caption
from bot.core.telegram_manager import TelegramManager

try:
    from natsort import natsorted
except ImportError:
    natsorted = sorted

logger = logging.getLogger(__name__)

# Concurrency semaphore to allow simultaneous uploads without hitting Telegram flood limits or DC5 socket drops
_UPLOAD_SEMAPHORE = asyncio.Semaphore(4)
# Concurrency semaphore to prevent multiple ffmpeg/ffprobe tasks from pinning CPU at 100%
_METADATA_SEMAPHORE = asyncio.Semaphore(4)
# Per-chat delivery lock to guarantee sequential message delivery and prevent interleaving
_CHAT_DELIVERY_LOCKS: dict[int, asyncio.Lock] = {}
_LOOP_DELIVERY_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[int, asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


def get_chat_delivery_lock(chat_id: int) -> asyncio.Lock:
    """Returns a FIFO lock per Telegram chat safely scoped to the running event loop."""
    try:
        loop = asyncio.get_running_loop()
        loop_map = _LOOP_DELIVERY_LOCKS.setdefault(loop, {})
        if chat_id not in loop_map:
            loop_map[chat_id] = asyncio.Lock()
        return loop_map[chat_id]
    except RuntimeError:
        if chat_id not in _CHAT_DELIVERY_LOCKS:
            _CHAT_DELIVERY_LOCKS[chat_id] = asyncio.Lock()
        return _CHAT_DELIVERY_LOCKS[chat_id]


async def get_document_type(file_path: Path) -> tuple[bool, bool, bool]:
    """
    Determines (is_video, is_audio, is_image) using ffprobe stream inspection.
    Ignores embedded cover-art streams (mjpeg/png/bmp) inside audio files so MP3/FLAC
    tracks are never misclassified as videos.
    """
    ext = file_path.suffix.lower()
    if ext in {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}:
        return False, False, True

    is_video = False
    is_audio = False
    cmd = [
        "ffprobe",
        "-hide_banner",
        "-loglevel", "error",
        "-print_format", "json",
        "-show_streams",
        str(file_path),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            stdout = b""
        if proc.returncode == 0 and stdout:
            streams = fast_json_loads(stdout).get("streams") or []
            for stream in streams:
                ctype = stream.get("codec_type")
                if ctype == "video":
                    codec_name = (stream.get("codec_name") or "").lower()
                    if codec_name not in {"mjpeg", "png", "bmp", "webp"}:
                        is_video = True
                elif ctype == "audio":
                    is_audio = True
            return is_video, is_audio, False
    except Exception:
        pass

    if ext in {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".ts", ".flv"}:
        return True, False, False
    if ext in {".mp3", ".flac", ".wav", ".m4a", ".ogg", ".opus", ".aac"}:
        return False, True, False
    return False, False, False


async def get_video_metadata(file_path: Path) -> tuple[int, int, int, bool]:
    """
    Returns (duration_seconds, width, height, has_audio) using ffprobe.
    Ensures duration is read from container format and streams so Telegram displays
    a full video player with controls rather than an animation/GIF.
    """
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_format",
        "-show_streams",
        "-of", "json",
        str(file_path)
    ]
    dur = 0.0
    width, height = 0, 0
    has_audio = False

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            stdout = b""
            logger.warning(f"ffprobe metadata timed out for {file_path.name}")
        if proc.returncode == 0:
            data = fast_json_loads(stdout)
            fmt = data.get("format", {})
            raw_dur = fmt.get("duration")
            dur = float(raw_dur) if raw_dur else 0.0

            for s in data.get("streams", []):
                ctype = s.get("codec_type")
                if ctype == "video" and width == 0:
                    width = int(s.get("width") or 0)
                    height = int(s.get("height") or 0)
                    if dur <= 0 and s.get("duration"):
                        try:
                            dur = float(s["duration"])
                        except (ValueError, TypeError):
                            pass
                elif ctype == "audio":
                    has_audio = True

    except Exception as e:
        logger.debug(f"ffprobe metadata extraction failed for {file_path.name}: {e}")

    # Fallback duration parser from ffmpeg output if still <= 0
    if dur <= 0:
        try:
            f_proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-i", str(file_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE
            )
            try:
                _, f_stderr = await asyncio.wait_for(f_proc.communicate(), timeout=30.0)
            except asyncio.TimeoutError:
                f_proc.kill()
                await f_proc.wait()
                f_stderr = b""
            m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", f_stderr.decode("utf-8", errors="ignore"))
            if m:
                h, mins, s = m.groups()
                dur = int(h) * 3600 + int(mins) * 60 + float(s)
        except Exception:
            pass

    final_duration = int(round(dur))
    return final_duration, width, height, has_audio


async def ensure_video_has_audio(file_path: Path) -> Path:
    """
    If a video lacks an audio track, Telegram automatically treats it as a GIF/animation.
    Injects a silent AAC audio track without re-encoding video (-c:v copy),
    which takes < 0.5s and forces Telegram to display a full video player with scrubber.
    """
    temp_fixed = file_path.with_name(f"fixed_{uuid.uuid4().hex[:8]}_{file_path.name}")
    cmd = [
        "ffmpeg",
        "-y",
        "-i", str(file_path),
        "-f", "lavfi",
        "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
        "-c:v", "copy",
        "-c:a", "aac",
        "-shortest",
        "-movflags", "+faststart",
        str(temp_fixed)
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL
        )
        try:
            await asyncio.wait_for(proc.communicate(), timeout=120.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            logger.warning(f"Silent audio injection timed out for {file_path.name}")
            return file_path
        if proc.returncode == 0 and temp_fixed.exists() and temp_fixed.stat().st_size > 0:
            os.replace(temp_fixed, file_path)
            logger.info(f"Injected silent audio track into {file_path.name} to prevent GIF rendering.")
            return file_path
    except Exception as e:
        logger.debug(f"Failed to inject silent audio track: {e}")
    finally:
        if temp_fixed.exists():
            temp_fixed.unlink(missing_ok=True)
    return file_path


def _optimize_thumbnail_sync(thumb_path: Path, max_dim: int = 320, max_bytes: int = 180 * 1024) -> float:
    """
    Ensures thumbnail meets Telegram spec (RGB JPEG, <= 320px, <= 180 KB) using Pillow.
    Returns mean luminance (0-255) so callers can detect and skip black intro frames.
    """
    try:
        from PIL import Image, ImageStat
    except ImportError:
        return 128.0

    with Image.open(thumb_path) as img:
        rgb = img.convert("RGB")
        lum = float(ImageStat.Stat(rgb.convert("L")).mean[0])
        if max(rgb.size) > max_dim:
            rgb.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        for q in (88, 76, 62, 48):
            rgb.save(thumb_path, format="JPEG", quality=q, optimize=True)
            if thumb_path.stat().st_size <= max_bytes:
                break
    return lum


async def generate_thumbnail(file_path: Path, thumb_path: Path, duration: int = 1) -> Path:
    """Extracts a Telegram-spec JPG thumbnail (<=320px, <=180KB), skipping dark intro frames."""
    seek_candidates = [
        min(max(1, int(duration * 0.15)), max(1, duration - 1)) if duration > 2 else 0,
        min(max(1, int(duration * 0.40)), max(1, duration - 1)) if duration > 4 else 0,
    ]
    seen_seeks: list[int] = []
    for s in seek_candidates:
        if s not in seen_seeks:
            seen_seeks.append(s)

    for idx, seek_seconds in enumerate(seen_seeks):
        cmd = [
            "ffmpeg",
            "-y",
            "-ss", str(seek_seconds),
            "-i", str(file_path),
            "-vframes", "1",
            "-q:v", "2",
            str(thumb_path)
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL
            )
            try:
                await asyncio.wait_for(proc.communicate(), timeout=30.0)
            except asyncio.TimeoutError:
                await terminate_proc(proc)
                logger.debug(f"Thumbnail generation timed out for {file_path.name}")
                return None
            if thumb_path.exists() and thumb_path.stat().st_size > 0:
                lum = await asyncio.to_thread(_optimize_thumbnail_sync, thumb_path)
                # If intro frame is near-black and we have a second timestamp, try again
                if lum < 18.0 and idx < len(seen_seeks) - 1:
                    continue
                return thumb_path
        except Exception as e:
            logger.debug(f"Failed to generate thumbnail for {file_path.name}: {e}")
    return thumb_path if (thumb_path.exists() and thumb_path.stat().st_size > 0) else None


async def prepare_video_upload_data(
    file_path: Path,
    custom_thumb: str = None
) -> tuple[Path, int, int, int, Path | None, str | None]:
    """
    Unified helper to prepare a video for Telegram upload:
    1. Ensures audio track exists (so Telegram renders a playable video instead of a GIF).
    2. Probes video duration, width, and height.
    3. Handles custom thumbnail or generates a unique temporary thumbnail frame.
    Returns:
        (prepared_file_path, duration, width, height, generated_thumb_path, actual_thumb_str)
    """
    async with _METADATA_SEMAPHORE:
        duration, width, height, has_audio = await get_video_metadata(file_path)

        # Guard against corrupted files or ad scripts masquerading as video
        if width == 0 and height == 0 and duration <= 0:
            raise RuntimeError(f"Corrupted or invalid video: no playable video streams detected in {file_path.name}")
        if duration < 1 and (width == 0 or height == 0):
            raise RuntimeError(f"Invalid video file: corrupted media stream ({duration}s, {width}x{height}) in {file_path.name}")

        if not has_audio and width > 0 and height > 0:
            file_path = await ensure_video_has_audio(file_path)
            duration, width, height, _ = await get_video_metadata(file_path)

        upload_duration = max(1, duration)
        thumb_to_use = custom_thumb if (custom_thumb and Path(custom_thumb).exists()) else None
        generated_thumb = None

        if not thumb_to_use:
            generated_thumb = file_path.parent / f"thumb_{uuid.uuid4().hex[:8]}_{file_path.stem}.jpg"
            thumb_to_use = await generate_thumbnail(file_path, generated_thumb, upload_duration)
            if not thumb_to_use:
                generated_thumb = None

        actual_thumb = str(thumb_to_use) if (thumb_to_use and Path(thumb_to_use).exists() and Path(thumb_to_use).stat().st_size > 0) else None
        return file_path, upload_duration, width, height, generated_thumb, actual_thumb


async def upload_file(
    client,
    chat_id: int,
    file_path: Path,
    caption: str = "",
    custom_thumb: str = None,
    progress_callback = None,
    as_document: bool = False
):
    """
    Uploads a file to Telegram.
    Tries send_video with metadata and thumbnail first; falls back to send_document.
    Uses unique thumbnail names per task and verifies file existence to prevent concurrency race conditions.
    Handles Telegram FloodWait and network drops with automatic retry.
    """
    if not file_path.exists() or file_path.stat().st_size == 0:
        raise FileNotFoundError(f"File to upload does not exist or is empty: {file_path}")

    max_upload_retries = 3
    caption = truncate_caption(caption)
    file_size = file_path.stat().st_size
    tx_client = TelegramManager.get_upload_client(file_size, client, chat_id=chat_id)

    async with _UPLOAD_SEMAPHORE:
        generated_thumb = None
        try:
            is_vid, is_aud, is_img = await get_document_type(file_path)
            if not as_document and is_vid:
                file_path, duration, width, height, generated_thumb, actual_thumb = await prepare_video_upload_data(
                    file_path, custom_thumb
                )
                for video_attempt in range(1, max_upload_retries + 1):
                    try:
                        await wait_for_chat_flood_cooldown(chat_id, min_gap=0.8)
                        sent = await tx_client.send_video(
                            chat_id=chat_id,
                            video=str(file_path),
                            caption=caption,
                            duration=duration,
                            width=width,
                            height=height,
                            thumb=actual_thumb,
                            supports_streaming=True,
                            progress=progress_callback
                        )
                        return sent
                    except (FloodWait, FloodPremiumWait) as fw:
                        raw_wait = float(getattr(fw, "value", 5) or 5)
                        total_wait = register_chat_flood_wait(chat_id, raw_wait)
                        logger.warning(
                            f"Telegram FloodWait in send_video: cooling down {total_wait:.1f}s (attempt {video_attempt}/{max_upload_retries})"
                        )
                    except BadRequest as br:
                        logger.warning(
                            f"Telegram BadRequest in send_video ({br}); immediately switching to send_document for {file_path.name}"
                        )
                        break
                    except (TimeoutError, asyncio.TimeoutError, BrokenPipeError, ConnectionResetError, OSError) as net_err:
                        logger.warning(
                            f"MTProto media session/network disconnect during send_video for {file_path.name} ({net_err}). "
                            f"Waiting 4s for session auto-reconnect before retry (attempt {video_attempt}/{max_upload_retries})..."
                        )
                        await asyncio.sleep(4.0)
                    except Exception as e:
                        logger.warning(f"send_video error on {file_path.name}: {e} (attempt {video_attempt}/{max_upload_retries})")
                        if video_attempt == max_upload_retries:
                            logger.warning(f"send_video exhausted retries ({e}); falling back to send_document for {file_path.name}")
                            break
                        await asyncio.sleep(3.0)

            # Fallback to document upload if as_document=True or if video streaming repeatedly failed
            doc_thumb = str(custom_thumb) if (custom_thumb and Path(custom_thumb).exists() and Path(custom_thumb).stat().st_size > 0) else None
            for doc_attempt in range(1, max_upload_retries + 1):
                try:
                    await wait_for_chat_flood_cooldown(chat_id, min_gap=0.8)
                    sent = await tx_client.send_document(
                        chat_id=chat_id,
                        document=str(file_path),
                        caption=caption,
                        thumb=doc_thumb,
                        progress=progress_callback
                    )
                    return sent
                except (FloodWait, FloodPremiumWait) as fw:
                    raw_wait = float(getattr(fw, "value", 5) or 5)
                    total_wait = register_chat_flood_wait(chat_id, raw_wait)
                    logger.warning(
                        f"Telegram FloodWait in send_document: cooling down {total_wait:.1f}s (attempt {doc_attempt}/{max_upload_retries})"
                    )
                except (TimeoutError, asyncio.TimeoutError, BrokenPipeError, ConnectionResetError, OSError) as net_err:
                    logger.warning(f"Network error during send_document: {net_err}, retrying in 3s...")
                    await asyncio.sleep(3.0)
                except Exception as e:
                    if doc_attempt == max_upload_retries:
                        raise
                    logger.warning(f"send_document error ({e}), retrying in 2s...")
                    await asyncio.sleep(2.0)

        finally:
            if generated_thumb and generated_thumb.exists():
                await async_remove_path(generated_thumb)


async def upload_video_albums(
    client,
    chat_id: int,
    video_items: list[tuple[Path, str]],
    custom_thumb: str = None,
    chunk_size: int = 10
):
    """
    Uploads a list of video files grouped into Telegram video albums.
    Uses chunk sizes up to 10 videos per album (Telegram's official max media group size).
    Falls back cleanly to individual upload_file if send_media_group encounters any error or timeout.
    """
    if not video_items:
        return

    if len(video_items) == 1:
        v_path, caption = video_items[0]
        await upload_file(client, chat_id, v_path, caption=caption, custom_thumb=custom_thumb)
        return

    for i in range(0, len(video_items), chunk_size):
        chunk = video_items[i:i + chunk_size]
        if len(chunk) == 1:
            v_path, caption = chunk[0]
            await upload_file(client, chat_id, v_path, caption=caption, custom_thumb=custom_thumb)
            continue

        temp_thumbs = []

        async def prepare_media_item(v_path, caption):
            file_path, duration, width, height, gen_thumb, actual_thumb = await prepare_video_upload_data(
                v_path, custom_thumb
            )
            if gen_thumb:
                temp_thumbs.append(gen_thumb)

            return InputMediaVideo(
                media=str(file_path),
                thumb=actual_thumb,
                caption=truncate_caption(caption),
                duration=duration,
                width=width,
                height=height,
                supports_streaming=True
            )

        # Parallelize video probing and thumbnail generation across all pack videos (capped by _METADATA_SEMAPHORE)
        media_group = list(await asyncio.gather(*(prepare_media_item(vp, cap) for vp, cap in chunk)))

        async with get_chat_delivery_lock(chat_id):
            async with _UPLOAD_SEMAPHORE:
                timeout_sec = max(300.0, len(chunk) * 60.0)
                try:
                    # Dynamic timeout based on batch size to prevent premature socket aborts
                    for attempt in range(3):
                        try:
                            await wait_for_chat_flood_cooldown(chat_id, min_gap=1.2)
                            await asyncio.wait_for(
                                client.send_media_group(chat_id=chat_id, media=media_group),
                                timeout=timeout_sec
                            )
                            break
                        except (FloodWait, FloodPremiumWait) as fw:
                            raw_wait = float(getattr(fw, "value", 5) or 5)
                            total_wait = register_chat_flood_wait(chat_id, raw_wait)
                            logger.warning(f"FloodWait in upload_video_albums: cooling down {total_wait:.1f}s")
                    await asyncio.sleep(2.0)
                except Exception as e:
                    logger.warning(f"send_media_group failed or timed out ({e}), falling back to individual uploads")
                    for v_path, caption in chunk:
                        try:
                            await upload_file(client, chat_id, v_path, caption=caption, custom_thumb=custom_thumb)
                        except Exception as ex:
                            logger.error(f"Fallback single upload failed for {v_path.name}: {ex}")
                finally:
                    for t in temp_thumbs:
                        await async_remove_path(t)


async def upload_single_to_dump(
    client,
    dump_chat_id: int | str,
    file_path: Path,
    caption: str = "",
    custom_thumb: str = None,
    progress_callback = None
) -> dict:
    """
    Uploads a single video directly to the designated Dump Channel / Group (Option B).
    Uses Premium User session automatically for >1.95 GiB videos (up to 4 GiB) when configured.
    Immediately deletes the local video file from disk upon successful upload to prevent
    disk space buildup. Returns media descriptors including Telegram server-side file_id.
    Handles Telegram FloodWait / FloodPremiumWait with automatic sleep & retry.
    """
    if not file_path.exists() or file_path.stat().st_size == 0:
        raise FileNotFoundError(f"File to upload does not exist or is empty: {file_path}")

    file_size = file_path.stat().st_size
    caption = truncate_caption(caption)
    tx_client = TelegramManager.get_upload_client(file_size, client, chat_id=0, dump_channel=dump_chat_id)
    file_path, duration, width, height, generated_thumb, actual_thumb = await prepare_video_upload_data(
        file_path, custom_thumb
    )

    sent = None
    max_retries = 3

    async with _UPLOAD_SEMAPHORE:
        try:
            for attempt in range(1, max_retries + 1):
                try:
                    await wait_for_chat_flood_cooldown(dump_chat_id, min_gap=0.5)
                    sent = await tx_client.send_video(
                        chat_id=dump_chat_id,
                        video=str(file_path),
                        caption=caption,
                        duration=duration,
                        width=width,
                        height=height,
                        thumb=actual_thumb,
                        supports_streaming=True,
                        progress=progress_callback
                    )
                    break
                except (FloodWait, FloodPremiumWait) as fw:
                    raw_wait = float(getattr(fw, "value", 5) or 5)
                    total_wait = register_chat_flood_wait(dump_chat_id, raw_wait)
                    logger.warning(
                        f"Telegram FloodWait in dump relay: cooling down {total_wait:.1f}s (attempt {attempt}/{max_retries})"
                    )
                except BadRequest as br:
                    logger.warning(f"BadRequest in dump relay send_video ({br}), retrying as document...")
                    sent = await tx_client.send_document(
                        chat_id=dump_chat_id,
                        document=str(file_path),
                        caption=caption,
                        thumb=actual_thumb,
                        progress=progress_callback
                    )
                    break
                except (TimeoutError, asyncio.TimeoutError, BrokenPipeError, ConnectionResetError, OSError) as net_err:
                    logger.warning(
                        f"Telegram session drop in dump relay ({net_err}). Waiting 4s to auto-reconnect (attempt {attempt}/{max_retries})..."
                    )
                    await asyncio.sleep(4)
                except Exception as e:
                    if attempt == max_retries:
                        raise e
                    logger.warning(f"send_video error in dump relay ({e}), retrying in 3s...")
                    await asyncio.sleep(3)
        finally:
            if generated_thumb and generated_thumb.exists():
                await async_remove_path(generated_thumb)
            # CRITICAL: Only delete local video file once upload actually succeeded!
            if sent is not None:
                await async_remove_path(file_path)

    if not sent:
        raise RuntimeError(f"Failed to upload {file_path.name} to dump channel after {max_retries} attempts.")

    file_id = sent.video.file_id if sent.video else (sent.document.file_id if sent.document else None)
    thumb_id = sent.video.thumbs[0].file_id if (sent.video and sent.video.thumbs) else None

    return {
        "file_id": file_id,
        "thumb_id": thumb_id,
        "caption": caption,
        "duration": duration,
        "width": width,
        "height": height,
        "msg_id": sent.id,
        "is_large": file_size > (1.95 * 1024 * 1024 * 1024),
    }


async def deliver_dumped_album(
    client,
    target_chat_id: int,
    dump_chat_id: int | str,
    dumped_items: list[dict]
):
    """
    Delivers video album to user referencing files already on Telegram servers (Option B).
    Lightning-fast server-to-server delivery with zero local network re-upload.
    Automatically deletes temporary messages from the Dump Channel after delivery.
    """
    if not dumped_items:
        return

    dump_msg_ids = [item["msg_id"] for item in dumped_items if "msg_id" in item]
    delivered = False

    async with get_chat_delivery_lock(target_chat_id):
        try:
            if len(dumped_items) == 1:
                item = dumped_items[0]
                for attempt in range(3):
                    try:
                        await wait_for_chat_flood_cooldown(target_chat_id, min_gap=1.0)
                        await client.copy_messages(
                            chat_id=target_chat_id,
                            from_chat_id=dump_chat_id,
                            message_ids=item["msg_id"]
                        )
                        delivered = True
                        break
                    except (FloodWait, FloodPremiumWait) as fw:
                        raw_wait = float(getattr(fw, "value", 5) or 5)
                        total_wait = register_chat_flood_wait(target_chat_id, raw_wait)
                        logger.warning(f"FloodWait in copy_messages: cooling down {total_wait:.1f}s (attempt {attempt + 1}/3)")
                    except Exception as ce:
                        logger.warning(f"copy_messages failed ({ce}); trying send_video fallback")
                        try:
                            await wait_for_chat_flood_cooldown(target_chat_id, min_gap=1.0)
                            await client.send_video(
                                chat_id=target_chat_id,
                                video=item["file_id"],
                                caption=item["caption"],
                                duration=item["duration"],
                                width=item["width"],
                                height=item["height"],
                                supports_streaming=True
                            )
                            delivered = True
                        except (FloodWait, FloodPremiumWait) as fw2:
                            raw_wait2 = float(getattr(fw2, "value", 5) or 5)
                            total_wait2 = register_chat_flood_wait(target_chat_id, raw_wait2)
                            logger.warning(f"FloodWait in send_video fallback: registered {total_wait2:.1f}s cooldown")
                        except Exception as ve:
                            logger.error(f"send_video fallback also failed: {ve}")
                        break  # Don't retry copy_messages after send_video was attempted
                return

            has_large_item = any(item.get("is_large") for item in dumped_items)

            # Group into media group using Telegram file_ids (unless a >2GB Premium file requires copy_messages)
            if not has_large_item:
                media_group = [
                    InputMediaVideo(
                        media=item["file_id"],
                        caption=truncate_caption(item["caption"]),
                        duration=item["duration"],
                        width=item["width"],
                        height=item["height"],
                        supports_streaming=True
                    )
                    for item in dumped_items
                ]

                for attempt in range(3):
                    try:
                        await wait_for_chat_flood_cooldown(target_chat_id, min_gap=1.2)
                        await client.send_media_group(chat_id=target_chat_id, media=media_group)
                        delivered = True
                        break
                    except (FloodWait, FloodPremiumWait) as fw:
                        raw_wait = float(getattr(fw, "value", 5) or 5)
                        total_wait = register_chat_flood_wait(target_chat_id, raw_wait)
                        logger.warning(f"FloodWait in deliver_dumped_album send_media_group: cooling down {total_wait:.1f}s (attempt {attempt + 1}/3)")
                    except Exception as e:
                        logger.warning(f"send_media_group with file_ids failed ({e}); falling back to copy_messages")
                        break

            if not delivered:
                for copy_attempt in range(3):
                    try:
                        await wait_for_chat_flood_cooldown(target_chat_id, min_gap=1.2)
                        await client.copy_messages(
                            chat_id=target_chat_id,
                            from_chat_id=dump_chat_id,
                            message_ids=dump_msg_ids
                        )
                        delivered = True
                        break
                    except (FloodWait, FloodPremiumWait) as fw2:
                        raw_wait2 = float(getattr(fw2, "value", 5) or 5)
                        total_wait2 = register_chat_flood_wait(target_chat_id, raw_wait2)
                        logger.warning(f"FloodWait in copy_messages fallback: cooling down {total_wait2:.1f}s (attempt {copy_attempt + 1}/3)")
                    except Exception as copy_err:
                        logger.error(f"copy_messages failed: {copy_err}")
                        break

        finally:
            # Only delete temporary relayed videos from Dump Channel when delivery actually succeeded!
            if dump_msg_ids and delivered:
                try:
                    await asyncio.wait_for(
                        client.delete_messages(chat_id=dump_chat_id, message_ids=dump_msg_ids),
                        timeout=30.0
                    )
                    logger.info(f"Auto-deleted {len(dump_msg_ids)} temporary messages from Dump Channel {dump_chat_id}")
                except asyncio.TimeoutError:
                    logger.warning(f"Timed out deleting {len(dump_msg_ids)} messages from dump channel — will be cleaned up on next run")
                except Exception as del_err:
                    logger.debug(f"Failed to auto-delete messages from dump channel: {del_err}")
            elif dump_msg_ids and not delivered:
                logger.warning(f"Keeping {len(dump_msg_ids)} messages in Dump Channel {dump_chat_id} because chat delivery did not succeed.")


async def upload_photo_albums(client, chat_id: int, image_paths: list[Path]):
    """Uploads a list of images in grouped media albums (max 10 per album), naturally sorted."""
    sorted_imgs = natsorted(image_paths, key=lambda p: p.name)
    chunk_size = 10
    async with get_chat_delivery_lock(chat_id):
        for i in range(0, len(sorted_imgs), chunk_size):
            chunk = sorted_imgs[i:i + chunk_size]
            if len(chunk) == 1:
                try:
                    await client.send_photo(chat_id=chat_id, photo=str(chunk[0]))
                except Exception:
                    await client.send_document(chat_id=chat_id, document=str(chunk[0]))
                continue
            media_group = [InputMediaPhoto(media=str(p)) for p in chunk]
            for attempt in range(2):
                try:
                    await wait_for_chat_flood_cooldown(chat_id, min_gap=1.2)
                    await client.send_media_group(chat_id=chat_id, media=media_group)
                    await asyncio.sleep(1.5)  # Telegram rate limit buffer
                    break
                except (FloodWait, FloodPremiumWait) as fw:
                    raw_wait = float(getattr(fw, "value", 5) or 5)
                    total_wait = register_chat_flood_wait(chat_id, raw_wait)
                    logger.warning(f"FloodWait in upload_photo_albums: cooling down {total_wait:.1f}s")
                except Exception as e:
                    logger.error(f"Failed to send image media group: {e}")
                    # Fallback to single photo/document sends
                    for img in chunk:
                        try:
                            await wait_for_chat_flood_cooldown(chat_id, min_gap=0.8)
                            await client.send_photo(chat_id=chat_id, photo=str(img))
                        except (FloodWait, FloodPremiumWait) as fw:
                            register_chat_flood_wait(chat_id, float(getattr(fw, "value", 5) or 5))
                            await wait_for_chat_flood_cooldown(chat_id, min_gap=0.8)
                            try:
                                await client.send_photo(chat_id=chat_id, photo=str(img))
                            except Exception:
                                await client.send_document(chat_id=chat_id, document=str(img))
                        except Exception:
                            await wait_for_chat_flood_cooldown(chat_id, min_gap=0.8)
                            await client.send_document(chat_id=chat_id, document=str(img))
                    break


def _read_audio_tags_sync(file_path: Path) -> dict:
    """Reads optional ID3/audio metadata using mutagen if installed."""
    out = {"title": "", "performer": "", "duration": 0}
    try:
        import mutagen
        mf = mutagen.File(str(file_path), easy=True)
        if mf is None:
            return out
        if getattr(mf, "info", None) and getattr(mf.info, "length", None):
            out["duration"] = int(round(mf.info.length))
        tags = getattr(mf, "tags", None) or {}
        if tags.get("title"):
            out["title"] = str(tags["title"][0])
        if tags.get("artist"):
            out["performer"] = str(tags["artist"][0])
    except Exception:
        pass
    return out


async def upload_audio_file(
    client,
    chat_id: int,
    file_path: Path,
    caption: str = "",
    title: str = "",
    performer: str = "",
    duration: int = 0,
    custom_thumb: str = None,
    progress_callback=None,
):
    """Uploads an audio/MP3 file with optional mutagen metadata and FloodWait Shield."""
    if not file_path.exists() or file_path.stat().st_size == 0:
        raise FileNotFoundError(f"Audio file missing or empty: {file_path}")

    tags = await asyncio.to_thread(_read_audio_tags_sync, file_path)
    final_title = title or tags["title"] or file_path.stem
    final_performer = performer or tags["performer"] or ""
    final_duration = duration or tags["duration"] or 0
    if final_duration <= 0:
        dur, _, _, _ = await get_video_metadata(file_path)
        final_duration = max(0, dur)

    thumb = str(custom_thumb) if (custom_thumb and Path(custom_thumb).exists()) else None
    safe_cap = truncate_caption(caption)

    async with _UPLOAD_SEMAPHORE:
        for attempt in range(1, 4):
            try:
                await wait_for_chat_flood_cooldown(chat_id, min_gap=0.8)
                return await client.send_audio(
                    chat_id=chat_id,
                    audio=str(file_path),
                    caption=safe_cap,
                    title=final_title,
                    performer=final_performer or None,
                    duration=final_duration or None,
                    thumb=thumb,
                    progress=progress_callback,
                )
            except (FloodWait, FloodPremiumWait) as fw:
                register_chat_flood_wait(chat_id, float(getattr(fw, "value", 5) or 5))
            except Exception as e:
                if attempt == 3:
                    raise
                logger.warning(f"send_audio error ({e}), retrying...")
                await asyncio.sleep(2.0)

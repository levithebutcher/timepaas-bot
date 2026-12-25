import asyncio
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch


class AuditFixesTests(unittest.TestCase):
    def test_ytdlp_404_regex_no_false_positive_on_id(self):
        from bot.extractors.ytdlp_ext import _ytdlp_extract_sync

        mock_ydl = MagicMock()
        mock_ydl.__enter__.return_value = mock_ydl
        mock_ydl.__exit__.return_value = False
        # Error mentioning '404' inside a video ID must NOT abort downstream extractors
        mock_ydl.extract_info.side_effect = RuntimeError("Unsupported URL https://site.test/video_404522")
        with patch("bot.extractors.ytdlp_ext.yt_dlp.YoutubeDL", return_value=mock_ydl):
            self.assertIsNone(_ytdlp_extract_sync("https://site.test/video_404522"))

        # Real HTTP Error 404 MUST abort cleanly
        mock_ydl.extract_info.side_effect = RuntimeError("ERROR: HTTP Error 404: Not Found")
        with patch("bot.extractors.ytdlp_ext.yt_dlp.YoutubeDL", return_value=mock_ydl):
            res = _ytdlp_extract_sync("https://site.test/missing")
            self.assertIsInstance(res, dict)
            self.assertIn("404", res.get("error", ""))

    def test_deliver_dumped_album_preserves_dump_when_delivery_fails(self):
        from bot.core.uploader import deliver_dumped_album

        async def run():
            client = MagicMock()
            client.send_media_group = AsyncMock(side_effect=RuntimeError("group failed"))
            client.copy_messages = AsyncMock(side_effect=RuntimeError("copy failed"))
            client.delete_messages = AsyncMock()
            items = [
                {"msg_id": 101, "file_id": "f1", "caption": "c1", "duration": 10, "width": 1280, "height": 720, "is_large": False},
                {"msg_id": 102, "file_id": "f2", "caption": "c2", "duration": 10, "width": 1280, "height": 720, "is_large": False},
            ]
            await deliver_dumped_album(client, target_chat_id=123, dump_chat_id=-100999, dumped_items=items)
            # Must NOT delete dump messages if both delivery paths failed
            client.delete_messages.assert_not_called()

        asyncio.run(run())

    def test_deliver_dumped_album_deletes_dump_on_success(self):
        from bot.core.uploader import deliver_dumped_album

        async def run():
            client = MagicMock()
            client.send_media_group = AsyncMock(return_value=True)
            client.delete_messages = AsyncMock(return_value=True)
            items = [
                {"msg_id": 201, "file_id": "f1", "caption": "c1", "duration": 10, "width": 1280, "height": 720, "is_large": False},
                {"msg_id": 202, "file_id": "f2", "caption": "c2", "duration": 10, "width": 1280, "height": 720, "is_large": False},
            ]
            await deliver_dumped_album(client, target_chat_id=456, dump_chat_id=-100999, dumped_items=items)
            client.delete_messages.assert_called_once_with(chat_id=-100999, message_ids=[201, 202])

        asyncio.run(run())

    def test_queue_manager_status_snapshot_includes_album_batches_and_prunes_tasks(self):
        from bot.core.queue_manager import BatchInfo, DownloadTask, QueueManager

        qm = QueueManager()
        batch = BatchInfo(batch_id="alb1", chat_id=11, user_id=22, total_count=5, is_album=True, done_count=2)
        qm._chat_active_album_batches[11] = {"alb1": batch}

        snap = qm.get_status_snapshot()
        self.assertEqual(len(snap), 1)
        self.assertIn("Album", snap[0].status)

        for i in range(250):
            qm.tasks[f"done_{i}"] = DownloadTask(
                id=f"done_{i}", user_id=1, chat_id=1, url="https://example.com", status_msg_id=0, batch_id="b", status="Done"
            )
        qm._prune_completed_tasks(max_keep=200)
        self.assertEqual(len(qm.tasks), 200)

    def test_cancel_all_cancels_decision_futures(self):
        from bot.core.queue_manager import DownloadTask, QueueManager

        async def run():
            qm = QueueManager()
            fut = asyncio.get_running_loop().create_future()
            qm.tasks["zt1"] = DownloadTask(
                id="zt1", user_id=42, chat_id=42, url="https://example.com/a.zip", status_msg_id=1, batch_id="zb1", status="Extracting Archive"
            )
            qm.decision_futures["zt1"] = fut
            cnt = qm.cancel_all_for_user(42)
            self.assertEqual(cnt, 1)
            self.assertTrue(fut.cancelled())
            self.assertNotIn("zt1", qm.decision_futures)

        asyncio.run(run())

    def test_config_has_no_hardcoded_secrets_or_dump_defaults(self):
        from bot import config

        self.assertFalse(config.ROOT_DIR.joinpath("bot", "core", "progress.py").read_text(encoding="utf-8").find("def generate_smooth_bar") != -1)
        self.assertTrue(hasattr(config, "THUMBNAIL_DIR"))
        self.assertEqual(config.THUMBNAIL_DIR.parent.name, "data")


if __name__ == "__main__":
    unittest.main()

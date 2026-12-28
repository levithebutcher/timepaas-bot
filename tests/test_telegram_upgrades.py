import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class TelegramUpgradesTests(unittest.TestCase):
    def test_admin_auth_fails_closed_when_empty(self):
        with patch("bot.handlers.commands.ADMIN_IDS", set()):
            from bot.handlers.commands import is_authorized
            self.assertFalse(is_authorized(123456))
        with patch("bot.handlers.commands.ADMIN_IDS", {123456}):
            from bot.handlers.commands import is_authorized
            self.assertTrue(is_authorized(123456))
            self.assertFalse(is_authorized(999999))

    def test_truncate_caption_html_safe_under_1024(self):
        from bot.core.progress import truncate_caption
        raw = "🎬 <b><code>" + ("A" * 1500) + "</code></b>"
        out = truncate_caption(raw, max_len=1024)
        self.assertLessEqual(len(out), 1024)
        self.assertTrue(out.endswith("</code></b>"))
        self.assertIn("...", out)

    def test_windows_reserved_filenames_sanitized(self):
        from bot.core.downloader import sanitize_filename
        self.assertEqual(sanitize_filename("CON.mp4"), "_CON.mp4")
        self.assertEqual(sanitize_filename("nul"), "_nul")
        self.assertEqual(sanitize_filename("com1.txt"), "_com1.txt")
        self.assertEqual(sanitize_filename("normal_video.mp4"), "normal_video.mp4")

    def test_pillow_thumbnail_optimizer_enforces_telegram_spec(self):
        from PIL import Image
        from bot.core.uploader import _optimize_thumbnail_sync

        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "big.jpg"
            img = Image.new("RGB", (1920, 1080), color=(200, 120, 60))
            img.save(p, format="JPEG", quality=98)
            lum = _optimize_thumbnail_sync(p)
            self.assertGreater(lum, 100.0)
            self.assertLessEqual(p.stat().st_size, 180 * 1024)
            with Image.open(p) as out_img:
                self.assertEqual(out_img.mode, "RGB")
                self.assertLessEqual(max(out_img.size), 320)

    def test_url_cache_sqlite_lifecycle_isolated(self):
        from bot import database

        async def run():
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp_db = Path(tmpdir) / "test_cache.db"
                with patch.object(database, "DATABASE_PATH", tmp_db):
                    await database.init_db()
                    await database.save_cached_media("vidara:abc", "FILE123", "demo.mp4", "video")
                    hit = await database.get_cached_media("vidara:abc")
                    self.assertIsNotNone(hit)
                    self.assertEqual(hit["file_id"], "FILE123")
                    await database.delete_cached_media("vidara:abc")
                    self.assertIsNone(await database.get_cached_media("vidara:abc"))
                    await database.save_cached_media("vidara:xyz", "FILE456", "demo2.mp4", "video")
                    await database.clear_url_cache()
                    self.assertIsNone(await database.get_cached_media("vidara:xyz"))

        asyncio.run(run())

    def test_spawn_task_registry_and_host_semaphores(self):
        from bot.core.queue_manager import get_background_task_count, get_host_semaphore, spawn_task

        async def run():
            async def quick():
                await asyncio.sleep(0.01)

            t = spawn_task(quick(), name="unit-quick")
            self.assertGreaterEqual(get_background_task_count(), 1)
            await t
            await asyncio.sleep(0.01)
            self.assertEqual(get_background_task_count(), 0)

            self.assertEqual(get_host_semaphore("https://streamtape.com/v/abc")._value, 2)
            self.assertEqual(get_host_semaphore("https://vidara.to/v/abc")._value, 6)

        asyncio.run(run())

    def test_retry_store_and_settings_panel_callback_limits(self):
        from bot.core.queue_manager import QueueManager
        from bot.handlers.commands import render_settings_panel

        qm = QueueManager()
        rid = qm.store_retry_urls(42, ["https://a.test/1.mp4"], is_album=True)
        self.assertLessEqual(len(f"retry:{rid}".encode("utf-8")), 64)
        self.assertEqual(qm.pop_retry_urls(rid), (42, ["https://a.test/1.mp4"], True))
        self.assertIsNone(qm.pop_retry_urls(rid))

        async def run_settings():
            from bot import database
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp_db = Path(tmpdir) / "settings.db"
                with patch.object(database, "DATABASE_PATH", tmp_db):
                    await database.init_db()
                    text, markup = await render_settings_panel(42)
                    self.assertIn("BUTCHER CONTROL DECK", text)
                    if markup is not None:
                        for row in markup.inline_keyboard:
                            for btn in row:
                                self.assertLessEqual(len(btn.callback_data.encode("utf-8")), 64)

                    from bot.handlers.commands import (
                        render_hub_panel,
                        render_health_panel,
                        render_help_panel,
                        render_engine_panel,
                    )
                    for fn in (render_hub_panel(42), render_health_panel(), render_engine_panel()):
                        t, m = await fn
                        self.assertIn("<blockquote>", t)
                        if m is not None:
                            for row in m.inline_keyboard:
                                for btn in row:
                                    self.assertLessEqual(len(btn.callback_data.encode("utf-8")), 64)
                    ht, hm = render_help_panel()
                    self.assertIn("<blockquote expandable>", ht)
                    if hm is not None:
                        for row in hm.inline_keyboard:
                            for btn in row:
                                self.assertLessEqual(len(btn.callback_data.encode("utf-8")), 64)

        asyncio.run(run_settings())

    def test_butcher_engine_profiles_and_ema(self):
        from bot.core.engine import ButcherEngine, ENGINE_PROFILES

        eng = ButcherEngine()
        self.assertEqual(eng.profile.key, "turbo")
        self.assertEqual(eng.profile.aria2_splits, 16)

        for key in ("balanced", "stealth", "turbo"):
            prof = eng.set_profile(key)
            self.assertEqual(prof, ENGINE_PROFILES[key])

        # Rolling EMA speed & ETA
        sp1, eta1 = eng.record_progress("t1", 1_000_000, total_bytes=10_000_000, start_time=100.0, now=101.0)
        self.assertGreater(sp1, 0)
        self.assertGreater(eta1, 0)
        sp2, eta2 = eng.record_progress("t1", 5_000_000, total_bytes=10_000_000, start_time=100.0, now=102.0)
        self.assertGreater(sp2, sp1)
        self.assertGreater(eta2, 0)
        eng.clear_task("t1")
        self.assertEqual(eng.get_telemetry()["tracked_streams"], 0)


if __name__ == "__main__":
    unittest.main()

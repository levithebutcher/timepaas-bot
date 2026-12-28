# ⚡ BUTCHER MEDIA STUDIO (Engine v2.0)

An asynchronous Telegram media studio built with **Kurigram (MTProto)**, **Butcher Engine v2.0** (Keep-Alive HTTP Pool + 5s EMA Telemetry + Live-Tunable Concurrency), **aioaria2 RPC**, **yt-dlp**, **gallery-dl**, and **Playwright** that resolves video/archive/gallery links, downloads them in parallel, and uploads them to Telegram (up to **1.95 GiB** standard, or **3.90 GiB** with an optional Premium `USER_SESSION_STRING` Hybrid Relay).

Runs smoothly on **Google Colab Free Tier**, **Linux/VPS**, and **Windows**.

---

## Key Features

- **Multi-Link & Album Ingestion:** Send single links for direct video player delivery, or multiple links together / `/album <links>` for auto-grouped Telegram Video Albums (up to 10 videos per pack, naturally sorted).
- **Queue & Concurrency:** Bounded worker pool controlled by `MAX_CONCURRENT_TASKS` (default `8`), `ALBUM_CONCURRENT_DOWNLOADS` (default `8`), and `MAX_USER_TASKS` (default `50`).
- **Multi-Tier Extraction Pipeline:**
  1. URL shortener bypass (`ouo.io` / `ouo.press`)
  2. Specialized video hosts (Streamtape, Doodstream, Mixdrop, Streamwish, FileLions, Lulu/Lplaygo, StreamFiles, Vidara, Filemoon, Voe, Mp4Upload, VidGuard, Gofile, Krakenfiles, Pixeldrain, Eporner, Livecamrips, Streamcash, Uqload, Abstream, Thotplay, X-Video.tube, Leakedzone)
  3. Direct file/cloud hosts (Buzzheavier, MediaFire, Yandex.Disk, 1Fichier, SwissTransfer, pCloud, UploadHaven, Qiwi, TeraBox with cookies)
  4. `yt-dlp` auto-highest-quality DASH merge
  5. `gallery-dl` multi-image/media gallery extractor
  6. Universal HTML5 / OpenGraph / JSON-LD / iframe / JS extractor
  7. Playwright headless Chromium network sniffer fallback
- **Accelerated Downloading:** Persistent `aria2c` RPC daemon (`aioaria2`, up to 16 connections/server) with Python parallel byte-range, `aiohttp`, and `curl_cffi` TLS-impersonation fallbacks.
- **Archives & Splitting:** Extracts `.zip`, `.rar`, `.7z`, `.tar.*`, and split/password-protected archives (`7z` CLI + Python stdlib). Automatically splits videos exceeding the effective Telegram limit with FFmpeg keyframe segmenting (`-c copy`).
- **Option B Dump Channel Relay & Hybrid 4GB:** Uploads album items directly to a configured Dump Channel and relays server-side to users with zero re-upload; automatically cleans up temporary dump messages once delivery succeeds.
- **FloodWait Shield & Recovery Mode:** Per-chat edit pacing (`PROGRESS_UPDATE_INTERVAL`, default `4.0s`), text-diff guard, non-blocking progress skips, shared cooldowns across uploaders, escalating safety buffer, and 90-second post-release recovery slow-down mode.

---

## Studio Commands (with Backward-Compatible Aliases)

| Command | Alias(es) | Description |
| :--- | :--- | :--- |
| `/hub` | `/start`, `/menu` | Interactive **Command Center Hub** with inline navigation |
| `/radar` | `/status` | Live **Transfer Radar** (paginated tasks, packs & telemetry) |
| `/deck` | `/settings` | Interactive **Control Deck** (Auto-Clean, Auto-Unpack, Cover, Tag, Cache) |
| `/pulse` | `/health` | **System Pulse** (Engine, CPU/RAM, Disk, Aria2, FloodWait Shield) |
| `/engine` | — | Switch **Butcher Engine v2.0** profile (`Turbo` / `Balanced` / `Stealth`) |
| `/pack <links>` | `/album` | Force **Media Pack** mode (up to 10 videos per pack) |
| `/audio <link>` | `/mp3` | Extract **Studio MP3** audio with cover & ID3 tags |
| `/abort` | `/cancelall` | Abort all your active and queued jobs |
| `/cover` | `/setthumb` | Reply to or send an image to arm custom cover |
| `/uncover` | `/clearthumb` | Reset custom cover |
| `/tag <text>` | `/setcaption` | Arm custom caption tag |
| `/autoclean [on/off]` | `/autodelete`, `/autodel` | Toggle auto-deletion of link messages after delivery |
| `/vault <id/link>` | `/setdump`, `/dump` | Configure or inspect **Vault Relay** (Option B) |
| `/unvault` | `/cleardump` | Disconnect Vault Relay and revert to Direct mode |
| `/guide` | `/help` | Expandable **Command Matrix** |

---

## Local Setup (Windows / Linux)

### 1. Prerequisites
- Python 3.10+ (3.11–3.13 recommended for Kurigram/tgcrypto parity)
- `ffmpeg` and `ffprobe` on `PATH`
- Optional: `aria2c` and `7z`/`p7zip` for fastest downloads and `.rar`/`.7z`/encrypted archives

### 2. Installation
```bash
git clone https://github.com/levithebutcher/timepaas-bot.git
cd timepaas-bot
pip install -r requirements.txt
playwright install chromium --with-deps
```

### 3. Configuration
Copy `.env.example` to `.env` and fill in your Telegram API credentials:
```ini
API_ID=your_api_id
API_HASH=your_api_hash
BOT_TOKEN=your_bot_token
ADMIN_IDS=your_telegram_user_id
DUMP_CHANNEL_ID=
MAX_CONCURRENT_TASKS=8
MAX_USER_TASKS=50
PROGRESS_UPDATE_INTERVAL=4
VERIFY_SSL=true
```

### 4. Run
```bash
python -m bot.main
```

---

## Security & Privacy

Never commit `.env`, `*.session`, `*.db`, `data/`, or notebooks containing credentials. Run `python tests/test_credentials_leak.py` before pushing changes.

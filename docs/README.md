# telegram-share-bot

Share videos, clips, audio, and TikTok photo slideshows as native Telegram messages. Paste a media link in a private chat with the bot, or type `@YourBot <media-url>` in another chat. The bot prepares the file and sends it where you chose to share it. It does not need to join the target chat.


## See the sharing flow

```text
[Text placeholder for a future demo — no image or GIF]
Paste a link → choose a result → native media appears
```

In private chat the bot follows your saved format or asks you to choose Video or Audio. Public X post links always offer a third option, **Post**, in private chat and inline.


## What it can share

- Videos and audio from YouTube, TikTok, Instagram, X, Reddit, Facebook, etc. links.
- YouTube clips from a time range, with a choice to share the clip or full video.
- TikTok photo slideshows as video, or their soundtrack as audio when available.
- Media fitted to Telegram's upload limit, with Auto, Best, and Balanced video quality settings.
- Previously prepared media from its cache (caching Telegram video ids) when compatible with the selected format and quality.

The bot works in private chats, groups, and channels through inline mode. Supported content and quality depend on what the source makes available.


## BotFather setup (required)

1. Open [@BotFather](https://t.me/BotFather) in Telegram.
2. Send `/newbot`, choose a display name and a username ending in `bot`.
3. Copy the bot token into `.env` as `BOT_TOKEN`.
4. Enable inline mode:
   - `/setinline` → select your bot → set placeholder text, e.g. `Paste a media URL…`
5. **Enable inline feedback** (required for downloads to finish after you tap a result):
   - `/setinlinefeedback` → select your bot → enable (100% is fine)

Without `/setinline`, the bot will not appear when users type `@YourBot`.
Without `/setinlinefeedback`, the bot cannot learn which result you chose, so the media never replaces the placeholder.


## Docker setup (Recommended)

1. Configure `.env`:
   ```bash
   cp .env.example .env
   # Edit .env: BOT_TOKEN, STORAGE_CHAT_ID, and ALLOWED_USER_IDS (or ALLOW_PUBLIC=true)
   ```

   **Access control is mandatory.** Set `ALLOWED_USER_IDS` to your Telegram user id(s), or explicitly set `ALLOW_PUBLIC=true` if you intend to run an open downloader.

   **Storage chat privacy:** set `STORAGE_CHAT_ID` to your private user id (or a private channel only you can read). Do not use a shared group — every downloaded file is briefly uploaded there. The bot refuses non-private storage chats unless `ALLOW_SHARED_STORAGE=true`.

2. Create host dirs and fix ownership (container runs as uid/gid `1000`):
   ```bash
   mkdir -p downloads data logs
   sudo chown -R 1000:1000 ./downloads ./data ./logs
   ```
   On Windows this step is usually unnecessary; on Linux bind mounts owned by `root` will cause `PermissionDenied` when the bot writes downloads or logs.

3. Start the container in the background:
   ```bash
   docker compose up -d
   ```

   Compose drops Linux capabilities, runs a read-only root filesystem (with writable `downloads`/`data`/`logs` mounts and `/tmp`), and health-checks reachability of `api.telegram.org`. Back up `./data` to preserve per-user sharing preferences. For stronger SSRF defense, also restrict the host/container egress firewall to HTTPS destinations you trust (Telegram API + media CDNs).

4. **Accessing logs**:
   - Live stream in console:
     ```bash
     docker compose logs -f
     ```
   - Direct file access on host:
     Set `LOG_FILE=logs/bot.log` to enable file logging. The active file rolls on the first write of a new UTC day, on startup after a date change or at `LOG_MAX_FILE_MB` (10 MiB). Archives in `logs/archive/` include the filename, date and sequence. Gzip is enabled unless `LOG_COMPRESS=false`. Startup and rotation prune owned archives after `LOG_RETENTION_DAYS` (30) or to fit `LOG_MAX_TOTAL_MB` (100 MiB, including reserved active space). Existing numbered backups, Docker console logs and unrelated files are managed separately.

     Open `./logs/bot.log` in your editor. Each send logs its start and outcome with an `op` ID, provider, route and format. The outcome includes elapsed time, cache result and available media details or failure category. Use `LOG_LEVEL=DEBUG` for stage timing, transfer progress, metadata and audio analysis. Warnings and errors remain visible in both modes. Use the `op` ID to correlate stages and upload retries. Send events omit Telegram user IDs and captions. Look for `source=` on the `stage=start` line for private and inline sends. Recognized YouTube, TikTok, Instagram and X posts show canonical links. Other links show only the host. Signed links, credentials, bot tokens and URLs in ordinary log messages are redacted. Exception tracebacks retain exception types and stack locations while omitting exception messages and source lines. Known polling transport and gateway failures produce concise warnings. Unexpected application errors retain sanitized tracebacks. Routine polling requests are hidden.
   - Health: `docker compose ps` should show the bot as `healthy` after startup.

5. Stop or restart:
   ```bash
   docker compose restart
   docker compose down
   ```

6. Update to the latest image:
   ```bash
   docker compose pull
   docker compose up -d
   ```
   `pull` fetches the new image; `up -d` recreates the container if the image changed. To apply `.env` changes without pulling, use `docker compose up -d --force-recreate --pull never`.


## Local setup

```powershell
# from the project root
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
git config core.hooksPath .githooks
copy .env.example .env
```

`core.hooksPath` points Git at the repo’s `.githooks/pre-commit` script (LF line endings — required on Windows). That hook runs **ruff** and **mypy --strict -p telegram_share_bot** (same as CI) before each commit. Run `pre-commit run --all-files` to check everything without committing.

Edit `.env`:

1. Set `BOT_TOKEN` from BotFather.
2. Set `STORAGE_CHAT_ID` to a **private** chat the bot can write to (your user id works after you `/start` the bot once).
3. Set `ALLOWED_USER_IDS` to your Telegram user id (comma-separated for multiple). Or set `ALLOW_PUBLIC=true` only if you want an open bot.

Run:

```powershell
python -m telegram_share_bot
```

Open a private chat with the bot, send `/start`, then in any other chat type:

```text
@YourBot https://youtube.com/watch?v=…
```

With `CAPTION_MODE=custom`, append a caption after the link:

```text
@YourBot https://youtube.com/watch?v=… optional caption text
```

For a YouTube **clip**, either:

- put an absolute time range as the first token after the link (`start-end`, e.g. `1:20-2:05` or `90-150`), or
- use a share link with `?t=` / `start=` and a following duration in **seconds** (e.g. `?t=2022` + `30` → clip from 33:42 for 30 seconds), or
- use `?t=` / `start=` alone to choose a clip from that start through the end of the video (still offers full video as the other choice).

### Sharing X posts

Polls in a post or its quote show the latest results available from FxEmbed when shared, including vote percentages, total votes and the remaining time or final status when available. The shared image or video is a snapshot. Share the link again to refresh it. Vote on X itself.

For a public link such as `https://x.com/example/status/123`, choose **Post** or send `/post <link>` privately. You can optionally add `post - Render a public X post` to the BotFather command list. A numbered `/video/1` URL keeps Video and Audio choices. A `/photo/1` URL sends only the selected photo.

The post view includes the author, text, available counts, UTC timestamp and up to one quoted post. Text and single images are sent as Telegram photos. Videos play within the post. Multiple images advance every two seconds, mixed attachments play in order, and long text scrolls in a video. Size, duration and processing limits still apply.

Open `/settings` → **Configure X posts** for Dark or Light and Original, Translated or Both. Tap the current language to expand the choices. A local sample illustrates the selected appearance. If Telegram rejects the image, the bot retries with a text preview. Reset restores Dark and Translated with English. Missing translations fall back to the original.

Rendering and numbered photos use the third-party FxEmbed service. For Video and Audio, the bot also checks FxEmbed when yt-dlp reports a missing X video. A numbered link keeps its original attachment position, including photos. The bot checks public metadata and downloads only direct MP4s from the X video CDN. Access errors do not trigger this fallback. The bot requests the public post ID and, when needed, the target language. It downloads media from X CDN hosts. It checks metadata before reusing a rendered Telegram file so visible changes can refresh the result. Private or unavailable posts cannot be rendered. Local installations need `pango-view`, Noto fonts and FFmpeg. The Docker image includes them.

### Format and quality

Inline mode offers explicit Video and Audio results; YouTube clip links also offer clip and full-length versions in both formats. In a private chat, paste a link to use your saved format default, or choose from the menu when it is set to **Not specified**. Use `/settings` to set quality (Auto, Best, or Balanced), caption (Custom, Media title or Off), and format (Ask, Video or Audio). **Custom** uses text you add after the link or clip range; without that text, it sends no caption. **Media title** shows the title as a link to the original video. An explicit caption overrides Media title. **Off** suppresses even explicit captions. The bottom **Reset to default** button restores Auto quality, the bot's configured caption behavior, and Not specified format. Auto starts with the best source and switches quality when the estimated download exceeds 45 seconds by default. Best never steps down to another source format and reports when that source cannot fit Telegram. Balanced favors a good picture with a smaller download. Quality preferences are not literal height caps. `/video`, `/video best`, `/video balanced`, and `/audio` provide explicit per-request choices.

```text
@YourBot https://youtube.com/watch?v=… 1:20-2:05
@YourBot https://youtube.com/watch?v=… 1:20-2:05 optional caption
@YourBot https://youtu.be/…?t=2022 30
@YourBot https://youtu.be/…?t=2022 30 optional caption
@YourBot https://youtu.be/…?t=2022
```

Tap a format or clip result. A placeholder appears first; the bot prepares the media in the background and replaces it with the file. Tap **Cancel** to stop and clear the placeholder.

## How it works

1. Telegram sends an `inline_query` with the URL.
2. The bot answers **immediately** with a placeholder article (Telegram rejects answers that take too long).
3. When you tap the result, Telegram sends `chosen_inline_result` (needs `/setinlinefeedback`).
4. The bot downloads via `yt-dlp`, uploads to `STORAGE_CHAT_ID` for a `file_id`, deletes that storage message, then edits the inline message to the media. Auto video selection tries the highest feasible source first and steps down on a slow transfer or oversized output. Best stays on the top source format; Balanced prefers its target when available and may try the best alternative. Both can use at most two bounded `ffmpeg` optimization attempts to meet Telegram's size limit. Audio selection downloads an audio-only stream and prepares native Telegram audio; YouTube clips and TikTok slideshow soundtracks are supported when the source provides audio. Telegram direct URL imports are used for eligible audio streams and fall back to local delivery if Telegram rejects the URL.

Inline requests and their Cancel/Retry ownership are held in memory. A bot restart drops in-progress work and its old buttons cannot resume it; send the link again to start a new request.

## Limits

- Video and animation uploads include their final display dimensions to preserve portrait and landscape proportions. If Telegram reports invalid proportions, the bot returns a retryable error and does not cache that upload. Upgrading to `1.4.20` refreshes older cached videos and animations on their next send; audio cache entries and saved settings are preserved.
- Video outputs are checked with bundled `ffmpeg` before sending. Compatible files that fit are kept intact. When encoding is needed, the bot preserves the source dimensions and targets the available size budget, with at most two attempts from the original source. Best can fail if its source exceeds the download bound; it never silently substitutes a lower source. Local installations need `ffmpeg`; Docker includes it.
- Max file size ≈ 45 MB (Telegram Bot API upload limit is 50 MB). Video quality is adapted to fit this limit rather than capped at one fixed resolution.
- Download preparation defaults to 120 seconds, including queue wait, metadata discovery, and source transfer; source transfers are bounded to twice the output size limit.
- Auto video checks elapsed time and transferred bytes from five seconds onward. `MAX_ESTIMATED_DOWNLOAD_SECONDS=45` sets the projected total download target; `0` disables this speed-based step-down. Every retry shares the 120-second overall deadline. Best and Balanced use the full deadline without Auto's speed-based step-down. Best does not change source format; Balanced may fall back when its preferred format cannot be delivered.
- Global media work defaults to 6 active jobs, with up to four waiting jobs per active slot and a 30-second maximum queue wait. Each user may have 3 active requests. Set either concurrency limit to `0` to disable it. The per-user cooldown defaults to 2 seconds. If a download times out or is cancelled while its worker is still running, it continues to occupy capacity until that worker exits.
- Each user may make 10 download requests per rolling 60-second window by default (`MAX_DOWNLOADS_PER_MINUTE`); rejected requests due to cooldown or active-download limits count too. Set it to `0` to disable this rate limit.
- New full video and audio requests are limited to 30 minutes when source metadata provides a duration (`MAX_MEDIA_DURATION_SECONDS=1800`). Set `0` to disable this limit. Short YouTube clips from longer videos remain available under the 10-minute clip limit. Unknown durations still have the byte and timeout limits.
- User URLs are limited to YouTube / X / Instagram / TikTok / Reddit / Facebook by default (`ALLOWED_MEDIA_HOSTS=*` allows any host).
- TikTok (including `vm.tiktok.com` / `vt.tiktok.com` short links) needs `curl-cffi` for browser impersonation — it is pinned in `requirements.txt`.
- TikTok **photo posts** (image slideshows with sound) can be sent as a slideshow video or as the original soundtrack when present. Video slideshows are compiled into MP4 via `ffmpeg`: each image is shown for about `SLIDESHOW_SLIDE_MS` (default 2500 ms). `SLIDESHOW_IMAGES_LOOP=true` (default) makes the video match the **full** audio track and loops images to fill it; `false` shows each image once then trims the audio (a single-image post still uses the full audio). Multi-image posts get TikTok-style page dots at the bottom. At most `SLIDESHOW_MAX_IMAGES` (default 35) images are included. The Docker image already ships a static `ffmpeg`.
- `HTTPS_ONLY` defaults to true (set `false` to allow plain `http://` media URLs).
- Captions: `CAPTION_MODE=media` (default, linked media title for user sends), `custom` (only text after the URL), or `off` (no captions) sets the behavior for users who have not chosen a caption preference or have reset their settings. Custom captions are plain text, max 1024 characters, not stored in the media cache, and not sent to `STORAGE_CHAT_ID`.
- Per-user settings: `/settings` saves preferences in `./data/user_settings.db`, separate from temporary downloads. Back up `./data` to retain them; the directory is mounted at `/app/data` in Docker and ignored by Git.
- Media cache: Telegram file IDs are stored in `./downloads/media_cache.db` by default (or `CACHE_DB_PATH`). It is disposable and is pruned to about 10,000 least-recently-used entries over periodic maintenance. Losing it may cause media to download again; it does not erase user preferences.
- YouTube clips: optional `start-end` after the link, or `?t=` / `start=` on the URL plus a duration in seconds, or `?t=` alone (from start to end). Max clip length 10 minutes. Requires `ffmpeg` (already in the Docker image). When suitable HLS streams are available, video and audio are fetched separately and combined locally to avoid slow section transfers.
- Unsupported or oversize URLs replace the placeholder with an error message.

## Notes

- Users should `/start` the bot once before relying on inline mode.
- Respect platform Terms of Service for downloaded content; this project is for personal/lightweight use.
- Previously uploaded videos are reused when their recorded output quality is compatible with the requested policy. Auto prefers a cached Best upload when it is at least as good as the cached Auto upload. Clip ranges and full videos remain separate cache entries; captions are applied when sent.
- Source links containing a username or password are rejected before previews or downloads. The bot does not echo those credentials in messages or logs; signed media URLs produced internally by extractors remain usable and are not stored in the shared media cache.

## Persistent data, backups, and cache repair

`./data/user_settings.db` contains users' saved preferences and should be backed up. `./downloads/media_cache.db` contains reusable Telegram file IDs and can be rebuilt if needed. Keep the two databases separate when backing up or repairing them.

For a stopped-bot backup, stop the bot cleanly and copy each database along with any matching `-wal`, `-shm`, or `-journal` sidecar files that remain. For a live backup, use SQLite's online backup API for each database; copying only a live `.db` file may omit committed changes still in its WAL. Do not remove or rename SQLite sidecars while the bot is running.

The media cache is optional. If SQLite reports that it is corrupt or inaccessible, the bot disables cache use and continues serving new requests. Stop the bot before repair, keep a backup of `./data` and the cache files, then move only `media_cache.db` and its matching sidecars aside as one set before restarting. The bot will create an empty media cache. Never remove `./data/user_settings.db` as part of cache repair. If the error reports a lock, first check that only one bot process is using the database; a lock does not mean the database should be reset.

## Quiet audio

Quiet tracks are automatically adjusted in videos, clips, slideshow soundtracks, and audio downloads. The bot measures the whole track first, adjusts only tracks below -20 LUFS, and aims for -16 LUFS while limiting the requested loudness increase to 24 LU. Exceptionally quiet tracks may therefore remain below the target. Peak limiting controls loud transients; this can reduce the difference between quiet and loud passages. An extra peak margin allows for AAC encoding. Loud tracks, silence, and media without audio are left unchanged.

Video is copied without re-encoding; adjusted audio is encoded as AAC. Analysis adds processing time within the existing download deadline. The result must still fit the configured upload limit. A normalization failure reports an error with Retry rather than silently sending an unprocessed file. This improves audibility; it cannot recover missing sound or remove background noise.

Set `NORMALIZE_QUIET_AUDIO=false` in `.env` to preserve original volume, then recreate the container. Each mode uses separate cache entries, including inline previews, so previously cached quiet files do not bypass normalization. Existing cache entries remain available when normalization is disabled. No new Docker packages are required.

## Optional outbound proxy

Leave `HTTP_PROXY` unset or empty for direct networking. To route the bot's Telegram API calls, polling, uploads, previews, source requests, media downloads, and clip transfers through an HTTP(S) forward proxy, set:

```dotenv
HTTP_PROXY=http://username:password@proxy-host:3128
PROXY_DNS_PROTECTION=true
# Optional compatible HTTPS DNS-JSON resolver:
PROXY_DNS_URL=https://cloudflare-dns.com/dns-query
```

Credentials are optional; percent-encode reserved characters in usernames/passwords. Recreate the container after configuration changes. A proxy running on the Docker Desktop host is typically reached through `host.docker.internal`, not `127.0.0.1` (which refers to the bot container). Only the proxy endpoint itself may require host DNS; use its IP address if local DNS is unavailable. The configured proxy takes precedence over `HTTPS_PROXY`, `ALL_PROXY`, and `NO_PROXY`; there is no automatic direct fallback. The bot temporarily clears inherited `NO_PROXY` settings while proxy mode runs, including for external downloaders, and restores them on shutdown.

With a proxy, DNS protection is enabled by default. The bot makes encrypted DNS queries through that proxy, validates all returned destination addresses, and tunnels connections to checked public IPs. Cloudflare is the default provider: its public resolver is free and requires no account or API key. A custom `PROXY_DNS_URL` must implement Cloudflare/Google-compatible DNS-JSON responses. The proxy must support CONNECT to numeric IP addresses, including the required destination ports. No additional service, published port, Python package, or system package is required. Resolver failures fail the request; they do not trigger local DNS or direct connections. Cached DNS answers reduce lookup overhead. Use a stable proxy exit where possible: rotating exits can invalidate source URLs tied to an IP address. Cloudflare/provider lookups are only used when a proxy and protection are both enabled.

Set `PROXY_DNS_PROTECTION=false` to let the proxy resolve destination domains itself. This disables the external DNS provider, not DNS resolution. The bot still rejects obvious private IP literals and internal hostnames, but cannot verify domain answers at the proxy. A malicious domain, DNS rebinding, or redirect can then reach private/internal services accessible from that proxy, potentially exposing data or making unintended requests. HTTPS certificate checks and the media host allowlist still apply, but do not replace destination-address validation. Use this opt-out only with a trusted proxy that enforces public-only egress for both HTTP and CONNECT traffic. It does not affect direct mode's existing DNS safeguards.

The bot does not forward user media URLs to Telegram for direct source fetching while proxy mode is enabled. Already prepared cached Telegram media can still be reused. Thumbnail URLs and files fetched independently by Telegram's servers or clients are outside this process and cannot be controlled by its proxy setting.

This setting controls the running bot; Docker image pulls/builds use Docker's own network settings. The included Docker healthcheck uses the same proxy/DNS policy. No network request is made just by constructing the bot's configuration. A dead proxy or resolver can prevent startup/polling; check the bot/container logs. Credentials are redacted in logs; avoid sharing your `.env` or Docker environment output.

## Request history

Set `MONITORING_ENABLED=true` to store sanitized send summaries in `monitoring.db` beside the settings database. This is separate from application logs and contains public media links, so restrict access to the data directory. No captions or Telegram user IDs are stored. The bot keeps up to 100 recent operations for 30 minutes in memory and writes finished sends in batches. A crash or unavailable storage can lose recent monitoring events without stopping delivery.

History expires after 30 days or 20,000 requests, whichever comes first. The detailed stage timeline for each operation, including failed requests, expires after seven days. Configure `MONITORING_DAYS`, `MONITORING_MAX_REQUESTS` and `LOG_DIAGNOSTICS_RETENTION_DAYS` to adjust these limits. SQLite reuses freed pages. Maintenance runs at startup, on writes and hourly while idle.

### Private monitoring

Set `ADMIN_USER_IDS` to a comma-separated list of numeric Telegram user IDs and restart. This enables history and the private `/admin` command for those accounts only. It never inherits ordinary sharing permissions. Missing or malformed lists grant no access. Keep the command out of the public BotFather menu.

Use Requests or Issues, filter by provider, then tap a number for the source and stage timeline. Archive browses UTC dates within retained history. Statistics covers today, seven days or 30 days. System reports disk space, storage health and the latest 100 warning and error locations since startup. It omits free-form messages and exception text. Live activity updates on changes for five minutes and supports pause and resume. Panels expire after 15 minutes or when replaced. Close clears the panel. Telegram can retain old messages after expiry. Open diagnostics only on trusted devices.

Use **← Overview** to leave live activity, including while paused. Short reports and alerts have a **Copy** button. For longer reports, **Send copyable code block** sends the visible page as a separate, unprotected message to your private chat. It can be copied or forwarded and remains after closing the panel. Check for source links before sharing.

Monitoring is read-only. Protected messages reduce forwarding, but anyone with access to the authorized Telegram account may read them. Access attempts are logged separately under the admin audit logger without account IDs. No raw file or shell access is exposed.

The settings, X preferences, admin overview and retained diagnostic reports use native Telegram Rich Messages with embedded buttons. No Premium subscription is needed. If the Bot API rejects a rich panel, the bot uses the conventional keyboard layout. Older clients may require an update to display rich controls.

### Diagnostic reports

In a private `/admin` panel, inspect a recent issue or select a send under Requests or Issues. Expand the timeline, processing details, settings and environment in the protected report. **Full report** sends a separate copyable code block. **Download .txt** sends the same UTF-8 snapshot as a document. Reports longer than 4,000 UTF-16 units automatically use a file. Both exports are deliberately forwardable. Review public source links before sharing. Closing the panel or expiring a snapshot does not erase exported Telegram messages.

New sends capture their effective settings, version, sanitized link, timing, delivery path and available media measurements before cleanup. Public X links retain numbered video and photo positions. Reports distinguish recognized yt-dlp attachment errors from the outcome of an FxEmbed recovery attempt. Failure snapshots include exception classes and module locations without exception messages, raw subprocess output, credentials, private captions or Telegram identifiers. Worker facts are bounded to 48 entries. Cache hits have fewer measurements. Disk space is sampled when the history batch is written. Existing history has no retroactive snapshots.

Snapshots live in the monitoring database and follow `LOG_DIAGNOSTICS_RETENTION_DAYS` (seven days by default), capped by request retention. The release image records the Git revision. For local builds pass `--build-arg BOT_REVISION=<commit SHA>` to Docker Compose build if needed. Unknown revisions are explicitly labeled.

### Incident alerts

With administrators configured, alerts default to enabled. Set `MONITORING_ALERTS=false` to disable them. Each administrator must first open the bot privately. Alerts go only to those accounts, without source links or message text. A provider incident opens after `ALERT_FAILURE_COUNT` failures (default 5, maximum 100) within ten minutes and resolves after three consecutive successful sends. Errors are grouped over ten minutes. Unclean restarts, an unavailable history database, free space below 512 MiB, sustained queueing and a minute without successful Telegram polling are also monitored. Recovery is reported when a condition clears.

Enable `ALERT_DAILY_SUMMARY=true` for a summary of the previous UTC day at midnight. Notifications are best effort. A stopped process cannot report itself until restart, and Telegram outages may delay delivery. The bounded in-memory notification backlog and open incidents reset on restart.

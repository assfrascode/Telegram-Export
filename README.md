# tg-config-exporter

Sequential, config-only Telegram chat/group exporter using Telethon.

This version intentionally exports chats one after another. It uses one Telethon takeout context for the whole run, so it does **not** try to start multiple takeout sessions in parallel.

## What it creates

For every configured chat:

```text
exports/telegram_export_YYYYMMDD_HHMMSS/
  result.json                    # combined Telegram-like JSON
  index.html                     # links to each chat, if html: true
  chats/
    chat_01_Group Name/
      result.json                # single-chat JSON
      messages.html              # simple offline HTML
      css/style.css
      photos/
      video_files/
      voice_messages/
      audio_files/
      animation_files/
      stickers/
      files/
  zips/
    chat_01_Group Name.zip       # one ZIP per chat, if zip_per_chat: true
  telegram_export_YYYYMMDD_HHMMSS.zip  # combined ZIP, if zip_all: true
```

The structure is close to Telegram Desktop export conventions: JSON plus media folders and relative media paths. It is not byte-identical to Telegram Desktop because Telethon does not call Telegram Desktop's internal exporter or HTML renderer.

## Install

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install -e .
```

Optional speed-up for encrypted Telegram file transfers:

```bash
pip install cryptg
```

## Configure

Copy and edit the config:

```bash
cp config.example.yaml config.yaml
```

Minimum config:

```yaml
telegram:
  api_id: 123456
  api_hash: "your_api_hash"
  phone: "+491234567890"
  session: "telegram-exporter.session"

takeout:
  enabled: true
  finalize: true
  resume_existing: true
  fallback_without_takeout: false

export:
  output_dir: "exports"
  since: "2 weeks ago"
  until: null
  no_media: false
  html: true
  zip_all: true
  zip_per_chat: true
  resolve_senders: true
  chats:
    - "@example_group"
    - -1001234567890
```

## Run

From the directory containing `config.yaml`:

```bash
tg-export-from-config
```

Or without installing the script entry point:

```bash
python -m tg_config_exporter
```

You can also pass an explicit config path:

```bash
tg-export-from-config /path/to/config.yaml
```

## Date filters

Supported examples:

```yaml
since: "2 weeks ago"
since: "14d"
since: "last 30 days"
since: "2026-05-01"
since: "2026-05-01T12:00:00+02:00"
until: "now"
until: "2026-05-31T23:59:59+02:00"
```

The exporter iterates newest-to-oldest and stops when it reaches `since`, so recent-window exports do not need to scan the entire chat history.

## Takeout behavior

- `takeout.enabled: true` starts one takeout context for the whole export.
- `takeout.finalize: true` finishes the takeout on successful exit.
- `takeout.resume_existing: true` reuses a takeout ID left in the Telethon session file after a crashed/interrupted run.
- `takeout.fallback_without_takeout: false` fails rather than silently using the normal client if Telegram says you must wait before starting takeout.

If Telegram reports a takeout wait, either run again later or set:

```yaml
takeout:
  fallback_without_takeout: true
```

## Exported metadata

The JSON includes best-effort fields for:

- message ID and date
- sender name and sender ID
- replies
- edited timestamp
- forwarded-from metadata
- reactions exposed by Telegram/Telethon
- views and grouped album ID
- text entities
- media path, MIME type, size, width/height, duration, sticker emoji where available

## Notes

- The first login may require entering a Telegram login code in the terminal. Later runs use the saved `.session` file.
- Do not run two exporter processes with the same session file at the same time.
- Secret chats are not available through Telegram cloud APIs.
- For very large exports, keep `takeout.finalize: true` unless you intentionally want to preserve and resume the same takeout session.


## Takeout media size

When `export.no_media: false`, Telethon requires takeout to receive both `files: true` and `max_file_size`. The config includes:

```yaml
takeout:
  max_file_size: 4294967296
```

This means “include media files up to 4 GiB each”. Set a lower value to skip very large media.

## Stale takeout state recovery

If an interrupted run leaves a bad `takeout_id` in the Telethon session, older builds could fail with:

```text
struct.error: required argument is not an integer
```

This build normalizes the stored `takeout_id` before using it. Non-integer/stale values are cleared automatically and a fresh takeout is started. If Telegram reports that a resumed takeout is invalid during the first request, the exporter clears the stored id and retries once with a fresh takeout session.

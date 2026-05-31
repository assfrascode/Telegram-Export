from __future__ import annotations

import argparse
import asyncio
import html
import json
import logging
import os
import re
import shutil
import struct
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Iterable

import yaml
from telethon import TelegramClient, errors, utils

LOG = logging.getLogger("tg_config_exporter")


@dataclass(frozen=True)
class ChatTarget:
    ref: str | int
    title_override: str | None = None


@dataclass(frozen=True)
class ExportConfig:
    api_id: int
    api_hash: str
    phone: str | None
    password: str | None
    session: str
    chats: list[ChatTarget]
    output_dir: Path
    since: datetime | None
    until: datetime | None
    no_media: bool
    html: bool
    zip_all: bool
    zip_per_chat: bool
    use_takeout: bool
    finalize_takeout: bool
    resume_existing_takeout: bool
    fallback_without_takeout: bool
    takeout_max_file_size: int
    resolve_senders: bool
    limit: int | None
    flood_sleep_threshold: int
    message_wait_time: float
    progress_every: int
    log_level: str
    overwrite: bool


class SenderCache:
    def __init__(self, resolve_senders: bool):
        self.resolve_senders = resolve_senders
        self._cache: dict[int, Any] = {}

    async def get(self, message: Any) -> Any | None:
        sender_id = getattr(message, "sender_id", None)
        sender = getattr(message, "sender", None)
        if sender is not None:
            return sender
        if not self.resolve_senders or sender_id is None:
            return None
        if sender_id in self._cache:
            return self._cache[sender_id]
        try:
            sender = await message.get_sender()
        except Exception as exc:  # noqa: BLE001
            LOG.debug("Could not resolve sender for message %s: %s", getattr(message, "id", "?"), exc)
            sender = None
        if sender is not None:
            self._cache[sender_id] = sender
        return sender


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.astimezone()
    return value.astimezone(timezone.utc)


def dt_to_iso(value: datetime | None) -> str | None:
    value = ensure_utc(value)
    if value is None:
        return None
    return value.isoformat().replace("+00:00", "Z")


def dt_to_unix_string(value: datetime | None) -> str | None:
    value = ensure_utc(value)
    if value is None:
        return None
    return str(int(value.timestamp()))


def parse_date_expression(value: Any, now: datetime | None = None) -> datetime | None:
    """Parse ISO dates and practical relative expressions.

    Accepted examples:
      - 2026-05-31
      - 2026-05-31T12:30:00+02:00
      - 2 weeks ago
      - last 2 weeks
      - 14d, 48h, 30m
      - yesterday, today, now
    """
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None

    now = ensure_utc(now or utc_now())
    assert now is not None
    text = raw.lower().strip()

    if text == "now":
        return now
    if text == "today":
        local = datetime.now().astimezone()
        return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    if text == "yesterday":
        local = datetime.now().astimezone() - timedelta(days=1)
        return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)

    compact = re.fullmatch(r"(\d+)\s*(mo|[mhdwy])", text, re.IGNORECASE)
    verbose = re.fullmatch(
        r"(?:last\s+)?(\d+)\s*(minute|minutes|min|hour|hours|day|days|week|weeks|month|months|year|years)(?:\s+ago)?",
        text,
    )
    if compact or verbose:
        if compact:
            amount = int(compact.group(1))
            unit = compact.group(2)
        else:
            amount = int(verbose.group(1))
            unit = verbose.group(2)
        return now - timedelta_from_unit(amount, unit)

    single_last = re.fullmatch(r"last\s+(minute|hour|day|week|month|year)", text)
    if single_last:
        return now - timedelta_from_unit(1, single_last.group(1))

    try:
        iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        parsed = datetime.fromisoformat(iso)
        if parsed.tzinfo is None:
            parsed = parsed.astimezone()
        return parsed.astimezone(timezone.utc)
    except ValueError as exc:
        raise ValueError(f"Could not parse date expression: {raw!r}") from exc


def timedelta_from_unit(amount: int, unit: str) -> timedelta:
    unit = unit.lower()
    if unit in {"m", "minute", "minutes", "min"}:
        return timedelta(minutes=amount)
    if unit in {"h", "hour", "hours"}:
        return timedelta(hours=amount)
    if unit in {"d", "day", "days"}:
        return timedelta(days=amount)
    if unit in {"w", "week", "weeks"}:
        return timedelta(weeks=amount)
    if unit in {"mo", "month", "months"}:
        return timedelta(days=30 * amount)
    if unit in {"y", "year", "years"}:
        return timedelta(days=365 * amount)
    raise ValueError(f"Unsupported date unit: {unit!r}")


def load_yaml_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise SystemExit(f"Config file not found: {path}. Copy config.example.yaml to config.yaml and edit it.")
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise SystemExit("Config file must contain a YAML object at the top level.")
    return data


def nested_get(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
    cur: Any = data
    for key in keys:
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur[key]
    return cur


def first_present(*values: Any, default: Any = None) -> Any:
    for value in values:
        if value is not None:
            return value
    return default


def parse_chat_ref(value: Any) -> str | int:
    raw = str(value).strip()
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)
    return raw


def parse_chats(raw: Any) -> list[ChatTarget]:
    if not isinstance(raw, list) or not raw:
        raise SystemExit("export.chats must be a non-empty list in config.yaml.")
    chats: list[ChatTarget] = []
    for item in raw:
        if isinstance(item, dict):
            ref = item.get("ref", item.get("id", item.get("username")))
            if ref is None:
                raise SystemExit("Each chat object must contain ref, id, or username.")
            chats.append(ChatTarget(ref=parse_chat_ref(ref), title_override=item.get("title")))
        else:
            chats.append(ChatTarget(ref=parse_chat_ref(item)))
    return chats


def build_config(config_path: Path) -> ExportConfig:
    file_cfg = load_yaml_config(config_path)

    api_id = first_present(nested_get(file_cfg, "telegram", "api_id"), os.getenv("TG_API_ID"))
    api_hash = first_present(nested_get(file_cfg, "telegram", "api_hash"), os.getenv("TG_API_HASH"))
    if api_id is None or api_hash is None:
        raise SystemExit("Missing Telegram API credentials. Set telegram.api_id/api_hash in config.yaml or TG_API_ID/TG_API_HASH.")

    since = parse_date_expression(nested_get(file_cfg, "export", "since"))
    until = parse_date_expression(nested_get(file_cfg, "export", "until"))
    if since and until and since > until:
        raise SystemExit("Date filter is invalid: export.since is later than export.until.")

    return ExportConfig(
        api_id=int(api_id),
        api_hash=str(api_hash),
        phone=first_present(nested_get(file_cfg, "telegram", "phone"), os.getenv("TG_PHONE")),
        password=first_present(nested_get(file_cfg, "telegram", "password"), os.getenv("TG_PASSWORD")),
        session=str(nested_get(file_cfg, "telegram", "session", default="telegram-exporter.session")),
        chats=parse_chats(nested_get(file_cfg, "export", "chats", default=[])),
        output_dir=Path(str(nested_get(file_cfg, "export", "output_dir", default="exports"))).expanduser(),
        since=since,
        until=until,
        no_media=bool(nested_get(file_cfg, "export", "no_media", default=False)),
        html=bool(nested_get(file_cfg, "export", "html", default=True)),
        zip_all=bool(nested_get(file_cfg, "export", "zip_all", default=True)),
        zip_per_chat=bool(nested_get(file_cfg, "export", "zip_per_chat", default=True)),
        use_takeout=bool(nested_get(file_cfg, "takeout", "enabled", default=True)),
        finalize_takeout=bool(nested_get(file_cfg, "takeout", "finalize", default=True)),
        resume_existing_takeout=bool(nested_get(file_cfg, "takeout", "resume_existing", default=True)),
        fallback_without_takeout=bool(nested_get(file_cfg, "takeout", "fallback_without_takeout", default=False)),
        takeout_max_file_size=int(nested_get(file_cfg, "takeout", "max_file_size", default=4 * 1024 * 1024 * 1024)),
        resolve_senders=bool(nested_get(file_cfg, "export", "resolve_senders", default=True)),
        limit=(int(nested_get(file_cfg, "export", "limit")) if nested_get(file_cfg, "export", "limit") is not None else None),
        flood_sleep_threshold=int(nested_get(file_cfg, "telegram", "flood_sleep_threshold", default=60)),
        message_wait_time=float(nested_get(file_cfg, "export", "message_wait_time", default=0.0)),
        progress_every=max(1, int(nested_get(file_cfg, "export", "progress_every", default=250))),
        log_level=str(nested_get(file_cfg, "logging", "level", default="INFO")).upper(),
        overwrite=bool(nested_get(file_cfg, "export", "overwrite", default=False)),
    )


def safe_filename(value: str, fallback: str = "chat") -> str:
    value = re.sub(r"\s+", " ", value).strip()
    value = "".join(c if c.isalnum() or c in "._- ()[]" else "_" for c in value)
    value = value.strip(" ._")
    return value[:120] or fallback


def entity_display_name(entity: Any) -> str:
    if entity is None:
        return ""
    title = getattr(entity, "title", None)
    if title:
        return str(title)
    first = getattr(entity, "first_name", None) or ""
    last = getattr(entity, "last_name", None) or ""
    name = f"{first} {last}".strip()
    if name:
        return name
    username = getattr(entity, "username", None)
    if username:
        return f"@{username}"
    ident = getattr(entity, "id", None)
    return str(ident or "")


def peer_to_export_id(peer: Any) -> str | None:
    if peer is None:
        return None
    try:
        return str(utils.get_peer_id(peer))
    except Exception:  # noqa: BLE001
        return str(peer)


def json_safe(value: Any) -> Any:
    if isinstance(value, datetime):
        return dt_to_iso(value)
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    return str(value)


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, default=json_safe)
        f.write("\n")


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def export_entity_id(entity: Any) -> str | int | None:
    entity_id = getattr(entity, "id", None)
    if entity_id is None:
        return None
    try:
        return utils.get_peer_id(entity)
    except Exception:  # noqa: BLE001
        return entity_id


def extract_entities_raw(message: Any) -> list[dict[str, Any]]:
    entities = getattr(message, "entities", None) or []
    out: list[dict[str, Any]] = []
    for ent in entities:
        item = {"type": ent.__class__.__name__}
        for attr in ("offset", "length", "url", "user_id", "language", "document_id"):
            if hasattr(ent, attr):
                item[attr] = json_safe(getattr(ent, attr))
        out.append(item)
    return out


def entity_type_for_export(ent: Any) -> str:
    name = ent.__class__.__name__.replace("MessageEntity", "").lower()
    mapping = {
        "bold": "bold",
        "italic": "italic",
        "underline": "underline",
        "strike": "strikethrough",
        "code": "code",
        "pre": "pre",
        "url": "link",
        "texturl": "link",
        "mention": "mention",
        "mentionname": "mention_name",
        "hashtag": "hashtag",
        "cashtag": "cashtag",
        "botcommand": "bot_command",
        "email": "email",
        "phone": "phone",
        "customemoji": "custom_emoji",
    }
    return mapping.get(name, name or ent.__class__.__name__)


def extract_text_entities(message: Any, text: str) -> list[dict[str, Any]]:
    # Telegram Desktop exports text_entities as semantic chunks. This is a best-effort
    # representation based on Telethon's offset/length entities.
    entities = sorted(getattr(message, "entities", None) or [], key=lambda e: getattr(e, "offset", 0))
    if not text:
        return []
    if not entities:
        return [{"type": "plain", "text": text}]

    parts: list[dict[str, Any]] = []
    pos = 0
    for ent in entities:
        offset = int(getattr(ent, "offset", 0) or 0)
        length = int(getattr(ent, "length", 0) or 0)
        if offset > pos:
            parts.append({"type": "plain", "text": text[pos:offset]})
        piece = text[offset : offset + length]
        item: dict[str, Any] = {"type": entity_type_for_export(ent), "text": piece}
        for attr in ("url", "user_id", "language", "document_id"):
            if hasattr(ent, attr):
                item[attr] = json_safe(getattr(ent, attr))
        parts.append(item)
        pos = max(pos, offset + length)
    if pos < len(text):
        parts.append({"type": "plain", "text": text[pos:]})
    return parts


def reaction_to_dict(reaction: Any) -> dict[str, Any]:
    if reaction is None:
        return {"type": "unknown"}
    if hasattr(reaction, "emoticon"):
        return {"type": "emoji", "emoji": getattr(reaction, "emoticon")}
    if hasattr(reaction, "document_id"):
        return {"type": "custom_emoji", "document_id": str(getattr(reaction, "document_id"))}
    return {"type": reaction.__class__.__name__, "value": str(reaction)}


def extract_reactions(message: Any) -> list[dict[str, Any]] | None:
    reactions = getattr(message, "reactions", None)
    if reactions is None:
        return None

    result_items = []
    for item in getattr(reactions, "results", None) or []:
        reaction = reaction_to_dict(getattr(item, "reaction", None))
        result_items.append(
            {
                "reaction": reaction,
                "type": reaction.get("type"),
                "emoji": reaction.get("emoji"),
                "document_id": reaction.get("document_id"),
                "count": getattr(item, "count", None),
                "chosen_order": getattr(item, "chosen_order", None),
            }
        )
    return result_items or None


def extract_reaction_details(message: Any) -> dict[str, Any] | None:
    reactions = getattr(message, "reactions", None)
    if reactions is None:
        return None
    recent_items = []
    for item in getattr(reactions, "recent_reactions", None) or []:
        recent_items.append(
            {
                "peer_id": peer_to_export_id(getattr(item, "peer_id", None)),
                "date": dt_to_iso(getattr(item, "date", None)),
                "reaction": reaction_to_dict(getattr(item, "reaction", None)),
            }
        )
    return {
        "can_see_list": getattr(reactions, "can_see_list", None),
        "reactions_as_tags": getattr(reactions, "reactions_as_tags", None),
        "recent_reactions": recent_items,
    }


def extract_forward_info(message: Any) -> dict[str, Any] | None:
    fwd = getattr(message, "fwd_from", None)
    if fwd is None:
        return None
    return {
        "date": dt_to_iso(getattr(fwd, "date", None)),
        "date_unixtime": dt_to_unix_string(getattr(fwd, "date", None)),
        "from_id": peer_to_export_id(getattr(fwd, "from_id", None)),
        "from_name": getattr(fwd, "from_name", None),
        "channel_post": getattr(fwd, "channel_post", None),
        "post_author": getattr(fwd, "post_author", None),
        "saved_from_peer": peer_to_export_id(getattr(fwd, "saved_from_peer", None)),
        "saved_from_msg_id": getattr(fwd, "saved_from_msg_id", None),
        "psa_type": getattr(fwd, "psa_type", None),
    }


def extract_reply_message_id(message: Any) -> int | None:
    reply = getattr(message, "reply_to", None)
    if reply is None:
        return None
    return getattr(reply, "reply_to_msg_id", None)


def extract_reply_details(message: Any) -> dict[str, Any] | None:
    reply = getattr(message, "reply_to", None)
    if reply is None:
        return None
    return {
        "reply_to_msg_id": getattr(reply, "reply_to_msg_id", None),
        "reply_to_peer_id": peer_to_export_id(getattr(reply, "reply_to_peer_id", None)),
        "forum_topic": getattr(reply, "forum_topic", None),
        "reply_to_top_id": getattr(reply, "reply_to_top_id", None),
    }


def extract_file_info(message: Any) -> dict[str, Any] | None:
    file = getattr(message, "file", None)
    if file is None:
        return None
    return {
        "name": getattr(file, "name", None),
        "ext": getattr(file, "ext", None),
        "mime_type": getattr(file, "mime_type", None),
        "size": getattr(file, "size", None),
        "duration": getattr(file, "duration", None),
        "width": getattr(file, "width", None),
        "height": getattr(file, "height", None),
        "emoji": getattr(file, "emoji", None),
    }


def media_folder_and_type(message: Any) -> tuple[str, str, str]:
    if getattr(message, "photo", None):
        return "photos", "photo", "photo"
    if getattr(message, "video", None):
        return "video_files", "file", "video_file"
    if getattr(message, "voice", None):
        return "voice_messages", "file", "voice_message"
    if getattr(message, "audio", None):
        return "audio_files", "file", "audio_file"
    if getattr(message, "sticker", None):
        return "stickers", "file", "sticker"
    if getattr(message, "gif", None):
        return "animation_files", "file", "animation"
    return "files", "file", "file"


def media_stem(message: Any, folder: str) -> str:
    timestamp = ensure_utc(getattr(message, "date", None)) or utc_now()
    stamp = timestamp.strftime("%d-%m-%Y_%H-%M-%S")
    msg_id = int(getattr(message, "id", 0) or 0)
    file_info = extract_file_info(message) or {}
    original_name = file_info.get("name")
    if folder == "photos":
        return f"photo_{msg_id}@{stamp}"
    if folder == "voice_messages":
        return f"audio_{msg_id}@{stamp}"
    if folder == "video_files":
        return f"video_{msg_id}@{stamp}"
    if original_name:
        base = safe_filename(str(original_name), fallback=f"file_{msg_id}")
        return f"{msg_id}_{base}"
    return f"file_{msg_id}@{stamp}"


async def download_media_for_message(
    source_client: TelegramClient,
    message: Any,
    chat_dir: Path,
    no_media: bool,
) -> tuple[str | None, str | None, str | None]:
    if no_media or not getattr(message, "media", None):
        return None, None, None

    folder, field_name, media_type = media_folder_and_type(message)
    media_dir = chat_dir / folder
    media_dir.mkdir(parents=True, exist_ok=True)
    destination = media_dir / media_stem(message, folder)

    try:
        path = await source_client.download_media(message, file=str(destination))
    except errors.FloodWaitError:
        raise
    except Exception as exc:  # noqa: BLE001
        LOG.warning("Media download failed in message %s: %s", getattr(message, "id", "?"), exc)
        return None, None, media_type

    if not path:
        return None, None, media_type

    path_obj = Path(path)
    try:
        local_rel_path = path_obj.relative_to(chat_dir).as_posix()
    except ValueError:
        local_rel_path = f"{folder}/{path_obj.name}"
    return local_rel_path, field_name, media_type


def remove_none(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: remove_none(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [remove_none(v) for v in value]
    return value


async def message_to_record(
    source_client: TelegramClient,
    message: Any,
    chat_dir: Path,
    sender_cache: SenderCache,
    no_media: bool,
) -> dict[str, Any]:
    sender = await sender_cache.get(message)
    local_media_path, media_field, media_type = await download_media_for_message(source_client, message, chat_dir, no_media)

    message_date = ensure_utc(getattr(message, "date", None))
    edit_date = ensure_utc(getattr(message, "edit_date", None))
    text = getattr(message, "message", None) or ""
    forwarded = extract_forward_info(message)
    reply_message_id = extract_reply_message_id(message)
    file_info = extract_file_info(message) or {}

    record: dict[str, Any] = {
        "id": getattr(message, "id", None),
        "type": "message" if not getattr(message, "action", None) else "service",
        "date": dt_to_iso(message_date),
        "date_unixtime": dt_to_unix_string(message_date),
        "from": entity_display_name(sender) or getattr(message, "post_author", None),
        "from_id": str(getattr(message, "sender_id", "")) if getattr(message, "sender_id", None) is not None else None,
        "reply_to_message_id": reply_message_id,
        "text": text,
        "text_entities": extract_text_entities(message, text),
        "text_entities_raw": extract_entities_raw(message),
        "views": getattr(message, "views", None),
        "forwarded_from": (forwarded or {}).get("from_name") or (forwarded or {}).get("from_id") or None,
        "forwarded_from_details": forwarded,
        "reactions": extract_reactions(message),
        "reaction_details": extract_reaction_details(message),
        "grouped_id": str(getattr(message, "grouped_id", "")) if getattr(message, "grouped_id", None) else None,
        "action": getattr(getattr(message, "action", None), "__class__", type(None)).__name__ if getattr(message, "action", None) else None,
        "reply_details": extract_reply_details(message),
        "media_type": media_type,
        "mime_type": file_info.get("mime_type"),
        "file_name": file_info.get("name"),
        "file_size": file_info.get("size"),
        "duration_seconds": file_info.get("duration"),
        "width": file_info.get("width"),
        "height": file_info.get("height"),
        "sticker_emoji": file_info.get("emoji"),
    }

    if edit_date:
        record["edited"] = dt_to_iso(edit_date)
        record["edited_unixtime"] = dt_to_unix_string(edit_date)

    if local_media_path and media_field:
        record[media_field] = local_media_path
        if media_field != "file":
            # Also keep a generic field for easier processing by custom tooling.
            record["file"] = local_media_path

    return remove_none(record)


def copy_record_with_root_paths(record: dict[str, Any], root_chat_prefix: str) -> dict[str, Any]:
    copied = json.loads(json.dumps(record, ensure_ascii=False))
    for key in ("file", "photo", "thumbnail"):
        value = copied.get(key)
        if isinstance(value, str) and value and not value.startswith("chats/"):
            copied[key] = f"{root_chat_prefix}/{value}"
    return copied


def render_message_text(record: dict[str, Any]) -> str:
    text = record.get("text", "")
    if isinstance(text, list):
        text = "".join(str(part.get("text", part)) if isinstance(part, dict) else str(part) for part in text)
    return html.escape(str(text)).replace("\n", "<br>")


def render_reactions(record: dict[str, Any]) -> str:
    reactions = []
    for item in record.get("reactions") or []:
        label = item.get("emoji") or item.get("document_id") or item.get("type", "?")
        reactions.append(f"{html.escape(str(label))} × {html.escape(str(item.get('count', 0)))}")
    return ", ".join(reactions)


def render_chat_html(chat_title: str, records: list[dict[str, Any]], chat_dir: Path) -> None:
    rows: list[str] = []
    for msg in records:
        sender = html.escape(str(msg.get("from", "")))
        date = html.escape(str(msg.get("date", "")))
        text = render_message_text(msg)
        meta_bits: list[str] = []
        if msg.get("edited"):
            meta_bits.append(f"edited {html.escape(str(msg.get('edited', '')))}")
        if msg.get("forwarded_from"):
            meta_bits.append(f"forwarded from {html.escape(str(msg.get('forwarded_from')))}")
        if msg.get("reply_to_message_id"):
            meta_bits.append(f"reply to #{html.escape(str(msg.get('reply_to_message_id')))}")
        reactions = render_reactions(msg)
        if reactions:
            meta_bits.append("reactions: " + reactions)
        media_ref = msg.get("photo") or msg.get("file")
        if media_ref:
            meta_bits.append(f'<a href="{html.escape(str(media_ref))}">media/file</a>')
        meta = " · ".join(meta_bits)
        rows.append(
            "<article class='msg'>"
            f"<div class='hdr'><span class='sender'>{sender}</span><span class='date'>{date}</span></div>"
            f"<div class='text'>{text}</div>"
            f"<div class='meta'>{meta}</div>"
            "</article>"
        )

    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{html.escape(chat_title)}</title>
<link rel="stylesheet" href="css/style.css">
</head>
<body>
<main>
<h1>{html.escape(chat_title)}</h1>
<p>{len(records)} messages exported.</p>
{''.join(rows)}
</main>
</body>
</html>
"""
    write_text(chat_dir / "messages.html", doc)
    write_text(chat_dir / "css" / "style.css", DEFAULT_CSS)


DEFAULT_CSS = """
body { font-family: system-ui, -apple-system, Segoe UI, sans-serif; margin: 2rem; background: #f6f7f8; color: #111; }
main { max-width: 960px; margin: auto; }
.msg { background: white; border: 1px solid #ddd; border-radius: 10px; padding: 12px 14px; margin: 10px 0; }
.hdr { display: flex; justify-content: space-between; gap: 1rem; color: #555; font-size: 0.9rem; }
.sender { font-weight: 650; color: #222; }
.date { white-space: nowrap; }
.text { margin-top: 0.4rem; line-height: 1.45; white-space: normal; overflow-wrap: anywhere; }
.meta { margin-top: 0.5rem; color: #666; font-size: 0.85rem; }
a { color: #1558d6; }
""".strip() + "\n"


def render_index_html(root_dir: Path, export_info: dict[str, Any]) -> None:
    items = []
    for chat in export_info["chats"]["list"]:
        title = html.escape(str(chat["name"]))
        rel = html.escape(str(chat.get("html_path") or chat.get("json_path", "")))
        count = html.escape(str(chat.get("messages_count", 0)))
        items.append(f"<li><a href='{rel}'>{title}</a> — {count} messages</li>")
    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Telegram Export</title>
<style>
body {{ font-family: system-ui, -apple-system, Segoe UI, sans-serif; margin: 2rem; }}
li {{ margin: 0.5rem 0; }}
</style>
</head>
<body>
<h1>Telegram Export</h1>
<p>Exported at {html.escape(str(export_info.get('exported_at', '')))}</p>
<ul>{''.join(items)}</ul>
</body>
</html>
"""
    write_text(root_dir / "index.html", doc)


def make_zip_from_dir(source_dir: Path, dest_base_without_ext: Path) -> Path:
    dest_base_without_ext.parent.mkdir(parents=True, exist_ok=True)
    zip_path = Path(shutil.make_archive(str(dest_base_without_ext), "zip", source_dir))
    return zip_path


async def export_chat(
    entity_client: TelegramClient,
    source_client: TelegramClient,
    target: ChatTarget,
    chat_index: int,
    root_dir: Path,
    config: ExportConfig,
) -> tuple[dict[str, Any], dict[str, Any], Path]:
    entity = await entity_client.get_entity(target.ref)
    title = target.title_override or entity_display_name(entity) or str(target.ref)
    chat_slug = safe_filename(title, fallback=f"chat_{chat_index:02d}")
    chat_folder = f"chat_{chat_index:02d}_{chat_slug}"
    rel_chat_path = f"chats/{chat_folder}"
    chat_dir = root_dir / rel_chat_path
    chat_dir.mkdir(parents=True, exist_ok=True)

    LOG.info("[%d/%d] Exporting %s", chat_index, len(config.chats), title)
    sender_cache = SenderCache(config.resolve_senders)
    records_newest_first: list[dict[str, Any]] = []
    total_seen = 0

    iter_kwargs: dict[str, Any] = {"wait_time": config.message_wait_time}
    if config.limit:
        iter_kwargs["limit"] = int(config.limit)
    if config.until:
        iter_kwargs["offset_date"] = config.until

    async for message in source_client.iter_messages(entity, **iter_kwargs):
        msg_date = ensure_utc(getattr(message, "date", None))
        if config.until and msg_date and msg_date > config.until:
            continue
        if config.since and msg_date and msg_date < config.since:
            break

        total_seen += 1
        record = await message_to_record(source_client, message, chat_dir, sender_cache, config.no_media)
        records_newest_first.append(record)
        if total_seen % config.progress_every == 0:
            LOG.info("%s: %d messages processed", title, total_seen)

    records = list(reversed(records_newest_first))
    chat_export = {
        "name": title,
        "type": entity.__class__.__name__,
        "id": export_entity_id(entity),
        "messages": records,
    }
    if getattr(entity, "username", None):
        chat_export["username"] = getattr(entity, "username")

    write_json(chat_dir / "result.json", chat_export)
    if config.html:
        render_chat_html(title, records, chat_dir)

    if config.zip_per_chat:
        per_chat_zip_dir = root_dir / "zips"
        zip_path = make_zip_from_dir(chat_dir, per_chat_zip_dir / chat_folder)
        LOG.info("Created per-chat ZIP: %s", zip_path)

    LOG.info("Finished %s: %d messages", title, len(records))
    summary = {
        "name": title,
        "type": entity.__class__.__name__,
        "id": export_entity_id(entity),
        "messages_count": len(records),
        "json_path": f"{rel_chat_path}/result.json",
        "zip_path": f"zips/{chat_folder}.zip" if config.zip_per_chat else None,
    }
    if config.html:
        summary["html_path"] = f"{rel_chat_path}/messages.html"
    return remove_none(summary), chat_export, chat_dir


def full_export_chat_object(chat_export: dict[str, Any], rel_chat_path: str) -> dict[str, Any]:
    copied = {k: v for k, v in chat_export.items() if k != "messages"}
    copied["messages"] = [copy_record_with_root_paths(record, rel_chat_path) for record in chat_export.get("messages", [])]
    return copied


async def run_sequential_export(
    client: TelegramClient,
    source_client: TelegramClient,
    config: ExportConfig,
) -> tuple[Path, Path | None]:
    timestamp = utc_now().strftime("%Y%m%d_%H%M%S")
    base_root_dir = config.output_dir / f"telegram_export_{timestamp}"
    root_dir = base_root_dir
    if config.overwrite and root_dir.exists():
        shutil.rmtree(root_dir)
    elif not config.overwrite:
        suffix = 2
        while root_dir.exists():
            root_dir = config.output_dir / f"{base_root_dir.name}_{suffix}"
            suffix += 1
    root_dir.mkdir(parents=True, exist_ok=True)

    summaries: list[dict[str, Any]] = []
    full_chats: list[dict[str, Any]] = []

    for idx, target in enumerate(config.chats, start=1):
        summary, chat_export, chat_dir = await export_chat(client, source_client, target, idx, root_dir, config)
        summaries.append(summary)
        rel_chat_path = summary["json_path"].rsplit("/", 1)[0]
        full_chats.append(full_export_chat_object(chat_export, rel_chat_path))

    export_info = {
        "about": "Custom Telegram export generated with Telethon. Telegram-Desktop-like, not byte-identical to Telegram Desktop exports.",
        "exported_at": dt_to_iso(utc_now()),
        "date_filter": {
            "since": dt_to_iso(config.since),
            "until": dt_to_iso(config.until),
        },
        "settings": {
            "sequential_chats": True,
            "takeout_enabled": config.use_takeout,
            "takeout_finalize": config.finalize_takeout,
            "media_downloaded": not config.no_media,
            "html": config.html,
            "zip_per_chat": config.zip_per_chat,
        },
        "chats": {"list": full_chats},
        "chat_summaries": summaries,
    }
    write_json(root_dir / "result.json", export_info)
    if config.html:
        render_index_html(root_dir, {**export_info, "chats": {"list": summaries}})

    zip_path: Path | None = None
    if config.zip_all:
        zip_path = make_zip_from_dir(root_dir, root_dir)
        LOG.info("Created combined ZIP: %s", zip_path)
    return root_dir, zip_path


class RetryWithFreshTakeout(RuntimeError):
    """Raised when an existing takeout session is unusable and should be replaced."""


def normalize_takeout_id(value: Any) -> int | None:
    """Return a real int takeout id, or None for empty/invalid session state.

    Telethon stores the active takeout id in client.session.takeout_id and later
    serializes it as a signed 64-bit integer. Some interrupted runs can leave a
    non-integer value behind. Passing that value into InvokeWithTakeoutRequest
    causes `struct.error: required argument is not an integer`.
    """
    if value is None or value is False or value is True:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        raw = value.strip()
        if re.fullmatch(r"-?\d+", raw):
            return int(raw)
        return None
    try:
        converted = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return converted


def save_session(client: TelegramClient) -> None:
    save = getattr(client.session, "save", None)
    if callable(save):
        save()


def set_session_takeout_id(client: TelegramClient, takeout_id: int | None) -> None:
    setattr(client.session, "takeout_id", takeout_id)
    save_session(client)


def clear_session_takeout_id(client: TelegramClient, reason: str) -> None:
    previous = getattr(client.session, "takeout_id", None)
    if previous is not None:
        LOG.warning("Clearing stored takeout_id %r: %s", previous, reason)
    set_session_takeout_id(client, None)


def build_takeout_kwargs(config: ExportConfig) -> dict[str, Any]:
    files_enabled = not config.no_media

    # Telethon forwards these parameters to account.InitTakeoutSession.
    # Its TL request requires files and max_file_size to be supplied together:
    # files=True with max_file_size=None raises
    # "files, file_max_size parameters must all be False-y ... or all be True-y".
    takeout_kwargs: dict[str, Any] = {
        "finalize": config.finalize_takeout,
        "chats": True,
        "megagroups": True,
        "channels": True,
    }
    if files_enabled:
        takeout_kwargs["files"] = True
        takeout_kwargs["max_file_size"] = int(config.takeout_max_file_size)
    else:
        takeout_kwargs["files"] = False
    return takeout_kwargs


@asynccontextmanager
async def use_existing_takeout(
    client: TelegramClient,
    config: ExportConfig,
    takeout_id: int,
) -> AsyncIterator[TelegramClient]:
    set_session_takeout_id(client, takeout_id)
    LOG.info("Resuming existing takeout session id from Telethon session: %s", takeout_id)
    try:
        async with client.takeout(finalize=config.finalize_takeout) as takeout:
            yield takeout
    except (struct.error, TypeError) as exc:
        clear_session_takeout_id(client, "stored takeout_id was not usable as a Telegram integer")
        raise RetryWithFreshTakeout("Stored takeout_id was invalid; retrying with a fresh takeout session.") from exc
    except errors.TakeoutInvalidError as exc:
        clear_session_takeout_id(client, "Telegram reported that the stored takeout session is invalid")
        raise RetryWithFreshTakeout("Stored takeout session was invalid; retrying with a fresh takeout session.") from exc


@asynccontextmanager
async def maybe_takeout(client: TelegramClient, config: ExportConfig) -> AsyncIterator[TelegramClient]:
    if not config.use_takeout:
        LOG.info("Takeout disabled; using normal client.")
        yield client
        return

    raw_existing_takeout_id = getattr(client.session, "takeout_id", None)
    existing_takeout_id = normalize_takeout_id(raw_existing_takeout_id)

    if raw_existing_takeout_id is not None and existing_takeout_id is None:
        clear_session_takeout_id(client, "stored takeout_id was not an integer")
    elif existing_takeout_id is not None:
        if config.resume_existing_takeout:
            async with use_existing_takeout(client, config, existing_takeout_id) as takeout:
                yield takeout
            return
        clear_session_takeout_id(client, "config says not to resume existing takeout sessions")

    takeout_kwargs = build_takeout_kwargs(config)

    try:
        async with client.takeout(**takeout_kwargs) as takeout:
            yield takeout
            return
    except ValueError as exc:
        # Telethon raises this locally when session.takeout_id is set and a new
        # takeout request is attempted. Handle only the local stale-state case.
        if "another takeout" not in str(exc).lower():
            raise

        raw_late_takeout_id = getattr(client.session, "takeout_id", None)
        late_takeout_id = normalize_takeout_id(raw_late_takeout_id)

        if late_takeout_id is not None and config.resume_existing_takeout:
            LOG.warning("A takeout id appeared during startup; resuming it instead of starting another one.")
            async with use_existing_takeout(client, config, late_takeout_id) as takeout:
                yield takeout
            return

        clear_session_takeout_id(client, "stale non-resumable takeout state blocked startup")
        LOG.warning("Retrying with a fresh takeout session after clearing stale session state.")
        async with client.takeout(**takeout_kwargs) as takeout:
            yield takeout
            return
    except errors.TakeoutInitDelayError as exc:
        if config.fallback_without_takeout:
            LOG.warning("Telegram requires waiting %s seconds before takeout. Falling back to normal client.", exc.seconds)
            yield client
            return
        raise SystemExit(
            f"Telegram requires waiting {exc.seconds} seconds before starting takeout. "
            "Run again later, or set takeout.fallback_without_takeout: true."
        ) from exc


async def async_main(config: ExportConfig) -> tuple[Path, Path | None]:
    client = TelegramClient(
        config.session,
        config.api_id,
        config.api_hash,
        flood_sleep_threshold=config.flood_sleep_threshold,
        receive_updates=False,
    )
    await client.start(phone=config.phone, password=config.password)
    try:
        for attempt in range(2):
            try:
                async with maybe_takeout(client, config) as source_client:
                    return await run_sequential_export(client, source_client, config)
            except RetryWithFreshTakeout as exc:
                if attempt == 0:
                    LOG.warning("%s", exc)
                    clear_session_takeout_id(client, "retrying after unusable resumed takeout")
                    continue
                raise SystemExit(str(exc)) from exc
        raise SystemExit("Failed to initialize a usable takeout session.")
    finally:
        await client.disconnect()


def find_default_config() -> Path:
    cwd = Path.cwd()
    for name in ("config.yaml", "config.yml"):
        candidate = cwd / name
        if candidate.exists():
            return candidate
    return cwd / "config.yaml"


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tg-export-from-config",
        description="Sequential Telegram group/chat exporter controlled by config.yaml.",
    )
    parser.add_argument("config", nargs="?", default=None, help="Path to config.yaml. Defaults to ./config.yaml.")
    return parser


def main(argv: Iterable[str] | None = None) -> None:
    args = build_arg_parser().parse_args(argv)
    config_path = Path(args.config).expanduser() if args.config else find_default_config()
    try:
        config = build_config(config_path)
        logging.basicConfig(level=getattr(logging, config.log_level, logging.INFO), format="%(levelname)s %(message)s")
        LOG.info("Using config: %s", config_path)
        root_dir, zip_path = asyncio.run(async_main(config))
    except KeyboardInterrupt:
        raise SystemExit("Interrupted.")
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        LOG.exception("Export failed: %s", exc)
        raise SystemExit(1) from exc

    print(f"Export directory: {root_dir}")
    if zip_path:
        print(f"Combined ZIP archive: {zip_path}")
    print("Per-chat ZIP archives are in the export directory's zips/ folder when zip_per_chat is enabled.")


if __name__ == "__main__":
    main(sys.argv[1:])

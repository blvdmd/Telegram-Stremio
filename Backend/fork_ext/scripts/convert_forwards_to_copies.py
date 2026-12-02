"""Manual one-time migration: re-post forwarded files in every AUTH channel as copies (CONV-01..08).

Files forwarded from another channel or group stay tied to that origin chat. For each such message,
oldest first, the script forwards it into the same channel without the header, points every stored
playback reference (movie and TV entries, split parts, unsorted files, subtitles, stage mappings) at
the copy, and deletes the original. Progress is journaled in `tracking.forward_conversions`, so an
interrupted run can be started again without a second copy.

Dry run by default. Run from the repo root with the main app stopped:
    uv run python -m Backend.fork_ext.scripts.convert_forwards_to_copies
    uv run python -m Backend.fork_ext.scripts.convert_forwards_to_copies --apply --limit 5
    uv run python -m Backend.fork_ext.scripts.convert_forwards_to_copies --apply --user-delete

The bot must be an admin of each AUTH channel with post and delete rights. Bots can't delete channel
messages older than 48 hours; --user-delete deletes those with your own account, logging in once and
saving convert_user.session in the current directory. That file is a full login: delete it when done.
"""
import argparse
import asyncio
import os
from collections import defaultdict

from pyrogram import Client
from pyrogram.enums import ChatMemberStatus
from pyrogram.errors import FloodWait, MessageDeleteForbidden
from pyrogram.types import MessageOriginChannel, MessageOriginChat

from Backend import db
from Backend.config import Telegram
from Backend.fork_ext.scan.ingest import CONVERSIONS
from Backend.fork_ext.stage.service import COPIES
from Backend.fork_ext.unsorted.repo import COLLECTION as UNSORTED
from Backend.fork_ext.unsorted.schema import naive_utc
from Backend.helper.encrypt import decode_string, encode_string
from Backend.helper.pyro import is_media
from Backend.logger import LOGGER

BATCH_SIZE = 200
USER_SESSION = "convert_user"
SUBTITLES = "subtitles"
FLAT_ID = {UNSORTED: "telegram_id", SUBTITLES: "encoded"}  # stores with top-level chat_id/msg_id plus an encoded id
PROJECTION = {
    "movie": {"telegram.id": 1, "telegram.parts": 1},
    "tv": {"seasons.episodes.telegram.id": 1, "seasons.episodes.telegram.parts": 1},
    UNSORTED: {"chat_id": 1, "msg_id": 1, "telegram_id": 1},
    SUBTITLES: {"chat_id": 1, "msg_id": 1, "encoded": 1},
}
STATS = ("scanned", "candidates", "skipped_self_forward", "converted", "db_updated", "deleted_by_user", "failed")


def raw_chat(chat_id) -> str:
    """Chat id as stored in refs (no -100 prefix; int or fork-era str)."""
    return str(chat_id).replace("-100", "")


def is_ref(chat_id, msg_id, raw: str, old: int) -> bool:
    return chat_id is not None and raw_chat(chat_id) == raw and str(msg_id) == str(old)


def stores() -> list:
    """(db key, collection) of every store holding playback refs; stage mappings are updated by query."""
    storage = [key for key in db.dbs if key.startswith("storage_")]
    return [(key, coll) for key in storage for coll in ("movie", "tv", UNSORTED)] + [("tracking", SUBTITLES)]


def entries(doc: dict, coll: str) -> list:
    if coll == "movie":
        return doc.get("telegram") or []
    return [t for s in doc.get("seasons") or [] for e in s.get("episodes") or [] for t in e.get("telegram") or []]


async def decoded_refs(encoded) -> list:
    """The {chat_id, msg_id} dicts an encoded id points at (its parts for a split id)."""
    if not encoded:
        return []
    try:
        decoded = await decode_string(encoded)
    except Exception:
        LOGGER.warning(f"[Convert] Skipping undecodable file id {str(encoded)[:20]}...")
        return []
    return (decoded.get("parts") or [decoded]) if isinstance(decoded, dict) else []


async def doc_refs(doc: dict, coll: str) -> list:
    if coll in FLAT_ID:
        return [doc] + await decoded_refs(doc.get(FLAT_ID[coll]))
    return [ref for entry in entries(doc, coll) for ref in (entry.get("parts") or []) + await decoded_refs(entry.get("id"))]


async def load_references() -> dict:
    """(raw chat, str msg id) -> {(db key, collection, doc _id)} of every doc that references the message."""
    refs = defaultdict(set)
    for key, coll in stores():
        async for doc in db.dbs[key][coll].find({}, PROJECTION[coll]):
            for ref in await doc_refs(doc, coll):
                if isinstance(ref, dict) and ref.get("chat_id") is not None and ref.get("msg_id") is not None:
                    refs[(raw_chat(ref["chat_id"]), str(ref["msg_id"]))].add((key, coll, doc["_id"]))
    return refs


def move(ref: dict, new: int) -> None:
    ref["msg_id"] = type(ref["msg_id"])(new)  # fork-era ids may hold the msg id as a str


async def rewrite_id(encoded, raw: str, old: int, new: int):
    """`encoded` rebuilt from its decoded value with the matching msg_id set to `new`; None when nothing matches."""
    try:
        decoded = await decode_string(encoded) if encoded else None
    except Exception:
        return None
    if not isinstance(decoded, dict):
        return None
    hits = [r for r in decoded.get("parts") or [decoded] if is_ref(r.get("chat_id"), r.get("msg_id"), raw, old)]
    for ref in hits:
        move(ref, new)
    return await encode_string(decoded) if hits else None


async def rewrite_doc(doc: dict, coll: str, raw: str, old: int, new: int) -> dict:
    """The $set that points `doc` at the copy; {} when it has no ref to (raw, old)."""
    if coll in FLAT_ID:
        changes = {}
        if is_ref(doc.get("chat_id"), doc.get("msg_id"), raw, old):
            changes["msg_id"] = type(doc["msg_id"])(new)
        if encoded := await rewrite_id(doc.get(FLAT_ID[coll]), raw, old, new):
            changes[FLAT_ID[coll]] = encoded
        return changes
    changed = False
    for entry in entries(doc, coll):
        parts = [p for p in entry.get("parts") or [] if is_ref(p.get("chat_id"), p.get("msg_id"), raw, old)]
        for part in parts:
            move(part, new)
        encoded = await rewrite_id(entry.get("id"), raw, old, new)
        if encoded:
            entry["id"] = encoded
        elif parts:
            LOGGER.warning(f"[Convert] {coll} {doc['_id']}: part {old} repointed but the entry id could not be rebuilt")
        changed = changed or bool(parts or encoded)
    field = "telegram" if coll == "movie" else "seasons"
    return {field: doc[field]} if changed else {}


async def repoint(chat_id: int, old: int, new: int, refs: dict) -> int:
    """Point every playback ref to (chat_id, old) at `new`; returns the modified document count. Idempotent."""
    raw, modified = raw_chat(chat_id), 0
    for key, coll, doc_id in refs.get((raw, str(old)), ()):
        collection = db.dbs[key][coll]
        doc = await collection.find_one({"_id": doc_id})  # fresh read, so two parts of one entry both land
        changes = await rewrite_doc(doc, coll, raw, old, new) if doc else {}
        if changes:
            modified += (await collection.update_one({"_id": doc_id}, {"$set": changes})).modified_count
    stage = await db.dbs["tracking"][COPIES].update_many(
        {"auth_chat_id": chat_id, "auth_msg_id": old}, {"$set": {"auth_msg_id": new}}
    )
    return modified + stage.modified_count


async def call(fn, *args, **kwargs):
    while True:
        try:
            return await fn(*args, **kwargs)
        except FloodWait as e:
            LOGGER.warning(f"[Convert] FloodWait: sleeping {e.value}s")
            await asyncio.sleep(e.value + 1)


def same_file(copy, msg) -> bool:
    media = is_media(copy) if copy and not getattr(copy, "empty", False) else None
    return bool(media) and media.file_unique_id == is_media(msg).file_unique_id


def origin_chat(msg):
    """The channel or group a message was forwarded from; None when Telegram hides it."""
    origin = msg.forward_origin
    return origin.chat if isinstance(origin, MessageOriginChannel) else origin.sender_chat


async def newest_message_id(app, chat_id: int) -> int:
    """Bots can't read channel history, so post and delete a probe to learn the latest id."""
    probe = await call(app.send_message, chat_id, "Checking channel…", disable_notification=True)
    await call(app.delete_messages, chat_id, probe.id)
    return probe.id - 1


async def message_gone(app, chat_id: int, msg_id: int) -> bool:
    msg = await call(app.get_messages, chat_id, msg_id)
    return not msg or msg.empty


async def delete_original(app, user, chat_id: int, msg_id: int, stats: dict) -> bool:
    """Delete with the bot; messages older than 48 hours fall back to the user account."""
    by_user = False
    try:
        deleted = await call(app.delete_messages, chat_id, msg_id)
    except MessageDeleteForbidden:
        if not user:
            LOGGER.error(
                f"[Convert] {chat_id}/{msg_id}: Telegram won't let bots delete messages older than "
                f"48 hours. Re-run with --user-delete to delete it with your account"
            )
            return False
        deleted, by_user = await call(user.delete_messages, chat_id, msg_id), True
    # delete_messages returns pts_count, which can be 0 even when the message is gone
    gone = bool(deleted) or await message_gone(app, chat_id, msg_id)
    if gone and by_user:
        stats["deleted_by_user"] += 1
    return gone


async def user_can_delete(user, chat_id: int) -> bool:
    try:
        await call(user.get_chat, chat_id)
    except Exception:
        # A new session doesn't know the channel yet; listing dialogs caches it
        async for _ in user.get_dialogs():
            pass
    member = await call(user.get_chat_member, chat_id, "me")
    if member.status == ChatMemberStatus.OWNER:
        return True
    return member.status == ChatMemberStatus.ADMINISTRATOR and bool(member.privileges and member.privileges.can_delete_messages)


async def convert(app, user, chat_id: int, msg, refs: dict, journal: dict, stats: dict) -> None:
    conversions = db.dbs["tracking"][CONVERSIONS]
    key = {"_id": f"{chat_id}:{msg.id}"}
    entry = journal.get(msg.id)

    copy = None
    if entry and entry.get("new_msg_id"):
        copy = await call(app.get_messages, chat_id, entry["new_msg_id"])
        if same_file(copy, msg):
            LOGGER.info(f"[Convert] {chat_id}/{msg.id}: resuming, already copied to {copy.id}")
        else:
            LOGGER.warning(f"[Convert] {chat_id}/{msg.id}: earlier copy {entry['new_msg_id']} is gone, copying again")
            copy = None

    if not copy:
        copy = await call(app.forward_messages, chat_id, chat_id, msg.id, drop_author=True, disable_notification=True)
        if not same_file(copy, msg):
            LOGGER.error(f"[Convert] {chat_id}/{msg.id}: copy is missing or has a different file, original kept")
            stats["failed"] += 1
            return
        await conversions.update_one(key, {"$set": {
            "chat_id": chat_id, "old_msg_id": msg.id, "new_msg_id": copy.id,
            "status": "copied", "copied_on": naive_utc(),
        }}, upsert=True)

    stats["db_updated"] += await repoint(chat_id, msg.id, copy.id, refs)

    if not await delete_original(app, user, chat_id, msg.id, stats):
        LOGGER.error(f"[Convert] {chat_id}/{msg.id}: copied to {copy.id} but the old message was not deleted")
        stats["failed"] += 1
        return
    await conversions.update_one(key, {"$set": {"status": "done", "done_on": naive_utc()}})
    stats["converted"] += 1
    LOGGER.info(f"[Convert] {chat_id}/{msg.id} -> {copy.id} done")


async def process_channel(app, user, chat_id: int, refs: dict, args, budget: list) -> dict:
    stats = dict.fromkeys(STATS, 0)
    if user:
        try:
            allowed = await user_can_delete(user, chat_id)
        except Exception as e:
            LOGGER.error(f"[Convert] Channel {chat_id}: couldn't check your account's rights: {e}")
            allowed = False
        if not allowed:
            LOGGER.error(f"[Convert] Channel {chat_id}: your account is not the owner or an admin with delete rights, "
                         f"so old originals here can't be deleted")
            user = None
    top = args.max_id or await newest_message_id(app, chat_id)
    journal = {doc["old_msg_id"]: doc async for doc in db.dbs["tracking"][CONVERSIONS].find({"chat_id": chat_id})}
    LOGGER.info(f"[Convert] Channel {chat_id}: scanning messages 1-{top}")

    for start in range(1, top + 1, BATCH_SIZE):
        ids = list(range(start, min(start + BATCH_SIZE, top + 1)))
        messages = await call(app.get_messages, chat_id, ids)
        if not isinstance(messages, list):
            messages = [messages]

        for msg in sorted((m for m in messages if m and not m.empty), key=lambda m: m.id):
            stats["scanned"] += 1
            if msg.service or not isinstance(msg.forward_origin, (MessageOriginChannel, MessageOriginChat)) or not is_media(msg):
                continue
            origin = origin_chat(msg)
            if origin and origin.id == chat_id:
                stats["skipped_self_forward"] += 1
                continue

            stats["candidates"] += 1
            if not args.apply:
                name = getattr(is_media(msg), "file_name", None) or (msg.caption or "")[:60]
                indexed = "indexed" if (raw_chat(chat_id), str(msg.id)) in refs else "not indexed"
                source = f"'{origin.title}'" if origin else "a hidden chat"
                LOGGER.info(f"[Convert][dry-run] {chat_id}/{msg.id} from {source} ({indexed}): {name}")
                continue
            if budget[0] <= 0:
                return stats
            budget[0] -= 1

            try:
                await convert(app, user, chat_id, msg, refs, journal, stats)
            except Exception as e:
                LOGGER.error(f"[Convert] {chat_id}/{msg.id}: {e}")
                stats["failed"] += 1
            await asyncio.sleep(args.delay)

        LOGGER.info(f"[Convert] Channel {chat_id}: up to message {ids[-1]}/{top}, {stats}")
    return stats


async def main(argv=None) -> dict:
    parser = argparse.ArgumentParser(description="Re-post forwarded AUTH channel files as copies.")
    parser.add_argument("--apply", action="store_true", help="Make changes (default is a dry run)")
    parser.add_argument("--limit", type=int, default=0, help="Convert at most N messages in total (0 = unlimited)")
    parser.add_argument("--delay", type=float, default=3.0, help="Seconds to wait between conversions")
    parser.add_argument("--max-id", type=int, default=0, help="Highest message id to scan (skips the probe; one AUTH channel only)")
    parser.add_argument("--user-delete", action="store_true",
                        help="Delete originals older than 48 hours with your own Telegram account (asks you to log in)")
    args = parser.parse_args(argv)
    if not Telegram.AUTH_CHANNEL:
        parser.error("AUTH_CHANNEL is empty")
    if args.max_id and len(Telegram.AUTH_CHANNEL) > 1:
        parser.error("--max-id only works with a single AUTH_CHANNEL")

    await db.connect()
    totals = dict.fromkeys(STATS, 0)
    try:
        if "tracking" not in db.dbs:
            LOGGER.error("[Convert] Could not connect to the database")
            return totals
        LOGGER.info(f"[Convert] Mode: {'APPLY' if args.apply else 'DRY RUN'}")
        refs = await load_references()
        app = Client(
            "convert_forwards",
            api_id=Telegram.API_ID,
            api_hash=Telegram.API_HASH,
            bot_token=Telegram.BOT_TOKEN,
            in_memory=True,
            no_updates=True,
            sleep_threshold=60,
        )
        await app.start()
        user = None
        budget = [args.limit or float("inf")]
        try:
            if args.apply and args.user_delete:
                # Only the delete step uses this account; copies are still posted by the bot
                user = Client(USER_SESSION, api_id=Telegram.API_ID, api_hash=Telegram.API_HASH,
                              workdir=os.getcwd(), no_updates=True)
                await user.start()
                me = await user.get_me()
                LOGGER.info(f"[Convert] Old originals will be deleted as {me.first_name} (@{me.username or me.id})")
            for channel in Telegram.AUTH_CHANNEL:
                try:
                    stats = await process_channel(app, user, int(channel), refs, args, budget)
                except Exception as e:
                    LOGGER.error(f"[Convert] Channel {channel} stopped by an error, moving on: {e}")
                else:
                    LOGGER.info(f"[Convert] Channel {channel} finished: {stats}")
                    for k, v in stats.items():
                        totals[k] += v
                if budget[0] <= 0:
                    LOGGER.info("[Convert] --limit reached")
                    break
        finally:
            if user and user.is_connected:
                await user.stop()
            await app.stop()
    finally:
        await db.disconnect()
    LOGGER.info(f"[Convert] All done: {totals}")
    return totals


if __name__ == "__main__":
    asyncio.run(main())

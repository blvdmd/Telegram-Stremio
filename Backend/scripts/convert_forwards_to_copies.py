#!/usr/bin/env python3
"""
One-time migration: re-post forwarded files in every AUTH_CHANNEL as "forward as copy".

Files forwarded from another channel or group keep a link to that origin chat. This script
walks each AUTH_CHANNEL from the oldest message to the newest and, for every message that
carries a file and was forwarded from a channel or group:
1. forwards it into the same channel without the forward header (drop_author),
2. points every database entry (movies, TV episodes, unsorted files, stage mappings)
   at the new copy,
3. deletes the old forwarded message.

The copy keeps the same Telegram file; it only removes the dependency on the origin chat.
Copies are posted at the end of the channel, in the original oldest-to-newest order.

Progress is journaled in the tracking DB ("forward_conversions"), so an interrupted run can
be started again: a message that was already copied is finished, never copied twice.

Usage (from the project root, main app stopped):
    uv run -m Backend.scripts.convert_forwards_to_copies                 # dry run, lists candidates
    uv run -m Backend.scripts.convert_forwards_to_copies --apply --limit 5
    uv run -m Backend.scripts.convert_forwards_to_copies --apply
    uv run -m Backend.scripts.convert_forwards_to_copies --apply --user-delete

The bot (BOT_TOKEN) must be an admin of each AUTH_CHANNEL with post and delete rights.

Telegram does not let bots delete channel messages older than 48 hours, even with delete
rights. With --user-delete, originals the bot cannot delete are deleted with your own
Telegram account instead. The first run asks for your phone number, login code and 2FA
password, and saves the login to convert_user.session in the current directory. That file
is a full login to your account: delete it and end the session (Settings > Devices) when done.
"""

import argparse
import asyncio
import os
import sys
from collections import defaultdict
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from pyrogram import Client  # noqa: E402
from pyrogram.enums import ChatMemberStatus  # noqa: E402
from pyrogram.errors import FloodWait, MessageDeleteForbidden  # noqa: E402
from pyrogram.types import MessageOriginChannel, MessageOriginChat  # noqa: E402

from Backend import db  # noqa: E402
from Backend.config import Telegram  # noqa: E402
from Backend.helper.encrypt import decode_string, encode_string  # noqa: E402
from Backend.helper.stage import CONVERSIONS_COLLECTION, COPIES_COLLECTION  # noqa: E402
from Backend.helper.unsorted_collection import UnsortedCollection  # noqa: E402
from Backend.logger import LOGGER  # noqa: E402

JOURNAL_COLLECTION = CONVERSIONS_COLLECTION
BATCH_SIZE = 200
USER_SESSION = "convert_user"


def raw_chat_id(chat_id) -> str:
    """Chat ID as stored inside encoded file IDs (no -100 prefix)."""
    return str(chat_id).replace("-100", "")


def media_file(msg):
    return (
        msg.document or msg.video or msg.audio or msg.voice or
        msg.video_note or msg.animation or msg.photo or msg.sticker
    )


def same_file(copy, msg) -> bool:
    if not copy or getattr(copy, "empty", False) or not media_file(copy):
        return False
    return media_file(copy).file_unique_id == media_file(msg).file_unique_id


def forwarded_from_chat(msg) -> bool:
    return isinstance(getattr(msg, "forward_origin", None), (MessageOriginChannel, MessageOriginChat))


def origin_chat(msg):
    """The channel or group a message was forwarded from; None when Telegram hides it."""
    origin = msg.forward_origin
    return origin.chat if isinstance(origin, MessageOriginChannel) else origin.sender_chat


def storage_dbs():
    return [database for key, database in db.dbs.items() if key != "tracking"]


async def call(fn, *args, **kwargs):
    while True:
        try:
            return await fn(*args, **kwargs)
        except FloodWait as e:
            LOGGER.warning(f"[Convert] FloodWait: sleeping {e.value}s")
            await asyncio.sleep(e.value + 1)


async def load_references() -> dict:
    """Map raw chat ID -> msg ID -> {encoded file ID: decoded dict} for every DB reference."""
    refs = defaultdict(lambda: defaultdict(dict))

    async def add(encoded):
        if not encoded:
            return
        try:
            decoded = await decode_string(encoded)
            refs[raw_chat_id(decoded["chat_id"])][int(decoded["msg_id"])][encoded] = decoded
        except Exception:
            LOGGER.warning(f"[Convert] Skipping undecodable file ID {encoded[:20]}...")

    for database in storage_dbs():
        async for doc in database["movie"].find({}, {"telegram.id": 1}):
            for item in doc.get("telegram") or []:
                await add(item.get("id"))
        async for doc in database["tv"].find({}, {"seasons.episodes.telegram.id": 1}):
            for season in doc.get("seasons") or []:
                for episode in season.get("episodes") or []:
                    for item in episode.get("telegram") or []:
                        await add(item.get("id"))
        async for doc in database[UnsortedCollection.COLLECTION_NAME].find({}, {"telegram_id": 1}):
            await add(doc.get("telegram_id"))
    return refs


async def repoint(chat_id: int, old_id: int, new_id: int, refs: dict) -> int:
    """Point every DB reference to (chat_id, old_id) at new_id. Returns modified document count."""
    modified = 0
    for old_encoded, decoded in refs[raw_chat_id(chat_id)].pop(old_id, {}).items():
        # Keep the original fields and types so the new ID is encoded exactly like the old one
        new_encoded = await encode_string({**decoded, "msg_id": new_id})
        for database in storage_dbs():
            movies = await database["movie"].update_many(
                {"telegram.id": old_encoded},
                {"$set": {"telegram.$[t].id": new_encoded}},
                array_filters=[{"t.id": old_encoded}],
            )
            shows = await database["tv"].update_many(
                {"seasons.episodes.telegram.id": old_encoded},
                {"$set": {"seasons.$[s].episodes.$[e].telegram.$[t].id": new_encoded}},
                array_filters=[
                    {"s.episodes.telegram.id": old_encoded},
                    {"e.telegram.id": old_encoded},
                    {"t.id": old_encoded},
                ],
            )
            unsorted = await database[UnsortedCollection.COLLECTION_NAME].update_many(
                {"telegram_id": old_encoded},
                {"$set": {"telegram_id": new_encoded}},
            )
            modified += movies.modified_count + shows.modified_count + unsorted.modified_count

    stage_maps = await db.dbs["tracking"][COPIES_COLLECTION].update_many(
        {"auth_chat_id": chat_id, "auth_msg_id": old_id},
        {"$set": {"auth_msg_id": new_id}},
    )
    return modified + stage_maps.modified_count


async def newest_message_id(app: Client, chat_id: int) -> int:
    """Bots cannot read channel history, so post and delete a probe to learn the latest ID."""
    probe = await call(app.send_message, chat_id, "Checking channel…", disable_notification=True)
    await call(app.delete_messages, chat_id, probe.id)
    return probe.id - 1


async def message_gone(app: Client, chat_id: int, msg_id: int) -> bool:
    msg = await call(app.get_messages, chat_id, msg_id)
    return not msg or msg.empty


async def delete_original(app: Client, user, chat_id: int, msg_id: int, stats: dict) -> bool:
    """Delete with the bot; fall back to the user account for messages older than 48 hours."""
    try:
        deleted = await call(app.delete_messages, chat_id, msg_id)
    except MessageDeleteForbidden:
        if not user:
            LOGGER.error(
                f"[Convert] {chat_id}/{msg_id}: Telegram won't let bots delete messages older than "
                f"48 hours. Re-run with --user-delete to delete it with your account"
            )
            return False
        deleted = await call(user.delete_messages, chat_id, msg_id)
        if deleted:
            stats["deleted_by_user"] += 1
    # delete_messages returns pts_count, which can be 0 even when nothing is left to delete
    return bool(deleted) or await message_gone(app, chat_id, msg_id)


async def user_can_delete(user: Client, chat_id: int) -> bool:
    try:
        await user.get_chat(chat_id)
    except Exception:
        # A new session doesn't know the channel yet; listing dialogs caches it
        async for _ in user.get_dialogs():
            pass
    member = await user.get_chat_member(chat_id, "me")
    if member.status == ChatMemberStatus.OWNER:
        return True
    return member.status == ChatMemberStatus.ADMINISTRATOR and bool(
        member.privileges and member.privileges.can_delete_messages
    )


async def convert(app: Client, user, chat_id: int, msg, refs: dict, journal: dict, stats: dict):
    conversions = db.dbs["tracking"][JOURNAL_COLLECTION]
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

    if copy:
        new_id = copy.id
    else:
        copy = await call(
            app.forward_messages, chat_id, chat_id, msg.id,
            drop_author=True, disable_notification=True,
        )
        if not same_file(copy, msg):
            LOGGER.error(f"[Convert] {chat_id}/{msg.id}: copy is missing or has a different file, original kept")
            stats["failed"] += 1
            return
        new_id = copy.id
        await conversions.update_one(key, {"$set": {
            "chat_id": chat_id, "old_msg_id": msg.id, "new_msg_id": new_id,
            "status": "copied", "copied_on": datetime.utcnow(),
        }}, upsert=True)

    stats["db_updated"] += await repoint(chat_id, msg.id, new_id, refs)

    if not await delete_original(app, user, chat_id, msg.id, stats):
        LOGGER.error(f"[Convert] {chat_id}/{msg.id}: copied to {new_id} but the old message was not deleted")
        stats["failed"] += 1
        return
    await conversions.update_one(key, {"$set": {"status": "done", "done_on": datetime.utcnow()}})
    stats["converted"] += 1
    LOGGER.info(f"[Convert] {chat_id}/{msg.id} -> {new_id} done")


async def process_channel(app: Client, user, chat_id: int, refs: dict, args, budget: list) -> dict:
    stats = defaultdict(int)
    if user:
        try:
            allowed = await user_can_delete(user, chat_id)
        except Exception as e:
            LOGGER.error(f"[Convert] Channel {chat_id}: couldn't check your account's rights: {e}")
            allowed = False
        if not allowed:
            LOGGER.error(
                f"[Convert] Channel {chat_id}: your account is not the owner or an admin with delete rights, "
                f"so old originals here can't be deleted"
            )
            user = None
    top = args.max_id or await newest_message_id(app, chat_id)
    journal = {
        doc["old_msg_id"]: doc
        async for doc in db.dbs["tracking"][JOURNAL_COLLECTION].find({"chat_id": chat_id})
    }
    channel_refs = refs[raw_chat_id(chat_id)]
    LOGGER.info(f"[Convert] Channel {chat_id}: scanning messages 1-{top}")

    for start in range(1, top + 1, BATCH_SIZE):
        ids = list(range(start, min(start + BATCH_SIZE, top + 1)))
        messages = await call(app.get_messages, chat_id, ids)
        if not isinstance(messages, list):
            messages = [messages]

        for msg in sorted((m for m in messages if m and not m.empty), key=lambda m: m.id):
            stats["scanned"] += 1
            if msg.service or not forwarded_from_chat(msg) or not media_file(msg):
                continue
            origin = origin_chat(msg)
            if origin and origin.id == chat_id:
                stats["skipped_self_forward"] += 1
                continue

            stats["candidates"] += 1
            if not args.apply:
                name = getattr(media_file(msg), "file_name", None) or (msg.caption or "")[:60]
                indexed = "indexed" if msg.id in channel_refs else "not indexed"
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

        LOGGER.info(f"[Convert] Channel {chat_id}: up to message {ids[-1]}/{top}, {dict(stats)}")
    return stats


async def main():
    parser = argparse.ArgumentParser(description="Re-post forwarded AUTH_CHANNEL files as copies.")
    parser.add_argument("--apply", action="store_true", help="Make changes (default is a dry run)")
    parser.add_argument("--limit", type=int, default=0, help="Convert at most N messages in total")
    parser.add_argument("--delay", type=float, default=3.0, help="Seconds to wait between conversions")
    parser.add_argument("--max-id", type=int, default=0,
                        help="Highest message ID to scan (skips the probe message; one channel only)")
    parser.add_argument("--user-delete", action="store_true",
                        help="Delete originals older than 48 hours with your own Telegram account (asks you to log in)")
    args = parser.parse_args()

    if not Telegram.AUTH_CHANNEL:
        LOGGER.error("[Convert] AUTH_CHANNEL is empty")
        return
    if args.max_id and len(Telegram.AUTH_CHANNEL) > 1:
        LOGGER.error("[Convert] --max-id only makes sense with a single AUTH_CHANNEL")
        return

    await db.connect()
    if "tracking" not in db.dbs:
        LOGGER.error("[Convert] Could not connect to the database")
        return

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
    totals = defaultdict(int)
    try:
        if args.user_delete and args.apply:
            # Only the delete step uses this account; copies are still posted by the bot
            user = Client(
                USER_SESSION, api_id=Telegram.API_ID, api_hash=Telegram.API_HASH,
                workdir=os.getcwd(), no_updates=True,
            )
            await user.start()
            me = await user.get_me()
            LOGGER.info(f"[Convert] Old originals will be deleted as {me.first_name} (@{me.username or me.id})")
        for channel in Telegram.AUTH_CHANNEL:
            stats = await process_channel(app, user, int(channel), refs, args, budget)
            LOGGER.info(f"[Convert] Channel {channel} finished: {dict(stats)}")
            for k, v in stats.items():
                totals[k] += v
            if budget[0] <= 0:
                LOGGER.info("[Convert] --limit reached")
                break
    finally:
        if user and user.is_connected:
            await user.stop()
        await app.stop()
        await db.disconnect()
    LOGGER.info(f"[Convert] All done: {dict(totals)}")


if __name__ == "__main__":
    asyncio.run(main())

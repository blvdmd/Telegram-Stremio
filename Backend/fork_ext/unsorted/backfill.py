from pymongo.errors import DuplicateKeyError

from Backend.fork_ext.unsorted.repo import COLLECTION
from Backend.helper.encrypt import decode_string
from Backend.logger import LOGGER

PAIR_KEY = [("chat_id", 1), ("msg_id", 1)]
FIELDS = {"chat_id": 1, "msg_id": 1, "processing_error": 1, "file_name": 1}
LOG_LIMIT = 20


def _rank(doc: dict) -> tuple:
    """Lowest wins: an entry without a processing_error first, then the lowest _id."""
    return bool(doc.get("processing_error")), doc["_id"]


def _removed(counts: dict, db_key: str, doc: dict) -> None:
    counts["duplicates_removed"] += 1
    if counts["duplicates_removed"] <= LOG_LIMIT:
        LOGGER.info(f"[Unsorted] Removed duplicate {doc.get('chat_id')}/{doc.get('msg_id')} from {db_key}: {doc.get('file_name')}")


async def _has_unique_pair_index(coll) -> bool:
    return any(list(info.get("key", [])) == PAIR_KEY and info.get("unique") for info in (await coll.index_information()).values())


async def _set_pair(coll, db_key: str, doc_id, pair: dict, counts: dict) -> None:
    try:
        await coll.update_one({"_id": doc_id}, {"$set": pair})
    except DuplicateKeyError:
        other = await coll.find_one(pair, FIELDS)
        mine = await coll.find_one({"_id": doc_id}, FIELDS)
        if other is not None and mine is not None:
            loser = max(({**mine, **pair}, other), key=_rank)
            await coll.delete_one({"_id": loser["_id"]})
            _removed(counts, db_key, loser)
            if loser is other:
                try:
                    await coll.update_one({"_id": doc_id}, {"$set": pair})
                    counts["filled"] += 1
                except DuplicateKeyError:
                    LOGGER.warning(f"[Unsorted] {pair['chat_id']}/{pair['msg_id']} in {db_key} was taken again during the backfill; entry left as is")
        return
    counts["filled"] += 1


async def backfill_message_ids(db, storage_keys: list) -> dict:
    """Fill chat_id/msg_id on fork-era unsorted docs from telegram_id, then drop duplicate entries of one message."""
    counts = {"filled": 0, "duplicates_removed": 0, "undecodable": 0}
    for db_key in storage_keys:
        coll = db.dbs[db_key][COLLECTION]
        docs = await coll.find({"$or": [{"chat_id": None}, {"msg_id": None}]}, {"telegram_id": 1}).to_list(length=None)
        bad = 0
        for doc in docs:
            try:
                ids = await decode_string(doc["telegram_id"])
                pair = {"chat_id": int(str(ids["chat_id"]).replace("-100", "")), "msg_id": int(ids["msg_id"])}
            except Exception:
                bad += 1
                continue
            await _set_pair(coll, db_key, doc["_id"], pair, counts)
        if bad:
            counts["undecodable"] += bad
            LOGGER.warning(f"[Unsorted] {bad} entries in {db_key} have no decodable telegram_id; left without chat_id/msg_id")

    if counts["filled"] or not all([await _has_unique_pair_index(db.dbs[key][COLLECTION]) for key in storage_keys]):
        # shortcut: holds every entry's pair in memory; move to a per-DB $group aggregation if unsorted grows past ~1M entries
        groups: dict = {}
        for db_key in storage_keys:
            for doc in await db.dbs[db_key][COLLECTION].find({}, FIELDS).to_list(length=None):
                if doc.get("chat_id") is not None and doc.get("msg_id") is not None:
                    groups.setdefault((doc["chat_id"], doc["msg_id"]), []).append((db_key, doc))
        for entries in groups.values():
            for db_key, doc in sorted(entries, key=lambda e: _rank(e[1]))[1:]:
                await db.dbs[db_key][COLLECTION].delete_one({"_id": doc["_id"]})
                _removed(counts, db_key, doc)

    if counts["duplicates_removed"] > LOG_LIMIT:
        LOGGER.info(f"[Unsorted] Removed {counts['duplicates_removed']} duplicate entries in total")
    if counts["filled"] or counts["duplicates_removed"]:
        LOGGER.info(f"[Unsorted] Id backfill: filled {counts['filled']}, duplicates_removed {counts['duplicates_removed']}, undecodable {counts['undecodable']}")
    return counts

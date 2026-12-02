"""Manual one-time re-derivation of unsorted file names from their captions (UNS-17).

Entries stored before the caption rule (UNS-05) keep their raw Telegram name; this applies
`extract_best_filename` to every unsorted entry and updates the ones whose name changes.
Never runs automatically. Fine with the app running. Safe to rerun: a second run updates nothing.

Usage (from the repo root, with config.env in place):
    uv run python -m Backend.fork_ext.scripts.backfill_unsorted_filenames
"""
import asyncio

from Backend import db
from Backend.fork_ext.unsorted.repo import COLLECTION
from Backend.fork_ext.unsorted.schema import extract_best_filename, naive_utc
from Backend.logger import LOGGER

PROJECTION = {"_id": 1, "file_name": 1, "caption": 1, "file_extension": 1}


async def backfill_collection(collection, counts: dict) -> None:
    async for doc in collection.find({}, PROJECTION):
        counts["checked"] += 1
        try:
            old = doc.get("file_name") or ""
            new = extract_best_filename(old, doc.get("caption"), doc.get("file_extension") or "")
            if new == old:
                counts["unchanged"] += 1
                continue
            await collection.update_one({"_id": doc["_id"]}, {"$set": {"file_name": new, "updated_on": naive_utc()}})
            counts["updated"] += 1
            LOGGER.info(f"[Backfill] {old!r} -> {new!r}")
        except Exception as e:
            LOGGER.error(f"[Backfill] Failed on unsorted entry {doc.get('_id')}: {e}")
            counts["errors"] += 1


async def main() -> dict:
    counts = {"checked": 0, "updated": 0, "unchanged": 0, "errors": 0}
    await db.connect()
    try:
        for key in [k for k in db.dbs if k.startswith("storage_")]:
            await backfill_collection(db.dbs[key][COLLECTION], counts)
            LOGGER.info(f"[Backfill] {key}/{COLLECTION} done, checked so far: {counts['checked']}")
    finally:
        await db.disconnect()
    LOGGER.info(
        f"[Backfill] Done: checked={counts['checked']} updated={counts['updated']} "
        f"unchanged={counts['unchanged']} errors={counts['errors']}"
    )
    return counts


if __name__ == "__main__":
    asyncio.run(main())

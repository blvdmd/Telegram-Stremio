import asyncio

# Serializes media DB writes across the live receiver and ScanManager (DEF-19).
db_lock = asyncio.Lock()

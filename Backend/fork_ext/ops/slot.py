import asyncio
from typing import Optional

BUSY_MESSAGE = "Another operation is already running"


class OperationSlot:
    """One Telegram-facing operation at a time (MNT-13).

    Plain attributes only: no asyncio primitive binds the singleton to one event loop.
    """

    def __init__(self) -> None:
        self._holder: Optional[str] = None

    def try_acquire(self, name: str) -> bool:
        # Synchronous, so check and set can't interleave with another start (DEF-17).
        if self._holder is not None:
            return False
        self._holder = name
        return True

    def release(self, name: str) -> None:
        if self._holder == name:
            self._holder = None

    def holder(self) -> Optional[str]:
        return self._holder

    async def wait_free(self, poll: float = 5.0) -> None:
        while self._holder is not None:
            await asyncio.sleep(poll)


slot = OperationSlot()

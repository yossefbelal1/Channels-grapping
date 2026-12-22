"""
app/sales_copilot/debouncer.py
Per-conversation sliding silence coalescer (15–25s default) for burst messages.
"""

import asyncio
import logging
import random
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)


@dataclass
class BufferedMessage:
    text: str
    message_type: str = "text"
    telegram_msg_id: Optional[int] = None
    transcription_source: str = "none"


@dataclass
class _Bucket:
    items: List[BufferedMessage] = field(default_factory=list)
    task: Optional[asyncio.Task] = None


class MessageDebouncer:
    def __init__(
        self,
        on_flush: Callable[[int, List[BufferedMessage]], Awaitable[None]],
        min_delay_sec: float = 15.0,
        max_delay_sec: float = 25.0,
        delay_provider: Optional[Callable[[], float]] = None,
    ):
        self.on_flush = on_flush
        self.min_delay_sec = min_delay_sec
        self.max_delay_sec = max_delay_sec
        self.delay_provider = delay_provider
        self._buckets: Dict[int, _Bucket] = {}

    async def enqueue(self, conversation_id: int, message: BufferedMessage) -> None:
        bucket = self._buckets.setdefault(conversation_id, _Bucket())
        bucket.items.append(message)

        if bucket.task and not bucket.task.done():
            bucket.task.cancel()

        delay = self.delay_provider() if self.delay_provider else random.uniform(self.min_delay_sec, self.max_delay_sec)
        bucket.task = asyncio.create_task(self._wait_and_flush(conversation_id, delay))

    async def _wait_and_flush(self, conversation_id: int, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            bucket = self._buckets.pop(conversation_id, None)
            if not bucket or not bucket.items:
                return
            await self.on_flush(conversation_id, bucket.items)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.error(f"MessageDebouncer flush error for conv {conversation_id}: {exc}", exc_info=True)

    def cancel(self, conversation_id: int) -> None:
        bucket = self._buckets.pop(conversation_id, None)
        if bucket and bucket.task and not bucket.task.done():
            bucket.task.cancel()

    def cancel_all(self) -> None:
        for conv_id in list(self._buckets.keys()):
            self.cancel(conv_id)

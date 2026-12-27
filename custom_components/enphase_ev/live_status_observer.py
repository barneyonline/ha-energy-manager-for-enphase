"""Temporary observers on an existing gateway subscription."""

import asyncio
from collections.abc import Callable
from typing import Any

from .api_models import LiveStatusObservation

LIVE_STATUS_MAX_SESSION_S = 60
type FrameObserver = Callable[[LiveStatusObservation], None]


async def observe_frames(
    task: asyncio.Task[Any], observers: set[FrameObserver], receive: FrameObserver
) -> None:
    """Detach when the current session ends without cancelling its owner."""
    observers.add(receive)
    try:
        await asyncio.wait((task,), timeout=LIVE_STATUS_MAX_SESSION_S)
    finally:
        observers.discard(receive)

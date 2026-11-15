"""Capture backend interface.

Frames are RGB uint8 arrays the size of the whole game window or screen.

Nothing here captures continuously. Reading the game window costs the game
frame time — a full-window grab several times a second showed up as a visible
spike in Warframe's own performance graph — so a backend is only asked for a
frame when something has said a reward screen is up, and then, where it can, for
just the part of the window the reward names are in. See DESIGN.md, "Capture
happens on the trigger, and only of the reward band".
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

import numpy as np

log = logging.getLogger(__name__)

Frame = np.ndarray


@dataclass(frozen=True)
class Region:
    """A rectangle of the game window, in pixels from its top-left corner."""

    x: int
    y: int
    width: int
    height: int

    def clamped(self, frame_width: int, frame_height: int) -> Region | None:
        """This region cut down to a frame of the given size, or None if no
        part of it is inside."""
        left = max(0, min(self.x, frame_width))
        top = max(0, min(self.y, frame_height))
        right = max(0, min(self.x + self.width, frame_width))
        bottom = max(0, min(self.y + self.height, frame_height))
        if right <= left or bottom <= top:
            return None
        return Region(left, top, right - left, bottom - top)


@dataclass(frozen=True)
class Shot:
    frame: Frame
    captured_at: float

    @property
    def age(self) -> float:
        return time.monotonic() - self.captured_at


class CaptureError(RuntimeError):
    """A backend could not be started, or is no longer usable."""


@runtime_checkable
class CaptureBackend(Protocol):
    #: Short identifier used in config and on the command line.
    name: str

    def grab(self, region: Region | None = None) -> Frame | None:
        """Return the current frame, or None if there is nothing to capture.

        The frame is always the size of the whole window. With `region`, a
        backend that can read part of a window fetches only that part and
        leaves the rest black, which is what makes a grab cheap; one that
        cannot is free to ignore it and return everything.
        """

    def size(self) -> tuple[int, int] | None:
        """(width, height) of what `grab` would return, without grabbing it.

        None when that is not knowable up front — no window yet, or a backend
        whose frames vary — in which case the caller asks for a whole frame.
        """

    def close(self) -> None: ...

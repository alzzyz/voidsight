"""Running against the live game: watch the log, and capture only on cue.

Nothing is captured until EE.log says a reward screen is coming. Reading the
game window costs the game frame time, and doing it several times a second for
a whole session — to keep a few seconds of frames in case the log line came
late — was visible in Warframe's own performance graph as a regular spike.

So the trigger starts a *burst*: a couple of grabs a second, of the reward band
only, each one read as it lands, until one reads well or the screen has had
long enough to come and go. The log line arrives before the panel has animated
in and the panel then stays up for about fifteen seconds, so looking forwards
from the line is where the frames worth reading are. The grabs that do happen
happen while the player is standing at the reward screen.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from voidsight.app.server import Session
from voidsight.capture.base import Frame, Shot
from voidsight.trigger.eelog import LogWatcher, RewardEvent

log = logging.getLogger(__name__)

#: Grabs per second while a burst is running. Reading one frame takes most of a
#: second with a single OCR process, so anything faster would only queue frames
#: nobody reads — and every grab is one the game pays for.
BURST_FPS = 2.0
#: How long a burst keeps looking after the trigger line.
#:
#: EE.log shows the panel staying up about fifteen seconds ("Got rewards" ->
#: "Selection countdown done"), and the line landing before it has animated in.
BURST_SECONDS = 15.0
#: The longest a burst may run however many more trigger lines extend it.
BURST_LIMIT_SECONDS = 40.0
#: Once a frame shows rewards but reads poorly, how long to hope for a better one.
#:
#: A burst starts before the panel is fully drawn, so its first reading can be
#: of a screen still fading in. Unmeasured: long enough for an animation, short
#: enough that a partial result does not sit unshown.
IMPROVE_SECONDS = 2.0
#: Stop looking once a frame reads this well.
GOOD_ENOUGH = 0.75
#: How many frames to try from a source that is not the running game. A replay
#: directory has no reward screen "coming"; there is nothing to wait for.
REPLAY_FRAMES = 6
#: How many unreadable reward screens to keep on disk.
KEPT_FAILURES = 3
#: How long after a reading to ignore further triggers.
#:
#: One reward screen produces several trigger lines, seconds apart. Once one of
#: them has been read, the rest would re-scan a screen that is on its way out
#: and report a failure to read the thing that was just read.
SETTLE_SECONDS = 12.0


class _Search:
    """The best reading found so far, across however many frames it took."""

    def __init__(self, session: Session, relic: object | None) -> None:
        self.session = session
        self.relic = relic
        self.best: Any = None
        self.best_rank = (0, 0.0)
        self.scanned = 0
        self.newest: Shot | None = None
        self.found = False
        #: Time spent inside the backend, for the log: this is the part of a
        #: burst the game can feel.
        self.grab_seconds = 0.0

    def consider(self, shot: Shot) -> bool:
        """Read one frame. True when it is good enough to stop looking."""
        self.scanned += 1
        self.newest = shot
        result = self.session.read(shot.frame, relic=self.relic)
        rank = (len(result.identified), result.confidence)
        if rank > self.best_rank:
            self.best, self.best_rank = result, rank
        if result.rewards:
            self.found = True
        return bool(result.ok and result.confidence >= GOOD_ENOUGH)

    @property
    def grab_ms(self) -> float:
        return 1000.0 * self.grab_seconds / self.scanned if self.scanned else 0.0


class LiveRunner:
    """The log watcher, and the burst of capture each reward line sets off."""

    def __init__(
        self,
        session: Session,
        log_path: Path,
        *,
        fps: float = BURST_FPS,
        burst_seconds: float = BURST_SECONDS,
        burst_limit: float = BURST_LIMIT_SECONDS,
        improve_seconds: float = IMPROVE_SECONDS,
        on_result: Callable[[dict[str, Any]], None] | None = None,
        on_problem: Callable[[str], None] | None = None,
        keep_failures: bool = True,
        settle_seconds: float = SETTLE_SECONDS,
    ) -> None:
        self.session = session
        self.fps = fps
        self.burst_seconds = burst_seconds
        self.burst_limit = burst_limit
        self.improve_seconds = improve_seconds
        self.on_result = on_result
        self.on_problem = on_problem
        self.keep_failures = keep_failures
        self.settle_seconds = settle_seconds
        self._last_success = 0.0
        self.watcher = LogWatcher(log_path, self._on_reward)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._burst: threading.Thread | None = None
        self._deadline = 0.0
        self._hard_deadline = 0.0

    def start(self) -> None:
        self._stop.clear()
        self.watcher.start()

    def stop(self) -> None:
        self._stop.set()
        self.watcher.stop()
        with self._lock:
            burst, self._burst = self._burst, None
        if burst is not None:
            burst.join(timeout=2.0)

    @property
    def capturing(self) -> bool:
        """Whether a burst is running — the only time frames are being grabbed."""
        with self._lock:
            return self._burst is not None and self._burst.is_alive()

    def _on_reward(self, event: RewardEvent) -> None:
        """A reward line landed: start a burst, or keep the running one going.

        The burst gets a thread of its own so the watcher keeps reading the log
        while it runs. A reward screen writes several trigger lines; handled in
        line, the later ones would queue behind a burst that failed and each
        set off another, for a screen that had already gone.
        """
        with self._lock:
            if self._burst is not None and self._burst.is_alive():
                # Another line for the screen already being watched. It is the
                # game saying the screen is still on its way or still up.
                self._deadline = min(
                    max(self._deadline, time.monotonic() + self.burst_seconds),
                    self._hard_deadline,
                )
                return
            self._burst = threading.Thread(
                target=self._handle, args=(event,), name="reward-burst", daemon=True
            )
            self._burst.start()

    def _handle(self, event: RewardEvent) -> None:
        try:
            payload = self.scan_for(event)
            if payload and self.on_result:
                self.on_result(payload)
        except Exception:
            # One failed scan must not cost every later trigger.
            log.exception("handling a reward trigger failed")

    def _capture_until_read(self, search: _Search) -> None:
        """Grab and read the reward band until a frame reads or time runs out."""
        live = self.session.live_capture
        interval = 1.0 / max(self.fps, 0.1) if live else 0.0
        now = time.monotonic()
        with self._lock:
            self._deadline = now + self.burst_seconds
            self._hard_deadline = now + max(self.burst_limit, self.burst_seconds)
        improve_by: float | None = None

        while not self._stop.is_set():
            started = time.monotonic()
            with self._lock:
                deadline = self._deadline
            if improve_by is not None:
                deadline = min(deadline, improve_by)
            if started >= deadline:
                return
            if not live and search.scanned >= REPLAY_FRAMES:
                return

            frame: Frame | None = None
            try:
                # Asked for each pass: a client that started before the game
                # may only acquire a backend, or the window, mid-burst.
                frame = self.session.grab_panel()
            except Exception as exc:  # a backend dying must not kill the burst
                log.warning("capture failed: %s", exc)
            if frame is not None:
                search.grab_seconds += time.monotonic() - started
                if search.consider(Shot(frame=frame, captured_at=started)):
                    return
                if search.found and improve_by is None:
                    improve_by = time.monotonic() + self.improve_seconds
            elif not live:
                # No backend, or a replay that has run out: nothing is coming.
                return
            self._stop.wait(max(0.0, interval - (time.monotonic() - started)))

    def _failure_frame(self, search: _Search) -> Shot | None:
        """The frame to keep when nothing read: the whole window if possible.

        The burst only ever held the reward band, and "the band was in the
        wrong place" — a wrong interface scale, an odd resolution — is exactly
        the fault a band-only picture cannot show. One full grab, at a moment
        the player is looking at a reward screen rather than playing.
        """
        if self.session.live_capture and self.session.backend is not None:
            try:
                if (frame := self.session.backend.grab()) is not None:
                    return Shot(frame=frame, captured_at=time.monotonic())
            except Exception as exc:
                log.warning("could not grab a full frame to keep: %s", exc)
        return search.newest

    def _keep_failure(self, shot: Shot | None) -> Path | None:
        """Write a reward screen we could not read, for scanning afterwards.

        The reward screen is up for ten seconds and does not come back, so a
        frame that defeated the vision pipeline is the only way to work out why
        — `voidsight scan <frame> --debug-dir` on it shows where it looked.
        """
        if shot is None or not self.keep_failures:
            return None
        import cv2

        from voidsight.config import state_dir

        directory = state_dir() / "unread"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            path = directory / f"reward-{stamp}.png"
            cv2.imwrite(str(path), cv2.cvtColor(shot.frame, cv2.COLOR_RGB2BGR))
            # Bounded: these are full-screen PNGs and nothing else prunes them.
            for old_frame in sorted(directory.glob("reward-*.png"))[:-KEPT_FAILURES]:
                old_frame.unlink(missing_ok=True)
        except Exception as exc:  # OSError, and whatever cv2 decides to raise
            log.warning("could not save the unread frame: %s", exc)
            return None
        return path

    def _report(self, message: str) -> None:
        """Tell the front end about a trigger that produced nothing.

        Without this a failed scan looks exactly like a mission with no rewards
        in it: the window simply never changes.
        """
        if self.on_problem is not None:
            self.on_problem(message)

    def scan_for(self, event: RewardEvent) -> dict[str, Any] | None:
        """Capture the reward screen this line announced, read it and price it.

        Blocks for as long as the burst runs — up to `burst_seconds` when
        nothing reads. `_on_reward` is what runs it off the watcher's thread.
        """
        since_success = time.monotonic() - self._last_success
        if since_success < self.settle_seconds:
            log.debug("ignoring a trigger %.1fs after a reading", since_success)
            return None

        relic = self.session.catalog.relic(event.relic) if event.relic else None
        if event.relic and relic is None:
            log.debug("log named relic %r, which is not in the catalog", event.relic)

        search = _Search(self.session, relic)
        self._capture_until_read(search)
        waited = time.monotonic() - event.seen_at

        best, scanned = search.best, search.scanned
        if best is None or not best.rewards:
            # Distinguish "could not read the rewards" from "there was nothing to
            # read": no frames means capture is broken, not OCR, and that is the
            # one failure a silent app makes impossible to guess at.
            if not scanned:
                self._report(
                    "Reward screen detected, but no frames were captured "
                    f"({self.session.describe_source()})"
                )
                log.warning(
                    "reward trigger fired and %.1fs of trying captured nothing "
                    "(source: %s)",
                    waited,
                    self.session.describe_source(),
                )
            else:
                saved = (
                    self._keep_failure(self._failure_frame(search))
                    if self.keep_failures
                    else None
                )
                frames = "frame" if scanned == 1 else "frames"
                where = f" — frame saved to {saved}" if saved else ""
                self._report(
                    f"Reward screen detected, but {scanned} captured {frames} "
                    f"did not read{where}"
                )
                log.info(
                    "reward trigger fired but no frame showed rewards "
                    "(%d captured over %.1fs, %.0f ms per grab)%s",
                    scanned,
                    waited,
                    search.grab_ms,
                    f"; saved {saved}" if saved else "",
                )
            return None
        # The numbers here are the measurement the burst's constants are waiting
        # on: how long after the line the panel became readable, and what a
        # grab costs.
        log.info(
            "reward screen read %.1fs after the trigger, on frame %d: "
            "%d/%d identified, confidence %.2f, %.0f ms per grab",
            waited,
            scanned,
            len(best.identified),
            len(best.rewards),
            best.confidence,
            search.grab_ms,
        )
        self._last_success = time.monotonic()
        return self.session.price_and_publish(best, source="ee.log")

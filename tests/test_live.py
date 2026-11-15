"""The live path: a log trigger setting off a burst of capture."""

from __future__ import annotations

import time

import numpy as np
import pytest

from tests.test_app import market_stub
from tests.test_catalog import FILTERED_ITEMS, MARKET_ITEMS, PRICES
from voidsight.app.server import Session
from voidsight.app.state import ScanStore
from voidsight.capture.base import Region
from voidsight.config import Config
from voidsight.data import catalog as C
from voidsight.live import REPLAY_FRAMES, LiveRunner
from voidsight.trigger.eelog import RewardEvent
from voidsight.vision import match as match_module
from voidsight.vision.pipeline import Reward, ScanResult


@pytest.fixture
def catalog() -> C.Catalog:
    return C.build(FILTERED_ITEMS, PRICES, MARKET_ITEMS)


def frame(value: int) -> np.ndarray:
    return np.full((4, 4, 3), value, dtype=np.uint8)


def result_for(catalog: C.Catalog, names: list[str | None], confidence: float = 1.0) -> ScanResult:
    """A ScanResult with a controllable confidence, built from part names."""
    rewards = []
    for index, name in enumerate(names):
        part = catalog.lookup(name) if name else None
        rewards.append(
            Reward(
                index=index,
                raw_text=name or "???",
                ocr_confidence=confidence,
                match=match_module.Match(
                    raw_text=name or "???",
                    part=part,
                    score=100.0 * confidence if part else 20.0,
                    constrained=False,
                ),
            )
        )
    return ScanResult(rewards=rewards)


class ScriptedScanner:
    """Returns a prepared result per frame, keyed by the frame's fill value."""

    def __init__(self, catalog: C.Catalog, by_value: dict[int, ScanResult]) -> None:
        self.catalog = catalog
        self.theme = None
        self.by_value = by_value
        self.seen: list[int] = []
        self.relics: list[object] = []

    def scan(self, frame, *, relic=None, debug_dir=None) -> ScanResult:
        value = int(frame[0, 0, 0])
        self.seen.append(value)
        self.relics.append(relic)
        return self.by_value.get(value, ScanResult())


class FrameSource:
    """A capture backend serving a prepared sequence of frames.

    Each grab hands out the next value; the last one repeats, the way a screen
    stays up. A None in the sequence is a grab that found nothing to capture.
    """

    def __init__(self, values, *, name: str = "x11", size=None) -> None:
        self.name = name
        self.pending = list(values)
        self._size = size
        self.regions: list[Region | None] = []

    @property
    def grabs(self) -> int:
        return len(self.regions)

    def size(self):
        return self._size

    def grab(self, region=None):
        self.regions.append(region)
        if not self.pending:
            return None
        value = self.pending.pop(0) if len(self.pending) > 1 else self.pending[0]
        return None if value is None else frame(value)

    def close(self) -> None:
        pass


def build(
    catalog: C.Catalog, scanner, tmp_path, frames=None, **kwargs
) -> tuple[LiveRunner, Session]:
    # Off unless a test asks for it: this writes into the real state directory,
    # and a test suite has no business leaving PNGs in someone's home.
    kwargs.setdefault("keep_failures", False)
    # Real bursts are paced for a game and last as long as a reward screen.
    kwargs.setdefault("fps", 200.0)
    kwargs.setdefault("burst_seconds", 0.3)
    kwargs.setdefault("improve_seconds", 0.05)
    log_path = tmp_path / "EE.log"
    log_path.write_text("")
    backend = frames if isinstance(frames, FrameSource) else None
    if backend is None and frames is not None:
        backend = FrameSource(frames)
    session = Session(
        scanner=scanner,
        market=market_stub(),
        config=Config(),
        store=ScanStore(),
        backend=backend,
    )
    return LiveRunner(session, log_path, **kwargs), session


def trigger(relic: str | None = None) -> RewardEvent:
    return RewardEvent(line="Got rewards", seen_at=time.monotonic(), relic=relic)


class TestNothingIsCapturedUntilTheTrigger:
    """Capture costs the game frame time, so there is none without a reason.

    A capture loop running for the whole session showed up in Warframe's
    performance graph as a spike on every grab. The only grabs now are the ones
    a reward line asks for.
    """

    def test_a_running_client_does_not_grab(self, catalog, tmp_path):
        runner, session = build(catalog, ScriptedScanner(catalog, {}), tmp_path, frames=[1])
        runner.start()
        try:
            time.sleep(0.2)
        finally:
            runner.stop()
        assert session.backend.grabs == 0
        assert not runner.capturing

    def test_a_reading_ends_the_burst(self, catalog, tmp_path):
        good = result_for(catalog, ["Nidus Prime Chassis"])
        scanner = ScriptedScanner(catalog, {1: good})
        runner, session = build(catalog, scanner, tmp_path, frames=[1], burst_seconds=5.0)

        started = time.monotonic()
        assert runner.scan_for(trigger())
        assert time.monotonic() - started < 1.0
        assert session.backend.grabs == 1
        time.sleep(0.1)
        assert session.backend.grabs == 1

    def test_only_the_reward_band_is_asked_for(self, catalog, tmp_path):
        good = result_for(catalog, ["Nidus Prime Chassis"])
        source = FrameSource([1], size=(3440, 1440))
        runner, _ = build(catalog, ScriptedScanner(catalog, {1: good}), tmp_path, frames=source)

        assert runner.scan_for(trigger())
        # About a seventh of the window: the box the vision pipeline crops to.
        assert source.regions == [Region(1075, 298, 1290, 560)]

    def test_the_band_follows_the_interface_scale(self, catalog, tmp_path):
        good = result_for(catalog, ["Nidus Prime Chassis"])
        source = FrameSource([1], size=(1920, 1080))
        runner, session = build(
            catalog, ScriptedScanner(catalog, {1: good}), tmp_path, frames=source
        )
        session.config.ui_scale = 0.5

        assert runner.scan_for(trigger())
        assert source.regions == [Region(718, 382, 484, 210)]

    def test_an_explicit_panel_region_is_what_gets_grabbed(self, catalog, tmp_path):
        good = result_for(catalog, ["Nidus Prime Chassis"])
        source = FrameSource([1], size=(2000, 1000))
        runner, session = build(
            catalog, ScriptedScanner(catalog, {1: good}), tmp_path, frames=source
        )
        session.config.panel_region = [0.25, 0.2, 0.5, 0.4]

        assert runner.scan_for(trigger())
        assert source.regions == [Region(500, 200, 1000, 400)]

    def test_a_backend_of_unknown_size_is_asked_for_everything(self, catalog, tmp_path):
        good = result_for(catalog, ["Nidus Prime Chassis"])
        source = FrameSource([1], size=None)
        runner, _ = build(catalog, ScriptedScanner(catalog, {1: good}), tmp_path, frames=source)

        assert runner.scan_for(trigger())
        assert source.regions == [None]


class TestBurst:
    """The trigger lands before the panel has rendered.

    Warframe writes "Got rewards" when the client receives them; the screen
    animates in afterwards and stays for about fifteen seconds. So the frames
    worth reading are the ones after the line, and the burst reads them as they
    come until one shows the rewards.
    """

    def test_reads_a_frame_that_arrives_after_the_trigger(self, catalog, tmp_path):
        good = result_for(catalog, ["Nidus Prime Chassis", "Bronco Prime Barrel"])
        scanner = ScriptedScanner(catalog, {7: good})
        # Two grabs of the mission still on screen, then the panel.
        runner, _ = build(catalog, scanner, tmp_path, frames=[1, 1, 7], burst_seconds=3.0)

        payload = runner.scan_for(trigger())
        assert payload is not None
        assert [entry["name"] for entry in payload["rewards"]] == [
            "Nidus Prime Chassis Blueprint",
            "Bronco Prime Barrel",
        ]
        assert scanner.seen == [1, 1, 7]

    def test_stops_at_the_first_confident_frame(self, catalog, tmp_path):
        good = result_for(catalog, ["Nidus Prime Chassis"])
        scanner = ScriptedScanner(catalog, {1: good, 2: good, 3: good})
        runner, _ = build(catalog, scanner, tmp_path, frames=[1, 2, 3])

        runner.scan_for(trigger())
        assert scanner.seen == [1]

    def test_gives_up_after_the_deadline(self, catalog, tmp_path):
        runner, _ = build(
            catalog, ScriptedScanner(catalog, {}), tmp_path, frames=[1], burst_seconds=0.3
        )

        started = time.monotonic()
        assert runner.scan_for(trigger()) is None
        assert 0.2 < time.monotonic() - started < 3.0

    def test_is_paced_rather_than_grabbing_flat_out(self, catalog, tmp_path):
        scanner = ScriptedScanner(catalog, {})
        runner, session = build(
            catalog, scanner, tmp_path, frames=[1], fps=10.0, burst_seconds=0.45
        )

        runner.scan_for(trigger())
        # Ten a second for under half a second: a handful, not hundreds.
        assert 3 <= session.backend.grabs <= 6

    def test_keeps_looking_briefly_for_a_better_reading(self, catalog, tmp_path):
        # The first frame to show rewards can be of a panel still fading in.
        partial = result_for(catalog, ["Nidus Prime Chassis", None], confidence=0.5)
        full = result_for(catalog, ["Nidus Prime Chassis", "Bronco Prime Barrel"], confidence=0.6)
        scanner = ScriptedScanner(catalog, {1: partial, 2: full})
        runner, _ = build(
            catalog, scanner, tmp_path, frames=[1, 2], improve_seconds=0.2, burst_seconds=5.0
        )

        started = time.monotonic()
        payload = runner.scan_for(trigger())
        assert len([e for e in payload["rewards"] if e["matched"]]) == 2
        # ...but a so-so reading is shown soon, not held for the whole burst.
        assert time.monotonic() - started < 2.0

    def test_passes_the_relic_from_the_log_to_the_scanner(self, catalog, tmp_path):
        good = result_for(catalog, ["Nidus Prime Chassis"])
        scanner = ScriptedScanner(catalog, {1: good})
        runner, _ = build(catalog, scanner, tmp_path, frames=[1])

        runner.scan_for(trigger(relic="Axi A1"))
        assert scanner.relics[0] is not None
        assert scanner.relics[0].name == "Axi A1"

    def test_unknown_relic_does_not_stop_the_scan(self, catalog, tmp_path):
        good = result_for(catalog, ["Nidus Prime Chassis"])
        scanner = ScriptedScanner(catalog, {1: good})
        runner, _ = build(catalog, scanner, tmp_path, frames=[1])

        assert runner.scan_for(trigger(relic="Axi ZZ9")) is not None
        assert scanner.relics[0] is None

    def test_result_is_published_to_the_store(self, catalog, tmp_path):
        good = result_for(catalog, ["Nidus Prime Chassis"])
        runner, session = build(catalog, ScriptedScanner(catalog, {1: good}), tmp_path, frames=[1])

        runner.scan_for(trigger())
        assert session.store.latest is not None
        assert session.store.latest["source"] == "ee.log"

    def test_a_window_that_appears_mid_burst_is_used(self, catalog, tmp_path):
        good = result_for(catalog, ["Nidus Prime Chassis"])
        scanner = ScriptedScanner(catalog, {7: good})
        runner, _ = build(
            catalog, scanner, tmp_path, frames=[None, None, 7], burst_seconds=3.0
        )

        assert runner.scan_for(trigger()) is not None

    def test_a_backend_that_raises_does_not_end_the_burst(self, catalog, tmp_path):
        good = result_for(catalog, ["Nidus Prime Chassis"])

        class Flaky(FrameSource):
            def grab(self, region=None):
                if not self.regions:
                    self.regions.append(region)
                    raise RuntimeError("BadMatch")
                return super().grab(region)

        runner, _ = build(
            catalog, ScriptedScanner(catalog, {1: good}), tmp_path, frames=Flaky([1])
        )
        assert runner.scan_for(trigger()) is not None


class TestReplayedSources:
    """Saved screenshots are not a screen that is about to appear."""

    def test_a_replay_is_read_without_waiting(self, catalog, tmp_path):
        scanner = ScriptedScanner(catalog, {})
        source = FrameSource([1], name="replay")
        runner, _ = build(catalog, scanner, tmp_path, frames=source, fps=1.0, burst_seconds=30.0)

        started = time.monotonic()
        assert runner.scan_for(trigger()) is None
        assert time.monotonic() - started < 1.0
        assert len(scanner.seen) == REPLAY_FRAMES

    def test_an_exhausted_replay_stops_at_once(self, catalog, tmp_path):
        source = FrameSource([], name="replay")
        runner, _ = build(
            catalog, ScriptedScanner(catalog, {}), tmp_path, frames=source, burst_seconds=30.0
        )

        started = time.monotonic()
        assert runner.scan_for(trigger()) is None
        assert time.monotonic() - started < 1.0

    def test_no_backend_is_not_waited_on(self, catalog, tmp_path):
        runner, session = build(
            catalog, ScriptedScanner(catalog, {}), tmp_path, burst_seconds=30.0
        )
        assert session.backend is None

        started = time.monotonic()
        assert runner.scan_for(trigger()) is None
        assert time.monotonic() - started < 1.0


class TestSilentFailures:
    """A trigger that yields nothing must say so.

    The first live run on real hardware had a working trigger and no capture
    backend, and the app's entire response was to carry on looking idle. There
    was nothing for the user to report and nothing in the window to read.
    """

    def test_no_backend_is_reported_as_a_capture_problem(self, catalog, tmp_path):
        problems: list[str] = []
        runner, _ = build(
            catalog, ScriptedScanner(catalog, {}), tmp_path, on_problem=problems.append
        )

        assert runner.scan_for(trigger()) is None
        assert len(problems) == 1
        assert "no frames were captured" in problems[0]

    def test_a_window_that_never_appears_is_a_capture_problem(self, catalog, tmp_path):
        problems: list[str] = []
        runner, _ = build(
            catalog,
            ScriptedScanner(catalog, {}),
            tmp_path,
            frames=[None],
            on_problem=problems.append,
        )

        assert runner.scan_for(trigger()) is None
        assert "no frames were captured" in problems[0]

    def test_unreadable_frames_are_reported_as_a_reading_problem(self, catalog, tmp_path):
        problems: list[str] = []
        source = FrameSource([1], name="replay")
        runner, _ = build(
            catalog, ScriptedScanner(catalog, {}), tmp_path, frames=source,
            on_problem=problems.append,
        )

        assert runner.scan_for(trigger()) is None
        # Frames existed and did not read: a different fault from having none.
        assert f"{REPLAY_FRAMES} captured frames did not read" in problems[0]

    def test_a_good_scan_reports_no_problem(self, catalog, tmp_path):
        problems: list[str] = []
        good = result_for(catalog, ["Nidus Prime Chassis"])
        runner, _ = build(
            catalog, ScriptedScanner(catalog, {1: good}), tmp_path, frames=[1],
            on_problem=problems.append,
        )

        assert runner.scan_for(trigger())
        assert problems == []


class TestSettling:
    """One reward screen writes several trigger lines; one reading is enough."""

    def test_a_second_trigger_is_ignored_after_a_reading(self, catalog, tmp_path):
        good = result_for(catalog, ["Nidus Prime Chassis"])
        scanner = ScriptedScanner(catalog, {1: good})
        problems: list[str] = []
        # The screen is read, and is gone by the time the next line lands.
        runner, session = build(
            catalog, scanner, tmp_path, frames=[1, 2],
            on_problem=problems.append, settle_seconds=30.0,
        )

        assert runner.scan_for(trigger())
        # Without settling this grabs again and reports a failure to read what
        # was just read.
        assert runner.scan_for(trigger()) is None
        assert problems == []
        assert scanner.seen == [1]
        assert session.backend.grabs == 1

    def test_a_later_mission_still_scans(self, catalog, tmp_path):
        good = result_for(catalog, ["Nidus Prime Chassis"])
        scanner = ScriptedScanner(catalog, {1: good, 2: good})
        runner, _ = build(catalog, scanner, tmp_path, frames=[1, 2], settle_seconds=0.0)

        assert runner.scan_for(trigger())
        assert runner.scan_for(trigger())
        assert scanner.seen == [1, 2]


class TestKeptFailures:
    """A reward screen that would not read is the only evidence there will be."""

    def test_an_unread_frame_is_saved(self, catalog, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
        problems: list[str] = []
        runner, _ = build(
            catalog,
            ScriptedScanner(catalog, {}),
            tmp_path,
            frames=[1],
            on_problem=problems.append,
            keep_failures=True,
        )

        assert runner.scan_for(trigger()) is None
        saved = sorted((tmp_path / "voidsight" / "unread").glob("reward-*.png"))
        assert len(saved) == 1
        assert saved[0].name in problems[0]

    def test_the_frame_kept_is_the_whole_window(self, catalog, tmp_path, monkeypatch):
        """The burst only saw the band; a misplaced band needs the full picture."""
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
        source = FrameSource([1], size=(3440, 1440))
        runner, _ = build(
            catalog, ScriptedScanner(catalog, {}), tmp_path, frames=source, keep_failures=True
        )

        assert runner.scan_for(trigger()) is None
        assert all(region is not None for region in source.regions[:-1])
        assert source.regions[-1] is None

    def test_no_full_grab_when_failures_are_not_kept(self, catalog, tmp_path):
        source = FrameSource([1], size=(3440, 1440))
        runner, _ = build(
            catalog, ScriptedScanner(catalog, {}), tmp_path, frames=source, keep_failures=False
        )

        assert runner.scan_for(trigger()) is None
        assert all(region is not None for region in source.regions)

    def test_only_a_few_are_kept(self, catalog, tmp_path, monkeypatch):
        import time as time_module

        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
        source = FrameSource([1], name="replay")
        runner, _ = build(
            catalog, ScriptedScanner(catalog, {}), tmp_path, frames=source, keep_failures=True
        )
        stamps = iter([f"2026091{n}-000000" for n in range(6)])
        monkeypatch.setattr(time_module, "strftime", lambda *a: next(stamps))

        for _ in range(5):
            runner.scan_for(trigger())

        kept = sorted((tmp_path / "voidsight" / "unread").glob("reward-*.png"))
        assert len(kept) == 3
        # Full-screen PNGs: the newest are the ones worth having.
        assert kept[-1].name == "reward-20260914-000000.png"

    def test_nothing_is_written_when_there_were_no_frames(self, catalog, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
        runner, _ = build(
            catalog, ScriptedScanner(catalog, {}), tmp_path, keep_failures=True
        )

        assert runner.scan_for(trigger()) is None
        assert not (tmp_path / "voidsight" / "unread").exists()


class TestTriggerFromTheLog:
    """End to end: a line in EE.log, a burst, a result."""

    def wait_for(self, condition, seconds: float = 3.0) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.01)
        return False

    def test_a_reward_line_produces_a_result(self, catalog, tmp_path):
        good = result_for(catalog, ["Nidus Prime Chassis"])
        results: list[dict] = []
        runner, session = build(
            catalog, ScriptedScanner(catalog, {7: good}), tmp_path, frames=[1, 7],
            on_result=results.append, burst_seconds=3.0,
        )
        runner.watcher.interval = 0.01
        runner.start()
        try:
            assert session.backend.grabs == 0
            with (tmp_path / "EE.log").open("a") as handle:
                handle.write("5478.855 Sys [Info]: Got rewards\n")
            assert self.wait_for(lambda: results)
        finally:
            runner.stop()
        assert results[0]["rewards"][0]["name"] == "Nidus Prime Chassis Blueprint"

    def test_the_watcher_is_not_held_up_by_a_burst(self, catalog, tmp_path):
        runner, _ = build(
            catalog, ScriptedScanner(catalog, {}), tmp_path, frames=[1],
            fps=20.0, burst_seconds=1.0,
        )
        try:
            started = time.monotonic()
            runner._on_reward(trigger())
            assert time.monotonic() - started < 0.5
            assert runner.capturing
        finally:
            runner.stop()

    def test_more_lines_extend_the_burst_rather_than_starting_another(self, catalog, tmp_path):
        scanner = ScriptedScanner(catalog, {})
        problems: list[str] = []
        runner, _ = build(
            catalog, scanner, tmp_path, frames=[1], fps=20.0,
            burst_seconds=0.4, burst_limit=5.0, on_problem=problems.append,
        )
        try:
            started = time.monotonic()
            runner._on_reward(trigger())
            first = runner._burst
            time.sleep(0.25)
            runner._on_reward(trigger())
            assert runner._burst is first
            assert self.wait_for(lambda: not runner.capturing)
            # Ran past its own 0.4s because the second line said "still up".
            assert time.monotonic() - started > 0.55
        finally:
            runner.stop()
        # One screen, one burst, one report.
        assert len(problems) == 1

    def test_extension_is_bounded(self, catalog, tmp_path):
        runner, _ = build(
            catalog, ScriptedScanner(catalog, {}), tmp_path, frames=[1], fps=20.0,
            burst_seconds=0.2, burst_limit=0.5,
        )
        try:
            started = time.monotonic()
            runner._on_reward(trigger())
            while runner.capturing and time.monotonic() - started < 3.0:
                runner._on_reward(trigger())
                time.sleep(0.05)
            assert time.monotonic() - started < 1.5
        finally:
            runner.stop()

    def test_stopping_ends_a_burst(self, catalog, tmp_path):
        runner, _ = build(
            catalog, ScriptedScanner(catalog, {}), tmp_path, frames=[1], fps=20.0,
            burst_seconds=30.0,
        )
        runner._on_reward(trigger())
        assert runner.capturing
        burst = runner._burst
        runner.stop()
        assert not burst.is_alive()

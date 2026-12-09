"""Tests for the Herdr state-reporting integration."""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence

import pytest

from quartz import herdr


def _state_of(argv: Sequence[str]) -> str | None:
    if "--state" not in argv:
        return None
    return argv[list(argv).index("--state") + 1]


class RecordingRunner:
    """Stands in for the herdr CLI, recording every call."""

    def __init__(self, version: str = "herdr 0.7.1") -> None:
        self.version = version
        self.calls: list[list[str]] = []
        self.gate: threading.Event | None = None
        self.started = threading.Event()

    def __call__(self, argv: Sequence[str], timeout: float) -> str | None:
        self.calls.append(list(argv))
        if "--version" in argv:
            return self.version
        if self.gate is not None and not self.gate.is_set():
            self.started.set()
            self.gate.wait(2.0)
        return ""

    def methods(self) -> list[str]:
        return [call[2] for call in self.calls if len(call) > 2]

    def states(self) -> list[str | None]:
        return [_state_of(call) for call in self.calls if "--state" in call]


class ReporterFactory:
    def __init__(self, runner: RecordingRunner) -> None:
        self.runner = runner
        self.made: list[herdr.HerdrReporter] = []

    def make(self, **kwargs: object) -> herdr.HerdrReporter:
        reporter = herdr.HerdrReporter(
            pane_id="p1", binary="/opt/herdr", runner=self.runner, **kwargs  # type: ignore[arg-type]
        )
        self.made.append(reporter)
        return reporter

    def close(self) -> None:
        for reporter in self.made:
            reporter.close(0.5)


@pytest.fixture
def factory() -> RecordingRunner:
    runner = RecordingRunner()
    try:
        yield runner
    finally:
        herdr.stop()


def test_detect_requires_herdr_env() -> None:
    assert herdr.detect({}) is None
    assert herdr.detect({"HERDR_ENV": "0", "HERDR_PANE_ID": "p1"}) is None
    assert herdr.detect({"HERDR_ENV": "1", "HERDR_PANE_ID": ""}) is None


def test_detect_uses_bin_path_or_path_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    env = {"HERDR_ENV": "1", "HERDR_PANE_ID": "p1", "HERDR_BIN_PATH": "/opt/herdr"}
    assert herdr.detect(env) == ("p1", "/opt/herdr")

    monkeypatch.setattr(herdr.shutil, "which", lambda name: "/usr/bin/herdr")
    assert herdr.detect({"HERDR_ENV": "1", "HERDR_PANE_ID": "p1"}) == ("p1", "/usr/bin/herdr")

    monkeypatch.setattr(herdr.shutil, "which", lambda name: None)
    assert herdr.detect({"HERDR_ENV": "1", "HERDR_PANE_ID": "p1"}) is None


def test_state_reports_use_the_documented_argv(factory: RecordingRunner) -> None:
    reporter = herdr.HerdrReporter(pane_id="w1:p3", binary="/opt/herdr", runner=factory)
    try:
        reporter.working()
        reporter.flush(2.0)
        reporter.blocked("Pick a model")
        reporter.flush(2.0)
    finally:
        reporter.close(0.5)

    assert factory.calls[0][:6] == [
        "/opt/herdr",
        "pane",
        "report-agent",
        "w1:p3",
        "--source",
        herdr.SOURCE,
    ]
    assert factory.calls[0][factory.calls[0].index("--agent") + 1] == herdr.AGENT
    assert factory.states() == ["working", "blocked"]
    blocked = next(call for call in factory.calls if "--state" in call and "blocked" in call)
    assert blocked[blocked.index("--message") + 1] == "Pick a model"


def test_seq_strictly_increases(factory: RecordingRunner) -> None:
    reporter = herdr.HerdrReporter(pane_id="p1", binary="/opt/herdr", runner=factory)
    try:
        for _ in range(3):
            reporter.idle()
        reporter.release()
        reporter.flush(2.0)
    finally:
        reporter.close(0.5)

    seqs = [int(call[call.index("--seq") + 1]) for call in factory.calls]
    assert seqs == sorted(seqs)
    assert len(set(seqs)) == len(seqs)


def test_session_report_and_state_carry_the_session_id(factory: RecordingRunner) -> None:
    reporter = herdr.HerdrReporter(pane_id="p1", binary="/opt/herdr", runner=factory)
    try:
        reporter.set_session("abc123")
        reporter.flush(2.0)
        reporter.working()
        reporter.flush(2.0)
    finally:
        reporter.close(0.5)

    session_call = next(call for call in factory.calls if "report-agent-session" in call)
    assert session_call[session_call.index("--agent-session-id") + 1] == "abc123"
    state_call = next(call for call in factory.calls if "--state" in call)
    assert state_call[state_call.index("--agent-session-id") + 1] == "abc123"


def test_resume_command_only_on_supported_versions() -> None:
    old = RecordingRunner(version="herdr 0.7.1")
    reporter = herdr.HerdrReporter(pane_id="p1", binary="/opt/herdr", runner=old)
    try:
        reporter.set_session("abc123")
        reporter.idle()
        reporter.flush(2.0)
    finally:
        reporter.close(0.5)
    assert all("--" not in call for call in old.calls if "--state" in call)

    new = RecordingRunner(version="herdr 0.9.2")
    reporter = herdr.HerdrReporter(pane_id="p1", binary="/opt/herdr", runner=new)
    try:
        reporter.set_session("abc123")
        reporter.idle()
        reporter.flush(2.0)
    finally:
        reporter.close(0.5)
    state_call = next(call for call in new.calls if "--state" in call)
    tail = state_call[state_call.index("--") + 1 :]
    assert tail == [herdr.SESSION_COMMAND, "-r", "abc123"]


def test_close_releases_the_pane_and_stops_the_worker(factory: RecordingRunner) -> None:
    reporter = herdr.HerdrReporter(pane_id="p1", binary="/opt/herdr", runner=factory)
    reporter.idle()
    reporter.close(2.0)

    methods = factory.methods()
    assert "release-agent" in methods
    assert methods.index("release-agent") > methods.index("report-agent")
    assert not reporter._thread.is_alive()


def test_newest_state_wins_while_a_report_is_in_flight(factory: RecordingRunner) -> None:
    factory.gate = threading.Event()
    reporter = herdr.HerdrReporter(pane_id="p1", binary="/opt/herdr", runner=factory)
    try:
        reporter.working()
        assert factory.started.wait(2.0)
        reporter.blocked("stale")
        reporter.working("stale")
        reporter.idle()
        factory.gate.set()
        reporter.flush(2.0)
    finally:
        reporter.close(0.5)

    assert factory.states() == ["working", "idle"]


def test_start_is_a_noop_outside_herdr() -> None:
    assert herdr.start(env={}) is None
    herdr.working()
    herdr.idle()
    herdr.blocked("nothing happens")
    herdr.session_changed("abc")
    assert herdr.get() is None


def test_start_reports_inside_herdr_and_is_idempotent(factory: RecordingRunner) -> None:
    env = {"HERDR_ENV": "1", "HERDR_PANE_ID": "p9", "HERDR_BIN_PATH": "/opt/herdr"}
    first = herdr.start("abc123", env=env, runner=factory)
    second = herdr.start("def456", env=env, runner=factory)
    try:
        assert first is not None and first is second
        herdr.working()
        second.flush(2.0)
    finally:
        herdr.stop()

    session_ids = [call[call.index("--agent-session-id") + 1] for call in factory.calls if "--agent-session-id" in call]
    assert "def456" in session_ids  # the newest session wins the one-slot queue
    assert herdr.get() is None


def test_stop_flushes_pending_reports(factory: RecordingRunner) -> None:
    env = {"HERDR_ENV": "1", "HERDR_PANE_ID": "p9", "HERDR_BIN_PATH": "/opt/herdr"}
    assert herdr.start(env=env, runner=factory) is not None
    herdr.working()
    herdr.stop()

    assert factory.states() == ["working"]
    assert "release-agent" in factory.methods()
    time.sleep(0)  # keep the worker-teardown path honest without a busy wait


# --- modal reporting ---------------------------------------------------


def test_screen_title_reads_modal_labels() -> None:
    from quartz.tui.modals import screen_title
    from quartz.tui.textual_modals import OptionPicker, TextPrompt

    assert screen_title(OptionPicker("Pick a model", [("a", "A")])) == "Pick a model"
    assert screen_title(TextPrompt("API key", secret=True)) == "API key"


def test_screen_title_falls_back_to_the_class_name() -> None:
    from textual.screen import ModalScreen

    from quartz.tui.modals import screen_title

    class PlainScreen(ModalScreen[None]):
        pass

    assert screen_title(PlainScreen()) == "Plain Screen"


async def test_ask_reports_blocked_while_the_modal_is_open(factory: RecordingRunner) -> None:
    import asyncio

    from quartz.tui import modals
    from quartz.tui.render import set_active_dock
    from quartz.tui.textual_modals import OptionPicker

    started = asyncio.Event()
    release = asyncio.Event()

    class Dock:
        async def ask(self, screen: object) -> str:
            started.set()
            await release.wait()
            return "chosen"

    env = {"HERDR_ENV": "1", "HERDR_PANE_ID": "p1", "HERDR_BIN_PATH": "/opt/herdr"}
    reporter = herdr.start(env=env, runner=factory)
    assert reporter is not None
    set_active_dock(Dock())
    try:
        task = asyncio.create_task(modals._ask(OptionPicker("Pick a model", [("a", "A")])))
        await started.wait()
        reporter.flush(2.0)
        assert factory.states() == ["blocked"]
        blocked = factory.calls[0]
        assert blocked[blocked.index("--message") + 1] == "Pick a model"

        release.set()
        assert await task == "chosen"
        reporter.flush(2.0)
        assert factory.states() == ["blocked", "idle"]
    finally:
        set_active_dock(None)
        herdr.stop()

"""Session persistence, naming, concurrency, indexing, and the session controller.

Merged from `test_session.py`, `test_session_cadence.py`, `test_session_concurrency.py`, `test_session_controller.py`, `test_session_index.py`, `test_session_naming.py`.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from quartz.bootstrap import BootstrapOptions, build_runtime
from quartz.core.commands.registry import COMMAND_REGISTRY
from quartz.core.session import ORIGIN_CHANNEL, ORIGIN_CLI, Session
from quartz.kernel.records import (
    decode_line,
    decode_lines,
    encode_record,
    iter_file_records,
    meta_fields,
    read_tail_bytes,
    type_of,
)
from quartz.kernel.session_index import SessionIndex, get_session_index
from quartz.settings import Settings, clear_settings_cache, save_settings
from quartz.storage import QuartzDB

# --- from test_session.py ---


def test_session_jsonl_save_load_and_compaction(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    s = Session.create(tmp_path, sessions_dir=sessions_dir)

    msgs = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi there"},
    ]
    s.save_messages(msgs)

    msgs.append({"role": "user", "content": "next"})
    s.save_messages(msgs)

    loaded_s, loaded_msgs = Session.load(s.id, sessions_dir=sessions_dir)
    assert loaded_s.id == s.id
    assert loaded_msgs == msgs

    # Simulate compaction replacing older messages
    compacted = [{"role": "user", "content": "[compaction-summary]"}, {"role": "user", "content": "next"}]
    loaded_s.save_messages(compacted, compacted=True)

    _, reloaded_msgs = Session.load(s.id, sessions_dir=sessions_dir)
    assert reloaded_msgs == compacted


def test_session_fork_and_latest(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    s1 = Session.create(tmp_path, sessions_dir=sessions_dir)
    s1.save_messages([{"role": "user", "content": "one"}])

    assert Session.latest_id(sessions_dir=sessions_dir) == s1.id

    forked, f_msgs = Session.fork(s1.id, tmp_path, sessions_dir=sessions_dir)
    assert forked.id != s1.id
    assert f_msgs == [{"role": "user", "content": "one"}]


def test_session_model_config_round_trips(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    s = Session.create(tmp_path, sessions_dir=sessions_dir, provider="deepseek", model="deepseek-pro", effort="max")
    s.save_messages([{"role": "user", "content": "hello"}])

    loaded, _ = Session.load(s.id, sessions_dir=sessions_dir)
    assert (loaded.provider, loaded.model, loaded.effort) == ("deepseek", "deepseek-pro", "max")

    loaded.set_effort("low")
    reloaded, _ = Session.load(s.id, sessions_dir=sessions_dir)
    assert (reloaded.provider, reloaded.model, reloaded.effort) == ("deepseek", "deepseek-pro", "low")


def test_session_without_model_config_loads_as_none(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    s = Session.create(tmp_path, sessions_dir=sessions_dir)
    s.save_messages([{"role": "user", "content": "hello"}])

    loaded, _ = Session.load(s.id, sessions_dir=sessions_dir)
    assert (loaded.provider, loaded.model, loaded.effort) == (None, None, None)


def test_session_fork_copies_model_config(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    s = Session.create(tmp_path, sessions_dir=sessions_dir, provider="openai", model="o4-mini", effort="high")
    s.save_messages([{"role": "user", "content": "one"}])

    forked, _ = Session.fork(s.id, tmp_path, sessions_dir=sessions_dir)
    loaded, _ = Session.load(forked.id, sessions_dir=sessions_dir)
    assert (loaded.provider, loaded.model, loaded.effort) == ("openai", "o4-mini", "high")


def test_session_lazy_create_and_latest_skips_empty(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    s1 = Session.create(tmp_path, sessions_dir=sessions_dir)
    s1.save_messages([{"role": "user", "content": "real message"}])

    # Creating a new session without saving messages should not write a file
    s_unused = Session.create(tmp_path, sessions_dir=sessions_dir)
    assert not s_unused.jsonl_path.exists()

    # Even if an empty meta-only .jsonl exists with newer mtime, latest_id skips it
    empty_file = sessions_dir / "99999999-999999-empty0.jsonl"
    empty_file.write_text('{"type": "meta", "id": "empty"}\n', encoding="utf-8")
    assert Session.latest_id(sessions_dir=sessions_dir) == s1.id


def test_session_latest_filters_by_cwd_and_persists_usage(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()

    s_a = Session.create(dir_a, sessions_dir=sessions_dir)
    s_a.save_messages([{"role": "user", "content": "in dir_a"}])
    s_a.save_usage({"prompt_tokens": 4200, "cached_tokens": 1000, "total_prompt_tokens": 4200})

    s_b = Session.create(dir_b, sessions_dir=sessions_dir)
    s_b.save_messages([{"role": "user", "content": "in dir_b"}])

    # Latest for dir_a should still be s_a even though s_b is newer globally
    assert Session.latest_id(cwd=dir_a, sessions_dir=sessions_dir) == s_a.id
    assert Session.latest_id(cwd=dir_b, sessions_dir=sessions_dir) == s_b.id
    assert Session.latest_id(cwd=tmp_path, sessions_dir=sessions_dir) is None

    loaded_a, _ = Session.load(s_a.id, sessions_dir=sessions_dir)
    assert loaded_a.last_usage == {"prompt_tokens": 4200, "cached_tokens": 1000, "total_prompt_tokens": 4200}

    forked_a, _ = Session.fork(s_a.id, dir_a, sessions_dir=sessions_dir)
    reloaded_fork, _ = Session.load(forked_a.id, sessions_dir=sessions_dir)
    assert reloaded_fork.last_usage == loaded_a.last_usage


def test_session_list_for_cwd(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()

    s1 = Session.create(dir_a, sessions_dir=sessions_dir)
    s1.save_messages([{"role": "user", "content": "first in a"}, {"role": "assistant", "content": "ok"}])

    s_other = Session.create(dir_b, sessions_dir=sessions_dir)
    s_other.save_messages([{"role": "user", "content": "in b"}])

    s2 = Session.create(dir_a, sessions_dir=sessions_dir)
    s2.save_messages([{"role": "user", "content": "second in a"}])

    # Two sessions written in the same filesystem tick share an mtime, which makes the
    # newest-first order incidental. Backdate s1 so the assertion tests the contract.
    stale = s1.jsonl_path.stat().st_mtime_ns
    os.utime(s1.jsonl_path, ns=(stale - 1_000_000_000, stale - 1_000_000_000))

    listed = Session.list_for_cwd(dir_a, sessions_dir=sessions_dir)
    assert [item["id"] for item in listed] == [s2.id, s1.id]
    assert listed[0]["preview"] == "second in a"
    assert listed[0]["message_count"] == 1
    assert listed[1]["preview"] == "first in a"
    assert listed[1]["message_count"] == 2


def test_latest_id_skips_channel_sessions(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    cli = Session.create(tmp_path, sessions_dir=sessions_dir)
    cli.save_messages([{"role": "user", "content": "terminal work"}])
    chan = Session.create(tmp_path, sessions_dir=sessions_dir, origin=ORIGIN_CHANNEL)
    assert chan.origin == ORIGIN_CHANNEL
    chan.save_messages([{"role": "user", "content": "[channel:email from:user@example.internal]\n\nemail work"}])
    # Ensure deterministic mtime ordering when both sessions are created within the same second.
    chan_file = sessions_dir / f"{chan.id}.jsonl"
    st = chan_file.stat()
    os.utime(chan_file, (st.st_atime + 2.0, st.st_mtime + 2.0))
    assert Session.latest_id(cwd=tmp_path, sessions_dir=sessions_dir) == cli.id
    assert Session.latest_id(cwd=tmp_path, sessions_dir=sessions_dir, origins=(ORIGIN_CLI, ORIGIN_CHANNEL)) == chan.id
    listed = Session.list_for_cwd(tmp_path, sessions_dir=sessions_dir, origins=(ORIGIN_CLI,))
    assert [item["id"] for item in listed] == [cli.id]
    loaded, _ = Session.load(chan.id, sessions_dir=sessions_dir)
    assert loaded.origin == ORIGIN_CHANNEL


def test_legacy_channel_prefix_reindexes_as_channel(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    _write_session(
        sessions_dir,
        "20261228-022034-b5aa71",
        tmp_path,
        [
            {"role": "user", "content": '[channel:email from:user@example.internal subject:"x"]\n\nhello'},
            {"role": "assistant", "content": "reply"},
        ],
        origin=ORIGIN_CLI,
    )
    rows, _ = Session.list_all(cwd=tmp_path, sessions_dir=sessions_dir, limit=None)
    assert [r["origin"] for r in rows] == ["channel"]
    assert Session.latest_id(cwd=tmp_path, sessions_dir=sessions_dir) is None


def test_session_save_messages_detects_in_place_and_grown_compaction(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    s = Session.create(tmp_path, sessions_dir=sessions_dir)

    msgs = [
        {"role": "user", "content": "run"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "ipython", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "tc1", "content": "huge output " * 50},
        {"role": "assistant", "content": "done"},
    ]
    s.save_messages(msgs)

    # 1) Same-length CLEARED_TOOL_RESULTS style replacement without compacted=True
    cleared = [
        msgs[0],
        msgs[1],
        {"role": "tool", "tool_call_id": "tc1", "content": "[cleared]"},
        msgs[3],
    ]
    s.save_messages(cleared)
    _, reloaded = Session.load(s.id, sessions_dir=sessions_dir)
    assert reloaded == cleared

    # 2) SUMMARIZED-then-grown list (longer than _persisted_count=4) without compacted=True
    summarized_and_grown = [
        {"role": "user", "content": "[compaction-summary]"},
        {"role": "assistant", "content": "resumed"},
        {"role": "user", "content": "follow up 1"},
        {"role": "assistant", "content": "ok 1"},
        {"role": "user", "content": "follow up 2"},
    ]
    s.save_messages(summarized_and_grown)
    _, reloaded2 = Session.load(s.id, sessions_dir=sessions_dir)
    assert reloaded2 == summarized_and_grown


def test_created_session_records_its_origin(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    legacy = Session.create(tmp_path, sessions_dir=sessions_dir, origin="web")
    cli = Session.create(tmp_path, sessions_dir=sessions_dir)
    for session in (legacy, cli):
        session.save_messages([{"role": "user", "content": "hi"}])

    # "web" belonged to the removed web transport; it normalizes to the one
    # origin that still exists. The field is written explicitly so a reader never
    # has to know which fields were optional when the file was created.
    meta = json.loads((sessions_dir / f"{legacy.id}.jsonl").read_text().splitlines()[0])
    assert meta["origin"] == "cli"
    assert json.loads((sessions_dir / f"{cli.id}.jsonl").read_text().splitlines()[0])["origin"] == "cli"

    loaded, _ = Session.load(legacy.id, sessions_dir=sessions_dir)
    assert loaded.origin == "cli"


def test_unknown_origin_is_stamped_as_cli(tmp_path: Path) -> None:
    """A typo must not create a second origin nothing can reason about."""
    sessions_dir = tmp_path / "sessions"
    session = Session.create(tmp_path, sessions_dir=sessions_dir, origin="browser")
    assert session.origin == "cli"


def test_session_without_origin_reads_as_cli(tmp_path: Path) -> None:
    """Sessions written before `origin` existed must not crash or look like web."""
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    legacy = sessions_dir / "20200101-000000-legacy.jsonl"
    legacy.write_text(
        json.dumps({"type": "meta", "id": "legacy", "cwd": str(tmp_path)})
        + "\n"
        + json.dumps({"type": "message", "message": {"role": "user", "content": "old"}})
        + "\n",
        encoding="utf-8",
    )

    rows, _ = Session.list_all(sessions_dir=sessions_dir)
    assert [row["origin"] for row in rows] == ["cli"]

    loaded, _ = Session.load("20200101-000000-legacy", sessions_dir=sessions_dir)
    assert loaded.origin == "cli"


def test_list_all_surfaces_origin_and_whether_the_cwd_still_exists(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    here = tmp_path / "here"
    here.mkdir()
    gone = tmp_path / "gone"
    gone.mkdir()

    present = Session.create(here, sessions_dir=sessions_dir)
    present.save_messages([{"role": "user", "content": "in here"}])
    vanished = Session.create(gone, sessions_dir=sessions_dir)
    vanished.save_messages([{"role": "user", "content": "in a removed worktree"}])
    # A worktree removal, which is exactly how a workspace goes missing.
    gone.rmdir()

    rows, _ = Session.list_all(sessions_dir=sessions_dir)
    by_id = {row["sessionId"]: row for row in rows}
    assert by_id[present.id]["origin"] == "cli"
    assert by_id[present.id]["cwdExists"] is True
    assert by_id[vanished.id]["origin"] == "cli"
    assert by_id[vanished.id]["cwdExists"] is False


def test_list_all_without_a_limit_returns_every_session(tmp_path: Path) -> None:
    """A caller that draws folders rather than pages asks for all of them."""
    sessions_dir = tmp_path / "sessions"
    for index in range(3):
        session = Session.create(tmp_path, sessions_dir=sessions_dir)
        session.save_messages([{"role": "user", "content": f"msg {index}"}])

    rows, cursor = Session.list_all(sessions_dir=sessions_dir, limit=None)
    assert len(rows) == 3
    assert cursor is None


def test_fork_keeps_the_origin_of_its_source(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    # A log written by the removed web transport; load normalizes it.
    legacy = sessions_dir / "20200101-000000-legacy.jsonl"
    legacy.write_text(
        json.dumps({"type": "meta", "id": "20200101-000000-legacy", "cwd": str(tmp_path), "origin": "web"})
        + "\n"
        + json.dumps({"type": "message", "message": {"role": "user", "content": "one"}})
        + "\n",
        encoding="utf-8",
    )

    source, _ = Session.load("20200101-000000-legacy", sessions_dir=sessions_dir)
    assert source.origin == "cli"

    forked, _ = Session.fork(source.id, tmp_path, sessions_dir=sessions_dir)
    assert forked.origin == "cli"


def test_session_id_rejects_path_traversal(tmp_path: Path) -> None:

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    secret = tmp_path / "secret.jsonl"
    secret.write_text('{"type": "meta", "cwd": "/tmp"}\n', encoding="utf-8")

    # Symlink inside sessions_dir pointing outside must also be rejected.
    escape_link = sessions_dir / "escape.jsonl"
    os.symlink(secret, escape_link)

    bad_ids = [
        "../secret",
        "/abs/path",
        str(secret.with_suffix("")),
        "foo/bar",
        "foo\\bar",
        ".",
        "..",
        "",
        "   ",
        "bad\x00id",
        "escape",
    ]
    for bad_id in bad_ids:
        with pytest.raises(ValueError):
            Session(bad_id, sessions_dir=sessions_dir)
        with pytest.raises(ValueError):
            Session.load(bad_id, sessions_dir=sessions_dir)
        with pytest.raises(ValueError):
            Session.fork(bad_id, tmp_path, sessions_dir=sessions_dir)
        with pytest.raises(ValueError):
            Session.recorded_cwd(bad_id, sessions_dir=sessions_dir)


def test_load_ignores_legacy_ui_meta_records(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    s = Session.create(tmp_path, sessions_dir=sessions_dir)
    s.save_messages([{"role": "user", "content": "hello"}])
    with s.jsonl_path.open("a", encoding="utf-8") as fh:
        fh.write('{"type":"ui_meta","cell_meta":{"tc_1":{"ok":true,"duration_s":1.5}},"steering_indices":[0]}\n')
    loaded, loaded_msgs = Session.load(s.id, sessions_dir=sessions_dir)
    assert loaded.id == s.id
    assert loaded_msgs == [{"role": "user", "content": "hello"}]


def test_list_all_includes_preview_for_forked_session(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    source = Session.create(tmp_path, sessions_dir=sessions_dir)
    source.save_messages(
        [
            {"role": "user", "content": "Explain the compaction preview"},
            {"role": "assistant", "content": "Sure."},
        ]
    )
    forked, _ = Session.fork(source.id, tmp_path, sessions_dir=sessions_dir)

    rows, _ = Session.list_all(sessions_dir=sessions_dir)
    by_id = {row["sessionId"]: row for row in rows}
    assert by_id[forked.id]["title"] == "Explain the compaction preview"


def test_load_repairs_dangling_tool_calls_and_heals_on_next_save(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    s = Session.create(tmp_path, sessions_dir=sessions_dir)
    s.save_messages(
        [
            {"role": "user", "content": "First"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "tc_missing", "type": "function", "function": {"name": "ipython", "arguments": "{}"}}
                ],
            },
            {"role": "user", "content": "Continue"},
        ]
    )

    loaded, msgs = Session.load(s.id, sessions_dir=sessions_dir)
    assert [m["role"] for m in msgs] == ["user", "user"]
    assert [m["content"] for m in msgs] == ["First", "Continue"]

    msgs.append({"role": "assistant", "content": "Back on track."})
    loaded.save_messages(msgs)

    _, reloaded = Session.load(s.id, sessions_dir=sessions_dir)
    assert [m["role"] for m in reloaded] == ["user", "user", "assistant"]


# --- from test_session_cadence.py ---


def test_session_cadence_persists_loads_forks_and_clears(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    cwd = tmp_path / "proj"
    cwd.mkdir()

    s = Session.create(cwd, sessions_dir=sessions_dir)
    s.set_progress_every(10)
    s.save_messages([{"role": "user", "content": "hi"}])

    loaded, _ = Session.load(s.id, sessions_dir=sessions_dir)
    assert loaded.progress_every == 10

    forked, _ = Session.fork(s.id, cwd, sessions_dir=sessions_dir)
    forked_loaded, _ = Session.load(forked.id, sessions_dir=sessions_dir)
    assert forked_loaded.progress_every == 10

    loaded.set_progress_every(None)
    reloaded, _ = Session.load(s.id, sessions_dir=sessions_dir)
    assert reloaded.progress_every is None


def test_session_cadence_rejects_invalid_values(tmp_path: Path) -> None:
    s = Session.create(tmp_path, sessions_dir=tmp_path / "sessions")
    with pytest.raises(ValueError):
        s.set_progress_every(-1)
    with pytest.raises(ValueError):
        s.set_progress_every(True)


def test_bootstrap_resolves_session_cadence_with_global_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr("quartz.settings.config_file_path", lambda: cfg_path)
    monkeypatch.setattr("quartz.core.session.default_sessions_dir", lambda: tmp_path / "sessions")
    clear_settings_cache()
    save_settings(Settings(progress_every=7), path=cfg_path)

    cwd = tmp_path / "work"
    cwd.mkdir()
    sessions_dir = tmp_path / "sessions"
    sess = Session.create(cwd, sessions_dir=sessions_dir)
    sess.set_progress_every(2)
    sess.save_messages([{"role": "user", "content": "hello"}])

    class _FakeKernel:
        def __init__(self, **_kw: Any) -> None:
            self.configured: list[dict[str, Any]] = []

        def start(self) -> None:
            pass

        def close(self) -> None:
            pass

        def configure(self, **kw: Any) -> None:
            self.configured.append(kw)

        def running_bash_count(self) -> int:
            return 0

    fake_client = SimpleNamespace(list_models=list, list_model_details=list)
    rt, _ = build_runtime(
        BootstrapOptions(
            cwd=cwd,
            resume_id=sess.id,
            kernel_factory=lambda cwd: _FakeKernel(),
            client_factory=lambda: (fake_client, "openai", "gpt-5", "medium", 128_000),
        )
    )
    assert rt.progress_every == 2
    clear_settings_cache()


# --- from test_session_concurrency.py ---


def test_concurrent_save_messages_and_meta_updates_preserve_all_records(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    session = Session.create(tmp_path, sessions_dir=sessions_dir)
    messages: list[dict[str, object]] = [{"role": "user", "content": "seed"}]
    session.save_messages(messages)

    total_appends = 60
    errors: list[BaseException] = []
    start_barrier = threading.Barrier(3)

    def writer_messages() -> None:
        try:
            start_barrier.wait()
            for idx in range(total_appends):
                messages.append({"role": "assistant", "content": f"msg-{idx}"})
                session.save_messages(messages)
        except BaseException as exc:  # pragma: no cover - surfaced by assert below
            errors.append(exc)

    def writer_name() -> None:
        try:
            start_barrier.wait()
            for idx in range(total_appends):
                session.set_name(f"Session {idx}")
        except BaseException as exc:  # pragma: no cover - surfaced by assert below
            errors.append(exc)

    def writer_progress() -> None:
        try:
            start_barrier.wait()
            for idx in range(total_appends):
                session.set_progress_every(idx)
        except BaseException as exc:  # pragma: no cover - surfaced by assert below
            errors.append(exc)

    threads = [
        threading.Thread(target=writer_messages),
        threading.Thread(target=writer_name),
        threading.Thread(target=writer_progress),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors
    assert all(not t.is_alive() for t in threads)

    raw_lines = session.jsonl_path.read_text(encoding="utf-8").splitlines()
    parsed = [json.loads(line) for line in raw_lines]
    assert parsed[0]["type"] == "meta"

    loaded, loaded_msgs = Session.load(session.id, sessions_dir=sessions_dir)
    assert loaded_msgs == messages
    assert len(loaded_msgs) == total_appends + 1
    assert loaded.name == f"Session {total_appends - 1}"
    assert loaded.progress_every == total_appends - 1


def test_incremental_save_messages_detects_prefix_replacement(
    tmp_path: Path,
) -> None:
    """Append-only saves keep the prefix; replacing a persisted message object
    (compaction-style) is detected by identity and writes a compaction record.
    In-place mutation of a persisted dict is outside the append-only contract:
    production paths never do it (compaction/repair build replacements)."""
    sessions_dir = tmp_path / "sessions"
    session = Session.create(tmp_path, sessions_dir=sessions_dir)

    messages: list[dict[str, object]] = [
        {"role": "user", "content": [{"type": "text", "text": "first"}]},
        {"role": "assistant", "content": "second"},
    ]
    session.save_messages(messages)
    id0, id1 = session._persisted_ids[0], session._persisted_ids[1]

    # Append-only save keeps earlier persisted identities untouched.
    messages.append({"role": "user", "content": [{"type": "text", "text": "third"}]})
    session.save_messages(messages)

    assert session._persisted_ids[0] == id0
    assert session._persisted_ids[1] == id1
    assert len(session._persisted_ids) == 3

    # Replacing a persisted message object is detected as a prefix change.
    messages[2] = {"role": "user", "content": [{"type": "text", "text": "replaced-third"}]}
    messages.append({"role": "assistant", "content": "fourth"})
    session.save_messages(messages)

    _, loaded_msgs = Session.load(session.id, sessions_dir=sessions_dir)
    assert loaded_msgs == messages


def test_meta_patch_appends_without_rewriting_jsonl_file(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    session = Session.create(tmp_path, sessions_dir=sessions_dir)
    session.save_messages([{"role": "user", "content": "hello"}])

    st_before = session.jsonl_path.stat()
    session.set_name("fast-patch")
    session.set_progress_every(3)
    st_after = session.jsonl_path.stat()

    # Appending meta_patch preserves the file inode instead of rewriting via temp file.
    assert st_after.st_ino == st_before.st_ino
    assert st_after.st_size > st_before.st_size
    loaded, msgs = Session.load(session.id, sessions_dir=sessions_dir)
    assert loaded.name == "fast-patch"
    assert loaded.progress_every == 3
    assert msgs == [{"role": "user", "content": "hello"}]


# --- from test_session_index.py ---


def _write_session(
    sessions_dir: Path,
    session_id: str,
    cwd: Path,
    messages: list[dict[str, object]],
    *,
    # Legacy value: sessions written by the removed web transport still parse.
    origin: str = "web",
) -> Path:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    path = sessions_dir / f"{session_id}.jsonl"
    lines = [json.dumps({"type": "meta", "cwd": str(cwd.resolve()), "origin": origin})]
    for msg in messages:
        lines.append(json.dumps({"type": "message", "message": msg}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestSessionIndex:
    def test_sync_and_fts5_search_and_incremental_updates(self, tmp_path: Path) -> None:
        sessions_dir = tmp_path / "sessions"
        ws_a = tmp_path / "proj-a"
        ws_b = tmp_path / "proj-b"
        ws_a.mkdir()
        ws_b.mkdir()

        p1 = _write_session(
            sessions_dir,
            "20260401-100000-aaaaaa",
            ws_a,
            [
                {"role": "user", "content": "Help me migrate Quartz bots to SQLite WAL mode"},
                {"role": "assistant", "content": "Sure, let's enable PRAGMA journal_mode=WAL."},
            ],
            origin="web",
        )
        _write_session(
            sessions_dir,
            "20260401-110000-bbbbbb",
            ws_b,
            [
                {"role": "user", "content": "Fix C++ compiler flags and foo-bar parser"},
                {"role": "assistant", "content": "Updated CMakeLists.txt for foo-bar."},
            ],
            origin=ORIGIN_CLI,
        )

        with QuartzDB(tmp_path / "index.db") as db:
            idx = SessionIndex(db)
            rows, next_cursor = idx.list_all(sessions_dir, limit=None)
            assert next_cursor is None
            assert {r["sessionId"] for r in rows} == {
                "20260401-100000-aaaaaa",
                "20260401-110000-bbbbbb",
            }

            # FTS5 keyword search
            hits = idx.search(sessions_dir, "SQLite WAL")
            assert [h["sessionId"] for h in hits] == ["20260401-100000-aaaaaa"]
            assert hits[0]["snippet"]

            # Punctuation / FTS5 operator characters must NEVER raise syntax errors
            hits_punct = idx.search(sessions_dir, 'foo-bar c++ "parser: *')
            assert any(h["sessionId"] == "20260401-110000-bbbbbb" for h in hits_punct)

            # Empty/whitespace query returns empty list safely
            assert idx.search(sessions_dir, "   ") == []

            # CWD filtering
            hits_cwd = idx.search(sessions_dir, "WAL", cwd=ws_b)
            assert hits_cwd == []

            # Deleting a .jsonl outside Session writes removes it from index and
            # FTS5 on the next explicit sync (reads no longer rescan the directory).
            p1.unlink()
            idx.sync_dir(sessions_dir)
            assert idx.search(sessions_dir, "SQLite WAL") == []
            rows_after, _ = idx.list_all(sessions_dir, limit=None)
            assert [r["sessionId"] for r in rows_after] == ["20260401-110000-bbbbbb"]

    def test_session_search_classmethod_and_http_route(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sessions_dir = tmp_path / "sessions"
        ws = tmp_path / "workspace"
        ws.mkdir()
        monkeypatch.setenv("SESSION_DIR", str(sessions_dir))
        monkeypatch.setenv("QUARTZ_DB_PATH", str(tmp_path / "quartz.db"))

        _write_session(
            sessions_dir,
            "20260402-120000-cccccc",
            ws,
            [
                {"role": "user", "content": "Investigate kubernetes pod eviction"},
                {"role": "assistant", "content": "Checking OOMKilled events."},
            ],
            origin="web",
        )

        # Core classmethod works directly
        core_hits = Session.search("kubernetes", sessions_dir=sessions_dir)
        assert len(core_hits) == 1
        assert core_hits[0]["sessionId"] == "20260402-120000-cccccc"

    def test_incremental_tail_sync_keyset_pagination_and_rowid_alignment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import os
        import time

        from quartz.kernel import session_index as si

        sessions_dir = tmp_path / "sessions"
        ws = tmp_path / "ws"
        ws.mkdir()

        s1 = Session.create(ws, sessions_dir=sessions_dir)
        s1_messages: list[dict[str, str]] = [{"role": "user", "content": "alpha topic"}]
        s1.save_messages(s1_messages)
        s2 = Session.create(ws, sessions_dir=sessions_dir)
        s2.save_messages([{"role": "user", "content": "beta topic"}])
        s3 = Session.create(ws, sessions_dir=sessions_dir)
        s3.save_messages([{"role": "user", "content": "gamma topic"}])

        now = time.time()
        os.utime(s1.jsonl_path, (now - 30, now - 30))
        os.utime(s2.jsonl_path, (now - 20, now - 20))
        os.utime(s3.jsonl_path, (now - 10, now - 10))

        # get_session_index caches its instance per DB path so _existing_cache persists across calls.
        idx_a = si.get_session_index(sessions_dir)
        idx_b = si.get_session_index(sessions_dir)
        assert idx_a is idx_b

        # Keyset pagination returns non-overlapping pages in newest-first order.
        page1, cursor1 = idx_a.list_all(sessions_dir, limit=2)
        assert [r["sessionId"] for r in page1] == [s3.id, s2.id]
        assert cursor1 == s2.id
        page2, cursor2 = idx_a.list_all(sessions_dir, cursor=cursor1, limit=2)
        assert [r["sessionId"] for r in page2] == [s1.id]
        assert cursor2 is None
        # Unknown cursor returns empty page cleanly.
        assert idx_a.list_all(sessions_dir, cursor="does-not-exist", limit=2) == ([], None)

        # Verify sessions_fts rowids match sessions_index rowids (O(log N) deletes).
        pairs = (
            idx_a._db.read_connection()
            .execute("SELECT i.rowid, f.rowid FROM sessions_index i JOIN sessions_fts f ON i.session_id = f.session_id")
            .fetchall()
        )
        assert len(pairs) == 3
        assert all(int(r[0]) == int(r[1]) for r in pairs)

        # Appending a new message + meta_patch updates metadata via tail delta
        # with zero full JSONL re-parses and defers FTS5 re-indexing until search.
        full_parse_calls = 0
        orig_full = si._parse_jsonl_for_index

        def _counting_full(path: Path, st: os.stat_result):
            nonlocal full_parse_calls
            full_parse_calls += 1
            return orig_full(path, st)

        monkeypatch.setattr(si, "_parse_jsonl_for_index", _counting_full)
        s1_messages.append({"role": "assistant", "content": "delta unique keyword"})
        s1.save_messages(s1_messages)
        s1.set_name("renamed-via-patch")
        assert full_parse_calls == 0

        # Metadata listing already reflects the tail delta without touching FTS.
        cwd_list = idx_a.list_for_cwd(sessions_dir, ws)
        by_id = {row["id"]: row for row in cwd_list}
        assert by_id[s1.id]["name"] == "renamed-via-patch"
        assert by_id[s1.id]["message_count"] == 2
        assert full_parse_calls == 0

        # Search lazily refreshes the dirty FTS entry once, then reuses it.
        hits = idx_a.search(sessions_dir, "delta unique")
        assert [h["sessionId"] for h in hits] == [s1.id]
        assert full_parse_calls == 1
        hits_again = idx_a.search(sessions_dir, "delta unique")
        assert [h["sessionId"] for h in hits_again] == [s1.id]
        assert full_parse_calls == 1


# --- from test_session_naming.py ---


def test_session_set_name_persists_before_and_after_first_message(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    cwd = tmp_path / "proj"
    cwd.mkdir()

    # Name set before first message is written to _pending_meta and flushed with first message.
    s = Session.create(cwd, sessions_dir=sessions_dir)
    assert s.set_name("  initial-task  ") == "initial-task"
    assert s.name == "initial-task"
    s.save_messages([{"role": "user", "content": "hello"}])

    loaded, _msgs = Session.load(s.id, sessions_dir=sessions_dir)
    assert loaded.name == "initial-task"

    # Renaming an already-persisted session updates the JSONL meta record.
    assert loaded.set_name("renamed-task") == "renamed-task"
    reloaded, _ = Session.load(s.id, sessions_dir=sessions_dir)
    assert reloaded.name == "renamed-task"

    # Clearing the name sets it back to None.
    assert reloaded.set_name("   ") is None
    cleared, _ = Session.load(s.id, sessions_dir=sessions_dir)
    assert cleared.name is None


def test_resolve_resume_target_scoped_to_cwd_for_names_but_allows_exact_id(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()

    s_a = Session.create(dir_a, sessions_dir=sessions_dir)
    s_a.set_name("auth-work")
    s_a.save_messages([{"role": "user", "content": "work in dir_a"}])

    # Same directory resolves by name.
    assert Session.resolve_resume_target("auth-work", dir_a, sessions_dir=sessions_dir) == s_a.id
    # Different directory cannot see or resume by name.
    assert Session.resolve_resume_target("auth-work", dir_b, sessions_dir=sessions_dir) is None
    # Exact session ID still resolves from any directory.
    assert Session.resolve_resume_target(s_a.id, dir_b, sessions_dir=sessions_dir) == s_a.id
    # Unknown target returns None.
    assert Session.resolve_resume_target("nonexistent", dir_a, sessions_dir=sessions_dir) is None


def test_resolve_resume_target_picks_newest_on_duplicate_name_in_same_cwd(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    cwd = tmp_path / "proj"
    cwd.mkdir()

    older = Session.create(cwd, sessions_dir=sessions_dir)
    older.set_name("dup-name")
    older.save_messages([{"role": "user", "content": "older"}])

    newer = Session.create(cwd, sessions_dir=sessions_dir)
    newer.set_name("dup-name")
    newer.save_messages([{"role": "user", "content": "newer"}])

    # Ensure distinct mtimes so ordering is deterministic.
    now = time.time()
    os.utime(older.jsonl_path, (now - 10, now - 10))
    os.utime(newer.jsonl_path, (now, now))
    get_session_index(sessions_dir).invalidate_cache()

    assert Session.resolve_resume_target("dup-name", cwd, sessions_dir=sessions_dir) == newer.id


def test_list_for_cwd_and_list_all_include_session_name(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    cwd = tmp_path / "proj"
    cwd.mkdir()

    s = Session.create(cwd, sessions_dir=sessions_dir)
    s.set_name("api-cleanup")
    s.save_messages([{"role": "user", "content": "clean up endpoints"}])

    cwd_rows = Session.list_for_cwd(cwd, sessions_dir=sessions_dir)
    assert len(cwd_rows) == 1
    assert cwd_rows[0]["name"] == "api-cleanup"

    all_rows, _ = Session.list_all(cwd=cwd, sessions_dir=sessions_dir)
    assert len(all_rows) == 1
    assert all_rows[0]["name"] == "api-cleanup"


def test_rename_slash_command(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    cwd = tmp_path / "proj"
    cwd.mkdir()
    s = Session.create(cwd, sessions_dir=sessions_dir)
    rt = SimpleNamespace(active_session=s)

    cmd = COMMAND_REGISTRY.lookup("/rename")
    assert cmd is not None

    # No arg with no name set.
    res_empty = cmd.handler(rt, "")
    assert res_empty is not None
    assert "Usage:" in res_empty.body

    # Set name.
    res_set = cmd.handler(rt, "my-branch")
    assert res_set is not None
    assert s.name == "my-branch"
    assert "my-branch" in res_set.body

    # No arg shows current name.
    res_show = cmd.handler(rt, "")
    assert res_show is not None
    assert "my-branch" in res_show.body

    # Clear name.
    res_clear = cmd.handler(rt, "clear")
    assert res_clear is not None
    assert s.name is None


def test_decode_line_skips_blank_garbled_and_non_object_lines() -> None:
    assert decode_line("") is None
    assert decode_line("   ") is None
    assert decode_line("not json") is None
    assert decode_line('["a", "b"]') is None
    assert decode_line("42") is None


def test_decode_line_round_trips_a_record() -> None:
    line = encode_record({"type": "meta", "cwd": "/tmp", "origin": "cli"})
    record = decode_line(line)
    assert record == {"type": "meta", "cwd": "/tmp", "origin": "cli"}
    assert type_of(record) == "meta"


def test_decode_lines_keeps_only_valid_records() -> None:
    lines = [
        '{"type": "meta", "cwd": "/a"}',
        "",
        "garbage",
        '{"type": "message"}',
        "[1, 2]",
    ]
    assert list(decode_lines(lines)) == [
        {"type": "meta", "cwd": "/a"},
        {"type": "message"},
    ]


def test_meta_fields_only_for_meta_and_meta_patch() -> None:
    assert meta_fields({"type": "meta", "cwd": "/a"}) == {"type": "meta", "cwd": "/a"}
    assert meta_fields({"type": "meta_patch", "patch": {"name": "n"}}) == {"name": "n"}
    assert meta_fields({"type": "meta_patch"}) is None
    assert meta_fields({"type": "meta_patch", "patch": "nope"}) is None
    assert meta_fields({"type": "message"}) is None
    assert meta_fields({}) is None


def test_type_of_defaults_to_empty_for_missing_or_non_string() -> None:
    assert type_of({"type": "meta"}) == "meta"
    assert type_of({}) == ""
    assert type_of({"type": 3}) == ""


def test_iter_file_records_yields_valid_records_only(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    path.write_text(
        '{"type": "meta", "cwd": "/a"}\nnot json\n{"type": "message"}\n',
        encoding="utf-8",
    )
    assert list(iter_file_records(path)) == [
        {"type": "meta", "cwd": "/a"},
        {"type": "message"},
    ]


def test_iter_file_records_missing_file_yields_nothing(tmp_path: Path) -> None:
    assert list(iter_file_records(tmp_path / "gone.jsonl")) == []


def test_read_tail_bytes_empty_tail_is_not_a_failure(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    path.write_text("abc", encoding="utf-8")
    assert read_tail_bytes(path, 0) == b"abc"
    assert read_tail_bytes(path, 3) == b""
    assert read_tail_bytes(path, 99) == b""
    assert read_tail_bytes(tmp_path / "gone.jsonl", 0) is None


def test_list_for_cwd_exposes_first_title_and_last_preview_separately(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    cwd = tmp_path / "proj"
    cwd.mkdir()

    s = Session.create(cwd, sessions_dir=sessions_dir)
    s.save_messages(
        [
            {"role": "user", "content": "Fix the continue picker navigation"},
            {"role": "assistant", "content": "done"},
            {"role": "user", "content": "Go for both"},
        ]
    )

    rows = Session.list_for_cwd(cwd, sessions_dir=sessions_dir)
    assert len(rows) == 1
    row = rows[0]
    # title is the first user prompt; last_user_preview / preview track the last.
    assert row["title"] == "Fix the continue picker navigation"
    assert row["last_user_preview"] == "Go for both"
    assert row["preview"] == "Go for both"
    assert row["updated_at_ts"] > 0


def test_sanitize_session_name() -> None:
    from quartz.core.session_naming import sanitize_session_name

    assert sanitize_session_name('  "Fix continue picker nav." \n extra line ') == "Fix continue picker nav"
    assert sanitize_session_name("## **Auto-name sessions on exit**") == "Auto-name sessions on exit"
    assert sanitize_session_name("   \n  ") is None
    long_title = "Refactor the authentication token refresh pipeline across all providers"
    cleaned = sanitize_session_name(long_title, max_chars=40)
    assert cleaned is not None
    assert len(cleaned) <= 40
    assert not cleaned.endswith(" ")


async def test_auto_name_session_names_unnamed_interactive_session(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from quartz.core.session_naming import AUTO_NAME_PROMPT, AUTO_NAME_SYSTEM_PROMPT, auto_name_session
    from quartz.providers.base import CompletionResult, Usage

    sessions_dir = tmp_path / "sessions"
    session = Session.create(tmp_path, sessions_dir=sessions_dir)
    messages = [
        {"role": "user", "content": "Fix the /continue picker navigation"},
        {"role": "assistant", "content": "Updated SearchablePicker key handling."},
    ]
    session.save_messages(messages)

    seen: dict[str, Any] = {}

    class _FakeClient:
        async def complete(
            self,
            model: str,
            messages: list[dict[str, Any]],
            tools: Any = None,
            *,
            effort: str | None = None,
        ) -> CompletionResult:
            seen["model"] = model
            seen["messages"] = messages
            seen["tools"] = tools
            seen["effort"] = effort
            return CompletionResult(text='"Fix continue picker navigation."', tool_calls=[], usage=Usage())

    rt = SimpleNamespace(
        headless=False,
        system_prompt="HUGE SYSTEM PROMPT",
        messages=messages,
        active_session=session,
        client=_FakeClient(),
        model="test-model",
    )

    name = await auto_name_session(rt)  # type: ignore[arg-type]
    assert name == "Fix continue picker navigation"
    assert session.name == "Fix continue picker navigation"
    # Transcript is untouched (synthetic naming prompt is not persisted).
    assert len(rt.messages) == 2
    assert seen["model"] == "test-model"
    assert seen["tools"] is None
    assert seen["effort"] == "low"
    assert seen["messages"][0] == {"role": "system", "content": AUTO_NAME_SYSTEM_PROMPT}
    assert len(seen["messages"]) == 2
    assert "Fix the /continue picker navigation" in seen["messages"][1]["content"]
    assert AUTO_NAME_PROMPT in seen["messages"][1]["content"]

    reloaded, _ = Session.load(session.id, sessions_dir=sessions_dir)
    assert reloaded.name == "Fix continue picker navigation"


def test_build_auto_name_messages_compacts_long_transcript() -> None:
    from quartz.core.session_naming import AUTO_NAME_SYSTEM_PROMPT, build_auto_name_messages

    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "First user prompt " + ("alpha " * 300)},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "name": "bash"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "HUGE TOOL OUTPUT " * 5000},
        {"role": "assistant", "content": "First assistant reply " + ("beta " * 200)},
    ]
    for i in range(10):
        messages.append({"role": "user", "content": f"Follow-up turn {i}"})
        messages.append({"role": "assistant", "content": f"Reply {i}"})

    built = build_auto_name_messages(messages)
    assert len(built) == 2
    assert built[0] == {"role": "system", "content": AUTO_NAME_SYSTEM_PROMPT}
    user_body = built[1]["content"]
    assert "HUGE TOOL OUTPUT" not in user_body
    assert "First user prompt" in user_body
    assert "Follow-up turn 9" in user_body
    assert len(user_body) < 2500


async def test_schedule_auto_name_deduplicates_and_exit_joins_inflight(tmp_path: Path) -> None:
    import asyncio as _asyncio
    from types import SimpleNamespace

    from quartz.core.session_naming import auto_name_session, schedule_auto_name
    from quartz.providers.base import CompletionResult, Usage

    sessions_dir = tmp_path / "sessions"
    session = Session.create(tmp_path, sessions_dir=sessions_dir)
    messages = [{"role": "user", "content": "Speed up exit session naming"}]
    session.save_messages(messages)

    started = _asyncio.Event()
    release = _asyncio.Event()
    calls = 0

    class _ControlledClient:
        async def complete(self, *args: Any, **kwargs: Any) -> CompletionResult:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return CompletionResult(text="Speed up exit naming", tool_calls=[], usage=Usage())

    rt = SimpleNamespace(
        headless=False,
        system_prompt="SYS",
        messages=messages,
        active_session=session,
        client=_ControlledClient(),
        model="m",
    )

    t1 = schedule_auto_name(rt)  # type: ignore[arg-type]
    assert t1 is not None
    t2 = schedule_auto_name(rt)  # type: ignore[arg-type]
    assert t2 is t1

    await started.wait()
    exit_task = _asyncio.create_task(auto_name_session(rt))  # type: ignore[arg-type]
    await _asyncio.sleep(0)
    release.set()

    name = await exit_task
    assert name == "Speed up exit naming"
    assert session.name == "Speed up exit naming"
    assert calls == 1
    # Already named: a subsequent exit call is an immediate no-op.
    assert await auto_name_session(rt) is None  # type: ignore[arg-type]
    assert calls == 1


async def test_schedule_auto_name_persists_to_original_session_after_switch(tmp_path: Path) -> None:
    import asyncio as _asyncio
    from types import SimpleNamespace

    from quartz.core.session_naming import schedule_auto_name
    from quartz.providers.base import CompletionResult, Usage

    sessions_dir = tmp_path / "sessions"
    s1 = Session.create(tmp_path, sessions_dir=sessions_dir)
    s2 = Session.create(tmp_path, sessions_dir=sessions_dir)
    s1.save_messages([{"role": "user", "content": "Refactor database pool"}])

    started = _asyncio.Event()
    release = _asyncio.Event()

    class _ControlledClient:
        async def complete(self, *args: Any, **kwargs: Any) -> CompletionResult:
            started.set()
            await release.wait()
            return CompletionResult(text="Refactor database pool", tool_calls=[], usage=Usage())

    rt = SimpleNamespace(
        headless=False,
        system_prompt="SYS",
        messages=[{"role": "user", "content": "Refactor database pool"}],
        active_session=s1,
        client=_ControlledClient(),
        model="m",
    )

    task = schedule_auto_name(rt)  # type: ignore[arg-type]
    assert task is not None
    await started.wait()
    # User switches to a new session while background naming is still running.
    rt.active_session = s2
    release.set()
    await task

    assert s1.name == "Refactor database pool"
    assert s2.name is None


async def test_auto_name_session_skips_named_headless_empty_and_errors(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from quartz.core.session_naming import auto_name_session
    from quartz.providers.base import CompletionResult, Usage

    sessions_dir = tmp_path / "sessions"
    calls = 0

    class _CountingClient:
        async def complete(self, *args: Any, **kwargs: Any) -> CompletionResult:
            nonlocal calls
            calls += 1
            return CompletionResult(text="Should Not Run", tool_calls=[], usage=Usage())

    # 1. Already named (by user or prior auto-name): never overwritten.
    named = Session.create(tmp_path, sessions_dir=sessions_dir)
    named.save_messages([{"role": "user", "content": "hi"}])
    named.set_name("Custom Name")
    rt_named = SimpleNamespace(
        headless=False,
        system_prompt="SYS",
        messages=[{"role": "user", "content": "hi"}],
        active_session=named,
        client=_CountingClient(),
        model="m",
    )
    assert await auto_name_session(rt_named) is None  # type: ignore[arg-type]
    assert named.name == "Custom Name"
    assert calls == 0

    # 2. Headless session: skipped.
    headless_s = Session.create(tmp_path, sessions_dir=sessions_dir)
    headless_s.save_messages([{"role": "user", "content": "hi"}])
    rt_headless = SimpleNamespace(
        headless=True,
        system_prompt="SYS",
        messages=[{"role": "user", "content": "hi"}],
        active_session=headless_s,
        client=_CountingClient(),
        model="m",
    )
    assert await auto_name_session(rt_headless) is None  # type: ignore[arg-type]
    assert headless_s.name is None
    assert calls == 0

    # 3. Empty session: skipped.
    empty_s = Session.create(tmp_path, sessions_dir=sessions_dir)
    rt_empty = SimpleNamespace(
        headless=False,
        system_prompt="SYS",
        messages=[],
        active_session=empty_s,
        client=_CountingClient(),
        model="m",
    )
    assert await auto_name_session(rt_empty) is None  # type: ignore[arg-type]
    assert calls == 0

    # 4. Provider failure: swallowed cleanly.
    class _FailingClient:
        async def complete(self, *args: Any, **kwargs: Any) -> CompletionResult:
            raise RuntimeError("offline")

    err_s = Session.create(tmp_path, sessions_dir=sessions_dir)
    err_s.save_messages([{"role": "user", "content": "hi"}])
    rt_err = SimpleNamespace(
        headless=False,
        system_prompt="SYS",
        messages=[{"role": "user", "content": "hi"}],
        active_session=err_s,
        client=_FailingClient(),
        model="m",
    )
    assert await auto_name_session(rt_err) is None  # type: ignore[arg-type]
    assert err_s.name is None


async def test_auto_name_session_logs_failures_at_info(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    import asyncio as _asyncio
    import logging as _logging

    from quartz.core.session_naming import auto_name_session

    sessions_dir = tmp_path / "sessions"

    class _FailingClient:
        async def complete(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("Event loop is closed")

    class _SlowClient:
        async def complete(self, *args: Any, **kwargs: Any) -> Any:
            await _asyncio.sleep(1)
            return None

    def _rt(session: Session, client: Any) -> Any:
        return SimpleNamespace(
            headless=False,
            system_prompt="SYS",
            messages=[{"role": "user", "content": "hi"}],
            active_session=session,
            client=client,
            model="m",
        )

    failed = Session.create(tmp_path, sessions_dir=sessions_dir)
    failed.save_messages([{"role": "user", "content": "hi"}])
    with caplog.at_level(_logging.INFO, logger="quartz.core.session_naming"):
        assert await auto_name_session(_rt(failed, _FailingClient())) is None  # type: ignore[arg-type]
    failures = [r for r in caplog.records if "Auto-naming session on exit failed" in r.getMessage()]
    assert failures and failures[0].exc_info is not None

    caplog.clear()
    slow = Session.create(tmp_path, sessions_dir=sessions_dir)
    slow.save_messages([{"role": "user", "content": "hi"}])
    with caplog.at_level(_logging.INFO, logger="quartz.core.session_naming"):
        assert await auto_name_session(_rt(slow, _SlowClient()), timeout_s=0.01) is None  # type: ignore[arg-type]
    assert any("timed out after" in r.getMessage() for r in caplog.records)

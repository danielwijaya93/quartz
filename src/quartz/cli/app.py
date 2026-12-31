"""CLI entrypoint for quartz (interactive REPL, `-p` headless mode, and `mcp` subcommands)."""

from __future__ import annotations

import contextlib
import importlib
import os
import signal
import sys
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import argparse

    from quartz.bootstrap import BootstrapOptions
    from quartz.core.runtime import AgentRuntime

_LAZY_ATTRS: dict[str, tuple[str, str | None]] = {
    "Path": ("pathlib", "Path"),
    "BootstrapOptions": ("quartz.bootstrap", "BootstrapOptions"),
    "build_runtime": ("quartz.bootstrap", "build_runtime"),
    "herdr": ("quartz.herdr", None),
    "emit_session_title": ("quartz.core.session_naming", "emit_session_title"),
    "_handle_auth_cli": ("quartz.cli.subcommands", "_handle_auth_cli"),
    "_handle_channel_cli": ("quartz.channels.cli", "_handle_channel_cli"),
    "_handle_mcp_cli": ("quartz.cli.subcommands", "_handle_mcp_cli"),
    "_handle_acp_cli": ("quartz.cli.subcommands", "_handle_acp_cli"),
    "_handle_acp_serve_cli": ("quartz.acp_server", "_handle_acp_serve_cli"),
    "_handle_setup_cli": ("quartz.cli.onboarding", "_handle_setup_cli"),
    "_handle_sudo_cli": ("quartz.sudo.cli", "_handle_sudo_cli"),
    "PROVIDERS": ("quartz.providers.catalog", "PROVIDERS"),
    "resolve_context_tokens": ("quartz.providers.registry", "resolve_context_tokens"),
    "build_provider": ("quartz.providers.selection", "build_provider"),
    "load_settings": ("quartz.settings", "load_settings"),
    "_active_printer": ("quartz.tui.render", "_active_printer"),
    "_format_turn_timing": ("quartz.tui.render", "_format_turn_timing"),
    "_short_path": ("quartz.tui.render", "_short_path"),
    "console": ("quartz.tui.render", "console"),
    "make_turn_view": ("quartz.tui.turn_view", "make_turn_view"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_ATTRS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name)
    value = mod if attr_name is None else getattr(mod, attr_name)
    globals()[name] = value
    return value


def _get_attr(name: str) -> Any:
    """Resolve an attribute respecting monkeypatches in ``globals()``."""
    if name in globals():
        return globals()[name]
    return __getattr__(name)


def _print_error(message: str) -> None:
    """Print an error message, avoiding rich/TUI imports in headless mode unless loaded."""
    if "console" in globals():
        from rich.markup import escape

        globals()["console"].print(f"[red]Error: {escape(message)}[/red]")
        return
    if sys.stdout.isatty():
        from rich.markup import escape

        _get_attr("console").print(f"[red]Error: {escape(message)}[/red]")
        return
    sys.stderr.write(f"Error: {message}\n")
    sys.stderr.flush()


class _HeadlessTurnView:
    """Zero-rich plain stdout view for `quartz -p` (headless non-verbose) runs."""

    def __init__(self, rt: AgentRuntime) -> None:
        self._rt = rt
        self.streamed_any: list[bool] = [False]
        self.pending_cells: dict[str, tuple[str, float]] = {}
        self.turn_reasoning: list[str] = []

    def on_status(self, label: str | None) -> None:
        return None

    def on_thinking_delta(self, text: str) -> None:
        self.turn_reasoning.append(text)

    def on_text_delta(self, text: str) -> None:
        self.streamed_any[0] = True
        sys.stdout.write(text)
        sys.stdout.flush()

    def on_tool_call(self, tool_call_id: str, code: str) -> None:
        if self.streamed_any[0]:
            sys.stdout.write("\n")
            sys.stdout.flush()
            self.streamed_any[0] = False
        self.pending_cells[tool_call_id] = (code, time.monotonic())

    def on_tool_result(self, tool_call_id: str, cell: Any) -> None:
        code, started = self.pending_cells.pop(tool_call_id, ("", time.monotonic()))
        duration = time.monotonic() - started
        self._rt.cell_history.append((code, cell, duration))

    def on_compaction(self, result: Any) -> None:
        return None

    def on_bash_notice(self, notice: str) -> None:
        sys.stdout.write(notice.rstrip() + "\n")
        sys.stdout.flush()

    def on_steering(self, text: str) -> None:
        sys.stdout.write(f"\n[steering] {text.strip()}\n")
        sys.stdout.flush()

    def on_todo(self, todos: list[dict[str, str]]) -> None:
        return None

    def reset(self) -> None:
        return None

    def finish(self) -> None:
        if self.streamed_any[0]:
            sys.stdout.write("\n")
            sys.stdout.flush()

    def show_final(self, answer: str) -> None:
        sys.stdout.write(answer.rstrip() + "\n")
        sys.stdout.flush()


async def _run_turn(rt: AgentRuntime) -> tuple[str, list[dict[str, Any]], int]:
    """Run one turn, rendered by the terminal view (`core.turn.run_turn` + `TuiTurnView`)."""
    from quartz.core.turn import run_turn

    return await run_turn(rt, _get_attr("make_turn_view")(rt))


async def _run_headless_async(
    rt: AgentRuntime,
    prompt: str,
    image_args: list[str],
) -> int:
    from pathlib import Path

    from quartz.core.images import (
        MediaAttachment,
        build_user_content,
        extract_inline_media_mentions,
        load_media_file,
    )
    from quartz.core.providers_service import discovered_input_modalities
    from quartz.core.turn import run_turn

    cli_media: list[MediaAttachment] = []
    for raw_media in image_args:
        media_path = Path(raw_media).expanduser()
        if not media_path.is_absolute():
            media_path = rt.cwd / media_path
        try:
            cli_media.append(load_media_file(media_path))
        except (FileNotFoundError, ValueError) as exc:
            _print_error(str(exc))
            return 1
    try:
        allowed_mods = discovered_input_modalities(getattr(rt, "provider_name", ""), getattr(rt, "model", ""))
        cli_media.extend(extract_inline_media_mentions(prompt, rt.cwd, allowed_modalities=allowed_mods))
    except (OSError, ValueError) as exc:
        _print_error(str(exc))
        return 1
    astart_fn = getattr(rt.kernel, "astart", None)
    if callable(astart_fn):
        with contextlib.suppress(Exception):
            await astart_fn()
    from quartz.core.prompt import expand_skill_prompt

    expanded_prompt, _ = expand_skill_prompt(prompt, cwd=rt.cwd)
    rt.messages.append({"role": "user", "content": build_user_content(expanded_prompt, cli_media)})
    _get_attr("emit_session_title")(rt.active_session, rt.messages)
    herdr = _get_attr("herdr")
    herdr.working()
    try:
        if getattr(rt, "plain_output", True) and not getattr(rt, "verbose", False):
            _, rt.messages, _ = await run_turn(rt, _HeadlessTurnView(rt))  # ty: ignore[invalid-argument-type]
        else:
            _, rt.messages, _ = await _run_turn(rt)
    finally:
        herdr.idle()
    rt.persist()
    return 0


def _run_headless(rt: AgentRuntime, prompt: str, image_args: list[str]) -> int:
    import asyncio

    return asyncio.run(_run_headless_async(rt, prompt, image_args))
    # Nothing to wait for afterwards: a `-p` kernel runs `bash()` inline, so by the
    # time the turn returns, every command it started has already finished and its
    # output is in the transcript. The old `--background-wait` loop existed only to
    # service jobs that outlived their turn, which headless no longer creates.


def _select_tui() -> str:
    """Pick the interactive front end: `native` (default) or `plain`."""
    tui = os.environ.get("QUARTZ_TUI", "native").strip().lower()
    return "plain" if tui == "plain" else "native"


def _run_plain_repl(rt: AgentRuntime, resumed: bool) -> None:
    from rich.markup import escape
    from rich.text import Text

    from quartz import __version__
    from quartz.core.images import build_user_content, extract_inline_media_mentions
    from quartz.core.loop import drain_bash_events
    from quartz.core.providers_service import discovered_input_modalities
    from quartz.core.turn import TurnStatus, run_interactive_turn

    console = _get_attr("console")
    _active_printer = _get_attr("_active_printer")
    _format_turn_timing = _get_attr("_format_turn_timing")
    make_turn_view = _get_attr("make_turn_view")

    console.print(Text.assemble(("quartz", "bold"), (f" v{__version__} · Run /help for commands", "dim")))
    if resumed:
        from quartz.tui.replay import _replay_session

        _replay_session(
            rt.messages,
            rt.cell_history,
            verbose=rt.verbose,
        )

    herdr = _get_attr("herdr")
    emit_session_title = _get_attr("emit_session_title")

    async def _run_one_turn() -> None:
        herdr.working()
        final_state, final_msg = "idle", None
        try:
            outcome = await run_interactive_turn(rt, make_turn_view(rt))
            if outcome.status is TurnStatus.ABORTED:
                console.print("\n[yellow]Aborted (Esc).[/yellow]")
            elif outcome.status is TurnStatus.INTERRUPTED:
                console.print("\n[yellow]Interrupted.[/yellow]")
            elif outcome.status is TurnStatus.ERROR:
                final_state, final_msg = "error", str(outcome.error or "An error occurred")
                console.print(f"[red]Error: {escape(str(outcome.error))}[/red]")
            else:
                timing = _format_turn_timing(
                    outcome.elapsed_s, rt.total_elapsed_s, rt.turn_count, completion_tokens=outcome.completion_tokens
                )
                _active_printer().block(Text(timing, style="dim"))
                final_state, final_msg = "done", f"Completed in {outcome.elapsed_s:.1f}s"
        finally:
            getattr(herdr, final_state)(final_msg)

    async def _plain_loop() -> None:
        import asyncio

        from quartz.tui.command_modals import _handle_slash_command_async

        while True:
            while rt.kernel.has_pending_events():
                notice = drain_bash_events(rt.kernel, rt.messages)
                if notice:
                    await _run_one_turn()

            raw_line = await asyncio.to_thread(sys.stdin.readline)
            if not raw_line:
                break
            user_input = raw_line.strip()
            if not user_input:
                continue

            cmd_res = await _handle_slash_command_async(rt, user_input)
            if cmd_res is True:
                break
            if cmd_res is False:
                continue

            if sys.stdin.isatty():
                from quartz.tui.shell_runner import handle_shell_command_async

                if await handle_shell_command_async(rt, user_input):
                    continue

            try:
                allowed_mods = discovered_input_modalities(getattr(rt, "provider_name", ""), getattr(rt, "model", ""))
                inline_images = extract_inline_media_mentions(user_input, rt.cwd, allowed_modalities=allowed_mods)
            except (OSError, ValueError) as exc:
                console.print(f"[red]Error: {escape(str(exc))}[/red]")
                continue
            attached_images = [*rt.pending_images, *inline_images]
            rt.pending_images.clear()
            from quartz.core.prompt import expand_skill_prompt

            expanded_input, _ = expand_skill_prompt(user_input, cwd=rt.cwd)
            rt.messages.append({"role": "user", "content": build_user_content(expanded_input, attached_images)})
            emit_session_title(rt.active_session, rt.messages)
            await _run_one_turn()
            from quartz.core.session_naming import schedule_auto_name

            schedule_auto_name(rt)

        from quartz.core.session_naming import EXIT_AUTO_NAME_TIMEOUT_S, auto_name_session

        await auto_name_session(rt, timeout_s=EXIT_AUTO_NAME_TIMEOUT_S)

    import asyncio

    asyncio.run(_plain_loop())


def _run_interactive(rt: AgentRuntime, resumed: bool) -> None:
    if not rt.plain_output and sys.stdin.isatty() and sys.stdout.isatty() and _select_tui() == "native":
        from quartz.tui.native_dock import NativeDock

        NativeDock(rt, resumed=resumed).run()
        return
    _run_plain_repl(rt, resumed)


def _bootstrap_options(args: argparse.Namespace) -> BootstrapOptions:
    """Translate the parsed command line into transport-neutral bootstrap input.

    The only decisions made here are the ones that genuinely belong to a terminal:
    `plain_output` folds `--prompt` together with TTY detection, which a server has
    no use for.
    """
    BootstrapOptions = _get_attr("BootstrapOptions")
    return BootstrapOptions(
        cwd=args.cwd,
        provider=args.provider,
        model=args.model,
        effort=args.effort,
        headless=args.prompt is not None,
        resume_id=args.resume,
        fork=args.fork,
        cont=args.cont,
        verbose=args.verbose,
        plain_output=(args.prompt is not None) or not sys.stdout.isatty(),
        progress_every=args.progress_every,
        meter=getattr(args, "meter", True),
    )


def _build_runtime(args: argparse.Namespace) -> tuple[AgentRuntime, bool]:
    """Build the runtime for a terminal run, or exit 1 with the same red line as before.

    `build_runtime` raises instead of exiting so a server can survive a bad request;
    the terminal keeps its old contract by reporting and exiting here.
    """
    from quartz.errors import CredentialError, EndpointConfigError, SessionNotFoundError

    try:
        return _get_attr("build_runtime")(_bootstrap_options(args))
    except SessionNotFoundError as exc:
        short_cwd = _get_attr("_short_path")(exc.cwd)
        requested = getattr(args, "resume", None)
        if requested:
            message = f"No session named or with ID '{requested}' found for {short_cwd}."
            hint = "Tip: `quartz -c` resumes the latest session in this directory."
        elif getattr(args, "cont", False):
            message = f"No previous session found for {short_cwd}."
            hint = "Start a new session with `quartz`."
        else:
            message = f"No previous session found for {short_cwd}."
            hint = "Start a new session with `quartz`, or resume the latest here with `quartz -c`."
        _print_error(f"{message} {hint}")
        sys.exit(1)
    except (CredentialError, EndpointConfigError, FileNotFoundError) as exc:
        _print_error(str(exc))
        sys.exit(1)


def _load_env_files() -> None:
    """Load ~/.quartz/.env then the project .env, without overriding real env vars."""
    from quartz.cli._dotenv import load_env_files

    load_env_files()


def _build_arg_parser() -> argparse.ArgumentParser:
    import argparse
    from pathlib import Path

    from quartz import __version__

    providers = _get_attr("PROVIDERS")
    parser = argparse.ArgumentParser(
        description="quartz — minimal coding agent with a stateless Python execution tool.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "subcommands:\n"
            "  quartz setup     Interactive onboarding wizard (provider, model, sandbox, or agy acp)\n"
            "  quartz auth      Manage provider API keys (login / status / logout)\n"
            "  quartz mcp       Manage MCP servers in ~/.quartz/mcp.json\n"
            "  quartz channel   Email channel gateway (setup / email / systemd / doctor / send)\n"
            "  quartz acp       Check external ACP coding agent health (`quartz acp doctor`)\n"
            "  quartz sudo      Biometric mobile sudo approval over Tailscale\n"
        ),
    )
    parser.add_argument("-V", "--version", action="version", version=f"quartz {__version__}")
    parser.add_argument("-p", "--prompt", help="Run a single prompt in headless mode and exit.")
    parser.add_argument(
        "--image",
        "--attach",
        dest="image",
        action="append",
        default=[],
        metavar="PATH",
        help="Attach an image, audio, video, or PDF file to the -p prompt (repeatable).",
    )
    parser.add_argument("--cwd", type=Path, default=Path.cwd(), help="Working directory for the agent.")
    parser.add_argument("-c", "--continue", dest="cont", action="store_true", help="Resume the most recent session.")
    parser.add_argument(
        "-r",
        "--resume",
        metavar="ID_OR_NAME",
        help="Resume a specific session by ID or name (names are scoped to the current directory).",
    )
    parser.add_argument("--fork", action="store_true", help="Fork the resumed session into a new session ID.")
    parser.add_argument(
        "--provider",
        choices=["auto", *providers.keys()],
        default=os.getenv("PROVIDER", "auto"),
        help="LLM provider backend (default: auto).",
    )
    parser.add_argument("--model", help="Override MODEL from environment.")
    parser.add_argument("--effort", help="Reasoning effort level (e.g. low, medium, high, max, xhigh).")
    parser.add_argument(
        "--no-meter",
        dest="meter",
        action="store_false",
        default=True,
        help="Disable the per-turn [harness] status meter appended to model context.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Always show full ipython code and output panels instead of compact summaries.",
    )
    parser.add_argument(
        "--progress-every",
        type=int,
        metavar="N",
        default=None,
        help=(
            "Ask the model to update the user every N ipython calls (0 disables). "
            "Default: on for interactive sessions, off for -p."
        ),
    )
    return parser


def _close_runtime_resources(rt: AgentRuntime) -> None:
    import asyncio
    import logging

    log = logging.getLogger(__name__)
    rt.kernel.close()

    async def _aclose_all() -> None:
        aclose_client = getattr(rt.client, "aclose", None)
        if callable(aclose_client):
            try:
                res = aclose_client()
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                log.debug("Client close on exit failed", exc_info=True)
        try:
            from quartz.providers.http_pool import close_shared_async_http_clients

            await close_shared_async_http_clients()
        except Exception:
            log.debug("HTTP pool close on exit failed", exc_info=True)

    asyncio.run(_aclose_all())


def main() -> None:
    if sys.argv[1:] in (["-V"], ["--version"]):
        from quartz import __version__

        print(f"quartz {__version__}")
        return

    _load_env_files()

    if len(sys.argv) > 1 and sys.argv[1] == "setup":
        _get_attr("_handle_setup_cli")(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "mcp":
        _get_attr("_handle_mcp_cli")(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "acp":
        _get_attr("_handle_acp_cli")(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "acp-serve":
        _get_attr("_handle_acp_serve_cli")(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "auth":
        _get_attr("_handle_auth_cli")(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "channel":
        _get_attr("_handle_channel_cli")(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "sudo":
        _get_attr("_handle_sudo_cli")(sys.argv[2:])
        return

    received_sigterm = False

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        nonlocal received_sigterm
        received_sigterm = True
        raise SystemExit(0)

    with contextlib.suppress(OSError, ValueError):
        signal.signal(signal.SIGTERM, _handle_sigterm)

    parser = _build_arg_parser()
    args = parser.parse_args()
    if args.prompt is not None and not args.prompt.strip():
        parser.error("-p/--prompt cannot be empty")
    if args.fork and not args.resume and not args.cont:
        parser.error("--fork requires -r <session-id> (or -c)")

    herdr = _get_attr("herdr")
    herdr.set_process_name()

    from quartz.logging_config import configure_logging

    configure_logging()
    if args.prompt is None and args.provider == "auto" and sys.stdin.isatty() and sys.stdout.isatty():
        from quartz.core.providers_service import list_logged_in_providers

        if not list_logged_in_providers():
            import asyncio

            from quartz.cli.onboarding import run_onboarding_wizard

            should_launch = asyncio.run(run_onboarding_wizard(cwd=args.cwd, allow_mode_choice=False))
            if not should_launch:
                return
    rt, resumed = _build_runtime(args)
    session_lock = None
    acquire_fn = getattr(rt.active_session, "acquire_lock", None)
    if callable(acquire_fn):
        from quartz.errors import SessionLockedError

        try:
            session_lock = acquire_fn()
        except SessionLockedError:
            _print_error(
                f"session {rt.active_session.id} is currently active in another process (e.g. quartz channel)."
            )
            _close_runtime_resources(rt)
            sys.exit(1)
        attach_lock = getattr(rt, "attach_session_lock", None)
        if callable(attach_lock):
            attach_lock(session_lock)
    herdr.start(getattr(rt.active_session, "id", None))
    _get_attr("emit_session_title")(rt.active_session, rt.messages)
    herdr.idle()
    try:
        if args.prompt is not None:
            exit_code = _run_headless(rt, args.prompt, args.image)
            if exit_code:
                sys.exit(exit_code)
        else:
            if args.image:
                from pathlib import Path

                from quartz.core.images import load_media_file

                for raw_media in args.image:
                    media_path = Path(raw_media).expanduser()
                    if not media_path.is_absolute():
                        media_path = rt.cwd / media_path
                    try:
                        rt.pending_images.append(load_media_file(media_path))
                    except (FileNotFoundError, ValueError) as exc:
                        _print_error(str(exc))
                        sys.exit(1)
            _run_interactive(rt, resumed)
    finally:
        herdr.stop(clear_resume=not received_sigterm)
        release_lock = getattr(rt, "release_session_lock", None)
        if callable(release_lock):
            release_lock()
        if session_lock is not None:
            with contextlib.suppress(Exception):
                session_lock.release()
        _close_runtime_resources(rt)

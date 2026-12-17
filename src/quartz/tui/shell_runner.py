"""TUI runner and renderer for local `!command` shell execution (with interactive `!sudo`)."""

from __future__ import annotations

import asyncio
import sys
from typing import TYPE_CHECKING, Any

from rich.text import Text

from quartz.core.shell_command import (
    ShellCommandResult,
    parse_shell_command,
    run_shell_command,
)
from quartz.tui.modals import _prompt_input
from quartz.tui.palette import active_palette
from quartz.tui.render import (
    _active_printer,
    _render_prefixed_lines,
    dock_status,
    get_active_dock,
)

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime


async def _prompt_sudo_password(prompt: str, attempt: int) -> str | None:
    """Prompt the user securely for a sudo password via a masked inline modal."""
    if get_active_dock() is None and not sys.stdin.isatty():
        return None
    clean_prompt = prompt.strip().rstrip(":")
    label = clean_prompt or "Password"
    title = "sudo password" if attempt <= 1 else f"sudo password (attempt {attempt})"
    return await _prompt_input(
        label,
        secret=True,
        title=title,
        placeholder="Enter password",
        strip=False,
    )


def render_shell_command_header(command: str, *, width: int | None = None) -> Text:
    """Render a submitted `!command` line matching the user prompt style."""
    accent = active_palette().accent
    return _render_prefixed_lines(
        command.rstrip("\n"),
        prefix="! ",
        continuation_prefix="  ",
        prefix_style=accent,
        text_style=accent,
        width=width,
    )


def render_shell_command_result(
    result: ShellCommandResult, *, width: int | None = None
) -> Text:
    """Render stdout/stderr and exit status of a local `!command` without markup injection."""
    pal = active_palette()
    if result.cancelled:
        return Text("Cancelled.", style=pal.warning)

    stdout = result.stdout.rstrip("\n")
    stderr = result.stderr.rstrip("\n")
    bar_style = "dim" if result.returncode == 0 else pal.error

    chunks: list[Text] = []
    if stdout:
        chunks.append(Text.from_ansi(stdout))
    if stderr:
        chunks.append(Text.from_ansi(stderr) if "\x1b[" in stderr else Text(stderr, style=pal.error))

    if not chunks:
        if result.returncode == 0:
            return Text("(no output)", style="dim")
        return Text(f"Exited with code {result.returncode}", style=pal.error)

    combined = Text("\n").join(chunks)
    body = _render_prefixed_lines(
        combined,
        prefix="│ ",
        prefix_style=bar_style,
        width=width,
    )
    if result.returncode != 0:
        footer = Text()
        footer.append("│ ", style=bar_style)
        footer.append(f"exit {result.returncode}", style=pal.error)
        return Text.assemble(body, "\n", footer)
    return body


async def handle_shell_command_async(
    rt: AgentRuntime,
    user_input: str,
    *,
    active_printer: Any | None = None,
) -> bool:
    """Execute `!command` locally if *user_input* starts with `!`.

    Returns ``True`` when *user_input* was handled as a shell command, ``False`` otherwise.
    """
    command = parse_shell_command(user_input)
    if command is None:
        return False

    printer = active_printer if active_printer is not None else _active_printer()
    dock = get_active_dock()
    width = getattr(dock, "terminal_width", None)

    if not command:
        printer.block(Text("Usage: !<command> (run a local shell command; supports !sudo)", style="dim"))
        return True

    printer.block(render_shell_command_header(command, width=width))
    preview = command if len(command) <= 50 else command[:47] + "..."
    try:
        with dock_status(f"[dim]Running !{preview}...[/dim]"):
            result = await run_shell_command(
                command,
                cwd=rt.cwd,
                password_provider=_prompt_sudo_password,
            )
    except asyncio.CancelledError:
        printer.block(Text("Cancelled.", style=active_palette().warning))
        return True
    except OSError as exc:
        printer.block(Text(f"Error: {exc}", style=active_palette().error))
        return True

    printer.block(render_shell_command_result(result, width=width))
    return True

"""Slash command registry, result model, and transport-neutral metadata."""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from quartz.core.runtime import AgentRuntime

__all__ = [
    "COMMAND_REGISTRY",
    "CommandHandler",
    "CommandKind",
    "CommandRegistry",
    "CommandResult",
    "SlashCommand",
]

CommandKind = Literal["text", "list", "error"]


@dataclasses.dataclass(frozen=True)
class CommandResult:
    """What a command has to say, in a form every transport can render.

    ``kind`` is the only field a renderer must switch on:

    - ``text``: prose for the user. ``title`` non-empty means "put this in a titled
      frame" (the terminal draws a panel); empty means bare prose.
    - ``list``: ``items`` of flat dicts. The shapes are documented per command,
      because a list is data first -- the terminal draws it as a table and never
      invents the values.
    - ``error``: something the user asked for could not be done. ``message`` is the
      failure, ``body`` an optional hint on how to do it right.
    """

    kind: CommandKind
    title: str = ""
    body: str = ""
    items: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    message: str = ""

    @classmethod
    def text(cls, body: str, title: str = "") -> CommandResult:
        return cls(kind="text", title=title, body=body)

    @classmethod
    def listing(cls, items: list[dict[str, Any]], *, body: str = "") -> CommandResult:
        return cls(kind="list", items=items, body=body)

    @classmethod
    def error(cls, message: str, body: str = "") -> CommandResult:
        return cls(kind="error", message=message, body=body)


CommandHandler = Callable[
    ["AgentRuntime", str],
    "CommandResult | Awaitable[CommandResult | None] | None",
]


@dataclasses.dataclass
class SlashCommand:
    """A registered slash command with metadata and its transport-neutral handler.

    ``immediate`` means the command never waits on a busy kernel or mutates the
    live turn's model/history, so it is safe to run while a turn is in flight.
    That covers commands that only touch local state (config files, session
    metadata, in-memory stats, host-side helper discovery, scratch inspection)
    *and* commands that read a value the kernel already pushed to the client
    (``/jobs``).

    Commands that mutate the live model client (``/model``, ``/effort``),
    rewrite conversation history (``/compact``), restart the kernel
    (``/reset``, ``/continue``), or tear down the transport (``/exit``) are not
    immediate and queue behind the running turn.

    ``exits`` is separate from the handler's result because leaving is a transport
    action, not something a command has to say.

    A ``handler`` of ``None`` means the command only exists in the terminal. The
    terminal front end owns its execution; the registry carries just the name,
    description and usage so ``/help`` and completion can see it.
    """

    name: str
    description: str
    handler: CommandHandler | None
    usage: str = ""
    aliases: list[str] = dataclasses.field(default_factory=list)
    immediate: bool = False
    exits: bool = False
    arg_completions: tuple[tuple[str, str], ...] = ()


class CommandRegistry:
    """Registry for slash commands, enabling clean decoupling, registration, and discovery."""

    def __init__(self) -> None:
        self._commands: dict[str, SlashCommand] = {}
        self._aliases: dict[str, str] = {}

    def register(
        self,
        name: str,
        description: str,
        usage: str = "",
        aliases: list[str] | None = None,
        immediate: bool = False,
        exits: bool = False,
        arg_completions: tuple[tuple[str, str], ...] = (),
    ) -> Callable[[CommandHandler], CommandHandler]:
        def decorator(fn: CommandHandler) -> CommandHandler:
            cmd = SlashCommand(
                name=name,
                description=description,
                handler=fn,
                usage=usage,
                aliases=aliases or [],
                immediate=immediate,
                exits=exits,
                arg_completions=arg_completions,
            )
            self._add(cmd)
            return fn

        return decorator

    def register_terminal_only(
        self,
        name: str,
        description: str,
        usage: str = "",
        aliases: list[str] | None = None,
        immediate: bool = False,
        exits: bool = False,
        arg_completions: tuple[tuple[str, str], ...] = (),
    ) -> SlashCommand:
        """Register a command the terminal front end executes itself (`/login`, `/attach`)."""
        cmd = SlashCommand(
            name=name,
            description=description,
            handler=None,
            usage=usage,
            aliases=aliases or [],
            immediate=immediate,
            exits=exits,
            arg_completions=arg_completions,
        )
        self._add(cmd)
        return cmd

    def _add(self, cmd: SlashCommand) -> None:
        self._commands[cmd.name] = cmd
        for alias in cmd.aliases:
            self._aliases[alias] = cmd.name

    def get(self, name: str) -> SlashCommand | None:
        canonical = self._aliases.get(name, name)
        return self._commands.get(canonical)

    def lookup(self, user_input: str) -> SlashCommand | None:
        """Resolve the command a line invokes without running it.

        The dock asks this before dispatching so it knows whether the input can run
        beside a live turn.
        """
        trimmed = user_input.strip()
        if not trimmed.startswith("/"):
            return None
        return self.get(trimmed.split(maxsplit=1)[0].lower())

    def list_commands(self) -> list[SlashCommand]:
        return list(self._commands.values())

    def to_completion_dict(self) -> dict[str, str]:
        return {cmd.name: cmd.description for cmd in self._commands.values()}

    def to_completion_entries(self) -> list[tuple[str, str, str]]:
        """Return ``(value, display, description)`` tuples including argument usage hints."""
        return [(cmd.name, f"{cmd.name} {cmd.usage}".strip(), cmd.description) for cmd in self._commands.values()]

    def complete_args(self, cmd_name: str, arg_prefix: str = "") -> list[tuple[str, str]]:
        """Return ``(arg, description)`` candidates for *cmd_name* matching *arg_prefix*."""
        cmd = self.get(cmd_name.lower())
        if cmd is None or not cmd.arg_completions:
            return []
        needle = arg_prefix.lower()
        return [(arg, desc) for arg, desc in cmd.arg_completions if arg.lower().startswith(needle)]

    def format_help(self) -> str:
        """The help text. Keybindings live here rather than in the TUI so that
        "what can I type" has a single answer.
        """
        lines: list[str] = []
        for cmd in self._commands.values():
            if cmd.name == "/help":
                continue
            cmd_str = f"{cmd.name} {cmd.usage}".strip()
            col = f"{cmd_str:<17}" if len(cmd_str) < 16 else f"{cmd_str}  "
            lines.append(f"{col}{cmd.description}")
        lines.extend(["", "Keybindings:", *_CLI_KEYBINDINGS])
        return "\n".join(lines)


COMMAND_REGISTRY = CommandRegistry()

#: The terminal's keys. Byte-identical to what `/help` has always printed: people
#: learn these by running `/help`, and a reflowed column is a real cost to them.
_CLI_KEYBINDINGS = [
    "  Enter            Submit prompt or steer running turn",
    "  Ctrl+J / \\+Enter Insert newline",
    "  Esc              Abort running turn or cancel modal/completion",
    "  Ctrl+C           Clear draft / abort turn / exit",
    "  Ctrl+D           Exit when input is empty",
    "  Ctrl+Q           Toggle Enter: steer / queue",
    "  Ctrl+Shift+P     Search every command (fuzzy match)",
    "  @path            Attach or mention a file",
    "  !command         Run a local shell command (supports !sudo)",
    "  ↑/↓ PgUp/PgDn    Scroll /helpers, /prompt output (Esc dismisses)",
]

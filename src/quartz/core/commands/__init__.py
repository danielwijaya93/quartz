"""Slash commands as data: the transport-independent half of command handling.

A command is a function over the runtime. It mutates what it must and returns a
`CommandResult`; it never prints. Drawing belongs to the front end -- `tui/commands.py`
turns a result into `rich` output -- so each command is implemented exactly once.
"""

from __future__ import annotations

from quartz.core.commands import mcp_cmds as _mcp_cmds
from quartz.core.commands import model_cmds as _model_cmds
from quartz.core.commands import session_cmds as _session_cmds
from quartz.core.commands import settings_cmds as _settings_cmds
from quartz.core.commands import trace_cmds as _trace_cmds
from quartz.core.commands.mcp_cmds import (
    areload_runtime_mcp,
    cmd_mcp,
    format_mcp_detail,
    list_mcp_servers,
    save_mcp_server,
)
from quartz.core.commands.model_cmds import apply_effort_switch, apply_model_switch, resolve_model_arg
from quartz.core.commands.registry import (
    COMMAND_REGISTRY,
    CommandHandler,
    CommandKind,
    CommandRegistry,
    CommandResult,
    SlashCommand,
)
from quartz.core.commands.session_cmds import cmd_compact, cmd_jobs, cmd_schedule, switch_session
from quartz.core.commands.settings_cmds import apply_settings_default_model, cmd_settings
from quartz.core.commands.trace_cmds import cmd_trace

# Keep submodules referenced so registration decorators are guaranteed to execute.
_ = (_model_cmds, _session_cmds, _settings_cmds, _mcp_cmds, _trace_cmds)

__all__ = [
    "COMMAND_REGISTRY",
    "CommandHandler",
    "CommandKind",
    "CommandRegistry",
    "CommandResult",
    "SlashCommand",
    "apply_effort_switch",
    "apply_model_switch",
    "apply_settings_default_model",
    "areload_runtime_mcp",
    "cmd_compact",
    "cmd_jobs",
    "cmd_mcp",
    "cmd_schedule",
    "cmd_settings",
    "cmd_trace",
    "format_mcp_detail",
    "list_mcp_servers",
    "resolve_model_arg",
    "save_mcp_server",
    "switch_session",
]

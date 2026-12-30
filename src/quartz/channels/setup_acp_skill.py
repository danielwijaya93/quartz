"""Generate and install the lazy-loaded ``quartz-acp`` skill for ACP-direct agents."""

from __future__ import annotations

import shlex
from pathlib import Path

from quartz._platform import write_private_file

__all__ = [
    "DEFAULT_ACP_SKILL_DIR",
    "install_acp_skill",
    "render_acp_skill_markdown",
]

DEFAULT_ACP_SKILL_DIR = Path.home() / ".agents" / "skills" / "quartz-acp"


def _build_send_base_cmd(
    *,
    inbox: str,
    recipient: str,
    state_db: Path,
    transport: str,
    jmap_url: str | None = None,
    jmap_username: str | None = None,
    password_file: Path | None = None,
    proxy_socket: Path | None = None,
    send_bin: str = "quartz-go",
) -> str:
    parts = [
        send_bin,
        "channel",
        "send",
        "--inbox",
        shlex.quote(inbox),
        "--to",
        shlex.quote(recipient),
        "--state-db",
        shlex.quote(str(state_db)),
        "--transport",
        shlex.quote(transport),
    ]
    if transport == "mailbox-proxy" and proxy_socket is not None:
        parts.extend(["--proxy-socket", shlex.quote(str(proxy_socket))])
    else:
        if jmap_url:
            parts.extend(["--jmap-url", shlex.quote(jmap_url)])
        if jmap_username and jmap_username != inbox:
            parts.extend(["--jmap-username", shlex.quote(jmap_username)])
        if password_file is not None:
            parts.extend(["--password-file", shlex.quote(str(password_file))])
    return " ".join(parts)


def render_acp_skill_markdown(
    *,
    inbox: str,
    recipient: str,
    state_db: Path,
    transport: str,
    jmap_url: str | None = None,
    jmap_username: str | None = None,
    password_file: Path | None = None,
    proxy_socket: Path | None = None,
    unit_name: str = "quartz-channel-agy.service",
    send_bin: str = "quartz-go",
    include_sudo: bool = False,
) -> str:
    """Render a compact, machine-accurate ``SKILL.md`` for an ``--acp-direct`` email node."""
    send_base = _build_send_base_cmd(
        inbox=inbox,
        recipient=recipient,
        state_db=state_db,
        transport=transport,
        jmap_url=jmap_url,
        jmap_username=jmap_username,
        password_file=password_file,
        proxy_socket=proxy_socket,
        send_bin=send_bin,
    )
    sections = [
        "---",
        "name: quartz-acp",
        f"description: Hand off this session to email ({inbox}), send proactive deliverables/attachments, notify when long jobs finish, and check channel status.",
        "---",
        "",
        f"# Quartz Email Channel ({inbox})",
        "",
        "## Terminal to Email Handoff",
        "",
        'When the user says "continue over email" or asks to move this session to email, run:',
        "",
        "```bash",
        f'{send_base} --session-id "<current-conversation-id>" --subject "<topic>" --body "<brief summary>"',
        "```",
        "",
        "Then tell the user to reply to that email thread and stop sending messages in this terminal so there is no session conflict.",
        "",
        "## Proactive Emails & Attachments",
        "",
        "To send a standalone report, summary, or file without binding to the current session:",
        "",
        "```bash",
        f'{send_base} --subject "<topic>" --body "<markdown summary>" --attach /path/to/file',
        "```",
        "",
        "## Long-Running Job Completion Ping",
        "",
        "When the user asks to be emailed once a background command finishes, wait for completion, capture exit code and a concise summary, then send the session-bound `channel send` command above.",
        "",
        "## Status & Diagnostics",
        "",
        "```bash",
        f"{send_bin} channel status --state-db {shlex.quote(str(state_db))}",
        f"systemctl --user status {shlex.quote(unit_name)}",
        "quartz channel doctor",
        "```",
    ]
    if include_sudo:
        sections.extend(
            [
                "",
                "## Mobile Sudo Approval",
                "",
                "If a command requires root while the user is away from the keyboard, request mobile passkey approval instead of failing.",
                "",
                "Preferred (await in-turn): omit `--async` so the command blocks like `await` while the thread automatically flips to `qz-needs-approval` with an inline **Approve / Deny** card and mobile push notification:",
                "",
                "```bash",
                f"{send_bin} sudo req --reason '<short reason>' -- <absolute-root-cmd>",
                "```",
                "",
                "If you use `--async`, the channel gateway keeps the approval card alive and automatically resumes your session once the user approves or denies.",
            ]
        )
    sections.append("")
    return "\n".join(sections)


def install_acp_skill(
    *,
    inbox: str,
    recipient: str,
    state_db: Path,
    transport: str,
    jmap_url: str | None = None,
    jmap_username: str | None = None,
    password_file: Path | None = None,
    proxy_socket: Path | None = None,
    unit_name: str = "quartz-channel-agy.service",
    send_bin: str = "quartz-go",
    include_sudo: bool | None = None,
    skill_dir: Path | None = None,
) -> Path:
    """Write ``SKILL.md`` for the ACP-direct email channel without touching unrelated skills."""
    target_dir = (skill_dir or DEFAULT_ACP_SKILL_DIR).expanduser()
    eff_sudo = Path("/etc/quartz-sudo/config.json").exists() if include_sudo is None else include_sudo
    content = render_acp_skill_markdown(
        inbox=inbox,
        recipient=recipient,
        state_db=state_db,
        transport=transport,
        jmap_url=jmap_url,
        jmap_username=jmap_username,
        password_file=password_file,
        proxy_socket=proxy_socket,
        unit_name=unit_name,
        send_bin=send_bin,
        include_sudo=eff_sudo,
    )
    return write_private_file(target_dir / "SKILL.md", content, mode=0o644)

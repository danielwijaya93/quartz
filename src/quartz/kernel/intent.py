"""Human-readable intent summarising for ipython tool calls.

Turns a cell's calls and shell commands into the short labels the TUI dock
shows. Classification itself lives in `quartz.kernel.actions`.
"""

from __future__ import annotations

import ast
import contextlib
import logging
import os
import shlex
from pathlib import Path
from urllib.parse import urlparse

from .actions import (
    _CATEGORY_ORDER,
    _ENV_VAR_RE,
    _LIST_PROGS,
    _PATH_HELPER_VERBS,
    _SEARCH_VALUE_FLAGS,
    _SEGMENT_SPLIT_RE,
    _SH_FALLBACK_RE,
    _arg_int,
    _arg_str,
    _attr_chain,
    _intent_const,
    _kw_str,
    _parse_ast,
    classify_cell_actions,
)

logger = logging.getLogger(__name__)


_SINGLE_LABELS = {
    "list_dir": "List directory and files",
    "find": "Find files",
    "read": "Read files",
    "edit": "Edit files",
    "mcp": "Calling MCP",
    "run": "Run program or script",
}


_SHORT_LABELS = {
    "list_dir": "List directory",
    "find": "Find files",
    "read": "Read files",
    "edit": "Edit files",
    "mcp": "Calling MCP",
    "run": "Run script",
}


_FILE_VERBS = {"find": "Find", "read": "Read", "edit": "Edit"}


_MAX_INTENT_LEN = 60


def _join_labels(items: list[str]) -> str:
    return f"{items[0]} and {items[1]}" if len(items) == 2 else f"{', '.join(items[:-1])}, and {items[-1]}"


def format_action_labels(categories: list[str]) -> str:
    """Format one or more action category keys into a human-readable label."""
    if not categories:
        return "Run Python"
    if len(categories) == 1:
        return _SINGLE_LABELS[categories[0]]
    if all(cat in _FILE_VERBS for cat in categories):
        return f"{_join_labels([_FILE_VERBS[cat] for cat in categories])} files"
    return _join_labels([_SHORT_LABELS[cat] for cat in categories])


def describe_cell_actions(code: str) -> str:
    """Return a descriptive action label for a single ipython cell."""
    return format_action_labels(classify_cell_actions(code))


def describe_group_actions(codes: list[str]) -> str:
    """Return a combined descriptive action label across multiple ipython cells."""
    combined: set[str] = set()
    for code in codes:
        combined.update(classify_cell_actions(code))
    return format_action_labels([cat for cat in _CATEGORY_ORDER if cat in combined])


def _truncate_intent(text: str, limit: int = _MAX_INTENT_LEN) -> str:
    return text[: limit - 1].rstrip() + "…" if len(text) > limit else text


def _shorten_path(path: str) -> str:
    """Collapse the home directory to ``~``; defensive, never raises."""
    try:
        home = str(Path.home())
    except Exception:
        return path
    if path == home:
        return "~"
    return "~" + path[len(home) :] if path.startswith(home + os.sep) else path


def _shorten_url(url: str) -> str:
    """Return host + path for a URL (dropping scheme/query), else the raw string."""
    text = url.strip()
    if text:
        with contextlib.suppress(ValueError):
            parsed = urlparse(text)
            if parsed.netloc:
                host = parsed.netloc.split("@")[-1]
                path = parsed.path if parsed.path and parsed.path != "/" else ""
                return f"{host}{path}"
    return text


def _is_prompt_indirection(prompt: str) -> bool:
    """Return True when ``prompt`` is launcher plumbing, not a real prompt."""
    text = prompt.strip()
    return not text or text.startswith(("$(", "`", "$'", "$(cat", "`cat", "cat "))


def _describe_quartz_command(args: list[str]) -> str:
    """Label a ``quartz`` invocation (e.g. forked workers launched by spawn())."""
    prompt: str | None = None
    prompt_present = False
    cwd: str | None = None
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok in ("-p", "--prompt") and idx + 1 < len(args):
            prompt, prompt_present, idx = args[idx + 1], True, idx + 2
            continue
        if tok.startswith("--prompt="):
            prompt, prompt_present = tok.split("=", 1)[1], True
        elif tok.startswith("-p") and len(tok) > 2:
            prompt, prompt_present = tok[2:], True
        elif tok == "--cwd" and idx + 1 < len(args):
            cwd, idx = args[idx + 1], idx + 2
            continue
        elif tok.startswith("--cwd="):
            cwd = tok.split("=", 1)[1]
        idx += 1

    base = cwd.rstrip("/").rsplit("/", 1)[-1] if cwd and cwd.strip() not in ("", ".") else ""
    if prompt_present:
        if prompt and prompt.strip() and not _is_prompt_indirection(prompt):
            snippet = _truncate_intent(" ".join(prompt.split()), 30)
            parts = [f"Quartz: {snippet}"]
        else:
            parts = ["Quartz worker"]
    else:
        parts = ["Run quartz"]
    if base:
        parts.append(base)
    return _truncate_intent(" · ".join(parts))


def _clean_shell_token(token: str) -> str:
    """Strip surrounding quotes from one shell token; never raises."""
    text = str(token).strip()
    while len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()
    return text.strip("'\"")


def _shell_tokens(segment: str) -> list[str]:
    """Tokenize one shell segment; fall back to a plain split on bad quoting."""
    seg = segment.strip()
    if not seg:
        return []
    try:
        return shlex.split(seg)
    except Exception:
        return seg.split()


def _basename_token(token: str) -> str:
    """Return the final path component of a cleaned shell token."""
    cleaned = _clean_shell_token(token).rstrip("/")
    return cleaned.rsplit("/", 1)[-1] if cleaned else cleaned


def _is_env_assignment(token: str) -> bool:
    """Return True when *token* looks like a ``NAME=value`` assignment."""
    cleaned = _clean_shell_token(token)
    if "=" not in cleaned or cleaned.startswith(("-", "=")):
        return False
    head = cleaned.split("=", 1)[0]
    return bool(head and _ENV_VAR_RE.fullmatch(head))


def _strip_setup_tokens(tokens: list[str]) -> list[str]:
    """Drop leading ``env``/``sudo`` wrappers and ``K=V`` assignments."""
    idx = 0
    while idx < len(tokens):
        base = _basename_token(tokens[idx])
        if base == "env":
            idx += 1
            # Skip env flags such as -i, -u NAME, -C DIR.
            while idx < len(tokens):
                flag = _clean_shell_token(tokens[idx])
                if not flag.startswith("-") or flag == "-":
                    break
                idx += 1
                if flag in ("-u", "-C", "--unset", "--chdir") and idx < len(tokens):
                    idx += 1
            continue
        if base == "sudo":
            idx += 1
            continue
        if _is_env_assignment(tokens[idx]):
            idx += 1
            continue
        break
    return tokens[idx:]


def _cd_basename_from_tokens(tokens: list[str]) -> str | None:
    """Return the basename of the directory in a ``cd <dir>`` token list."""
    dir_arg = next(
        (_clean_shell_token(a) for a in tokens[1:] if not _clean_shell_token(a).startswith("-")),
        None,
    )
    if not dir_arg:
        return None
    stripped = dir_arg.rstrip("/")
    return (stripped.rsplit("/", 1)[-1] if stripped else dir_arg) or dir_arg


_SHELL_BOILERPLATE_PROGS = frozenset(
    {
        "export",
        "set",
        "unset",
        "local",
        "declare",
        "readonly",
        "typeset",
        "shopt",
        "trap",
        "for",
        "while",
        "until",
        "select",
        "if",
        "elif",
        "fi",
        "done",
        "case",
        "esac",
        "in",
        "true",
        "false",
        "test",
        ":",
        "{",
        "}",
        "(",
        ")",
        "[",
        "[[",
        "((",
    }
)
_SHELL_LEADING_KEYWORDS = frozenset({"do", "then", "else", "time", "nohup", "nice", "command", "builtin", "exec"})


def _select_effective_segment(cmd_str: str) -> tuple[list[str] | None, str | None]:
    """Pick the first non-setup segment; also return the last ``cd`` basename."""
    segments = [seg.strip() for seg in _SEGMENT_SPLIT_RE.split(cmd_str.strip()) if seg.strip()]
    last_cd: str | None = None
    for segment in segments:
        if segment.startswith("#"):
            continue
        tokens = _strip_setup_tokens(_shell_tokens(segment))
        while tokens and _clean_shell_token(tokens[0]) in _SHELL_LEADING_KEYWORDS:
            tokens = _strip_setup_tokens(tokens[1:])
        if not tokens:
            continue
        first_raw = _clean_shell_token(tokens[0])
        if not first_raw or first_raw.startswith(("-", "#", ")")):
            continue
        prog_base = _basename_token(tokens[0])
        if prog_base == "cd":
            last_cd = _cd_basename_from_tokens(tokens) or last_cd
            continue
        if prog_base in _SHELL_BOILERPLATE_PROGS:
            continue
        return tokens, last_cd
    return None, last_cd


def _unwrap_shell_wrappers(tokens: list[str]) -> tuple[list[str], bool]:
    """Strip leading ``env``/assignments and ``uv run`` wrappers repeatedly."""
    saw_uv_run = False
    while tokens:
        tokens = _strip_setup_tokens(tokens)
        if not tokens:
            break
        if _basename_token(tokens[0]) == "uv" and len(tokens) >= 2 and _clean_shell_token(tokens[1]) == "run":
            saw_uv_run = True
            if len(tokens) == 2:
                return [], True
            tokens = tokens[2:]
            if tokens and _clean_shell_token(tokens[0]) == "--":
                tokens = tokens[1:]
            continue
        break
    return tokens, saw_uv_run


def _special_shell_label(prog: str, args: list[str]) -> tuple[bool, str | None]:
    """Label the pre-existing special cases; ``(False, None)`` means no match."""
    if prog == "quartz":
        return True, _describe_quartz_command(args)
    if prog.startswith("python") and len(args) >= 2 and args[:2] == ["-m", "quartz"]:
        return True, _describe_quartz_command(args[2:])
    if prog == "pytest" or (prog.startswith("python") and "-m" in args and "pytest" in args):
        return True, "Run pytest"
    if prog == "git":
        sub = next((a for a in args if not a.startswith("-")), None)
        return True, f"git {sub}" if sub else "git"
    if prog == "gh":
        if len(args) >= 2 and args[0] == "pr" and not args[1].startswith("-"):
            return True, f"gh pr {args[1]}"
        sub = next((a for a in args if not a.startswith("-")), None)
        return True, f"gh {sub}" if sub else "gh"
    if prog in ("cat", "head", "tail"):
        files = [a for a in args if not a.startswith("-")]
        return True, f"Read {_shorten_path(files[-1])}" if files else f"Run {prog}"
    if prog in ("grep", "rg"):
        skip_next = False
        cleaned: list[str] = []
        for a in args:
            if skip_next:
                skip_next = False
            elif a in _SEARCH_VALUE_FLAGS:
                skip_next = True
            elif not a.startswith("-"):
                cleaned.append(a)
        if not cleaned:
            return True, f"Run {prog}"
        label = (
            f'Search "{cleaned[0]}" in {_shorten_path(cleaned[-1])}' if len(cleaned) > 1 else f'Search "{cleaned[0]}"'
        )
        return True, label
    if prog in _LIST_PROGS:
        paths = [a for a in args if not a.startswith("-")]
        return True, f"List {_shorten_path(paths[-1])}" if paths else "List"
    if prog in ("echo", "printf"):
        return True, None
    return False, None


def _describe_shell_command(cmd_str: str) -> str | None:
    """Map one shell command string to a short intent label (or None)."""
    if not cmd_str or not cmd_str.strip():
        return None
    effective, last_cd = _select_effective_segment(cmd_str)
    if effective is None:
        return _truncate_intent(last_cd) if last_cd else None
    tokens, saw_uv_run = _unwrap_shell_wrappers(effective)
    if not tokens:
        if saw_uv_run:
            return "Run uv"
        return _truncate_intent(last_cd) if last_cd else None

    prog_raw = _clean_shell_token(tokens[0])
    prog = _basename_token(tokens[0])
    args = [_clean_shell_token(a) for a in tokens[1:]]
    if prog == "cd":
        last_cd = _cd_basename_from_tokens(tokens) or last_cd
        return _truncate_intent(last_cd) if last_cd else None
    if prog in ("export", "env"):
        return _truncate_intent(last_cd) if last_cd else None

    handled, label = _special_shell_label(prog, args)
    if handled:
        return label

    # Named jobs: "harbor run --job-name ab074-x" -> "harbor: ab074-x".
    for idx, arg in enumerate(args):
        value: str | None = None
        if arg in ("--job-name", "--name") and idx + 1 < len(args):
            value = _clean_shell_token(args[idx + 1])
        elif arg.startswith(("--job-name=", "--name=")):
            value = _clean_shell_token(arg.split("=", 1)[1])
        if value:
            return _truncate_intent(f"{prog}: {value}")

    # "python -m <mod>" -> "<mod>".
    if prog.startswith("python") and len(args) >= 2 and args[0] == "-m":
        mod = _clean_shell_token(args[1])
        if mod:
            return _truncate_intent(mod)
    # "python <path>.py ..." -> script basename.
    if prog.startswith("python"):
        for arg in args:
            cleaned = _clean_shell_token(arg)
            if cleaned.startswith("-"):
                continue
            if cleaned.endswith(".py"):
                return _truncate_intent(_basename_token(cleaned))
            break

    if "/" in prog_raw:
        return _truncate_intent(prog)
    first_arg = next((a for a in args if a and not a.startswith("-")), None)
    if first_arg:
        return _truncate_intent(f"{prog} {_clean_shell_token(first_arg)}")
    return f"Run {prog}"


def _describe_call_intent(node: ast.Call) -> str | None:
    chain = _attr_chain(node.func)
    if not chain:
        return None
    root, name = chain[0], chain[-1]

    if root == "mcp" and len(chain) >= 3:
        server, tool = chain[1], chain[2]
        lowered = tool.lower()
        if "search" in lowered:
            query = _kw_str(node, "query") or (_intent_const(node.args[0]) if node.args else None)
            if query:
                q = " ".join(query.split())
                return f"Web search: {q[:40].rstrip() + '…' if len(q) > 40 else q}"
            return f"Web search via {server}"
        if "fetch" in lowered:
            url = _kw_str(node, "url") or _kw_str(node, "uri") or (_intent_const(node.args[0]) if node.args else None)
            return f"Fetch {_shorten_url(url)}" if url else f"Fetch via {server}"
        return f"MCP {server}.{tool}"
    if name == "call_mcp_tool":
        return "MCP call"
    if name == "cron":
        sched = _arg_str(node, 0, "schedule")
        prompt = _arg_str(node, 1, "prompt")
        if sched and prompt:
            short_p = " ".join(prompt.split())
            return _truncate_intent(f"Schedule cron ({sched}: {short_p})")
        return f"Schedule cron ({sched})" if sched else "Schedule cron"
    if name == "cron_list":
        return "List crons"
    if name == "cron_cancel":
        job_id = _arg_str(node, 0, "job_id")
        return f"Cancel cron {job_id}" if job_id else "Cancel cron"
    if name in ("sh", "bash", "spawn"):
        cmd = _intent_const(node.args[0]) if node.args else None
        return _describe_shell_command(cmd) if cmd is not None else None
    if name == "read":
        path = _arg_str(node, 0, "path")
        if path is None:
            return None
        short = _shorten_path(path)
        start, end = _arg_int(node, 1, "start"), _arg_int(node, 2, "end")
        if start is not None and start != 1:
            return f"Read {short} ({start}-{end})" if end is not None else f"Read {short} (from {start})"
        return f"Read {short}"
    if name in _PATH_HELPER_VERBS:
        path = _arg_str(node, 0, "path")
        return f"{_PATH_HELPER_VERBS[name]} {_shorten_path(path)}" if path else None
    if name == "ls":
        path = _arg_str(node, 0, "path")
        return f"List {_shorten_path(path)}" if path and path != "." else "List"
    if name in ("find", "rg"):
        pattern, path = _arg_str(node, 0, "pattern"), _arg_str(node, 1, "path")
        if not pattern:
            return None
        prefix = f"Find {pattern}" if name == "find" else f'Search "{pattern}"'
        return f"{prefix} in {_shorten_path(path)}" if path and path != "." else prefix
    return "Check date/time" if name == "now" else None


def _intents_from_source(code: str) -> list[str]:
    """Collect ordered, deduped intent labels from one cell's source."""
    try:
        tree = _parse_ast(code)
    except SyntaxError:
        found: list[str] = []
        for match in _SH_FALLBACK_RE.finditer(code):
            with contextlib.suppress(Exception):
                label = _describe_shell_command(match.group(2))
                if label and label not in found:
                    found.append(label)
        return found
    except Exception:
        return []

    labels: list[str] = []
    saw_now = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        try:
            label = _describe_call_intent(node)
        except Exception:
            logger.debug("Call intent inspection failed", exc_info=True)
            continue
        if label == "Check date/time":
            saw_now = True
        elif label and label not in labels:
            labels.append(label)
    return labels if labels else (["Check date/time"] if saw_now else [])


def cell_detail_labels(code: str) -> list[str]:
    """Ordered, deduped intent labels for one cell (the parts `describe_cell_intent` joins).

    The aggregated turn summary groups cells by category but quotes these
    labels as evidence (`Explored 2 files (SKILL.md, session.py)`), so they
    must stay concrete: file names for reads, command heads for runs.
    """
    try:
        return _intents_from_source(code or "")
    except Exception:
        return []


def describe_cell_intent(code: str) -> str:
    """Return a short "what is this cell doing" label for one ipython cell (never raises)."""
    try:
        labels = _intents_from_source(code or "")
    except Exception:
        labels = []
    if not labels:
        return "Run Python"
    if len(labels) == 1:
        result = labels[0]
    elif len(labels) == 2:
        result = f"{labels[0]} · {labels[1]}"
    else:
        result = f"{labels[0]} · {labels[1]} · +{len(labels) - 2} more"
    return _truncate_intent(" ".join(str(result).split())) or "Run Python"


def describe_job_label(command: str) -> str:
    """Return a short label for a background shell command (pure, never raises)."""
    with contextlib.suppress(Exception):
        label = _describe_shell_command(command or "")
        if label and label.strip() not in {"Run cd", "Run export", "Run env"}:
            return _truncate_intent(label)
    return "Background job"

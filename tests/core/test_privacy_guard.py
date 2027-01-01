"""Privacy and secret-leak guardrails for tracked files, packaging metadata, and commits.

Catches accidental leaks of personal emails, real home-directory usernames,
real Tailscale tailnet IDs, or API/key prefixes without embedding any real
personal strings in this file.
"""

from __future__ import annotations

import os
import re
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SELF_REL = "tests/core/test_privacy_guard.py"

_SKIP_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".ico", ".woff", ".woff2", ".pdf", ".lock"})

_CONSUMER_EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud|protonmail)\.com"
    r"|[A-Za-z0-9._%+-]+@proton\.me",
    re.IGNORECASE,
)
_REAL_TAILNET_RE = re.compile(r"\.tail([0-9a-f]{4,})\.ts\.net", re.IGNORECASE)
_SYNTHETIC_TAILNETS = frozenset({"0000", "1234", "abcd", "dead", "beef", "cafe"})

_HOME_PATH_RE = re.compile(r"(?:/home|/Users)/([A-Za-z0-9._-]+)")
_ALLOWED_HOME_USERS = frozenset(
    {
        "user",
        "me",
        "quartz",
        "tester",
        "tester2",
        "runner",
        "ubuntu",
        "alice",
        "bob",
        "dev",
        "example",
        "you",
        "root",
        "admin",
    }
)

# Built from fragments so this test file itself does not contain literal secret prefixes.
_SECRET_RE = re.compile(
    "|".join(
        [
            "sk" + "-proj-[A-Za-z0-9_-]{12,}",
            "sk" + "-ant-[A-Za-z0-9_-]{12,}",
            "gh" + "p_[A-Za-z0-9]{20,}",
            "gh" + "o_[A-Za-z0-9]{20,}",
            "github" + "_pat_[A-Za-z0-9_]{20,}",
            "xox" + "b-[A-Za-z0-9-]{16,}",
            "AK" + "IA[0-9A-Z]{16}",
            "-----BEGIN " + "(?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----",
        ]
    )
)


def _tracked_text_files() -> list[Path]:
    if (ROOT / ".git").exists():
        try:
            out = subprocess.check_output(["git", "-C", str(ROOT), "ls-files"], text=True)
            paths = [ROOT / line for line in out.splitlines() if line]
            return [p for p in paths if p.is_file() and p.suffix.lower() not in _SKIP_SUFFIXES]
        except OSError, subprocess.CalledProcessError:
            pass
    files: list[Path] = []
    for base in ("src", "tests", "docs", "scripts"):
        d = ROOT / base
        if d.is_dir():
            files.extend(p for p in d.rglob("*") if p.is_file() and p.suffix.lower() not in _SKIP_SUFFIXES)
    for name in ("README.md", "SECURITY.md", "AGENTS.md", "pyproject.toml"):
        p = ROOT / name
        if p.is_file():
            files.append(p)
    return files


_SKIP_PERSONAL_NAME_FILES = frozenset({"LICENSE", "pyproject.toml", _SELF_REL})
_GITHUB_REPO_REF_RE = re.compile(
    r"(?:github\.com/|@users\.noreply\.github\.com|[A-Za-z0-9_-]+/quartz(?:-mail)?)", re.IGNORECASE
)


def _author_personal_tokens() -> list[str]:
    """Derive personal name tokens dynamically from pyproject.toml authors without embedding them here."""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    tokens: set[str] = set()
    for entry in data.get("project", {}).get("authors") or []:
        name = str(entry.get("name") or "")
        for part in re.findall(r"[A-Za-z]{4,}", name):
            tokens.add(part.lower())
    return sorted(tokens)


def test_no_personal_identities_or_secrets_in_tracked_files() -> None:
    findings: list[str] = []
    personal_tokens = _author_personal_tokens()
    personal_re = (
        re.compile(
            r"(?<![A-Za-z0-9])(?:" + "|".join(re.escape(t) for t in personal_tokens) + r")(?![A-Za-z0-9])",
            re.IGNORECASE,
        )
        if personal_tokens
        else None
    )
    for path in _tracked_text_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel == _SELF_REL:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for m in _CONSUMER_EMAIL_RE.finditer(text):
            findings.append(f"{rel}: consumer email pattern matched ({m.group(0)!r})")
        for m in _REAL_TAILNET_RE.finditer(text):
            if m.group(1).lower() not in _SYNTHETIC_TAILNETS:
                findings.append(f"{rel}: real tailnet hostname pattern matched ({m.group(0)!r})")
        for m in _HOME_PATH_RE.finditer(text):
            if m.group(1) not in _ALLOWED_HOME_USERS:
                findings.append(f"{rel}: non-synthetic home path ({m.group(0)!r})")
        for m in _SECRET_RE.finditer(text):
            findings.append(f"{rel}: secret/key material matched ({m.group(0)[:12]}...)")
        if personal_re is not None and rel not in _SKIP_PERSONAL_NAME_FILES:
            # Strip GitHub repo URLs / noreply handles (e.g. github.com/<owner>/quartz) before scanning.
            scrubbed = _GITHUB_REPO_REF_RE.sub("", text)
            for m in personal_re.finditer(scrubbed):
                findings.append(f"{rel}: author personal name token leaked ({m.group(0)!r})")
    assert findings == [], "Privacy/secret guard failed:\n" + "\n".join(findings)


def test_pyproject_author_email_is_noreply() -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    authors = data.get("project", {}).get("authors") or []
    assert authors, "pyproject.toml must declare at least one author"
    for entry in authors:
        email = str(entry.get("email") or "")
        assert email.endswith("@users.noreply.github.com"), (
            f"pyproject.toml author email must be a GitHub noreply address, got {email!r}"
        )


def test_recent_commits_do_not_leak_personal_email() -> None:
    if not (ROOT / ".git").exists():
        return
    try:
        lines = subprocess.check_output(
            ["git", "-C", str(ROOT), "log", "--no-merges", "-n", "10", "--format=%h %ae %ce"],
            text=True,
        ).splitlines()
    except OSError, subprocess.CalledProcessError:
        return
    require_noreply = bool(os.getenv("CI"))
    bad: list[str] = []
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        sha, ae, ce = parts[0], parts[1], parts[2]
        for role, email in (("author", ae), ("committer", ce)):
            if _CONSUMER_EMAIL_RE.fullmatch(email):
                bad.append(f"{sha} {role} email uses consumer provider: {email}")
            elif (
                require_noreply
                and not email.endswith("@users.noreply.github.com")
                and not (role == "committer" and email == "noreply@github.com")
            ):
                bad.append(f"{sha} {role} email is not GitHub noreply: {email}")
    assert bad == [], "Commit email privacy guard failed:\n" + "\n".join(bad)

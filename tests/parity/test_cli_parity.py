"""Deterministic CLI flag & subcommand parity tests for Go `quartz`."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _go_bin(tmp_path: Path) -> Path:
    bin_path = tmp_path / "quartz-go"
    subprocess.run(
        ["go", "build", "-ldflags", "-X main.version=2.0.5", "-o", str(bin_path), "./cmd/quartz"],
        cwd=str(REPO_ROOT),
        check=True,
        capture_output=True,
    )
    return bin_path


def test_cli_help_and_version_parity(tmp_path: Path) -> None:
    q = _go_bin(tmp_path)
    v = subprocess.run([str(q), "-V"], capture_output=True, text=True, check=True)
    assert v.stdout.strip() == "2.0.5"

    h = subprocess.run([str(q), "--help"], capture_output=True, text=True, check=True)
    help_text = h.stdout + h.stderr
    for needle in [
        "-V, -v, --version",
        "-p, --prompt",
        "--image, --attach",
        "--cwd",
        "-c, --continue",
        "-r, --resume",
        "--fork",
        "--provider",
        "--model",
        "--effort",
        "--verbose",
        "--no-meter",
        "--progress-every",
        "quartz auth",
        "quartz config",
        "quartz sessions",
        "quartz mcp",
        "quartz acp doctor",
        "quartz channel",
        "quartz sudo",
    ]:
        assert needle in help_text, f"--help missing {needle!r}:\n{help_text}"


def test_cli_mcp_auth_config_and_fork_guard(tmp_path: Path) -> None:
    q = _go_bin(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["QUARTZ_MCP_CONFIG"] = str(home / ".quartz" / "mcp.json")
    env["QUARTZ_CONFIG_FILE"] = str(home / ".quartz" / "config.json")

    # mcp add / list / show / disable / enable / remove
    r = subprocess.run(
        [str(q), "mcp", "add", "exa", "--url", "https://mcp.exa.ai/mcp", "--header", "x-api-key=secret", "--disabled"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Saved MCP server 'exa'" in r.stdout

    r = subprocess.run([str(q), "mcp", "list"], env=env, capture_output=True, text=True, check=True)
    assert "exa [disabled]" in r.stdout

    r = subprocess.run([str(q), "mcp", "show", "exa"], env=env, capture_output=True, text=True, check=True)
    assert "secret" not in r.stdout and "<redacted>" in r.stdout

    subprocess.run([str(q), "mcp", "enable", "exa"], env=env, check=True, capture_output=True)
    subprocess.run([str(q), "mcp", "remove", "exa"], env=env, check=True, capture_output=True)

    # config set effort xhigh + get
    subprocess.run([str(q), "config", "set", "effort", "xhigh"], env=env, check=True, capture_output=True)
    r = subprocess.run([str(q), "config", "get", "effort"], env=env, capture_output=True, text=True, check=True)
    assert r.stdout.strip() == "xhigh"

    # auth login / status / logout
    subprocess.run([str(q), "auth", "login", "openai", "sk-demo"], env=env, check=True, capture_output=True)
    r = subprocess.run([str(q), "auth", "status"], env=env, capture_output=True, text=True, check=True)
    assert "openai" in r.stdout
    subprocess.run([str(q), "auth", "logout", "openai"], env=env, check=True, capture_output=True)

    # --fork without -r or -c must fail with exit 2
    r = subprocess.run([str(q), "-p", "hi", "--fork"], env=env, capture_output=True, text=True)
    assert r.returncode == 2
    assert "--fork" in r.stderr

    # acp doctor --json reports structured JSON even when binary is missing
    acp_cfg = home / ".quartz" / "acp.json"
    acp_cfg.write_text(json.dumps({"command": "missing-acp-cli-xyz"}), encoding="utf-8")
    env["ACP_CONFIG"] = str(acp_cfg)
    r = subprocess.run([str(q), "acp", "doctor", "--json"], env=env, capture_output=True, text=True)
    assert r.returncode == 1
    payload = json.loads(r.stdout)
    assert payload["found"] is False


def test_embedded_docs_no_stale_python_drift(tmp_path: Path) -> None:
    q = _go_bin(tmp_path)
    r = subprocess.run([str(q), "docs", "list"], capture_output=True, text=True, check=True)
    for topic in ("README", "CHANNEL_MAINTENANCE", "STALWART_SETUP", "SECURITY_MODEL"):
        assert topic in r.stdout
        doc = subprocess.run([str(q), "docs", topic], capture_output=True, text=True, check=True).stdout
        for stale in (
            "uv tool install",
            "pip install",
            "quartz setup",
            "quartz channel setup",
            "sudo-req",
            "mcp-auth.json",
        ):
            assert stale not in doc, f"embedded doc {topic} still contains stale reference {stale!r}"

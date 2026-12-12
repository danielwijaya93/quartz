"""Compare two Harbor job directories side by side (e.g. quartz vs pi)."""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path
from typing import Any


def _parse_duration_sec(trial: dict[str, Any]) -> float | None:
    ae = trial.get("agent_execution") or {}
    started, finished = ae.get("started_at"), ae.get("finished_at")
    if not started or not finished:
        return None
    try:
        t0 = datetime.fromisoformat(started.replace("Z", "+00:00"))
        t1 = datetime.fromisoformat(finished.replace("Z", "+00:00"))
        return max(0.0, (t1 - t0).total_seconds())
    except ValueError:
        return None


def _load_job(job_dir: Path) -> dict[str, dict[str, Any]]:
    tasks: dict[str, dict[str, Any]] = {}
    for result_path in sorted(job_dir.glob("*/result.json")):
        data = json.loads(result_path.read_text(encoding="utf-8"))
        task_name = data.get("task_name") or result_path.parent.name
        agent_res = data.get("agent_result") or {}
        verifier_res = data.get("verifier_result") or {}
        rewards = verifier_res.get("rewards") or {}
        reward = rewards.get("reward")
        exc = (data.get("exception_info") or {}).get("exception_type")
        tasks[task_name] = {
            "reward": float(reward) if reward is not None else None,
            "exception": exc,
            "input_tokens": int(agent_res.get("n_input_tokens") or 0),
            "cache_tokens": int(agent_res.get("n_cache_tokens") or 0),
            "output_tokens": int(agent_res.get("n_output_tokens") or 0),
            "llm_calls": (agent_res.get("metadata") or {}).get("llm_calls"),
            "duration_sec": _parse_duration_sec(data),
        }
    return tasks


def _fmt_tok(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _fmt_dur(sec: float | None) -> str:
    if sec is None:
        return "-"
    m, s = divmod(int(round(sec)), 60)
    return f"{m}m{s:02d}s"


def _fmt_status(row: dict[str, Any] | None) -> str:
    if row is None:
        return "MISSING"
    if row["exception"] and row["reward"] is None:
        return f"ERR ({row['exception']})"
    if row["reward"] is None:
        return "N/A"
    tag = "PASS" if row["reward"] >= 1.0 else f"FAIL ({row['reward']:.2f})"
    if row["exception"]:
        tag += f" [{row['exception']}]"
    return tag


def format_report(name_a: str, dir_a: Path, name_b: str, dir_b: Path) -> str:
    a = _load_job(dir_a)
    b = _load_job(dir_b)
    all_tasks = sorted(set(a) | set(b))

    lines = [
        f"### {name_a} vs {name_b} ({len(all_tasks)} tasks)",
        "",
        f"| Task | {name_a} | {name_b} | {name_a} In/Out | {name_b} In/Out | {name_a} Time | {name_b} Time |",
        "| :--- | :--- | :--- | ---: | ---: | ---: | ---: |",
    ]

    pass_a = pass_b = 0
    in_a = out_a = in_b = out_b = 0
    dur_a = dur_b = 0.0

    for t in all_tasks:
        ra, rb = a.get(t), b.get(t)
        if ra and (ra["reward"] or 0.0) >= 1.0:
            pass_a += 1
        if rb and (rb["reward"] or 0.0) >= 1.0:
            pass_b += 1
        if ra:
            in_a += ra["input_tokens"]
            out_a += ra["output_tokens"]
            dur_a += ra["duration_sec"] or 0.0
        if rb:
            in_b += rb["input_tokens"]
            out_b += rb["output_tokens"]
            dur_b += rb["duration_sec"] or 0.0

        tok_a = f"{_fmt_tok(ra['input_tokens'])}/{_fmt_tok(ra['output_tokens'])}" if ra else "-"
        tok_b = f"{_fmt_tok(rb['input_tokens'])}/{_fmt_tok(rb['output_tokens'])}" if rb else "-"
        lines.append(
            f"| `{t}` | {_fmt_status(ra)} | {_fmt_status(rb)} | {tok_a} | {tok_b} | "
            f"{_fmt_dur(ra['duration_sec']) if ra else '-'} | {_fmt_dur(rb['duration_sec']) if rb else '-'} |"
        )

    lines.extend(
        [
            "",
            f"**Summary:** `{name_a}` passed **{pass_a}/{len(all_tasks)}** "
            f"({_fmt_tok(in_a)} in / {_fmt_tok(out_a)} out, {_fmt_dur(dur_a)} agent time) vs "
            f"`{name_b}` passed **{pass_b}/{len(all_tasks)}** "
            f"({_fmt_tok(in_b)} in / {_fmt_tok(out_b)} out, {_fmt_dur(dur_b)} agent time).",
        ]
    )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare two Harbor job directories.")
    parser.add_argument("name_a")
    parser.add_argument("dir_a", type=Path)
    parser.add_argument("name_b")
    parser.add_argument("dir_b", type=Path)
    args = parser.parse_args()
    print(format_report(args.name_a, args.dir_a, args.name_b, args.dir_b))


if __name__ == "__main__":
    main()

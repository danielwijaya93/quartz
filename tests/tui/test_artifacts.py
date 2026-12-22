"""Tests for clickable terminal artifact links and OSC 7501 emission."""

from __future__ import annotations

import base64
import io
from pathlib import Path

import pytest
from rich.console import Console

from quartz.tui import render
from quartz.tui.artifacts import (
    build_artifact_link,
    emit_cell_artifacts,
    format_artifact_size,
    format_osc7501_artifact,
    is_previewable_path,
)


def test_format_artifact_size() -> None:
    assert format_artifact_size(0) == "0 B"
    assert format_artifact_size(512) == "512 B"
    assert format_artifact_size(1536) == "1.5 KB"
    assert format_artifact_size(42 * 1024) == "42 KB"
    assert format_artifact_size(2 * 1024 * 1024) == "2.0 MB"


def test_is_previewable_path() -> None:
    assert is_previewable_path(Path("report.html")) is True
    assert is_previewable_path(Path("index.htm")) is True
    assert is_previewable_path(Path("diagram.svg")) is True
    assert is_previewable_path(Path("chart.png")) is True
    assert is_previewable_path(Path("photo.webp")) is True
    assert is_previewable_path(Path("data.csv")) is False
    assert is_previewable_path(Path("archive.zip")) is False


def test_build_artifact_link_served_and_local(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    html_file = workspace / "out" / "my report.html"
    html_file.parent.mkdir()
    html_file.write_text("<h1>ok</h1>", encoding="utf-8")
    csv_file = workspace / "data.csv"
    csv_file.write_text("a,b\n1,2\n", encoding="utf-8")
    outside = tmp_path / "other.html"
    outside.write_text("<h1>ext</h1>", encoding="utf-8")

    name, uri, rel = build_artifact_link({"path": str(html_file), "name": "Report"}, cwd=workspace, served=True)
    assert name == "Report"
    assert rel == "out/my report.html"
    assert uri == "quartz-preview:out/my%20report.html"

    name2, uri2, rel2 = build_artifact_link({"path": str(csv_file)}, cwd=workspace, served=True)
    assert name2 == "data.csv"
    assert rel2 == "data.csv"
    assert uri2 == "quartz-download:data.csv"

    _name3, uri3, rel3 = build_artifact_link({"path": str(html_file)}, cwd=workspace, served=False)
    assert rel3 == "out/my report.html"
    assert uri3 == html_file.resolve().as_uri()

    _name4, uri4, rel4 = build_artifact_link({"path": str(outside)}, cwd=workspace, served=True)
    assert rel4 is None
    assert uri4 == outside.resolve().as_uri()


def test_format_osc7501_artifact() -> None:
    seq = format_osc7501_artifact("reports/a b.svg", name="My Chart", mime_type="image/svg+xml", size=128)
    assert seq.startswith("\x1b]7501;state=artifact;app=quartz;")
    assert seq.endswith("\x1b\\")
    assert base64.b64encode(b"reports/a b.svg").decode("ascii") in seq
    assert base64.b64encode(b"My Chart").decode("ascii") in seq
    assert "mime=image/svg+xml" in seq
    assert "size=128" in seq


def test_emit_cell_artifacts_emits_osc7501_and_rich_osc8_link(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    svg = workspace / "diagram.svg"
    svg.write_text("<svg></svg>", encoding="utf-8")

    monkeypatch.setenv("QUARTZ_OSC7501", "1")
    osc_buf = io.StringIO()
    rich_buf = io.StringIO()
    fake_console = Console(file=rich_buf, force_terminal=True, color_system="truecolor", width=120)
    monkeypatch.setattr(render, "printer", render.BlockPrinter(fake_console))

    emit_cell_artifacts(
        [{"path": str(svg), "name": "diagram.svg", "mime_type": "image/svg+xml", "size": 11}],
        cwd=workspace,
        plain_output=False,
        stream=osc_buf,
    )

    osc_out = osc_buf.getvalue()
    assert "\x1b]7501;state=artifact;" in osc_out
    rendered = rich_buf.getvalue()
    assert "Attached:" in rendered
    assert "diagram.svg" in rendered
    assert "quartz-preview:diagram.svg" in rendered

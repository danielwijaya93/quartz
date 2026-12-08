"""Dock render-cache behavior."""

from __future__ import annotations

from rich.text import Text


def test_dock_ansi_fragments_cached_per_renderable(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from test_interactive import _make_dock

    with _make_dock(tmp_path) as (dock, _):
        a = Text("hello")
        first = dock._render_ansi_fragments(a)
        assert dock._render_ansi_fragments(a) is first
        b = Text("world")
        assert dock._render_ansi_fragments(b) is not first

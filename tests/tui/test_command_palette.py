"""The slash-command registry as a command-palette provider."""

from __future__ import annotations

from textual.app import App

from quartz.core.commands import COMMAND_REGISTRY
from quartz.tui.command_palette import SlashCommandProvider


class _Host(App[None]):
    pass


async def test_discovery_lists_every_command() -> None:
    app = _Host()
    async with app.run_test():
        provider = SlashCommandProvider(app.screen)
        discovered = [hit async for hit in provider.discover()]
    names = {hit.text for hit in discovered}
    assert {cmd.name for cmd in COMMAND_REGISTRY.list_commands()} == names


async def test_search_matches_a_command_by_name() -> None:
    app = _Host()
    async with app.run_test():
        provider = SlashCommandProvider(app.screen)
        hits = [hit async for hit in provider.search("them")]
    # The matcher also returns weaker matches; the exact one has to score highest.
    best = max(hits, key=lambda hit: hit.score)
    assert best.text == "/theme"
    assert best.help == COMMAND_REGISTRY.get("/theme").description  # type: ignore[union-attr]


async def test_search_matches_a_command_by_description() -> None:
    app = _Host()
    async with app.run_test():
        provider = SlashCommandProvider(app.screen)
        hits = [hit async for hit in provider.search("background")]
    assert any(hit.text == "/jobs" for hit in hits)


async def test_an_unknown_query_matches_nothing() -> None:
    app = _Host()
    async with app.run_test():
        provider = SlashCommandProvider(app.screen)
        hits = [hit async for hit in provider.search("zzzznope")]
    assert hits == []

"""Slash commands as command-palette providers.

The registry already carries a name, a description, and a usage string per
command, which is exactly what Textual's palette searches. Mapping it here means
one source of truth: a command that appears in `/help` and in completions is
also discoverable by fuzzy search, without a second hand-written index.
"""

from __future__ import annotations

from functools import partial

from textual.command import DiscoveryHit, Hit, Hits, Provider


class SlashCommandProvider(Provider):
    """Search ``COMMAND_REGISTRY`` with the palette's matcher."""

    async def discover(self) -> Hits:
        from quartz.core.commands import COMMAND_REGISTRY

        for cmd in COMMAND_REGISTRY.list_commands():
            yield DiscoveryHit(
                f"{cmd.name} — {cmd.description}",
                partial(self._run, cmd.name),
                text=cmd.name,
                help=cmd.description,
            )

    async def search(self, query: str) -> Hits:
        from quartz.core.commands import COMMAND_REGISTRY

        matcher = self.matcher(query)
        for cmd in COMMAND_REGISTRY.list_commands():
            label = f"{cmd.name} — {cmd.description}"
            if (score := matcher.match(label)) > 0:
                yield Hit(
                    score,
                    matcher.highlight(label),
                    partial(self._run, cmd.name),
                    text=cmd.name,
                    help=cmd.description,
                )

    def _run(self, name: str) -> None:
        run = getattr(self.app, "run_command_text", None)
        if callable(run):
            run(name)

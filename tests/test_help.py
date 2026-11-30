"""Embed help command (utils/help.py)."""
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from utils import help as help_mod
from utils.help import RichHelpCommand


class BulkTasks(commands.Cog):
    @commands.command(aliases=["bd"])
    async def bulkdelete(self, ctx, count: int):
        """Delete messages."""

    @commands.command(description="Prune members")
    async def prune(self, ctx):
        pass


class Rules(commands.Cog):
    @commands.hybrid_group(name="gamerules", fallback="ask")
    async def gamerules(self, ctx, game: str):
        """Ask a rules question."""

    @gamerules.command(name="list")
    async def list_(self, ctx):
        """List games."""


class Unnamed(commands.Cog):
    @commands.command()
    async def bare(self, ctx):
        pass


def _help():
    h = RichHelpCommand()
    dest = SimpleNamespace(send=AsyncMock())
    h.context = MagicMock(clean_prefix="!")
    h.get_destination = MagicMock(return_value=dest)
    h.filter_commands = AsyncMock(side_effect=lambda cmds, sort=False: sorted(cmds, key=lambda c: c.name)
                                  if sort else list(cmds))
    return h, dest


def _cmd(cog, name):
    """A cog's command with its cog bound, as adding the cog to a bot would do."""
    for c in cog.walk_commands():
        c.cog = cog
    return next(c for c in cog.walk_commands() if c.qualified_name == name)


def _embed(dest) -> discord.Embed:
    return dest.send.await_args.kwargs["embed"]


class HelpFormattingTests(unittest.TestCase):
    def test_usage_and_summary(self):
        cmd = BulkTasks().bulkdelete
        self.assertEqual(help_mod._usage("!", cmd), "`!bulkdelete <count>`")
        self.assertEqual(help_mod._usage("!", BulkTasks().prune), "`!prune`")
        self.assertEqual(help_mod._summary(cmd), "Delete messages.")
        self.assertEqual(help_mod._summary(BulkTasks().prune), "Prune members")
        self.assertEqual(help_mod._summary(Unnamed().bare), "No description.")

    def test_hybrid_groups_show_as_slash(self):
        rules = Rules()
        self.assertEqual(help_mod._invoke_prefix("!", rules.gamerules), "/")
        self.assertEqual(help_mod._invoke_prefix("!", rules.gamerules.get_command("list")), "/")
        self.assertEqual(help_mod._invoke_prefix("!", BulkTasks().prune), "!")


class HelpSendTests(unittest.IsolatedAsyncioTestCase):
    async def test_bot_help_lists_cogs_and_skips_empty(self):
        h, dest = _help()
        bulk, rules = BulkTasks(), Rules()
        mapping = {bulk: bulk.get_commands(), rules: rules.get_commands(), None: [], Unnamed(): Unnamed().get_commands()}
        with patch.dict(sys.modules, {"bot": SimpleNamespace(__version__="9.9.9")}):
            await h.send_bot_help(mapping)
        embed = _embed(dest)
        self.assertIn("v9.9.9", embed.footer.text)
        values = "\n".join(f.value for f in embed.fields)
        self.assertIn("`!bulkdelete`", values)
        self.assertIn("`/gamerules`", values)
        self.assertIn("📂  Unnamed", [f.name for f in embed.fields])

    async def test_cog_help(self):
        h, dest = _help()
        await h.send_cog_help(BulkTasks())
        embed = _embed(dest)
        self.assertEqual([f.name for f in embed.fields], ["`!bulkdelete <count>`", "`!prune`"])
        self.assertIn("!help <command>", embed.footer.text)

    async def test_group_help_lists_fallback_first(self):
        h, dest = _help()
        await h.send_group_help(_cmd(Rules(), "gamerules"))
        embed = _embed(dest)
        self.assertEqual(embed.fields[0].name, "`/gamerules ask`")
        self.assertEqual(embed.fields[1].name, "`/gamerules list`")
        self.assertEqual(embed.footer.text, help_mod._COG_ACCESS["Rules"])

    async def test_group_help_without_cog_or_fallback(self):
        h, dest = _help()

        @commands.group()
        async def grp(ctx):
            """A group."""

        @grp.command()
        async def sub(ctx):
            pass

        await h.send_group_help(grp)
        embed = _embed(dest)
        self.assertEqual(embed.title, "Command: !grp")
        self.assertEqual(embed.footer.text, help_mod._DEFAULT_ACCESS)

    async def test_command_help_shows_aliases_and_category(self):
        h, dest = _help()
        await h.send_command_help(_cmd(BulkTasks(), "bulkdelete"))
        embed = _embed(dest)
        names = [f.name for f in embed.fields]
        self.assertEqual(names, ["Usage", "Aliases", "Category"])
        self.assertEqual(embed.fields[1].value, "`bd`")

    async def test_command_help_without_cog(self):
        h, dest = _help()

        @commands.command()
        async def lone(ctx):
            pass

        await h.send_command_help(lone)
        self.assertEqual([f.name for f in _embed(dest).fields], ["Usage"])

    async def test_error_message(self):
        h, dest = _help()
        await h.send_error_message("No command called x")
        self.assertIn("No command called x", _embed(dest).description)


if __name__ == "__main__":
    unittest.main()

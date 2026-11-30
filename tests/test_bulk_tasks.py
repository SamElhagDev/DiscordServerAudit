"""Bulk task commands (cogs/bulk_tasks.py) with confirmation reactions driven by a fake bot."""
import asyncio
import datetime
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from cogs.bulk_tasks import BulkTasks, _guild_ctx

from tests.db_case import AsyncTempDBTestCase

AUTHOR = SimpleNamespace(id=7, mention="<@7>", __str__=lambda self: "alice")


def _http_error(status, headers=None):
    resp = MagicMock(status=status, headers=headers or {})
    return discord.HTTPException(resp, "err")


class _Harness:
    """A cog wired to a bot whose wait_for answers the confirmation prompt with *emoji*."""

    def __init__(self, emoji="✅", guild=None):
        self.confirm = SimpleNamespace(id=555, add_reaction=AsyncMock(), edit=AsyncMock())
        self.progress = SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())
        self.sent = []

        async def send(content=None, **kw):
            self.sent.append((content, kw))
            if kw.get("embed") is not None and kw["embed"].title.startswith("⚠️ Confirm"):
                return self.confirm
            return self.progress

        async def wait_for(event, timeout, check):
            if emoji is None:
                raise asyncio.TimeoutError
            reaction = SimpleNamespace(emoji=emoji, message=SimpleNamespace(id=555))
            assert check(reaction, AUTHOR)
            assert not check(SimpleNamespace(emoji="👍", message=SimpleNamespace(id=555)), AUTHOR)
            return reaction, AUTHOR

        self.bot = SimpleNamespace(wait_for=wait_for)
        self.cog = BulkTasks(self.bot)
        self.guild = guild or SimpleNamespace(name="g", id=1)
        self.ctx = SimpleNamespace(guild=self.guild, author=AUTHOR, send=send)

    def titles(self):
        return [kw["embed"].title for _, kw in self.sent if kw.get("embed") is not None]

    def edited_to(self):
        return self.confirm.edit.await_args.kwargs["embed"].description


class GuildCtxTests(unittest.TestCase):
    def test_formats_guild_and_dm(self):
        ctx = SimpleNamespace(guild=SimpleNamespace(name="g", id=1), author=SimpleNamespace(id=2))
        self.assertIn("guild='g' (ID=1)", _guild_ctx(ctx))
        ctx.guild = None
        self.assertTrue(_guild_ctx(ctx).endswith("guild=DM"))


@patch("cogs.bulk_tasks.asyncio.sleep", new=AsyncMock())
class ConfirmationFlowTests(unittest.IsolatedAsyncioTestCase):
    """Every confirmed command shares the same timeout / cancel exits."""

    async def _run(self, emoji, name, *args, guild=None):
        h = _Harness(emoji, guild=guild)
        await getattr(h.cog, name).callback(h.cog, h.ctx, *args)
        return h

    def _role_guild(self):
        role = SimpleNamespace(name="vip", id=3)
        member = SimpleNamespace(roles=[role], bot=False)
        other = SimpleNamespace(roles=[], bot=False)
        guild = SimpleNamespace(name="g", id=1, members=[member, other],
                                estimate_pruned_members=AsyncMock(return_value=4))
        return guild, role

    async def test_timeouts_and_cancellations(self):
        guild, role = self._role_guild()
        channel = SimpleNamespace(name="c", id=9, mention="#c")
        category = SimpleNamespace(name="cat", id=8, channels=[SimpleNamespace(name="x")])
        cases = [("bulk_delete", (channel, 5)), ("prune_members", (30,)), ("bulk_role_add", (role,)),
                 ("bulk_role_remove", (role,)), ("bulk_delete_channels", (category,))]
        for name, args in cases:
            with self.subTest(name=name):
                h = await self._run(None, name, *args, guild=guild)
                self.assertEqual(h.edited_to(), "Timed out.")
                h = await self._run("❌", name, *args, guild=guild)
                self.assertIn("cancelled", h.edited_to())

    async def test_nothing_to_do_paths(self):
        role = SimpleNamespace(name="vip", id=3)
        members = [SimpleNamespace(roles=[role], bot=False), SimpleNamespace(roles=[], bot=True)]
        guild = SimpleNamespace(name="g", id=1, members=members)
        h = await self._run("✅", "bulk_role_add", role, guild=guild)
        self.assertEqual(h.titles(), ["Nothing to do"])
        h = await self._run("✅", "bulk_role_remove", SimpleNamespace(name="none", id=4), guild=guild)
        self.assertEqual(h.titles(), ["Nothing to do"])
        h = await self._run("✅", "bulk_delete_channels", SimpleNamespace(name="cat", id=8, channels=[]), guild=guild)
        self.assertEqual(h.titles(), ["Nothing to do"])


@patch("cogs.bulk_tasks.asyncio.sleep", new=AsyncMock())
class ConfirmedActionTests(AsyncTempDBTestCase):
    def _logged(self):
        return [(r["task_type"], json.loads(r["details"])) for r in self.execute("SELECT * FROM bulk_task_log")]

    async def test_bulk_delete_warns_about_old_messages_and_logs(self):
        old = SimpleNamespace(created_at=discord.utils.utcnow() - datetime.timedelta(days=20))
        new = SimpleNamespace(created_at=discord.utils.utcnow())

        def history(limit):
            async def gen():
                for m in (old, new):
                    yield m
            return gen()

        channel = SimpleNamespace(name="c", id=9, mention="#c", history=history, purge=AsyncMock(return_value=[1, 2]))
        h = _Harness("✅")
        await h.cog.bulk_delete.callback(h.cog, h.ctx, channel, 500)
        channel.purge.assert_awaited_once()
        self.assertEqual(channel.purge.await_args.kwargs["limit"], 100)
        self.assertIn("⚠️ Old Messages Detected", h.titles())
        self.assertEqual(h.titles()[-1], "✅ Bulk Delete Complete")
        expected = {"channel": "9", "requested": 100, "deleted": 2, "old_messages": 1}
        self.assertEqual(self._logged(), [("bulk_delete", expected)])

    async def test_bulk_delete_retries_once_after_rate_limit(self):
        def history(limit):
            async def gen():
                return
                yield
            return gen()

        purge = AsyncMock(side_effect=[_http_error(429, {"X-RateLimit-Reset-After": "0.1"}), [1]])
        channel = SimpleNamespace(name="c", id=9, mention="#c", history=history, purge=purge)
        h = _Harness("✅")
        with self.assertLogs("cogs.bulk_tasks", level="WARNING"):
            await h.cog.bulk_delete.callback(h.cog, h.ctx, channel, 1)
        self.assertEqual(purge.await_count, 2)

    async def test_bulk_delete_reraises_other_http_errors(self):
        def history(limit):
            async def gen():
                return
                yield
            return gen()

        channel = SimpleNamespace(name="c", id=9, mention="#c", history=history,
                                  purge=AsyncMock(side_effect=_http_error(500)))
        h = _Harness("✅")
        with self.assertRaises(discord.HTTPException):
            await h.cog.bulk_delete.callback(h.cog, h.ctx, channel, 1)

    async def test_prune_clamps_days_and_logs(self):
        guild = SimpleNamespace(name="g", id=1, estimate_pruned_members=AsyncMock(return_value=3),
                                prune_members=AsyncMock(return_value=3))
        h = _Harness("✅", guild=guild)
        await h.cog.prune_members.callback(h.cog, h.ctx, 99)
        guild.prune_members.assert_awaited_once()
        self.assertEqual(guild.prune_members.await_args.kwargs["days"], 30)
        self.assertEqual(self._logged(), [("prune_members", {"days": 30, "pruned": 3})])

    async def test_bulk_role_add_counts_failures(self):
        role = SimpleNamespace(name="vip", id=3)
        ok = SimpleNamespace(roles=[], bot=False, id=1, add_roles=AsyncMock())
        bad = SimpleNamespace(roles=[], bot=False, id=2, add_roles=AsyncMock(side_effect=_http_error(403)))
        h = _Harness("✅", guild=SimpleNamespace(name="g", id=1, members=[ok, bad]))
        with self.assertLogs("cogs.bulk_tasks", level="WARNING"):
            await h.cog.bulk_role_add.callback(h.cog, h.ctx, role)
        self.assertIn("**1** members. (1 failed)", h.sent[-1][1]["embed"].description)
        h.progress.delete.assert_awaited_once()
        self.assertEqual(self._logged()[0][1], {"role": "3", "targets": 2, "failed": 1})

    async def test_bulk_role_remove_counts_failures(self):
        role = SimpleNamespace(name="vip", id=3)
        ok = SimpleNamespace(roles=[role], id=1, remove_roles=AsyncMock())
        bad = SimpleNamespace(roles=[role], id=2, remove_roles=AsyncMock(side_effect=_http_error(403)))
        h = _Harness("✅", guild=SimpleNamespace(name="g", id=1, members=[ok, bad]))
        with self.assertLogs("cogs.bulk_tasks", level="WARNING"):
            await h.cog.bulk_role_remove.callback(h.cog, h.ctx, role)
        self.assertIn("from **1** members. (1 failed)", h.sent[-1][1]["embed"].description)

    async def test_bulk_create_channels(self):
        made = []

        async def create(name, category):
            made.append(name)
            return SimpleNamespace(name=name, id=len(made), mention=f"#{name}")

        guild = SimpleNamespace(name="g", id=1, create_text_channel=create)
        h = _Harness("✅", guild=guild)
        await h.cog.bulk_create_channels.callback(h.cog, h.ctx, SimpleNamespace(name="cat", id=8),
                                                  channel_names="one two")
        self.assertEqual(made, ["one", "two"])
        self.assertIn("#one\n#two", h.sent[-1][1]["embed"].description)

    async def test_bulk_delete_channels_retries_rate_limits_and_skips_failures(self):
        limited = SimpleNamespace(name="a", delete=AsyncMock(
            side_effect=[_http_error(429, {"X-RateLimit-Reset-After": "0"}), None]))
        broken = SimpleNamespace(name="b", delete=AsyncMock(side_effect=_http_error(403)))
        category = SimpleNamespace(name="cat", id=8, channels=[limited, broken])
        h = _Harness("✅")
        with self.assertLogs("cogs.bulk_tasks", level="WARNING"):
            await h.cog.bulk_delete_channels.callback(h.cog, h.ctx, category)
        self.assertEqual(limited.delete.await_count, 2)
        self.assertEqual(broken.delete.await_count, 1)
        self.assertEqual(self._logged(), [("bulk_delete_channels", {"category": "8", "deleted": ["a", "b"]})])

    async def test_task_logs(self):
        h = _Harness()
        await h.cog.task_logs.callback(h.cog, h.ctx)
        self.assertEqual(h.titles(), ["Task Logs"])
        import database
        database.log_bulk_task("purge", "7", 1, "{}")
        h = _Harness()
        await h.cog.task_logs.callback(h.cog, h.ctx, 5)
        self.assertIn("**purge** by <@7>", h.sent[-1][1]["embed"].description)


if __name__ == "__main__":
    unittest.main()

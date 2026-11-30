"""Stats cog (cogs/stats.py): listeners, scheduler jobs, dashboards, maintenance, and /scan."""
import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import database
from cogs.stats import Stats

from tests.db_case import AsyncTempDBTestCase
from tests.fakes import aiter, http_error, override_config
from tests.test_stats_read_db import ALICE, BOB, CAROL, G, GENERAL, RANDOM, VOICE, seed_guild


def _member(uid, name="Member", bot=False, status=discord.Status.online, joined_at=None):
    return SimpleNamespace(id=uid, display_name=name, bot=bot, status=status, joined_at=joined_at,
                           display_avatar=SimpleNamespace(url=f"https://avatar/{uid}"),
                           guild=SimpleNamespace(id=G), mention=f"<@{uid}>")


def _guild(**over):
    members = {ALICE: _member(ALICE, "Alice"), BOB: _member(BOB, "Bob", status=discord.Status.offline),
               CAROL: _member(CAROL, "Carol", bot=True)}
    channels = {GENERAL: SimpleNamespace(id=GENERAL, name="general"), RANDOM: SimpleNamespace(id=RANDOM, name="random"),
                VOICE: SimpleNamespace(id=VOICE, name="Lounge")}
    g = dict(id=G, name="Guild", icon=SimpleNamespace(url="https://icon"), member_count=22,
             members=list(members.values()), voice_channels=[SimpleNamespace(id=VOICE, members=[members[ALICE]])],
             get_member=members.get, get_channel=channels.get, premium_subscription_count=2, premium_tier=1)
    g.update(over)
    return SimpleNamespace(**g)


def _ctx(guild=None):
    return SimpleNamespace(guild=guild or _guild(), send=AsyncMock(), defer=AsyncMock(), author=_member(1, "Admin"))


def _cog():
    bot = MagicMock()
    bot.intents.presences = True
    return Stats(bot)


def _sent_embeds(ctx):
    out = []
    for call in ctx.send.await_args_list:
        if "embeds" in call.kwargs:
            out.extend(call.kwargs["embeds"])
        elif "embed" in call.kwargs:
            out.append(call.kwargs["embed"])
    return out


CHART = patch("cogs.stats.chart_url", new=AsyncMock(return_value="https://chart.png"))


class LifecycleAndSchedulerTests(AsyncTempDBTestCase):
    async def test_load_and_unload(self):
        cog = _cog()
        with self.assertLogs("cogs.stats", level="INFO"):
            await cog.cog_load()
        buf = cog._events_buffer
        self.assertIsNotNone(buf)
        await cog.cog_unload()
        cog.bot.unregister_write_buffer.assert_called_once_with(buf)
        with override_config({"performance.batch_writes.enabled": False}), self.assertLogs("cogs.stats", level="INFO"):
            await cog.cog_load()
        self.assertIsNone(cog._events_buffer)
        await cog.cog_unload()

    async def test_on_ready_registers_once_and_resumes_voice(self):
        cog = _cog()
        human, bot = _member(ALICE), _member(CAROL, bot=True)
        guild = SimpleNamespace(id=G, name="g", voice_channels=[SimpleNamespace(id=VOICE, members=[human, bot])])
        cog.bot.guilds = [guild]
        with self.assertLogs("cogs.stats", level="INFO"):
            await cog.on_ready()
        await cog.on_ready()
        self.assertEqual(cog.bot.scheduler.register.call_count, 2)
        self.assertEqual([r["user_id"] for r in self.execute("SELECT user_id FROM voice_sessions")], [ALICE])
        for call in cog.bot.scheduler.register.call_args_list:
            self.assertTrue(callable(call.kwargs["coro_factory"]))

    async def test_on_ready_with_stats_disabled_skips_voice(self):
        cog = _cog()
        cog.bot.guilds = [SimpleNamespace(id=G, name="g", voice_channels=[SimpleNamespace(id=1, members=[_member(1)])])]
        with override_config({"stats.enabled": False}), self.assertLogs("cogs.stats", level="INFO"):
            await cog.on_ready()
        self.assertEqual(self.execute("SELECT * FROM voice_sessions"), [])

    async def test_snapshot(self):
        cog = _cog()
        await cog._take_snapshot(_guild())
        row = self.execute("SELECT total_members, online_members, bot_count FROM member_snapshots")[0]
        self.assertEqual(tuple(row), (22, 2, 1))
        with override_config({"stats.enabled": False}):
            await cog._take_snapshot(_guild())
        self.assertEqual(len(self.execute("SELECT * FROM member_snapshots")), 1)
        with self.assertLogs("cogs.stats", level="ERROR"):
            await cog._take_snapshot(SimpleNamespace(id=G, member_count=None, members=None))

    async def test_rollup_catches_up_missed_days(self):
        database.bulk_log_message_events([(G, GENERAL, ALICE, "2000-01-01T00:00:00", 1)])
        with database.get_conn() as conn:
            conn.execute("INSERT INTO scheduler_state (key, last_run) VALUES (?, ?)",
                         (f"stats_rollup_{G}", (datetime.datetime.now(datetime.timezone.utc)
                                                - datetime.timedelta(days=200)).strftime("%Y-%m-%dT%H:%M:%S")))
        cog = _cog()
        with patch("cogs.stats.database.rollup_user_activity") as rollup, self.assertLogs("cogs.stats", level="INFO"):
            await cog._run_rollup(SimpleNamespace(id=G, name="g"))
        self.assertEqual(rollup.call_count, 90)  # capped at 90 days back
        self.assertEqual(self.execute("SELECT * FROM message_events"), [])  # pruned

    async def test_rollup_first_run_and_failure(self):
        cog = _cog()
        with self.assertLogs("cogs.stats", level="INFO"):
            await cog._run_rollup(SimpleNamespace(id=G, name="g"))
        with patch("cogs.stats.database.get_last_run", side_effect=RuntimeError), \
                self.assertLogs("cogs.stats", level="ERROR"):
            await cog._run_rollup(SimpleNamespace(id=G, name="g"))


class ListenerTests(AsyncTempDBTestCase):
    def _message(self, **kw):
        base = dict(guild=SimpleNamespace(id=G), author=SimpleNamespace(id=ALICE, bot=False),
                    channel=SimpleNamespace(id=GENERAL), content="three word message")
        base.update(kw)
        return SimpleNamespace(**base)

    async def test_on_message_gates_and_direct_write(self):
        cog = _cog()
        cog._scanning = True
        await cog.on_message(self._message())
        cog._scanning = False
        with override_config({"stats.enabled": False}):
            await cog.on_message(self._message())
        await cog.on_message(self._message(guild=None))
        await cog.on_message(self._message(author=SimpleNamespace(id=1, bot=True)))
        with override_config({"stats.excluded_channels": [GENERAL], "stats.excluded_users": [BOB]}):
            await cog.on_message(self._message())
            await cog.on_message(self._message(channel=SimpleNamespace(id=RANDOM), author=SimpleNamespace(id=BOB, bot=False)))
        self.assertEqual(self.execute("SELECT * FROM message_events"), [])
        await cog.on_message(self._message(content=None))
        await cog.on_message(self._message())
        self.assertEqual(sorted(r[0] for r in self.execute("SELECT word_count FROM message_events")), [0, 3])

    async def test_on_message_buffered_and_failure(self):
        cog = _cog()
        cog._events_buffer = MagicMock()
        await cog.on_message(self._message())
        self.assertEqual(cog._events_buffer.enqueue.call_args.args[0][4], 3)
        cog._events_buffer.enqueue.side_effect = RuntimeError
        with self.assertLogs("cogs.stats", level="ERROR"):
            await cog.on_message(self._message())

    async def test_voice_state_transitions(self):
        cog = _cog()
        member = _member(ALICE)
        vc1, vc2 = SimpleNamespace(id=1), SimpleNamespace(id=2)
        none = SimpleNamespace(channel=None)
        await cog.on_voice_state_update(member, none, SimpleNamespace(channel=vc1))
        await cog.on_voice_state_update(member, SimpleNamespace(channel=vc1), SimpleNamespace(channel=vc2))
        await cog.on_voice_state_update(member, SimpleNamespace(channel=vc2), SimpleNamespace(channel=vc2))  # mute etc.
        await cog.on_voice_state_update(member, SimpleNamespace(channel=vc2), none)
        rows = self.execute("SELECT channel_id, left_at FROM voice_sessions ORDER BY id")
        self.assertEqual([r[0] for r in rows], [1, 2])
        self.assertTrue(all(r[1] for r in rows))
        await cog.on_voice_state_update(_member(5, bot=True), none, SimpleNamespace(channel=vc1))
        with override_config({"stats.enabled": False}):
            await cog.on_voice_state_update(member, none, SimpleNamespace(channel=vc1))
        self.assertEqual(len(self.execute("SELECT * FROM voice_sessions")), 2)
        with patch("cogs.stats.database.run", side_effect=RuntimeError), self.assertLogs("cogs.stats", level="ERROR"):
            await cog.on_voice_state_update(member, none, SimpleNamespace(channel=vc1))

    async def test_member_events(self):
        cog = _cog()
        m = _member(ALICE)
        guild, user = SimpleNamespace(id=G), SimpleNamespace(id=BOB)
        await cog.on_member_join(m)
        await cog.on_member_remove(m)
        with self.assertLogs("cogs.stats", level="INFO"):
            await cog.on_member_ban(guild, user)
            await cog.on_member_unban(guild, user)
        types = [r[0] for r in self.execute("SELECT event_type FROM member_events ORDER BY id")]
        self.assertEqual(types, ["join", "leave", "ban", "unban"])
        with patch("cogs.stats.database.log_member_event", side_effect=RuntimeError), \
                self.assertLogs("cogs.stats", level="ERROR") as cm:
            await cog.on_member_join(m)
            await cog.on_member_remove(m)
            await cog.on_member_ban(guild, user)
            await cog.on_member_unban(guild, user)
        self.assertEqual(len(cm.output), 4)

    async def test_resolve_message_author(self):
        cog = _cog()
        payload = SimpleNamespace(message_author_id=9, message_id=1, channel_id=2)
        self.assertEqual(await cog._resolve_message_author(payload), 9)
        payload.message_author_id = None
        cog.bot.cached_messages = [SimpleNamespace(id=1, author=SimpleNamespace(id=8))]
        self.assertEqual(await cog._resolve_message_author(payload), 8)
        cog.bot.cached_messages = []
        channel = SimpleNamespace(fetch_message=AsyncMock(return_value=SimpleNamespace(author=SimpleNamespace(id=7))))
        cog.bot.get_channel.return_value = channel
        self.assertEqual(await cog._resolve_message_author(payload), 7)
        for err in (http_error(discord.NotFound, 404), http_error(discord.Forbidden, 403)):
            channel.fetch_message.side_effect = err
            self.assertIsNone(await cog._resolve_message_author(payload))
        channel.fetch_message.side_effect = RuntimeError
        with self.assertLogs("cogs.stats", level="WARNING"):
            self.assertIsNone(await cog._resolve_message_author(payload))
        cog.bot.get_channel.return_value = None
        self.assertIsNone(await cog._resolve_message_author(payload))

    async def test_reaction_listeners(self):
        cog = _cog()
        payload = SimpleNamespace(guild_id=G, user_id=BOB, message_id=1, channel_id=2, message_author_id=ALICE,
                                  member=SimpleNamespace(bot=False))
        await cog.on_raw_reaction_add(payload)
        await cog.on_raw_reaction_add(payload)
        await cog.on_raw_reaction_remove(payload)
        row = self.execute("SELECT reactions_given FROM user_activity_daily WHERE user_id = ?", (BOB,))[0]
        self.assertEqual(row[0], 1)
        with override_config({"stats.track_reactions": False}):
            await cog.on_raw_reaction_add(payload)
            await cog.on_raw_reaction_remove(payload)
        await cog.on_raw_reaction_add(SimpleNamespace(guild_id=None))
        await cog.on_raw_reaction_remove(SimpleNamespace(guild_id=None))
        payload.member = SimpleNamespace(bot=True)
        await cog.on_raw_reaction_add(payload)
        self.assertEqual(self.execute("SELECT reactions_given FROM user_activity_daily WHERE user_id = ?",
                                      (BOB,))[0][0], 1)
        with patch("cogs.stats.database.run", side_effect=RuntimeError), \
                self.assertLogs("cogs.stats", level="ERROR"):
            payload.member = None
            await cog.on_raw_reaction_add(payload)
            await cog.on_raw_reaction_remove(payload)


@CHART
class EmptyDashboardTests(AsyncTempDBTestCase):
    async def test_commands_report_no_data(self):
        cog = _cog()
        guild = _guild(icon=None)
        member = _member(ALICE, "Alice")
        channel = SimpleNamespace(id=GENERAL, name="general", mention="#general")
        calls = [
            (cog.stats_cmd, ()), (cog.userstats_cmd, (member,)), (cog.channelstats_cmd, (channel,)),
            (cog.voicestats_cmd, ()), (cog.growth_cmd, ()), (cog.peakhours_cmd, ()), (cog.insights_cmd, ()),
            (cog.leaderboard_cmd, (7, "messages")), (cog.activity_cmd, (member, _member(BOB, "Bob"))),
        ]
        for cmd, args in calls:
            with self.subTest(cmd=cmd.name):
                ctx = _ctx(guild)
                await cmd.callback(cog, ctx, *args)
                ctx.send.assert_awaited()

    async def test_serverpulse_on_empty_guild(self):
        cog = _cog()
        cog.bot.intents.presences = False
        ctx = _ctx(_guild(icon=None, member_count=0, voice_channels=[]))
        await cog.serverpulse_cmd.callback(cog, ctx)
        fields = {f.name: f.value for f in _sent_embeds(ctx)[0].fields}
        self.assertIn("N/A (presence tracking off)", fields["\U0001f525 Right Now"])


@CHART
class SeededDashboardTests(AsyncTempDBTestCase):
    def setUp(self):
        super().setUp()
        seed_guild()
        self.cog = _cog()

    async def _run(self, cmd, *args, guild=None):
        ctx = _ctx(guild)
        await cmd.callback(self.cog, ctx, *args)
        return ctx, _sent_embeds(ctx)

    async def test_stats_dashboard(self):
        _, embeds = await self._run(self.cog.stats_cmd, 30)
        self.assertEqual(len(embeds), 5)
        self.assertIn("**14 messages**", embeds[0].description)
        self.assertIn("Alice", embeds[1].description)
        self.assertIn("#general", embeds[2].description)
        self.assertEqual(embeds[3].image.url, "https://chart.png")
        bare = _guild(icon=None, get_member=lambda _: None, get_channel=lambda _: None)
        _, embeds = await self._run(self.cog.stats_cmd, 1, guild=bare)
        self.assertTrue(embeds)

    async def test_user_and_channel_stats(self):
        _, embeds = await self._run(self.cog.userstats_cmd, _member(ALICE, "Alice"), 30)
        self.assertTrue(embeds)
        self.assertTrue(any("Alice" in (e.title or "") for e in embeds))
        _, embeds = await self._run(self.cog.userstats_cmd, _member(BOB, "Bob"), 30,
                                    guild=_guild(get_channel=lambda _: None))
        self.assertTrue(embeds)
        channel = SimpleNamespace(id=GENERAL, name="general", mention="#general")
        _, embeds = await self._run(self.cog.channelstats_cmd, channel, 30)
        self.assertTrue(any("general" in (e.title or "") for e in embeds))
        _, embeds = await self._run(self.cog.channelstats_cmd, channel, 30, guild=_guild(get_member=lambda _: None))
        self.assertTrue(embeds)

    async def test_voice_growth_peak(self):
        for cmd in (self.cog.voicestats_cmd, self.cog.growth_cmd, self.cog.peakhours_cmd):
            with self.subTest(cmd=cmd.name):
                _, embeds = await self._run(cmd, 30)
                self.assertTrue(embeds)
                _, embeds = await self._run(cmd, 30, guild=_guild(get_member=lambda _: None,
                                                                  get_channel=lambda _: None, icon=None))
                self.assertTrue(embeds)

    async def test_serverpulse(self):
        _, embeds = await self._run(self.cog.serverpulse_cmd)
        self.assertEqual(embeds[0].title, "\U0001f493 Server Pulse")
        self.assertEqual(embeds[0].thumbnail.url, "https://icon")

    async def test_leaderboard(self):
        ctx, _ = await self._run(self.cog.leaderboard_cmd, 7, "bogus")
        self.assertIn("Invalid category", ctx.send.await_args.args[0])
        for cat in ("messages", "voice", "engagement", "SOCIAL"):
            with self.subTest(cat=cat):
                _, embeds = await self._run(self.cog.leaderboard_cmd, 30, cat,
                                            guild=_guild(get_member=lambda uid: None if uid == BOB else _member(uid, "A")))
                self.assertIn("Leaderboard", embeds[0].title)

    async def test_activity_comparison(self):
        _, embeds = await self._run(self.cog.activity_cmd, _member(ALICE, "Alice"), _member(BOB, "Bob"), 30)
        self.assertEqual(len(embeds), 2)
        self.assertIn("Alice vs Bob", embeds[0].title)
        self.assertIn("#general", embeds[0].description)
        _, embeds = await self._run(self.cog.activity_cmd, _member(BOB, "Bob"), _member(CAROL, "Carol"), 30,
                                    guild=_guild(get_channel=lambda _: None))
        self.assertIn("N/A", embeds[0].description)

    async def test_insights(self):
        ctx, embeds = None, None
        with patch("utils.gemini.get_client", return_value=None):
            _, embeds = await self._run(self.cog.insights_cmd, 30)
        self.assertIn("not configured", embeds[0].description)

        gen = AsyncMock(return_value=SimpleNamespace(text="Great server."))
        client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=gen)))
        with patch("utils.gemini.get_client", return_value=client), self.assertLogs("cogs.stats", level="INFO"):
            ctx, embeds = await self._run(self.cog.insights_cmd, 30, guild=_guild(get_channel=lambda _: None))
        ctx.defer.assert_awaited_once()
        self.assertEqual(embeds[0].description, "Great server.")
        self.assertIn('"total_messages": 14', gen.await_args.kwargs["contents"])

        gen.side_effect = RuntimeError("quota")
        with patch("utils.gemini.get_client", return_value=client), self.assertLogs("cogs.stats", level="ERROR"):
            _, embeds = await self._run(self.cog.insights_cmd, 30)
        self.assertIn("Gemini API error", embeds[0].description)


class MaintenanceTests(AsyncTempDBTestCase):
    def _dupes(self):
        ts = "2026-01-01T00:00:00"
        database.bulk_log_message_events([(G, GENERAL, ALICE, ts, 1)] * 3)
        database.bulk_log_member_events([(G, ALICE, "join", ts)] * 2)
        with database.get_conn() as conn:
            for _ in range(2):
                conn.execute("INSERT INTO voice_sessions (guild_id, channel_id, user_id, joined_at) VALUES (?, ?, ?, ?)",
                             (G, VOICE, ALICE, ts))

    async def test_dbcheck_and_dbclean(self):
        cog = _cog()
        ctx = _ctx()
        await cog.dbcheck_cmd.callback(cog, ctx)
        self.assertEqual(_sent_embeds(ctx)[0].footer.text, "No duplicates found — all tables clean")

        self._dupes()
        ctx = _ctx()
        await cog.dbcheck_cmd.callback(cog, ctx)
        embed = _sent_embeds(ctx)[0]
        self.assertIn("message_events: 3 rows (2 dupes)", embed.description)
        self.assertIn("#general: 3", embed.description)
        self.assertIn("4 total duplicate rows", embed.footer.text)

        ctx = _ctx()
        await cog.dbclean_cmd.callback(cog, ctx)
        embed = _sent_embeds(ctx)[0]
        self.assertIn("Removed **4** duplicate rows", embed.description)
        ctx = _ctx()
        await cog.dbclean_cmd.callback(cog, ctx)
        self.assertEqual(_sent_embeds(ctx)[0].title, "Database Clean")

    async def test_dbcheck_paginates_long_channel_lists(self):
        database.bulk_log_message_events([(G, 10_000 + i, ALICE, "2026-01-01T00:00:00", 1) for i in range(400)])
        ctx = _ctx(_guild(get_channel=lambda _: None))
        await _cog().dbcheck_cmd.callback(_cog(), ctx)
        embeds = _sent_embeds(ctx)
        self.assertGreater(len(embeds), 2)
        self.assertTrue(embeds[-1].footer.text)


class ScanTests(AsyncTempDBTestCase):
    def _channel(self, cid, messages=(), readable=True, error=None):
        def history(limit, after, oldest_first):
            if error:
                raise error
            return aiter(messages)
        perms = SimpleNamespace(read_message_history=readable)
        return SimpleNamespace(id=cid, name=f"c{cid}", history=history, permissions_for=lambda me: perms)

    def _msg(self, author_id, content="hi there", bot=False, reactions=()):
        return SimpleNamespace(author=SimpleNamespace(id=author_id, bot=bot), content=content,
                               created_at=datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1),
                               reactions=[SimpleNamespace(count=c) for c in reactions])

    async def test_scan_backfills_and_reports(self):
        msgs = [self._msg(ALICE, reactions=(2, 1))] + [self._msg(ALICE) for _ in range(500)] + \
            [self._msg(BOB, bot=True), self._msg(99), self._msg(ALICE, content=None)]
        channels = [self._channel(i) for i in range(1, 5)]
        channels[0] = self._channel(1, msgs)
        channels += [self._channel(6, error=http_error(discord.Forbidden, 403)),
                     self._channel(7, error=RuntimeError("boom")), self._channel(8), self._channel(9, readable=False),
                     self._channel(5)]
        now = datetime.datetime.now(datetime.timezone.utc)
        members = [_member(ALICE, joined_at=now - datetime.timedelta(days=1)),
                   _member(BOB, joined_at=now - datetime.timedelta(days=400)), _member(CAROL)]
        progress = SimpleNamespace(edit=AsyncMock(side_effect=[http_error(), None, None, http_error(), None]))
        guild = _guild(text_channels=channels[:4], voice_channels=channels[4:7], stage_channels=channels[7:],
                       members=members, me=object())
        ctx = _ctx(guild)
        ctx.send.return_value = progress
        cog = _cog()
        with override_config({"stats.excluded_channels": [5], "stats.excluded_users": [99]}), \
                self.assertLogs("cogs.stats", level="INFO"):
            await cog.scan_cmd.callback(cog, ctx, 7)
        self.assertFalse(cog._scanning)
        result = progress.edit.await_args.kwargs["embed"]
        fields = {f.name: f.value for f in result.fields}
        self.assertEqual(fields["\U0001f4ac Messages Logged"], "502")
        self.assertEqual(fields["\U0001f504 Reactions Found"], "3")
        self.assertEqual(fields["\U0001f465 Member Joins Logged"], "1")
        self.assertEqual(fields["⏭️ Channels Skipped"], "3")
        self.assertEqual(len(self.execute("SELECT * FROM message_events")), 502)

    async def test_scan_already_running(self):
        cog = _cog()
        cog._scanning = True
        ctx = _ctx()
        await cog.scan_cmd.callback(cog, ctx, 1000)
        self.assertEqual(_sent_embeds(ctx)[0].title, "\U0001f50d Scan In Progress")


if __name__ == "__main__":
    unittest.main()

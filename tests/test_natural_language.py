"""Natural-language executor (cogs/natural_language.py): resolvers, retry helpers, the !ask flow and every action."""
import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from cogs import natural_language as nl
from cogs.natural_language import ConfirmView, NaturalLanguage

from tests.fakes import aiter, http_error, override_config

NOW = datetime.datetime.now(datetime.timezone.utc)


def _named(spec, name, id_, **attrs):
    obj = MagicMock(spec=spec)
    obj.name = name
    obj.id = id_
    for k, v in attrs.items():
        setattr(obj, k, v)
    return obj


def _history(messages):
    return lambda **kw: aiter(messages)


def _text(name, id_, messages=(), category=None):
    ch = _named(discord.TextChannel, name, id_, mention=f"<#{id_}>", position=3, category=category, topic=None,
                slowmode_delay=0, type=discord.ChannelType.text, created_at=NOW - datetime.timedelta(days=5))
    ch.history = _history(messages)
    ch.is_nsfw.return_value = False
    ch.clone.return_value = _named(discord.TextChannel, name, id_ + 1000)
    ch.create_invite.return_value = SimpleNamespace(url="https://discord.gg/x")
    return ch


def _role(name, id_, position=1, default=False, members=()):
    role = _named(discord.Role, name, id_, position=position, members=list(members),
                  permissions=discord.Permissions(kick_members=True), color=discord.Color.red(),
                  mentionable=False, hoist=True)
    role.is_default.return_value = default
    return role


def _member(name, id_, roles, display=None, bot=False, voice=True, admin=False, joined_days=2):
    m = _named(discord.Member, name, id_, display_name=display or name.title(), bot=bot, roles=roles,
               voice=SimpleNamespace(channel=SimpleNamespace(name="Lounge")) if voice else None,
               joined_at=NOW - datetime.timedelta(days=joined_days), created_at=NOW - datetime.timedelta(days=3),
               guild_permissions=discord.Permissions(administrator=admin), mention=f"<@{id_}>")
    m.is_timed_out.return_value = False
    return m


class _Emoji:
    name = "alice"

    def __str__(self):
        return "<:alice:1>"


def _world():
    everyone = _role("@everyone", 1, position=0, default=True)
    mods = _role("Moderators", 2, position=5)
    category = _named(discord.CategoryChannel, "Projects", 30)
    old_msg = SimpleNamespace(created_at=NOW - datetime.timedelta(days=40))
    recent = MagicMock()
    recent.created_at = NOW
    recent.add_reaction, recent.pin = AsyncMock(), AsyncMock()
    general = _text("general", 10, messages=[recent], category=category)
    stale = _text("old-stuff", 11, messages=[old_msg])
    empty = _text("empty", 12)
    category.channels = [stale, empty]
    voice = _named(discord.VoiceChannel, "Lounge", 20, members=[], category=None, type=discord.ChannelType.voice,
                   created_at=NOW - datetime.timedelta(days=1))
    alice = _member("alice", 100, [everyone, mods], display="Alice", admin=True)
    bob = _member("bob", 101, [everyone], display="Bobby", voice=False)
    bot = _member("helper", 102, [everyone], bot=True)
    mods.members = [alice, bot]
    voice.members = [alice]
    texts, voices = [general, stale, empty], [voice]
    by_id = {c.id: c for c in texts + voices + [category]}
    guild = MagicMock()
    guild.configure_mock(name="Guild", id=1, text_channels=texts, voice_channels=voices, categories=[category],
                         channels=texts + voices + [category], roles=[everyone, mods], members=[alice, bob, bot],
                         default_role=everyone, created_at=NOW - datetime.timedelta(days=100), owner="owner",
                         premium_tier=1, premium_subscription_count=2, verification_level=discord.VerificationLevel.low,
                         emojis=[])
    guild.get_channel.side_effect = by_id.get
    guild.get_role.side_effect = {1: everyone, 2: mods}.get
    guild.get_member.side_effect = {100: alice, 101: bob, 102: bot}.get
    guild.by_category.return_value = [(None, [general]), (category, [stale, voice])]
    bans = [SimpleNamespace(user=SimpleNamespace(id=900, name="Spammer"), reason=None),
            SimpleNamespace(user=SimpleNamespace(id=901, name="troll"), reason="trolling")]
    guild.bans = lambda: aiter(bans)
    for meth in ("prune_members", "create_category", "create_text_channel", "create_voice_channel", "create_role",
                 "invites", "unban", "create_custom_emoji"):
        setattr(guild, meth, AsyncMock())
    guild.prune_members.return_value = 4
    guild.create_category.return_value = SimpleNamespace(name="New Cat", id=31)
    guild.create_text_channel.return_value = SimpleNamespace(mention="<#40>", name="made")
    guild.create_voice_channel.return_value = SimpleNamespace(name="made-vc")
    guild.create_role.return_value = SimpleNamespace(name="Fresh")
    invite = SimpleNamespace(url="https://discord.gg/i", inviter="alice", uses=2, delete=AsyncMock())
    guild.invites.return_value = [invite]
    guild.create_custom_emoji.return_value = _Emoji()
    return SimpleNamespace(guild=guild, everyone=everyone, mods=mods, category=category, general=general,
                           stale=stale, empty=empty, voice=voice, alice=alice, bob=bob, bot=bot, invite=invite)


def _ctx(world):
    return SimpleNamespace(guild=world.guild, author=SimpleNamespace(id=7, mention="<@7>", display_name="Admin"),
                           send=AsyncMock())


class ApiRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_retries_rate_limits_and_server_errors(self):
        limited = http_error(status=429)
        limited.retry_after = 0.25
        factory = AsyncMock(side_effect=[limited, http_error(status=502), "ok"])
        with patch("cogs.natural_language.asyncio.sleep", new=AsyncMock()) as sleep, \
                self.assertLogs("cogs.natural_language", level="WARNING"):
            self.assertEqual(await nl._api(factory), "ok")
        self.assertEqual([c.args[0] for c in sleep.await_args_list], [0.25, 2])

    async def test_gives_up(self):
        with patch("cogs.natural_language.asyncio.sleep", new=AsyncMock()), \
                self.assertLogs("cogs.natural_language", level="WARNING"):
            with self.assertRaises(discord.HTTPException):
                await nl._api(AsyncMock(side_effect=http_error(status=500)), retries=2)
        with self.assertRaises(discord.HTTPException):
            await nl._api(AsyncMock(side_effect=http_error(status=403)))


class PurgeRecentTests(unittest.IsolatedAsyncioTestCase):
    def _msgs(self, n, old=False, author=1):
        out = []
        for _ in range(n):
            m = MagicMock()
            m.created_at = NOW - datetime.timedelta(days=30 if old else 0)
            m.author.id = author
            m.delete = AsyncMock()
            out.append(m)
        return out

    def _channel(self, pages, errors=()):
        calls = {"n": 0}
        errors = list(errors)

        def history(limit, before, oldest_first):
            if errors:
                raise errors.pop(0)
            page = pages[calls["n"]] if calls["n"] < len(pages) else []
            calls["n"] += 1
            return aiter(page[:limit])

        ch = SimpleNamespace(name="c", history=history, delete_messages=AsyncMock())
        return ch

    async def test_deletes_recent_skips_old_and_filters(self):
        page1 = self._msgs(60, author=1) + self._msgs(40, author=2)
        page2 = self._msgs(50, author=1) + self._msgs(5, old=True)
        ch = self._channel([page1, page2], errors=[http_error(status=503)])
        with patch("cogs.natural_language.asyncio.sleep", new=AsyncMock()), \
                self.assertLogs("cogs.natural_language", level="WARNING"):
            deleted, skipped = await nl._purge_recent(ch, check=lambda m: m.author.id == 1 or m.created_at < NOW)
        self.assertEqual((deleted, skipped), (110, 5))
        self.assertEqual(ch.delete_messages.await_count, 2)

    async def test_single_message_and_limit(self):
        msgs = self._msgs(3)
        ch = self._channel([msgs])
        with patch("cogs.natural_language.asyncio.sleep", new=AsyncMock()):
            self.assertEqual(await nl._purge_recent(ch, limit=1), (1, 0))
        msgs[0].delete.assert_awaited_once()

    async def test_history_errors_propagate(self):
        ch = self._channel([], errors=[http_error(status=403)])
        with self.assertRaises(discord.HTTPException):
            await nl._purge_recent(ch)


class ResolverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.w = _world()
        self.g = self.w.guild

    def test_text_channel(self):
        r = nl.resolve_text_channel
        self.assertIs(r(self.g, "<#10>"), self.w.general)
        self.assertIs(r(self.g, "11"), self.w.stale)
        self.assertIs(r(self.g, "#general"), self.w.general)
        self.assertIs(r(self.g, "GENERAL"), self.w.general)
        self.assertIs(r(self.g, "stuff"), self.w.stale)
        self.assertIsNone(r(self.g, "nope"))

    def test_role(self):
        r = nl.resolve_role
        self.assertIs(r(self.g, "<@&2>"), self.w.mods)
        self.assertIs(r(self.g, "2"), self.w.mods)
        self.assertIs(r(self.g, "Moderators"), self.w.mods)
        self.assertIs(r(self.g, "moderators"), self.w.mods)
        self.assertIs(r(self.g, "mod"), self.w.mods)
        self.assertIsNone(r(self.g, "zzz"))

    def test_category(self):
        r = nl.resolve_category
        self.assertIs(r(self.g, "30"), self.w.category)
        self.assertIsNone(r(self.g, "10"))  # a text channel, not a category
        self.assertIs(r(self.g, "Projects"), self.w.category)
        self.assertIs(r(self.g, "projects"), self.w.category)
        self.assertIs(r(self.g, "proj"), self.w.category)
        self.assertIsNone(r(self.g, "zzz"))

    def test_member(self):
        r = nl.resolve_member
        self.assertIs(r(self.g, "<@!100>"), self.w.alice)
        self.assertIs(r(self.g, "101"), self.w.bob)
        self.assertIs(r(self.g, "Bobby"), self.w.bob)
        self.assertIs(r(self.g, "ALICE"), self.w.alice)
        self.assertIs(r(self.g, "obb"), self.w.bob)
        self.assertIsNone(r(self.g, "zzz"))

    def test_voice_and_any_channel(self):
        rv, ra = nl.resolve_voice_channel, nl.resolve_any_channel
        self.assertIs(rv(self.g, "<#20>"), self.w.voice)
        self.assertIs(rv(self.g, "20"), self.w.voice)
        self.assertIs(rv(self.g, "Lounge"), self.w.voice)
        self.assertIs(rv(self.g, "lounge"), self.w.voice)
        self.assertIs(rv(self.g, "lou"), self.w.voice)
        self.assertIsNone(rv(self.g, "zzz"))
        self.assertIs(ra(self.g, "<#30>"), self.w.category)
        self.assertIs(ra(self.g, "20"), self.w.voice)
        self.assertIs(ra(self.g, "Lounge"), self.w.voice)
        self.assertIs(ra(self.g, "PROJECTS"), self.w.category)
        self.assertIs(ra(self.g, "emp"), self.w.empty)
        self.assertIsNone(ra(self.g, "zzz"))

    async def test_ban(self):
        r = nl.resolve_ban
        self.assertEqual((await r(self.g, "<@900>")).user.id, 900)
        self.assertEqual((await r(self.g, "Spammer")).user.id, 900)
        self.assertEqual((await r(self.g, "TROLL")).user.id, 901)
        self.assertEqual((await r(self.g, "spam")).user.id, 900)
        self.assertIsNone(await r(self.g, "nobody"))

    def test_not_found_messages(self):
        self.assertIn("Sample members: Alice, Bobby", nl._member_not_found(self.g, "x"))
        self.assertIn("Available: Moderators", nl._role_not_found(self.g, "x"))
        self.assertIn("#general", nl._channel_not_found(self.g, "x"))
        self.assertIn("Projects", nl._category_not_found(self.g, "x"))


class ConfirmViewTests(unittest.IsolatedAsyncioTestCase):
    async def test_buttons_and_author_check(self):
        view = ConfirmView(author_id=7, is_destructive=True)
        confirm, cancel = view.children
        self.assertEqual(confirm.style, discord.ButtonStyle.danger)
        other = SimpleNamespace(user=SimpleNamespace(id=8), response=SimpleNamespace(send_message=AsyncMock()))
        self.assertFalse(await view.interaction_check(other))
        other.response.send_message.assert_awaited_once()
        me = SimpleNamespace(user=SimpleNamespace(id=7), response=SimpleNamespace(defer=AsyncMock()))
        self.assertTrue(await view.interaction_check(me))
        await view._on_confirm(me)
        self.assertTrue(view.result)
        view = ConfirmView(author_id=7, is_destructive=False)
        self.assertEqual(view.children[0].style, discord.ButtonStyle.success)
        await view._on_cancel(me)
        self.assertFalse(view.result)


class AskFlowTests(unittest.IsolatedAsyncioTestCase):
    def _ctx(self):
        status = SimpleNamespace(edit=AsyncMock())
        ctx = SimpleNamespace(guild=SimpleNamespace(name="g", id=1), author=SimpleNamespace(id=7, mention="<@7>"),
                              send=AsyncMock(return_value=status))
        return ctx, status

    def _plan(self, *steps, destructive=False):
        return {"steps": list(steps), "overall_summary": "do things", "is_destructive": destructive}

    async def _ask(self, plan, result=None, execute=None):
        cog = NaturalLanguage(bot=None)
        cog._execute = execute or AsyncMock(return_value="done")
        ctx, status = self._ctx()

        async def wait(view):
            view.result = result

        with patch("cogs.natural_language.build_plan", new=AsyncMock(return_value=plan)), \
                patch.object(ConfirmView, "wait", new=wait), \
                self.assertLogs("cogs.natural_language", level="INFO"):
            await cog.ask.callback(cog, ctx, query="please")
        return cog, ctx, status

    async def test_gemini_error_and_unknown(self):
        _, ctx, status = await self._ask(None)
        self.assertEqual(status.edit.await_args.kwargs["embed"].title, "⚠️ Gemini error")
        _, _, status = await self._ask(self._plan({"action": "unknown"}))
        self.assertEqual(status.edit.await_args.kwargs["embed"].title, "❓ No matching action")
        _, _, status = await self._ask(self._plan())
        self.assertEqual(status.edit.await_args.kwargs["embed"].title, "❓ No matching action")

    async def test_confirmed_plan_runs_every_step_and_reports_errors(self):
        steps = [{"action": f"a{i}", "parameters": {"x": i} if i else {}, "summary": "s", "is_destructive": i == 1}
                 for i in range(4)]
        forbidden = http_error(discord.Forbidden, 403)
        execute = AsyncMock(side_effect=["ok", forbidden, http_error(status=500), ValueError("bad")])
        _, ctx, status = await self._ask(self._plan(*steps, destructive=True), result=True, execute=execute)
        review = status.edit.await_args_list[0].kwargs["embed"]
        self.assertTrue(review.title.startswith("⚠️ Destructive — Review Plan (4 steps)"))
        final = ctx.send.await_args.kwargs["embed"].description
        self.assertIn("**Step 1 (`a0`):** ok", final)
        self.assertIn("lacks permission", final)
        self.assertIn("Discord API error 500", final)
        self.assertIn("ValueError: bad", final)

    async def test_cancel_and_timeout(self):
        step = {"action": "list_roles", "summary": "s"}
        _, ctx, status = await self._ask(self._plan(step), result=False)
        self.assertEqual(ctx.send.await_args.kwargs["embed"].title, "❌ Cancelled")
        self.assertIn("(1 step)", status.edit.await_args_list[0].kwargs["embed"].title)
        _, ctx, _ = await self._ask(self._plan(step), result=None)
        self.assertEqual(ctx.send.await_args.kwargs["embed"].title, "⏰ Timed out")


@patch("cogs.natural_language.asyncio.sleep", new=AsyncMock())
class ExecuteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.w = _world()
        self.bot = MagicMock()
        self.cog = NaturalLanguage(self.bot)

    async def run_action(self, action, **params):
        return await self.cog._execute(_ctx(self.w), action, params)

    async def assertResult(self, needle, action, **params):
        result = await self.run_action(action, **params)
        self.assertIn(needle, result, f"{action} {params}")
        return result

    async def test_not_found_paths(self):
        cases = [
            ("bulk_delete", {"channel_name": "zzz"}), ("bulk_role_add", {"role_name": "zzz"}),
            ("bulk_role_remove", {"role_name": "zzz"}), ("bulk_delete_channels", {"category_name": "zzz"}),
            ("find_members_with_role", {"role_name": "zzz"}), ("kick_member", {"member_name": "zzz"}),
            ("ban_member", {"member_name": "zzz"}), ("set_slowmode", {"channel_name": "zzz"}),
            ("lock_channel", {"channel_name": "zzz"}), ("unlock_channel", {"channel_name": "zzz"}),
            ("rename_channel", {"channel_name": "zzz", "new_name": "x"}), ("set_channel_topic", {"channel_name": "zzz"}),
            ("delete_user_messages", {"member_name": "zzz"}),
            ("delete_user_messages", {"member_name": "alice", "channel_name": "zzz"}),
            ("rename_member", {"member_name": "zzz"}), ("clear_nickname", {"member_name": "zzz"}),
            ("timeout_member", {"member_name": "zzz"}), ("remove_timeout", {"member_name": "zzz"}),
            ("unban_member", {"member_name": "zzz"}), ("member_info", {"member_name": "zzz"}),
            ("move_to_voice", {"member_name": "zzz"}),
            ("move_to_voice", {"member_name": "alice", "voice_channel_name": "zzz"}),
            ("disconnect_from_voice", {"member_name": "zzz"}), ("assign_role", {"member_name": "zzz"}),
            ("assign_role", {"member_name": "alice", "role_name": "zzz"}), ("remove_role", {"member_name": "zzz"}),
            ("remove_role", {"member_name": "alice", "role_name": "zzz"}), ("delete_role", {"role_name": "zzz"}),
            ("rename_role", {"role_name": "zzz", "new_name": "x"}), ("delete_channel", {"channel_name": "zzz"}),
            ("move_channel", {"channel_name": "zzz"}), ("move_channel", {"channel_name": "general", "category_name": "zzz"}),
            ("set_channel_nsfw", {"channel_name": "zzz"}), ("send_message", {"channel_name": "zzz"}),
            ("send_embed", {"channel_name": "zzz"}), ("announce", {"channel_name": "zzz"}),
            ("send_dm", {"member_name": "zzz"}), ("bulk_dm", {"role_name": "zzz"}),
            ("add_reaction", {"channel_name": "zzz"}), ("pin_message", {"channel_name": "zzz"}),
            ("unpin_message", {"channel_name": "zzz"}), ("vc_mute", {"member_name": "zzz"}),
            ("mute_all_voice", {"voice_channel_name": "zzz"}), ("softban_member", {"member_name": "zzz"}),
            ("create_invite", {"channel_name": "zzz"}), ("role_info", {"role_name": "zzz"}),
            ("channel_info", {"channel_name": "zzz"}), ("create_emoji_from_avatar", {"member_name": "zzz"}),
        ]
        with self.assertLogs("cogs.natural_language", level="WARNING"):
            for action, params in cases:
                with self.subTest(action=action, params=params):
                    result = await self.run_action(action, **params)
                    self.assertTrue("not found" in result or "No banned member" in result, result)

    async def test_bulk_delete(self):
        with patch("cogs.natural_language._purge_recent", new=AsyncMock(return_value=(3, 2))), \
                self.assertLogs("cogs.natural_language", level="INFO"):
            await self.assertResult("Deleted 3 messages from `#general` (2 messages older", "bulk_delete",
                                    channel_name="general", count="10")
        with self.assertLogs("cogs.natural_language", level="INFO"):
            await self.assertResult("channel recreated", "bulk_delete", channel_name="general", count="all")
            await self.assertResult("channel recreated", "bulk_delete", channel_name="general", count="lots")
        self.w.general.delete.assert_awaited()
        with override_config({"audit_channel_id": 10}), self.assertLogs("cogs.natural_language", level="WARNING"):
            await self.assertResult("configured audit/log channel", "bulk_delete", channel_name="general", count=1000)

    async def test_bulk_member_and_channel_actions(self):
        with self.assertLogs("cogs.natural_language", level="INFO"):
            await self.assertResult("Pruned 4 inactive members (30+", "prune_members", days=99)
            await self.assertResult("Added `Moderators` to 2 members", "bulk_role_add", role_name="Moderators")
            await self.assertResult("Removed `Moderators` from 1 members", "bulk_role_remove", role_name="Moderators")
            await self.assertResult("Created 2 channels in `Projects`", "bulk_create_channels",
                                    category_name="Projects", channel_names="a, b,")
            await self.assertResult("Created 1 channels in `New Cat`", "bulk_create_channels",
                                    category_name="Brand New", channel_names="a")
            await self.assertResult("Deleted 2 channels from `Projects`", "bulk_delete_channels", category_name="Projects")
        self.assertEqual(await self.run_action("bulk_create_channels", channel_names=" , "), "No channel names provided.")

    async def test_audits(self):
        audit = SimpleNamespace(run_audit=AsyncMock(return_value=[1, 2]), post_audit_results=AsyncMock())
        self.bot.get_cog.return_value = audit
        await self.assertResult("2 findings", "security_audit")
        await self.assertResult("2 recommendations", "server_audit")
        self.bot.get_cog.return_value = None
        with self.assertLogs("cogs.natural_language", level="ERROR"):
            await self.assertResult("not loaded", "security_audit")
            await self.assertResult("not loaded", "server_audit")

    async def test_finders(self):
        def forbidden_history(**kw):
            raise http_error(discord.Forbidden, 403)

        self.w.empty.history = forbidden_history
        result = await self.assertResult("**1 inactive channels**", "find_inactive_channels", days=14)
        self.assertIn("#old-stuff (40d ago)", result)
        self.w.guild.text_channels = [self.w.general]
        await self.assertResult("No channels inactive", "find_inactive_channels")
        self.w.guild.text_channels = [_text(f"c{i}", 500 + i) for i in range(22)]
        await self.assertResult("…and 2 more", "find_inactive_channels")

        await self.assertResult("**1 members with no roles:** Bobby", "find_roleless_members")
        self.w.guild.members = [self.w.alice]
        await self.assertResult("No members without roles", "find_roleless_members")
        self.w.guild.members = [_member(f"m{i}", 200 + i, [self.w.everyone]) for i in range(21)]
        await self.assertResult("(+1 more)", "find_roleless_members")

        await self.assertResult("**1 members with `Moderators`:** Alice", "find_members_with_role", role_name="Moderators")
        self.w.mods.members = [_member(f"m{i}", 300 + i, [self.w.mods]) for i in range(21)]
        await self.assertResult("(+1 more)", "find_members_with_role", role_name="Moderators")
        self.w.mods.members = []
        await self.assertResult("No members have", "find_members_with_role", role_name="Moderators")

    async def test_moderation(self):
        await self.assertResult("Kicked **Alice**", "kick_member", member_name="alice")
        await self.assertResult("Banned **Alice**. Reason: spam", "ban_member", member_name="alice", reason="spam")
        await self.assertResult("Softbanned **Alice**", "softban_member", member_name="alice")
        self.w.guild.unban.assert_awaited()
        await self.assertResult("Unbanned **Spammer**", "unban_member", member_name="Spammer")
        await self.assertResult("timed out for 1 minute", "timeout_member", member_name="alice", duration_minutes=0)
        await self.assertResult("Timeout removed", "remove_timeout", member_name="alice")
        await self.assertResult("⏱️ Timed out 1 roleless", "mass_timeout", duration_minutes=5)
        self.w.bob.timeout.side_effect = http_error(discord.Forbidden, 403)
        await self.assertResult("Timed out 0 roleless", "mass_timeout")

    async def test_channel_settings(self):
        await self.assertResult("set to 30s", "set_slowmode", channel_name="general", seconds=30)
        await self.assertResult("Slowmode disabled", "set_slowmode", channel_name="general", seconds=0)
        await self.assertResult("is now locked", "lock_channel", channel_name="general")
        await self.assertResult("is now unlocked", "unlock_channel", channel_name="general")
        self.assertEqual(await self.run_action("rename_channel", channel_name="general"), "No new name provided.")
        await self.assertResult("Renamed `#general` → `#chat`", "rename_channel", channel_name="general", new_name="chat")
        await self.assertResult("Topic updated", "set_channel_topic", channel_name="general", topic="t")
        await self.assertResult("marked as NSFW", "set_channel_nsfw", channel_name="general")
        await self.assertResult("unmarked as NSFW", "set_channel_nsfw", channel_name="general", enabled="false")
        self.w.empty.edit.side_effect = http_error(discord.Forbidden, 403)
        await self.assertResult("Set slowmode to 10s on 2 channels", "slowmode_all_channels", seconds=10)
        await self.assertResult("Disabled slowmode", "slowmode_all_channels")

    async def test_delete_user_messages(self):
        purge = AsyncMock(side_effect=[(2, 1), http_error(discord.Forbidden, 403), (1, 0)])
        with patch("cogs.natural_language._purge_recent", new=purge), \
                self.assertLogs("cogs.natural_language", level="INFO"):
            await self.assertResult("Deleted **3** messages from **Alice** across all channels (1 messages",
                                    "delete_user_messages", member_name="alice", scan_limit="all")
            purge.side_effect = None
            purge.return_value = (5, 0)
            await self.assertResult("across `#general`.", "delete_user_messages", member_name="alice",
                                    channel_name="#general", scan_limit=5000)
        check = purge.await_args.kwargs["check"]
        self.assertTrue(check(SimpleNamespace(author=SimpleNamespace(id=100))))
        self.assertEqual(purge.await_args.kwargs["limit"], 1000)

    async def test_member_management(self):
        await self.assertResult("Renamed **alice** → **Al**", "rename_member", member_name="alice", nickname="Al")
        await self.assertResult("Cleared nickname", "clear_nickname", member_name="alice")
        info = await self.assertResult("**Alice** (`alice`)", "member_info", member_name="alice")
        self.assertIn("Roles: Moderators", info)
        self.w.bob.joined_at = None
        info = await self.assertResult("Joined server: ?d ago", "member_info", member_name="bob")
        self.assertIn("Roles: None", info)
        await self.assertResult("**1 new members**", "find_new_members", days=7)
        await self.assertResult("No new members", "find_new_members", days=1)
        self.w.guild.members = [_member(f"m{i}", 400 + i, [self.w.everyone]) for i in range(21)]
        await self.assertResult("…and 1 more", "find_new_members")
        await self.assertResult("…and 1 more", "find_new_accounts")
        await self.assertResult("No members with accounts newer", "find_new_accounts", days=1)

    async def test_voice(self):
        await self.assertResult("Moved **Alice** to **Lounge**", "move_to_voice", member_name="alice",
                                voice_channel_name="Lounge")
        await self.assertResult("is not in a voice channel", "move_to_voice", member_name="bob")
        await self.assertResult("Disconnected **Alice**", "disconnect_from_voice", member_name="alice")
        await self.assertResult("is not in a voice channel", "disconnect_from_voice", member_name="bob")
        for action, verb in (("vc_mute", "server-muted"), ("vc_unmute", "unmuted"), ("vc_deafen", "server-deafened"),
                             ("vc_undeafen", "undeafened")):
            await self.assertResult(verb, action, member_name="alice")
        await self.assertResult("is not in a voice channel", "vc_mute", member_name="bob")
        for action, verb in (("mute_all_voice", "Muted"), ("unmute_all_voice", "Unmuted"),
                             ("disconnect_all_voice", "Disconnected")):
            await self.assertResult(f"{verb} 1 member(s)", action, voice_channel_name="Lounge")
        self.w.alice.edit.side_effect = http_error(discord.Forbidden, 403)
        await self.assertResult("Muted 0 member(s)", "mute_all_voice", voice_channel_name="Lounge")
        self.w.voice.members = []
        await self.assertResult("is empty", "mute_all_voice", voice_channel_name="Lounge")

    async def test_roles(self):
        await self.assertResult("Assigned **Moderators** to **Bobby**", "assign_role", member_name="bob",
                                role_name="Moderators")
        await self.assertResult("Removed **Moderators** from **Alice**", "remove_role", member_name="alice",
                                role_name="Moderators")
        await self.assertResult("Created role **Fresh**", "create_role", role_name="Fresh", color="#00ff00")
        await self.assertResult("Created role **Fresh**", "create_role", role_name="Fresh")
        await self.assertResult("Deleted role **Moderators**", "delete_role", role_name="Moderators")
        self.assertEqual(await self.run_action("rename_role", role_name="Moderators"), "No new name provided.")
        await self.assertResult("Renamed role **Moderators** → **Mods**", "rename_role", role_name="Moderators",
                                new_name="Mods")
        await self.assertResult("**Moderators** — 2 member(s)", "list_roles")
        self.w.guild.roles = [self.w.everyone] + [_role(f"r{i}", 50 + i, position=i + 1) for i in range(26)]
        await self.assertResult("…and 1 more", "list_roles")
        self.w.guild.roles = [self.w.everyone]
        self.assertEqual(await self.run_action("list_roles"), "No roles found.")
        info = await self.assertResult("**Moderators**\nID: 2", "role_info", role_name="2")
        self.assertIn("Kick Members", info)

    async def test_channels(self):
        await self.assertResult("Created <#40>", "create_channel", channel_name="made", category_name="Projects")
        await self.assertResult("Created <#40>", "create_channel", channel_name="made")
        await self.assertResult("Created voice channel **made-vc**", "create_voice_channel", channel_name="v",
                                category_name="Projects")
        await self.assertResult("Created voice channel", "create_voice_channel", channel_name="v")
        await self.assertResult("Created category **New Cat**", "create_category", category_name="New Cat")
        await self.assertResult("Deleted channel **#empty**", "delete_channel", channel_name="empty")
        await self.assertResult("Moved **#general** to **Projects**", "move_channel", channel_name="general",
                                category_name="Projects")
        info = await self.assertResult("**#general**", "channel_info", channel_name="general")
        self.assertIn("Category: Projects", info)
        self.assertIn("NSFW: False", info)
        voice = await self.assertResult("Category: None", "channel_info", channel_name="Lounge")
        self.assertNotIn("Slowmode", voice)
        listing = await self.assertResult("**No Category**: #general", "list_channels")
        self.assertIn("🔊Lounge", listing)
        self.w.guild.by_category.return_value = [(None, [_text("x" * 100, 600 + i) for i in range(30)])]
        self.assertTrue((await self.run_action("list_channels")).endswith("…"))

    async def test_server_management(self):
        await self.assertResult("Deleted 1 active invite", "delete_invites")
        self.w.invite.delete.assert_awaited_once()
        await self.assertResult("**2 banned member(s):**", "list_bans")
        info = await self.assertResult("**Guild**", "server_info")
        self.assertIn("Members: 2 humans, 1 bots", info)
        await self.assertResult("https://discord.gg/i — by alice, 2 use(s)", "list_invites")
        self.w.guild.invites.return_value = [self.w.invite] * 21
        await self.assertResult("…and 1 more", "list_invites")
        self.w.guild.invites.return_value = []
        await self.assertResult("No active invites", "list_invites")
        self.w.guild.bans = lambda: aiter([SimpleNamespace(user=SimpleNamespace(name=f"u{i}"), reason=None)
                                          for i in range(21)])
        await self.assertResult("…and 1 more", "list_bans")
        self.w.guild.bans = lambda: aiter([])
        await self.assertResult("No members are currently banned", "list_bans")

    async def test_messaging(self):
        await self.assertResult("Sent message to `#general`", "send_message", channel_name="general", message="hi")
        self.assertEqual(await self.run_action("send_message", channel_name="general"), "No message text provided.")
        await self.assertResult("Sent embed **T**", "send_embed", channel_name="general", title="T", description="D")
        await self.assertResult("with an @everyone ping", "announce", channel_name="general", title="T",
                                ping_everyone="true")
        result = await self.assertResult("Posted announcement", "announce", channel_name="general", title="T")
        self.assertNotIn("@everyone", result)
        await self.assertResult("Sent a DM to **Alice**", "send_dm", member_name="alice", message="hi")
        self.w.alice.send.side_effect = http_error(discord.Forbidden, 403)
        await self.assertResult("DMs disabled", "send_dm", member_name="alice", message="hi")
        await self.assertResult("DMed 0 member(s) with `Moderators` (1 had DMs closed)", "bulk_dm",
                                role_name="Moderators", message="hi")

    async def test_reactions_and_pins(self):
        msg = MagicMock()
        msg.add_reaction, msg.pin, msg.unpin = AsyncMock(), AsyncMock(), AsyncMock()
        self.w.general.fetch_message.return_value = msg
        await self.assertResult("Reacted with 👍", "add_reaction", channel_name="general", emoji="👍", message_id="5")
        await self.assertResult("Reacted with 👍", "add_reaction", channel_name="general", emoji="👍")
        await self.assertResult("has no messages to react to", "add_reaction", channel_name="empty", emoji="👍")
        await self.assertResult("Pinned a message", "pin_message", channel_name="general", message_id=5)
        await self.assertResult("Pinned a message", "pin_message", channel_name="general")
        await self.assertResult("has no messages to pin", "pin_message", channel_name="empty")
        await self.assertResult("A message ID is required", "unpin_message", channel_name="general")
        await self.assertResult("Unpinned a message", "unpin_message", channel_name="general", message_id="5")
        self.w.general.fetch_message.side_effect = http_error(discord.NotFound, 404)
        for action in ("add_reaction", "pin_message", "unpin_message"):
            self.assertEqual(await self.run_action(action, channel_name="general", message_id="5", emoji="x"),
                             "Message not found.")

    async def test_invites_and_inspection(self):
        await self.assertResult("(expires in 2h, 3 use(s))", "create_invite", channel_name="general",
                                max_age_hours=2, max_uses=3)
        await self.assertResult("(never expires, unlimited uses)", "create_invite", channel_name="general",
                                max_age_hours=0)
        self.w.guild.emojis = ["<:a:1>"]
        await self.assertResult("**1 custom emoji(s):**", "list_emojis")
        self.w.guild.emojis = []
        await self.assertResult("no custom emojis", "list_emojis")
        await self.assertResult("**1 member(s) with Administrator:** Alice", "list_admins")
        self.w.guild.members = [_member(f"a{i}", 700 + i, [], admin=True) for i in range(26)]
        await self.assertResult("(+1 more)", "list_admins")
        self.w.guild.members = [self.w.bob]
        await self.assertResult("No members have administrator", "list_admins")

    async def test_emoji_from_avatar(self):
        with patch("cogs.natural_language.avatar_emoji_bytes", new=AsyncMock(return_value=None)):
            await self.assertResult("256 KB", "create_emoji_from_avatar", member_name="alice")
        with patch("cogs.natural_language.avatar_emoji_bytes", new=AsyncMock(return_value=b"png")):
            await self.assertResult("Created <:alice:1> `:alice:`", "create_emoji_from_avatar", member_name="alice")
            self.w.guild.create_custom_emoji.side_effect = http_error(status=400)
            await self.assertResult("Couldn't create emoji", "create_emoji_from_avatar", member_name="alice",
                                    emoji_name="x")

    async def test_unknown_action(self):
        with self.assertLogs("cogs.natural_language", level="WARNING"):
            self.assertEqual(await self.run_action("fly_to_moon"), "Executor for `fly_to_moon` is not implemented.")


if __name__ == "__main__":
    unittest.main()

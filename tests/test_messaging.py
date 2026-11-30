"""Messaging/moderation commands (cogs/messaging.py) against mock channels and members."""
import asyncio
import datetime
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from cogs.messaging import Messaging, _confirm, _guild_ctx

from tests.db_case import AsyncTempDBTestCase


def _http(status=500):
    return discord.HTTPException(MagicMock(status=status, reason="x"), "err")


def _not_found():
    return discord.NotFound(MagicMock(status=404, reason="x"), "gone")


def _forbidden():
    return discord.Forbidden(MagicMock(status=403, reason="x"), "no")


def _channel(**kw):
    ch = MagicMock()
    ch.configure_mock(name=kw.pop("name", "general"), id=9, mention="#general", members=kw.pop("members", []))
    ch.category = kw.pop("category", None)
    for meth in ("send", "edit", "set_permissions"):
        setattr(ch, meth, AsyncMock())
    ch.fetch_message = AsyncMock(return_value=kw.pop("message", _message()))
    ch.create_invite = AsyncMock(return_value=SimpleNamespace(url="https://discord.gg/abc"))
    ch.overwrites_for.return_value = discord.PermissionOverwrite()
    ch.is_nsfw.return_value = kw.pop("nsfw", False)
    return ch


def _message(author_id=1):
    msg = MagicMock()
    msg.author.id = author_id
    for meth in ("add_reaction", "clear_reactions", "pin", "unpin", "edit"):
        setattr(msg, meth, AsyncMock())
    return msg


def _member(voice=True, **kw):
    m = MagicMock()
    m.configure_mock(id=kw.pop("id", 42), name="bob", display_name="Bobby", mention="<@42>", bot=kw.pop("bot", False))
    m.voice = SimpleNamespace(channel=SimpleNamespace(name="Lounge")) if voice else None
    for meth in ("send", "edit", "timeout", "move_to", "kick", "ban", "add_roles", "remove_roles"):
        setattr(m, meth, AsyncMock())
    return m


class _Ctx:
    def __init__(self, confirm_with="✅"):
        self.guild = MagicMock()
        self.guild.configure_mock(name="g", id=1)
        self.guild.unban = AsyncMock()
        self.guild.create_role = AsyncMock(return_value=SimpleNamespace(name="New", id=5, mention="<@&5>"))
        self.author = SimpleNamespace(id=7, display_name="Admin", mention="<@7>")
        self.message = SimpleNamespace(add_reaction=AsyncMock())
        self.prompt = SimpleNamespace(id=555, add_reaction=AsyncMock(), edit=AsyncMock())
        self.progress = SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())
        self.sent = []

        async def wait_for(event, timeout, check):
            if confirm_with is None:
                raise asyncio.TimeoutError
            reaction = SimpleNamespace(emoji=confirm_with, message=SimpleNamespace(id=555))
            assert check(reaction, self.author)
            return reaction, self.author

        self.bot = SimpleNamespace(wait_for=wait_for, user=SimpleNamespace(id=1))

    async def send(self, content=None, **kw):
        self.sent.append(kw.get("embed") if kw.get("embed") is not None else content)
        embed = kw.get("embed")
        return self.prompt if embed is not None and embed.title.startswith("⚠️") else self.progress

    @property
    def last(self):
        return self.sent[-1]

    @property
    def reacted(self):
        return self.message.add_reaction.await_count > 0


class HelperTests(unittest.IsolatedAsyncioTestCase):
    def test_guild_ctx(self):
        ctx = SimpleNamespace(guild=None, author=SimpleNamespace(id=1))
        self.assertIn("guild=DM", _guild_ctx(ctx))

    async def test_confirm_outcomes(self):
        embed = discord.Embed(title="⚠️ Sure?")
        ctx = _Ctx("✅")
        self.assertTrue(await _confirm(ctx, embed))
        ctx = _Ctx("❌")
        self.assertFalse(await _confirm(ctx, embed))
        self.assertEqual(ctx.prompt.edit.await_args.kwargs["embed"].description, "Action cancelled.")
        ctx = _Ctx(None)
        self.assertFalse(await _confirm(ctx, embed))
        self.assertEqual(ctx.prompt.edit.await_args.kwargs["embed"].description, "Timed out.")


@patch("cogs.messaging.asyncio.sleep", new=AsyncMock())
class MessagingCommandTests(AsyncTempDBTestCase):
    def setUp(self):
        super().setUp()
        self.cog = Messaging(bot=SimpleNamespace(user=SimpleNamespace(id=1)))

    async def call(self, name, *args, ctx=None, **kwargs):
        ctx = ctx or _Ctx()
        await getattr(self.cog, name).callback(self.cog, ctx, *args, **kwargs)
        return ctx

    def logged(self):
        return {r["task_type"]: json.loads(r["details"]) for r in self.execute("SELECT * FROM bulk_task_log")}

    async def test_sending_commands(self):
        ch = _channel()
        ctx = await self.call("say", ch, message="hello")
        ch.send.assert_awaited_with("hello")
        self.assertTrue(ctx.reacted)
        await self.call("say_embed", ch, "T", description="D")
        self.assertEqual(ch.send.await_args.kwargs["embed"].title, "T")
        await self.call("announce", ch, True, "News", body="B")
        self.assertEqual(ch.send.await_args.kwargs["content"], "@everyone")
        await self.call("announce", ch, False, "News", body="B")
        self.assertIsNone(ch.send.await_args.kwargs["content"])
        await self.call("timed_message", ch, 1, message="bye")
        self.assertEqual(ch.send.await_args.kwargs["delete_after"], 5)
        logged = self.logged()
        self.assertEqual(set(logged), {"say", "say_embed", "announce", "timed_message"})
        self.assertEqual(logged["timed_message"]["seconds"], 5)

    async def test_dm(self):
        member = _member()
        ctx = await self.call("dm_member", member, message="hi")
        self.assertEqual(ctx.last.title, "✅ DM Sent")
        member.send.side_effect = _forbidden()
        ctx = await self.call("dm_member", member, message="hi")
        self.assertEqual(ctx.last.title, "❌ DM Failed")

    async def test_bulk_dm(self):
        ok, closed, bot = _member(id=1), _member(id=2), _member(id=3, bot=True)
        closed.send.side_effect = _forbidden()
        role = SimpleNamespace(name="vip", id=5, members=[ok, closed, bot])
        ctx = await self.call("bulk_dm", role, message="hi")
        self.assertIn("Sent to **1** members. **1** skipped", ctx.last.description)
        bot.send.assert_not_awaited()
        ctx.progress.delete.assert_awaited_once()

        ctx = await self.call("bulk_dm", SimpleNamespace(name="vip", id=5, members=[bot]), message="hi")
        self.assertEqual(ctx.last.title, "Nothing to do")
        ctx = await self.call("bulk_dm", role, message="hi", ctx=_Ctx("❌"))
        self.assertEqual(ctx.sent[-1].title, "⚠️ Confirm Bulk DM")

    async def test_message_actions_and_not_found(self):
        msg = _message()
        ch = _channel(message=msg)
        for name, meth in (("react", "add_reaction"), ("clear_reactions", "clear_reactions"),
                           ("pin_message", "pin"), ("unpin_message", "unpin")):
            args = (ch, 123, "👍") if name == "react" else (ch, 123)
            ctx = await self.call(name, *args)
            self.assertTrue(ctx.reacted, name)
            getattr(msg, meth).assert_awaited()
            ch.fetch_message.side_effect = _not_found()
            ctx = await self.call(name, *args)
            self.assertEqual(ctx.last.title, "❌ Not Found", name)
            ch.fetch_message.side_effect = None

    async def test_react_http_failure(self):
        msg = _message()
        msg.add_reaction.side_effect = _http()
        ctx = await self.call("react", _channel(message=msg), 1, "bad")
        self.assertEqual(ctx.last.title, "❌ Failed")

    async def test_edit_message(self):
        own, other = _message(author_id=1), _message(author_id=2)
        ctx = await self.call("edit_message", _channel(message=own), 1, new_content="new")
        own.edit.assert_awaited_with(content="new")
        self.assertTrue(ctx.reacted)
        ctx = await self.call("edit_message", _channel(message=other), 1, new_content="new")
        self.assertEqual(ctx.last.title, "❌ Forbidden")
        ch = _channel()
        ch.fetch_message.side_effect = _not_found()
        ctx = await self.call("edit_message", ch, 1, new_content="new")
        self.assertEqual(ctx.last.title, "❌ Not Found")

    async def test_channel_settings(self):
        ch = _channel(category=SimpleNamespace(name="Old"))
        ctx = await self.call("slowmode", ch, 99999)
        ch.edit.assert_awaited_with(slowmode_delay=21600, reason=unittest.mock.ANY)
        ctx = await self.call("slowmode", ch, 0)
        self.assertIn("disabled", ctx.last.description)

        await self.call("lock_channel", ch, reason="raid")
        self.assertFalse(ch.set_permissions.await_args.kwargs["overwrite"].send_messages)
        await self.call("unlock_channel", ch)
        self.assertIsNone(ch.set_permissions.await_args.kwargs["overwrite"].send_messages)

        ctx = await self.call("rename_channel", ch, new_name="chat")
        self.assertIn("**#general** → **#chat**", ctx.last.description)
        ctx = await self.call("set_topic", ch, topic="T")
        self.assertIn("T", ctx.last.description)
        ctx = await self.call("toggle_nsfw", ch)
        self.assertIn("enabled", ctx.last.description)
        ctx = await self.call("toggle_nsfw", _channel(nsfw=True))
        self.assertIn("disabled", ctx.last.description)
        await self.call("move_channel", ch, SimpleNamespace(name="New"))
        await self.call("move_channel", _channel(), SimpleNamespace(name="New"))
        self.assertEqual(self.logged()["move_channel"]["old_category"], "none")

    async def test_member_moderation(self):
        m = _member()
        ctx = await self.call("set_nick", m, nickname="B")
        self.assertIn("**Bobby** → **B**", ctx.last.description)
        await self.call("clear_nick", m)
        m.edit.assert_awaited_with(nick=None, reason=unittest.mock.ANY)
        await self.call("timeout_member", m, 0, reason="r")
        self.assertEqual(m.timeout.await_args.args[0], datetime.timedelta(minutes=1))
        await self.call("untimeout_member", m)
        self.assertIsNone(m.timeout.await_args.args[0])
        ctx = await self.call("kick_member", m, reason="r")
        self.assertEqual(ctx.last.title, "👢 Member Kicked")
        await self.call("softban_member", m, reason="r")
        self.assertEqual(m.ban.await_args.kwargs["delete_message_seconds"], 86400)
        await self.call("add_role", m, SimpleNamespace(name="vip"))
        m.add_roles.assert_awaited()
        await self.call("remove_role", m, SimpleNamespace(name="vip"))
        m.remove_roles.assert_awaited()

    async def test_ban_and_unban(self):
        m = _member()
        ctx = await self.call("ban_member", m, reason="r")
        self.assertEqual(ctx.last.title, "🔨 Member Banned")
        m2 = _member()
        await self.call("ban_member", m2, reason="r", ctx=_Ctx("❌"))
        m2.ban.assert_not_awaited()

        user = SimpleNamespace(id=3, mention="<@3>")
        ctx = await self.call("unban_user", user, reason="r")
        self.assertEqual(ctx.last.title, "✅ Member Unbanned")
        ctx = _Ctx()
        ctx.guild.unban.side_effect = _not_found()
        await self.call("unban_user", user, ctx=ctx)
        self.assertEqual(ctx.last.title, "❌ Not Banned")

    async def test_voice_commands_require_voice(self):
        for name in ("move_member", "vc_mute", "vc_deafen", "vc_disconnect"):
            args = (_member(voice=False), SimpleNamespace(name="AFK")) if name == "move_member" \
                else (_member(voice=False),)
            ctx = await self.call(name, *args)
            self.assertEqual(ctx.last.title, "❌ Not in Voice", name)

    async def test_voice_commands(self):
        m = _member()
        ctx = await self.call("move_member", m, SimpleNamespace(name="AFK"))
        self.assertIn("**Lounge** → **AFK**", ctx.last.description)
        await self.call("vc_mute", m, reason="r")
        m.edit.assert_awaited_with(mute=True, reason=unittest.mock.ANY)
        await self.call("vc_unmute", m)
        await self.call("vc_deafen", m, reason="r")
        m.edit.assert_awaited_with(deafen=True, reason=unittest.mock.ANY)
        await self.call("vc_undeafen", m)
        ctx = await self.call("vc_disconnect", m)
        m.move_to.assert_awaited_with(None, reason=unittest.mock.ANY)
        self.assertIn("removed from **Lounge**", ctx.last.description)

    async def test_info_commands(self):
        role = SimpleNamespace(name="vip", id=5, members=[1, 2], color=discord.Color.red(), mentionable=True,
                               hoist=False, position=3, permissions=discord.Permissions(kick_members=True))
        ctx = await self.call("role_info", role)
        self.assertEqual(ctx.last.fields[-1].value, "kick_members")
        role.permissions = discord.Permissions.none()
        ctx = await self.call("role_info", role)
        self.assertEqual(ctx.last.fields[-1].value, "None")

        now = discord.utils.utcnow()
        member = _member()
        member.roles = [SimpleNamespace(name="@everyone", mention="@everyone"), SimpleNamespace(name="vip", mention="<@&5>")]
        member.configure_mock(joined_at=now, created_at=now, timed_out_until=now + datetime.timedelta(hours=1),
                              color=discord.Color.red())
        ctx = await self.call("user_info", member)
        self.assertEqual(ctx.last.fields[-1].value, "<@&5>")
        self.assertNotEqual(ctx.last.fields[5].value, "No")
        member.configure_mock(joined_at=None, timed_out_until=None)
        member.roles = []
        ctx = await self.call("user_info", member)
        self.assertEqual(ctx.last.fields[3].value, "N/A")
        self.assertEqual(ctx.last.fields[-1].value, "None")

        ctx = _Ctx()
        ctx.guild.configure_mock(icon=SimpleNamespace(url="https://i"), owner=SimpleNamespace(mention="<@1>"),
                                 member_count=3, channels=[1], roles=[1, 2], emojis=[], premium_subscription_count=0,
                                 created_at=now, verification_level=discord.VerificationLevel.low)
        await self.call("server_info", ctx=ctx)
        self.assertEqual(ctx.last.thumbnail.url, "https://i")
        ctx.guild.configure_mock(icon=None, owner=None)
        await self.call("server_info", ctx=ctx)
        self.assertEqual(ctx.last.fields[0].value, "N/A")

    async def test_roles_and_invites(self):
        ctx = await self.call("create_role", "New", "#ff0000")
        self.assertEqual(ctx.guild.create_role.await_args.kwargs["color"], discord.Color(0xFF0000))
        ctx = await self.call("create_role", "New", "notahex")
        self.assertNotIn("color", ctx.guild.create_role.await_args.kwargs)
        ctx = await self.call("create_role", "New")
        role = SimpleNamespace(name="old", delete=AsyncMock())
        ctx = await self.call("delete_role", role)
        role.delete.assert_awaited_once()
        self.assertIn("**old**", ctx.last.description)
        ch = _channel()
        ctx = await self.call("create_invite", ch, -5, -1)
        self.assertEqual(ch.create_invite.await_args.kwargs["max_age"], 0)
        self.assertEqual(ctx.last.description, "https://discord.gg/abc")

    async def test_bulk_voice(self):
        ok, bad = _member(id=1), _member(id=2)
        bad.edit.side_effect = _http()
        bad.move_to.side_effect = _http()
        vc = _channel(name="Lounge", members=[ok, bad])
        with self.assertLogs("cogs.messaging", level="WARNING"):
            ctx = await self.call("vc_mute_all", vc)
        self.assertIn("Muted **1**", ctx.last.description)
        with self.assertLogs("cogs.messaging", level="WARNING"):
            ctx = await self.call("vc_unmute_all", vc)
        self.assertIn("Unmuted **1**", ctx.last.description)
        with self.assertLogs("cogs.messaging", level="WARNING"):
            ctx = await self.call("vc_kick_all", vc)
        self.assertIn("Disconnected **1**", ctx.last.description)
        ctx = await self.call("vc_kick_all", vc, ctx=_Ctx("❌"))
        self.assertEqual(ctx.last.title, "⚠️ Confirm Disconnect All")
        ctx = await self.call("vc_kick_all", _channel(name="Empty"))
        self.assertEqual(ctx.last.title, "Nothing to do")


if __name__ == "__main__":
    unittest.main()

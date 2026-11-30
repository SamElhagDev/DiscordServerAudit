"""Security/server audits plus the Admin and Info cogs, against fake guild objects."""
import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import database
from cogs.admin import Admin
from cogs.info import Info
from cogs.security_audit import SecurityAudit
from cogs.server_audit import ServerAudit

from tests.db_case import AsyncTempDBTestCase

NOW = datetime.datetime.now(datetime.timezone.utc)


class FakeRole:
    def __init__(self, name, position=1, perms=None, members=(), default=False, managed=False):
        self.name = name
        self.position = position
        self.permissions = discord.Permissions(**(perms or {}))
        self.members = list(members)
        self._default = default
        self.managed = managed
        self.mention = f"<@&{name}>"

    def is_default(self):
        return self._default

    def __ge__(self, other):
        return self.position >= other.position


def _history(messages=(), forbidden=False):
    def history(limit=1):
        async def gen():
            if forbidden:
                raise discord.Forbidden(MagicMock(status=403), "no")
            for m in messages:
                yield m
        return gen()
    return history


def _text(name, topic=None, category=None, last=None, forbidden=False, overwrites=None):
    msgs = [SimpleNamespace(created_at=last)] if last else []
    return SimpleNamespace(name=name, id=hash(name) & 0xFFFF, topic=topic, category=category,
                           history=_history(msgs, forbidden), overwrites=overwrites or {})


def _ctx(guild):
    return SimpleNamespace(guild=guild, author=SimpleNamespace(id=7, mention="<@7>"), send=AsyncMock())


def _audit_channel():
    return SimpleNamespace(name="audit", send=AsyncMock())


class SecurityAuditTests(AsyncTempDBTestCase):
    def _risky_guild(self):
        everyone = FakeRole("@everyone", 0, {"mention_everyone": True, "kick_members": True}, default=True)
        humans = [SimpleNamespace(bot=False) for _ in range(4)]
        admins = [FakeRole(f"admin{i}", 10 + i, {"administrator": True}) for i in range(4)]
        mods = FakeRole("mods", 5, {"ban_members": True}, members=humans[:3])
        empties = [FakeRole(f"empty{i}", 2) for i in range(12)]
        bot_member = SimpleNamespace(bot=True, name="evilbot", top_role=FakeRole("botrole", 3, {"manage_roles": True}))
        overwrite = discord.PermissionOverwrite(manage_messages=True)
        helpers = MagicMock()
        helpers.name = "helpers"
        chan = SimpleNamespace(name="general", overwrites={helpers: overwrite, "raw": overwrite})
        return SimpleNamespace(
            name="g", id=1, mfa_level=discord.MFALevel.disabled,
            roles=[everyone, *admins, mods, *empties], default_role=everyone,
            member_count=4, members=humans + [bot_member], channels=[chan],
        )

    async def test_risky_guild_reports_every_category_and_persists(self):
        cog = SecurityAudit(bot=None)
        findings = await cog.run_audit(self._risky_guild(), "tester")
        cats = {f["category"] for f in findings}
        self.assertEqual(cats, {"2fa", "permissions", "bot_permissions", "channel_overwrites", "role_hygiene"})
        descs = "\n".join(f["description"] for f in findings)
        self.assertIn("4 roles have Administrator", descs)
        self.assertIn("@everyone has dangerous permission: **Mention Everyone**", descs)
        self.assertIn("Role **mods** has Ban Members and is assigned to 75%", descs)
        self.assertIn("Bot **evilbot**", descs)
        self.assertIn("to `helpers`", descs)
        self.assertIn("to `raw`", descs)
        self.assertIn("...", descs)  # more than 10 empty roles
        self.assertEqual(len(database.get_recent_findings(1, "security", limit=100)), len(findings))

    async def test_clean_guild_with_one_admin_role_is_info_only(self):
        everyone = FakeRole("@everyone", 0, default=True)
        admin = FakeRole("owner", 5, {"administrator": True}, members=[object()])
        guild = SimpleNamespace(name="g", id=1, mfa_level=discord.MFALevel.require_2fa, roles=[everyone, admin],
                                default_role=everyone, member_count=10, members=[], channels=[])
        findings = await SecurityAudit(bot=None).run_audit(guild)
        self.assertEqual([f["severity"] for f in findings], ["info"])

    async def test_post_results(self):
        cog = SecurityAudit(bot=None)
        chan = _audit_channel()
        guild = SimpleNamespace(name="g", id=1, get_channel=lambda _id: chan)
        findings = [{"severity": "critical", "category": "c", "description": "d"},
                    {"severity": "warning", "category": "c", "description": "d"},
                    {"severity": "info", "category": "c", "description": "d"}]
        with patch("cogs.security_audit.summarize_findings", new=AsyncMock(return_value="plan")):
            await cog.post_audit_results(guild, findings)
        titles = [c.kwargs["embed"].title for c in chan.send.await_args_list if "embed" in c.kwargs]
        self.assertEqual(titles, ["🔒 Security Audit Results", "🤖 AI Action Plan"])
        self.assertTrue(any("embeds" in c.kwargs for c in chan.send.await_args_list))

    async def test_post_results_no_findings_and_no_channel(self):
        cog = SecurityAudit(bot=None)
        chan = _audit_channel()
        await cog.post_audit_results(SimpleNamespace(name="g", id=1, get_channel=lambda _id: chan), [])
        self.assertEqual(chan.send.await_args.kwargs["embed"].title, "🔒 Security Audit Complete")
        with self.assertLogs("cogs.security_audit", level="WARNING"):
            await cog.post_audit_results(SimpleNamespace(name="g", id=1, get_channel=lambda _id: None), [])

    async def test_commands(self):
        cog = SecurityAudit(bot=None)
        guild = SimpleNamespace(id=1)
        ctx = _ctx(guild)
        cog.run_audit = AsyncMock(return_value=[{"severity": "info"}])
        cog.post_audit_results = AsyncMock()
        await cog.security_audit_cmd.callback(cog, ctx)
        self.assertIn("1 findings", ctx.send.await_args.kwargs["embed"].description)

        ctx = _ctx(guild)
        await cog.last_audit.callback(cog, ctx)
        self.assertEqual(ctx.send.await_args.kwargs["embed"].title, "No Audit Data")

        run_id = database.start_audit_run("security", 1)
        database.add_finding(run_id, "warning", "perm", "risky")
        ctx = _ctx(guild)
        await cog.last_audit.callback(cog, ctx)
        self.assertIn("[WARNING] **perm**: risky", ctx.send.await_args.kwargs["embed"].description)


class ServerAuditTests(AsyncTempDBTestCase):
    def _guild(self, **over):
        bot_top = FakeRole("bot", 5)
        roles = [FakeRole("@everyone", 0, default=True), FakeRole("low", 2), FakeRole("high", 9), bot_top]
        old = NOW - datetime.timedelta(days=40)
        texts = [_text("quiet", last=old), _text("empty"), _text("secret", forbidden=True),
                 _text("busy", topic="t", category="cat", last=NOW)]
        texts += [_text(f"c{i}") for i in range(4)]
        g = dict(name="g", id=1, text_channels=texts, channels=texts + [SimpleNamespace(name=f"v{i}") for i in range(50)],
                 me=SimpleNamespace(top_role=bot_top), roles=roles, icon=None, description=None,
                 verification_level=discord.VerificationLevel.none, system_channel=None)
        g.update(over)
        return SimpleNamespace(**g)

    async def test_untidy_guild(self):
        findings = await ServerAudit(bot=None).run_audit(self._guild())
        cats = [f["category"] for f in findings]
        for c in ("dead_channels", "channel_descriptions", "onboarding", "role_hierarchy", "channel_bloat",
                  "branding", "verification", "organization"):
            self.assertIn(c, cats)
        dead = next(f for f in findings if f["category"] == "dead_channels")["description"]
        self.assertIn("#quiet (40d ago)", dead)
        self.assertIn("#empty (no messages)", dead)
        self.assertNotIn("secret", dead)
        hier = [f for f in findings if f["category"] == "role_hierarchy"]
        self.assertEqual(len(hier), 2)  # "high" and the bot's own role

    async def test_tidy_guild_has_no_findings(self):
        bot_top = FakeRole("bot", 5)
        names = ["welcome", "rules", "announcements"]
        texts = [_text(n, topic="t", category="cat", last=NOW) for n in names]
        guild = self._guild(text_channels=texts, channels=texts, roles=[FakeRole("@e", 0, default=True), bot_top],
                            me=SimpleNamespace(top_role=FakeRole("botabove", 6)), icon="i", description="d",
                            verification_level=discord.VerificationLevel.high, system_channel=object())
        self.assertEqual(await ServerAudit(bot=None).run_audit(guild), [])

    async def test_post_results_and_commands(self):
        cog = ServerAudit(bot=None)
        chan = _audit_channel()
        guild = SimpleNamespace(name="g", id=1, get_channel=lambda _id: chan)
        with patch("cogs.server_audit.summarize_findings", new=AsyncMock(return_value="plan")):
            await cog.post_audit_results(guild, [{"severity": "info", "category": "c", "description": "d"}])
        titles = [c.kwargs["embed"].title for c in chan.send.await_args_list if "embed" in c.kwargs]
        self.assertEqual(titles, ["📊 Server Audit Recommendations", "🤖 AI Action Plan"])

        await cog.post_audit_results(guild, [])
        self.assertEqual(chan.send.await_args.kwargs["embed"].title, "📊 Server Audit Complete")
        with self.assertLogs("cogs.server_audit", level="WARNING"):
            await cog.post_audit_results(SimpleNamespace(name="g", id=1, get_channel=lambda _id: None), [])

        ctx = _ctx(SimpleNamespace(id=1))
        cog.run_audit = AsyncMock(return_value=[])
        cog.post_audit_results = AsyncMock()
        await cog.server_audit_cmd.callback(cog, ctx)
        self.assertIn("0 recommendations", ctx.send.await_args.kwargs["embed"].description)

        await cog.last_server_audit.callback(cog, ctx)
        self.assertEqual(ctx.send.await_args.kwargs["embed"].title, "No Audit Data")
        run_id = database.start_audit_run("server", 1)
        database.add_finding(run_id, "info", "branding", "no icon")
        await cog.last_server_audit.callback(cog, ctx)
        self.assertIn("no icon", ctx.send.await_args.kwargs["embed"].description)


class AdminCogTests(unittest.IsolatedAsyncioTestCase):
    async def test_config_and_shutdown(self):
        bot = SimpleNamespace(close=AsyncMock())
        cog = Admin(bot)
        ctx = _ctx(SimpleNamespace(id=1))
        await cog.show_config.callback(cog, ctx)
        self.assertIn("**Prefix**", ctx.send.await_args.kwargs["embed"].description)
        with self.assertLogs("cogs.admin", level="INFO"):
            await cog.shutdown.callback(cog, ctx)
        bot.close.assert_awaited_once()


class InfoCogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cog = Info(bot=None)

    async def _call(self, cmd, guild, *args):
        ctx = _ctx(guild)
        await cmd.callback(self.cog, ctx, *args)
        return ctx.send.await_args.kwargs["embed"]

    async def test_channel_info_text_and_voice(self):
        text = MagicMock(spec=discord.TextChannel)
        text.configure_mock(name="general", id=1, type=discord.ChannelType.text, category=None, position=0,
                            created_at=NOW - datetime.timedelta(days=3), slowmode_delay=5, topic=None)
        text.is_nsfw.return_value = False
        embed = await self._call(self.cog.channel_info, None, text)
        self.assertEqual({f.name for f in embed.fields} >= {"Slowmode", "NSFW", "Topic"}, True)
        voice = SimpleNamespace(name="vc", id=2, type=discord.ChannelType.voice,
                                category=SimpleNamespace(name="Voice"), position=1, created_at=NOW)
        embed = await self._call(self.cog.channel_info, None, voice)
        self.assertNotIn("Slowmode", [f.name for f in embed.fields])

    async def test_list_channels(self):
        voice = MagicMock(spec=discord.VoiceChannel)
        voice.name = "lounge"
        guild = SimpleNamespace(by_category=lambda: [(None, [SimpleNamespace(name="general")]),
                                                     (SimpleNamespace(name="Voice"), [voice])])
        embed = await self._call(self.cog.list_channels, guild)
        self.assertIn("**No Category**\n#general", embed.description)
        self.assertIn("🔊lounge", embed.description)
        embed = await self._call(self.cog.list_channels, SimpleNamespace(by_category=lambda: []))
        self.assertEqual(embed.description, "No channels.")

    async def test_list_roles(self):
        roles = [FakeRole("@e", 0, default=True)] + [FakeRole(f"r{i}", i + 1) for i in range(45)]
        embed = await self._call(self.cog.list_roles, SimpleNamespace(roles=roles))
        self.assertIn("…and 5 more", embed.description)
        self.assertTrue(embed.description.startswith("<@&r44>"))
        embed = await self._call(self.cog.list_roles, SimpleNamespace(roles=roles[:1]))
        self.assertEqual(embed.description, "No roles.")

    async def test_list_bans(self):
        def bans_of(entries):
            async def bans():
                for e in entries:
                    yield e
            return bans

        entries = [SimpleNamespace(user=f"u{i}", reason=None if i else "spam") for i in range(31)]
        embed = await self._call(self.cog.list_bans, SimpleNamespace(bans=bans_of(entries)))
        self.assertIn("**u0** — spam", embed.description)
        self.assertIn("No reason", embed.description)
        self.assertIn("…and 1 more", embed.description)
        embed = await self._call(self.cog.list_bans, SimpleNamespace(bans=bans_of([])))
        self.assertEqual(embed.title, "Bans")

    async def test_list_invites(self):
        inv = SimpleNamespace(url="https://discord.gg/x", inviter="alice", uses=3)
        embed = await self._call(self.cog.list_invites, SimpleNamespace(invites=AsyncMock(return_value=[inv])))
        self.assertIn("by alice, 3 use(s)", embed.description)
        embed = await self._call(self.cog.list_invites, SimpleNamespace(invites=AsyncMock(return_value=[])))
        self.assertEqual(embed.description, "No active invites.")

    async def test_list_emojis(self):
        embed = await self._call(self.cog.list_emojis, SimpleNamespace(emojis=["<:a:1>", "<:b:2>"]))
        self.assertEqual(embed.description, "<:a:1> <:b:2>")
        embed = await self._call(self.cog.list_emojis, SimpleNamespace(emojis=[]))
        self.assertEqual(embed.description, "No custom emojis.")

    async def test_list_admins(self):
        admin = SimpleNamespace(guild_permissions=discord.Permissions(administrator=True), bot=False, mention="<@1>")
        bot = SimpleNamespace(guild_permissions=discord.Permissions(administrator=True), bot=True, mention="<@2>")
        embed = await self._call(self.cog.list_admins, SimpleNamespace(members=[admin] * 31 + [bot]))
        self.assertIn("…and 1 more", embed.description)
        self.assertNotIn("<@2>", embed.description)
        embed = await self._call(self.cog.list_admins, SimpleNamespace(members=[bot]))
        self.assertEqual(embed.description, "No members have Administrator.")

    async def test_avatar_and_member_count(self):
        member = SimpleNamespace(display_name="Al", color=discord.Color.red(),
                                 display_avatar=SimpleNamespace(url="https://cdn/x.png"))
        embed = await self._call(self.cog.avatar, None, member)
        self.assertEqual(embed.image.url, "https://cdn/x.png")
        guild = SimpleNamespace(member_count=3, members=[SimpleNamespace(bot=False), SimpleNamespace(bot=True)],
                                voice_channels=[SimpleNamespace(members=[1, 2])])
        embed = await self._call(self.cog.member_count, guild)
        self.assertIn("**Humans:** 1", embed.description)
        self.assertIn("**In voice:** 2", embed.description)


if __name__ == "__main__":
    unittest.main()

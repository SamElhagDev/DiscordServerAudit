"""Admin-role gate branches and embed helpers in utils/permissions.py."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from utils import permissions

from tests.test_permissions import _Ctx, _predicate, _role


def _run_admin_gate(ctx, admin_role="Bot Admin"):
    cfg = {"admin_role": admin_role}
    with patch("utils.permissions.config.get", side_effect=lambda k, d=None: cfg.get(k, d)):
        return asyncio.run(_predicate(permissions.has_admin_role(), ctx))


class AdminGateTests(unittest.TestCase):
    def test_unconfigured_denies_everywhere(self):
        for guild in (SimpleNamespace(name="G", id=9, roles=[]), None):
            ctx = _Ctx(guild, SimpleNamespace(roles=[], id=5))
            with self.assertLogs("utils.permissions", level="ERROR"):
                self.assertFalse(_run_admin_gate(ctx, admin_role=None))
            self.assertIn("not configured", ctx.sent[0][0])

    def test_dm_denied_silently(self):
        ctx = _Ctx(None, SimpleNamespace(roles=[], id=5))
        ctx.command = None
        with self.assertLogs("utils.permissions", level="WARNING"):
            self.assertFalse(_run_admin_gate(ctx))
        self.assertEqual(ctx.sent, [])

    def test_missing_and_ambiguous_roles_fail_closed(self):
        ctx = _Ctx(SimpleNamespace(name="G", id=9, roles=[]), SimpleNamespace(roles=[], id=5))
        with self.assertLogs("utils.permissions", level="ERROR"):
            self.assertFalse(_run_admin_gate(ctx))
        self.assertIn("does not exist", ctx.sent[0][0])

        a, b = _role("Bot Admin", 1), _role("Bot Admin", 2)
        ctx = _Ctx(SimpleNamespace(name="G", id=9, roles=[a, b]), SimpleNamespace(roles=[a], id=5))
        with self.assertLogs("utils.permissions", level="ERROR"):
            self.assertFalse(_run_admin_gate(ctx))
        self.assertIn("Multiple roles", ctx.sent[0][0])

    def test_holder_allowed(self):
        role = _role("Bot Admin", 1)
        ctx = _Ctx(SimpleNamespace(name="G", id=9, roles=[role]), SimpleNamespace(roles=[role], id=5))
        self.assertTrue(_run_admin_gate(ctx))

    def test_member_has_user_role_outside_a_guild(self):
        self.assertFalse(permissions.member_has_user_role(SimpleNamespace(roles=[]), None))


class EmbedHelperTests(unittest.TestCase):
    def test_build_embed_and_severity_colors(self):
        embed = permissions.build_embed("T", "D")
        self.assertEqual((embed.title, embed.description, embed.footer.text), ("T", "D", "Admin Bot"))
        self.assertEqual(permissions.severity_color("unknown"), permissions.discord.Color.greyple())

    def test_findings_embeds_empty_and_overflow(self):
        self.assertEqual(permissions.build_findings_embeds("T", []), [])
        findings = [{"severity": "info", "category": "c", "description": ""},
                    {"severity": "critical", "category": "c", "description": "x" * 3000},
                    {"severity": "warning", "category": "c", "description": "y" * 3000}]
        embeds = permissions.build_findings_embeds("T", findings)
        self.assertEqual(len(embeds), 2)
        self.assertEqual(embeds[0].fields[0].value, "—")
        self.assertEqual(embeds[0].color, permissions.discord.Color.red())


if __name__ == "__main__":
    unittest.main()

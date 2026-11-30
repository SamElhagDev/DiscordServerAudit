"""Remaining /gamerules paths in cogs/rules.py: list, books, ask/delete errors, confirm, forms, lifecycle."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from cogs import rules as rules_cog
from cogs.rules import AddGameModal, AddSourceModal, RemoveBookModal, Rules
from utils.rules_errors import RulesError

from tests.fakes import override_config
from tests.test_rules_cog import _ctx, _inter, _slash_ctx

ROW = {"id": 1, "name": "Catan"}


def _src(id_=7):
    return {"id": id_, "display_name": "Base", "size_bytes": 1024, "origin": "upload", "origin_ref": None,
            "file_path": None}


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_dynamic_items_registered_and_removed(self):
        bot = MagicMock()
        cog = Rules(bot)
        with self.assertLogs("cogs.rules", level="INFO"):
            await cog.cog_load()
        bot.add_dynamic_items.assert_called_once()
        await cog.cog_unload()
        bot.remove_dynamic_items.assert_called_once()

    async def test_cog_check_respects_enabled_flag(self):
        cog = Rules(SimpleNamespace())
        ctx = _ctx()
        self.assertTrue(await cog.cog_check(ctx))
        with override_config({"rules.enabled": False}):
            self.assertFalse(await cog.cog_check(ctx))
        self.assertIn("disabled", ctx.send.await_args.kwargs["embed"].description)

    async def test_every_autocomplete_delegates(self):
        cog = Rules(SimpleNamespace())
        cog.game_autocomplete = AsyncMock(return_value=["x"])
        for name in ("_ask_game_ac", "_books_game_ac", "_removebook_game_ac", "_delete_game_ac"):
            self.assertEqual(await getattr(cog, name)(None, "c"), ["x"])
        self.assertEqual(cog.game_autocomplete.await_count, 4)


class ListAndBooksTests(unittest.IsolatedAsyncioTestCase):
    async def test_list(self):
        cog = Rules(SimpleNamespace())
        ctx = _ctx()
        with patch("cogs.rules.database.run", new=AsyncMock(return_value=[])):
            await cog.gamerules.callback(cog, ctx)
        self.assertIn("embed", ctx.send.await_args.kwargs)
        ctx = _ctx()
        ctx.command = None
        with patch("cogs.rules.database.run", new=AsyncMock(side_effect=RulesError("db down"))), \
                self.assertLogs("cogs.rules", level="WARNING") as cm:
            await cog.gamerules.callback(cog, ctx)
        self.assertIn("cmd=unknown", cm.output[0])
        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])

    async def test_books(self):
        cog = Rules(SimpleNamespace())
        ctx = _ctx()
        with patch("cogs.rules.database.run", new=AsyncMock(side_effect=[ROW, [_src()]])):
            await cog.books.callback(cog, ctx, "catan")
        self.assertIn("Catan", ctx.send.await_args.kwargs["embed"].title)
        ctx = _ctx()
        with patch("cogs.rules.database.run", new=AsyncMock(side_effect=RulesError("no game"))), \
                self.assertLogs("cogs.rules", level="WARNING"):
            await cog.books.callback(cog, ctx, "nope")
        self.assertEqual(ctx.send.await_args.kwargs["embed"].description, "❌ no game")


class AskAndDeleteTests(unittest.IsolatedAsyncioTestCase):
    async def test_ask_service_error_after_defer(self):
        cog = Rules(SimpleNamespace())
        ctx = _ctx()
        with patch("cogs.rules.database.run", new=AsyncMock(side_effect=[ROW, [_src()]])), \
                patch("cogs.rules.rules_service.ask", new=AsyncMock(side_effect=RulesError("timeout"))), \
                self.assertLogs("cogs.rules", level="WARNING"):
            await cog.ask.callback(cog, ctx, "Catan", question="q")
        ctx.defer.assert_awaited_once()
        self.assertNotIn("ephemeral", ctx.send.await_args.kwargs)

    async def test_ask_game_without_books(self):
        cog = Rules(SimpleNamespace())
        ctx = _ctx()
        with patch("cogs.rules.database.run", new=AsyncMock(side_effect=[ROW, []])), \
                self.assertLogs("cogs.rules", level="WARNING"):
            await cog.ask.callback(cog, ctx, "Catan", question="q")
        self.assertIn("has no rulebooks yet", ctx.send.await_args.kwargs["embed"].description)

    async def test_ask_not_found_answer_has_no_view(self):
        cog = Rules(SimpleNamespace())
        ctx = _ctx()
        answer = SimpleNamespace(found=False, citations=[], text="Not in the rules.")
        with patch("cogs.rules.database.run", new=AsyncMock(side_effect=[ROW, [_src()]])), \
                patch("cogs.rules.rules_service.ask", new=AsyncMock(return_value=answer)), \
                patch("cogs.rules.emb.build_answer_embed", return_value="EMBED"):
            await cog.ask.callback(cog, ctx, "Catan", question="q")
        self.assertIsNone(ctx.send.await_args.kwargs["view"])

    async def test_delete_flows(self):
        cog = Rules(SimpleNamespace())
        ctx = _ctx()
        with patch("cogs.rules.database.run", new=AsyncMock(side_effect=RulesError("no game"))), \
                self.assertLogs("cogs.rules", level="WARNING"):
            await cog.delete.callback(cog, ctx, "x")
        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])

        cog._confirm = AsyncMock(return_value=True)
        ctx = _ctx()
        with patch("cogs.rules.database.run", new=AsyncMock(side_effect=[ROW, [_src()]])), \
                patch("cogs.rules.rules_service.delete_game", new=AsyncMock(return_value=1)):
            await cog.delete.callback(cog, ctx, "catan")
        self.assertIn("**Catan** and 1 rulebook were deleted", ctx.send.await_args.kwargs["embed"].description)

        ctx = _ctx()
        with patch("cogs.rules.database.run", new=AsyncMock(side_effect=[ROW, []])), \
                patch("cogs.rules.rules_service.delete_game", new=AsyncMock(side_effect=RulesError("store"))), \
                self.assertLogs("cogs.rules", level="WARNING"):
            await cog.delete.callback(cog, ctx, "catan")
        self.assertEqual(ctx.send.await_args.kwargs["embed"].description, "❌ store")


class ConfirmTests(unittest.IsolatedAsyncioTestCase):
    def _setup(self, emoji):
        msg = SimpleNamespace(id=9, add_reaction=AsyncMock(), edit=AsyncMock())
        ctx = _ctx()
        ctx.send = AsyncMock(return_value=msg)

        async def wait_for(event, timeout, check):
            if emoji is None:
                raise asyncio.TimeoutError
            reaction = SimpleNamespace(emoji=emoji, message=SimpleNamespace(id=9))
            assert check(reaction, ctx.author)
            return reaction, ctx.author

        return Rules(SimpleNamespace(wait_for=wait_for)), ctx, msg

    async def test_outcomes(self):
        cog, ctx, msg = self._setup("✅")
        self.assertTrue(await cog._confirm(ctx, "T", "P"))
        self.assertEqual(msg.add_reaction.await_count, 2)
        cog, ctx, msg = self._setup("❌")
        self.assertFalse(await cog._confirm(ctx, "T", "P"))
        msg.edit.assert_awaited_once()
        cog, ctx, msg = self._setup(None)
        self.assertFalse(await cog._confirm(ctx, "T", "P"))
        self.assertIn("Timed out", msg.edit.await_args.kwargs["embed"].description)


class FormPathTests(unittest.IsolatedAsyncioTestCase):
    async def test_addbook_list_failure_is_logged_and_raised(self):
        cog = Rules(SimpleNamespace())
        ctx = _slash_ctx()
        with patch("cogs.rules.database.run", new=AsyncMock(side_effect=RuntimeError("db"))), \
                self.assertLogs("cogs.rules", level="ERROR"):
            with self.assertRaises(RuntimeError):
                await cog.addbook.callback(cog, ctx)

    async def test_inter_error_uses_followup_once_responded(self):
        inter = _inter()
        inter.response.is_done = lambda: True
        await rules_cog._inter_error(inter, "boom")
        inter.followup.send.assert_awaited_once()
        inter.response.send_message.assert_not_awaited()

    async def test_progress_callback_edits_message(self):
        inter = _inter()

        async def process(guild_id, user_id, *, progress, **kw):
            await progress("Uploading…")
            raise RulesError("bad file")

        with patch("cogs.rules.member_has_user_role", return_value=True), \
                patch("cogs.rules.rules_forms.process_submission", new=process), \
                self.assertLogs("cogs.rules", level="WARNING"):
            await rules_cog._handle_submit(inter, game_name="G")
        first, last = inter.msg.edit.await_args_list[0], inter.msg.edit.await_args_list[-1]
        self.assertIn("Uploading", first.kwargs["embed"].description)
        self.assertEqual(last.kwargs["embed"].description, "❌ bad file")

    async def test_modal_on_error_handlers(self):
        rows = [AddGameModal(), AddSourceModal(["Catan"]), RemoveBookModal(ROW, [_src()])]
        for modal in rows:
            inter = _inter()
            with self.assertLogs("cogs.rules", level="ERROR"):
                await modal.on_error(inter, ValueError("x"))
            self.assertIn("Something went wrong", inter.response.send_message.await_args.kwargs["embed"].description)

    async def test_remove_book_requires_a_choice_and_notes_overflow(self):
        modal = RemoveBookModal(ROW, [_src(i) for i in range(30)])
        self.assertIn("first 25 of 30", modal.book.description)
        inter = _inter()
        with patch("cogs.rules.member_has_user_role", return_value=True):
            await modal.on_submit(inter)
        self.assertIn("Choose a rulebook", inter.response.send_message.await_args.kwargs["embed"].description)

    async def test_book_option_labels_link_origin(self):
        src = dict(_src(), origin="url")
        self.assertIn("link", rules_cog._book_option(src).description)


if __name__ == "__main__":
    unittest.main()

"""Error/edge paths in the rules helpers (files, store, service, views) and every cog's setup()."""
import importlib
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from google.genai import errors

from utils import rules_files, rules_service, rules_store
from utils import rules_views as rv
from utils.rules_store import Citation, RulesAnswer

from tests.fakes import override_config
from tests.test_rules_download import _inter, _src
from tests.test_rules_store import _fake_client


class StorageRootTests(unittest.TestCase):
    def test_relative_root_is_anchored_to_app_root(self):
        with override_config({"rules.storage_dir": "books"}), \
                patch.dict(os.environ, {"DiscordServerAudit_APP_ROOT": os.path.abspath("approot")}):
            self.assertEqual(rules_files.storage_root(), os.path.abspath(os.path.join("approot", "books")))

    def test_absolute_root_and_empty_default(self):
        absolute = os.path.abspath("somewhere")
        with override_config({"rules.storage_dir": absolute}):
            self.assertEqual(rules_files.storage_root(), absolute)
        with override_config({"rules.storage_dir": ""}):
            self.assertTrue(rules_files.storage_root().endswith("rulebooks"))


class FileDeleteTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        p = patch("utils.rules_files.storage_root", return_value=self.root)
        p.start()
        self.addCleanup(p.stop)

    def test_delete_noops_and_errors(self):
        rules_files.delete(None)
        rules_files.delete("1/missing.pdf")  # already gone
        with patch("utils.rules_files.os.remove", side_effect=PermissionError("locked")), \
                self.assertLogs("utils.rules_files", level="ERROR"):
            rules_files.delete("1/locked.pdf")

    def test_delete_game_dir(self):
        rules_files.delete_game_dir(5)  # nothing there
        rel = rules_files.save(5, 1, "a.pdf", b"x")
        self.assertTrue(rules_files.existing_path(rel))
        with patch("utils.rules_files.shutil.rmtree", side_effect=OSError("busy")), \
                self.assertLogs("utils.rules_files", level="ERROR"):
            rules_files.delete_game_dir(5)
        with self.assertLogs("utils.rules_files", level="INFO"):
            rules_files.delete_game_dir(5)
        self.assertIsNone(rules_files.existing_path(rel))


def _client_error(code):
    return errors.ClientError(code, {"error": {"code": code, "message": "x", "status": "X"}})


class StoreDeleteTests(unittest.IsolatedAsyncioTestCase):
    async def test_404s_are_ignored_and_other_errors_raised(self):
        client = _fake_client()
        with patch("utils.rules_store.get_client", return_value=client):
            client.aio.file_search_stores.documents.delete.side_effect = _client_error(404)
            client.aio.file_search_stores.delete.side_effect = _client_error(404)
            with self.assertLogs("utils.rules_store", level="INFO"):
                await rules_store.delete_document("doc")
                await rules_store.delete_store("store")
            client.aio.file_search_stores.documents.delete.side_effect = _client_error(403)
            client.aio.file_search_stores.delete.side_effect = _client_error(403)
            with self.assertRaises(errors.ClientError):
                await rules_store.delete_document("doc")
            with self.assertRaises(errors.ClientError):
                await rules_store.delete_store("store")


class ServiceErrorTests(unittest.IsolatedAsyncioTestCase):
    async def test_save_answer_failure_returns_none(self):
        answer = RulesAnswer(text="t", found=True, citations=[Citation(title="A", snippets=["s"])])
        with patch("utils.rules_service.database.run", new=AsyncMock(side_effect=RuntimeError("db"))), \
                self.assertLogs("utils.rules_service", level="ERROR"):
            self.assertIsNone(await rules_service.save_answer(1, {"id": 2}, "q", answer))


class ViewPathTests(unittest.IsolatedAsyncioTestCase):
    def test_intro_embed_states(self):
        view = rv.DownloadView(2, 1)
        view.games = []
        self.assertIn("No games yet", view.intro_embed().description)
        view.games = [{"id": i, "name": f"g{i}"} for i in range(30)]
        self.assertIn("first 25 of 30 games", view.intro_embed().description)
        view.game, view.books = {"id": 1, "name": "Catan"}, []
        self.assertIn("has no rulebooks yet", view.intro_embed().description)
        view.books = [_src(i) for i in range(30)]
        self.assertIn("first 25 of 30", view.intro_embed().description)

    async def test_show_game_and_send_book_missing(self):
        view = rv.DownloadView(2, 1)
        inter = _inter()
        with patch("utils.rules_views.database.run", new=AsyncMock(return_value=None)):
            await view.show_game(inter, 9)
        self.assertIn("no longer exists", inter.response.send_message.await_args.kwargs["embed"].description)
        view.game = {"id": 1, "name": "Catan"}
        inter = _inter()
        with patch("utils.rules_views.database.run", new=AsyncMock(return_value=None)):
            await view.send_book(inter, 9)
        self.assertIn("no longer in **Catan**", inter.response.send_message.await_args.kwargs["embed"].description)

    async def test_view_on_error_uses_followup_when_responded(self):
        view = rv.DownloadView(2, 1)
        inter = _inter()
        inter.response.is_done = lambda: True
        with self.assertLogs("utils.rules_views", level="ERROR"):
            await view.on_error(inter, ValueError("x"), None)
        inter.followup.send.assert_awaited_once()

    async def test_select_callbacks_delegate_to_view(self):
        view = MagicMock()
        view.show_game, view.send_book = AsyncMock(), AsyncMock()
        game_select = rv._GameSelect([{"id": 3, "name": "Catan", "source_count": 1}], 3)
        book_select = rv._BookSelect([_src(7)], {7: "file"})
        for select, value, target in ((game_select, "3", view.show_game), (book_select, "7", view.send_book)):
            select._values = [value]
            with patch.object(type(select), "view", new=view):
                await select.callback("inter")
            target.assert_awaited_once_with("inter", int(value))

    async def test_dynamic_buttons(self):
        src_btn = await rv.SourcesButton.from_custom_id(None, None, {"aid": "5"})
        dl_btn = await rv.DownloadButton.from_custom_id(None, None, {"gid": "6"})
        self.assertEqual((src_btn.answer_id, dl_btn.game_id), (5, 6))

        for btn in (src_btn, dl_btn):
            inter = _inter()
            with patch("utils.rules_views.member_has_user_role", return_value=False):
                await btn.callback(inter)
            self.assertIn("user role", inter.response.send_message.await_args.kwargs["embed"].description)

        inter = _inter()
        with patch("utils.rules_views.member_has_user_role", return_value=True), \
                patch("utils.rules_views.rules_service.load_answer", new=AsyncMock(return_value=None)):
            await src_btn.callback(inter)
        self.assertIn("expired", inter.response.send_message.await_args.kwargs["embed"].description)

        inter = _inter()
        cites = [Citation(title="A", snippets=["s"])]
        with patch("utils.rules_views.member_has_user_role", return_value=True), \
                patch("utils.rules_views.rules_service.load_answer", new=AsyncMock(return_value=("q", 9, cites))), \
                patch("utils.rules_views.database.run", new=AsyncMock(return_value=None)):
            await src_btn.callback(inter)
        self.assertIn("Deleted game", str(inter.response.send_message.await_args.kwargs["embed"].to_dict()))

        inter = _inter()
        with patch("utils.rules_views.member_has_user_role", return_value=True), \
                patch("utils.rules_views.database.run", new=AsyncMock(return_value=None)):
            await dl_btn.callback(inter)
        self.assertIn("no longer exists", inter.response.send_message.await_args.kwargs["embed"].description)


class CogSetupTests(unittest.IsolatedAsyncioTestCase):
    async def test_every_cog_registers_itself(self):
        names = ["admin", "bulk_tasks", "fact_check", "info", "messaging", "natural_language", "rules",
                 "security_audit", "server_audit", "stats"]
        for name in names:
            with self.subTest(cog=name):
                module = importlib.import_module(f"cogs.{name}")
                bot = SimpleNamespace(add_cog=AsyncMock())
                await module.setup(bot)
                bot.add_cog.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()

"""Small helpers: Gemini client + embeddings, planner, media, reconnect backoff, scheduler, config."""
import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import numpy as np

import config
from utils import embeddings, gemini, media, planner, reconnect
from utils.scheduler import IntervalScheduler


def _client(generate=None, embed=None):
    """A stand-in genai client exposing client.aio.models.{generate_content, embed_content}."""
    models = SimpleNamespace(generate_content=generate or AsyncMock(), embed_content=embed or AsyncMock())
    return SimpleNamespace(aio=SimpleNamespace(models=models))


class GeminiClientTests(unittest.TestCase):
    def setUp(self):
        self._saved = gemini._client
        gemini._client = None

    def tearDown(self):
        gemini._client = self._saved

    def test_no_key_returns_none(self):
        with patch("utils.gemini.config.get", return_value=None):
            self.assertIsNone(gemini.get_client())

    def test_client_is_built_once_and_cached(self):
        with patch("utils.gemini.config.get", return_value="k"), \
                patch("utils.gemini.genai.Client", return_value="client") as ctor:
            self.assertEqual(gemini.get_client(), "client")
            self.assertEqual(gemini.get_client(), "client")
        ctor.assert_called_once_with(api_key="k")

    def test_client_construction_failure_is_logged(self):
        with patch("utils.gemini.config.get", return_value="k"), \
                patch("utils.gemini.genai.Client", side_effect=ValueError("bad")), \
                self.assertLogs("utils.gemini", level="ERROR"):
            self.assertIsNone(gemini.get_client())


class SummarizeFindingsTests(unittest.IsolatedAsyncioTestCase):
    FINDINGS = [{"severity": "high", "category": "perm", "description": "too many admins"}]

    async def test_no_client_or_no_findings(self):
        with patch("utils.gemini.get_client", return_value=None):
            self.assertIsNone(await gemini.summarize_findings(self.FINDINGS, "security"))
        with patch("utils.gemini.get_client", return_value=_client()):
            self.assertIsNone(await gemini.summarize_findings([], "security"))

    async def test_summary_text_returned_and_prompt_lists_findings(self):
        gen = AsyncMock(return_value=SimpleNamespace(text="do X"))
        with patch("utils.gemini.get_client", return_value=_client(generate=gen)):
            self.assertEqual(await gemini.summarize_findings(self.FINDINGS, "security"), "do X")
        self.assertIn("[HIGH] perm: too many admins", gen.await_args.kwargs["contents"])

    async def test_failure_returns_none(self):
        gen = AsyncMock(side_effect=RuntimeError("quota"))
        with patch("utils.gemini.get_client", return_value=_client(generate=gen)), \
                self.assertLogs("utils.gemini", level="ERROR"):
            self.assertIsNone(await gemini.summarize_findings(self.FINDINGS, "security"))


class EmbeddingTests(unittest.IsolatedAsyncioTestCase):
    def test_config_accessors(self):
        with patch("utils.embeddings.config.get", side_effect=lambda k, d=None: d):
            self.assertEqual(embeddings.model_name(), "gemini-embedding-001")
            self.assertEqual(embeddings.dimensions(), 768)
            self.assertTrue(embeddings.semantic_enabled())

    def test_embed_available_needs_flag_and_client(self):
        with patch("utils.embeddings.semantic_enabled", return_value=True), \
                patch("utils.embeddings.get_client", return_value=object()):
            self.assertTrue(embeddings.embed_available())
        with patch("utils.embeddings.semantic_enabled", return_value=True), \
                patch("utils.embeddings.get_client", return_value=None):
            self.assertFalse(embeddings.embed_available())
        with patch("utils.embeddings.semantic_enabled", return_value=False):
            self.assertFalse(embeddings.embed_available())

    def test_normalize(self):
        v = embeddings._normalize([3, 4])
        self.assertEqual(v.dtype, np.dtype("<f4"))
        np.testing.assert_allclose(v, [0.6, 0.8], rtol=1e-6)
        np.testing.assert_array_equal(embeddings._normalize([0, 0]), [0, 0])

    async def test_documents_are_normalized_in_order(self):
        resp = SimpleNamespace(embeddings=[SimpleNamespace(values=[2, 0]), SimpleNamespace(values=[0, 5])])
        emb = AsyncMock(return_value=resp)
        with patch("utils.embeddings.get_client", return_value=_client(embed=emb)):
            out = await embeddings.embed_documents(["a", "b"])
        np.testing.assert_allclose(out[0], [1, 0])
        np.testing.assert_allclose(out[1], [0, 1])
        self.assertEqual(emb.await_args.kwargs["config"].task_type, "RETRIEVAL_DOCUMENT")

    async def test_no_client_or_no_texts(self):
        with patch("utils.embeddings.get_client", return_value=None):
            self.assertIsNone(await embeddings.embed_documents(["a"]))
        with patch("utils.embeddings.get_client", return_value=_client()):
            self.assertIsNone(await embeddings.embed_documents([]))

    async def test_failures_return_none(self):
        cases = [
            AsyncMock(side_effect=RuntimeError("down")),
            AsyncMock(return_value=SimpleNamespace(embeddings=None)),
            AsyncMock(return_value=SimpleNamespace(embeddings=[SimpleNamespace(values=[1])])),  # count mismatch
            AsyncMock(return_value=SimpleNamespace(embeddings=[SimpleNamespace(values=None),
                                                               SimpleNamespace(values=[1])])),
        ]
        for emb in cases:
            with self.subTest(emb=emb), patch("utils.embeddings.get_client", return_value=_client(embed=emb)), \
                    self.assertLogs("utils.embeddings", level="WARNING"):
                self.assertIsNone(await embeddings.embed_documents(["a", "b"]))

    async def test_query(self):
        self.assertIsNone(await embeddings.embed_query("   "))
        self.assertIsNone(await embeddings.embed_query(""))
        resp = SimpleNamespace(embeddings=[SimpleNamespace(values=[0, 2])])
        emb = AsyncMock(return_value=resp)
        with patch("utils.embeddings.get_client", return_value=_client(embed=emb)):
            np.testing.assert_allclose(await embeddings.embed_query("q"), [0, 1])
        self.assertEqual(emb.await_args.kwargs["config"].task_type, "RETRIEVAL_QUERY")
        with patch("utils.embeddings.get_client", return_value=None):
            self.assertIsNone(await embeddings.embed_query("q"))


class PlannerTests(unittest.IsolatedAsyncioTestCase):
    def test_action_catalogue_is_well_formed(self):
        names = [a["name"] for a in planner.ACTIONS]
        self.assertEqual(len(names), len(set(names)))
        for a in planner.ACTIONS:
            self.assertEqual(set(a), {"name", "description", "parameters", "is_destructive"})
        self.assertIn('"bulk_delete"', planner._ACTIONS_TEXT)

    async def test_no_client(self):
        with patch("utils.planner.get_client", return_value=None):
            self.assertIsNone(await planner.build_plan("x"))

    async def test_parses_fenced_json(self):
        text = '```json\n{"steps": [{"action": "list_roles"}], "is_destructive": false}\n```'
        gen = AsyncMock(return_value=SimpleNamespace(text=text))
        with patch("utils.planner.get_client", return_value=_client(generate=gen)):
            plan = await planner.build_plan("show roles")
        self.assertEqual(plan["steps"][0]["action"], "list_roles")
        self.assertIn('typed: "show roles"', gen.await_args.kwargs["contents"])

    async def test_bad_json_returns_none(self):
        gen = AsyncMock(return_value=SimpleNamespace(text="not json"))
        with patch("utils.planner.get_client", return_value=_client(generate=gen)), \
                self.assertLogs("utils.planner", level="ERROR"):
            self.assertIsNone(await planner.build_plan("x"))


class MediaTests(unittest.IsolatedAsyncioTestCase):
    def test_sanitize_emoji_name(self):
        self.assertEqual(media.sanitize_emoji_name("Al!ce 99"), "Alce99")
        self.assertEqual(media.sanitize_emoji_name("x"), "xemoji")
        self.assertEqual(media.sanitize_emoji_name(None), "emoji")
        self.assertEqual(len(media.sanitize_emoji_name("a" * 50)), 32)

    def _member(self, sizes):
        """Avatar whose successive renderings read back as blobs of the given sizes (None = HTTP error)."""
        reads = []
        for s in sizes:
            if s is None:
                reads.append(AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "x")))
            else:
                reads.append(AsyncMock(return_value=b"\0" * s))
        assets = [SimpleNamespace(read=r) for r in reads]
        avatar = MagicMock()
        avatar.with_size.return_value = assets[0]
        avatar.replace.side_effect = assets[1:]
        return SimpleNamespace(display_avatar=avatar)

    async def test_first_small_enough_rendering_wins(self):
        member = self._member([10, 20, 30, 40])
        self.assertEqual(len(await media.avatar_emoji_bytes(member)), 10)

    async def test_falls_back_past_errors_and_oversize(self):
        big = media.EMOJI_MAX_BYTES + 1
        member = self._member([None, big, 64, 1])
        self.assertEqual(len(await media.avatar_emoji_bytes(member)), 64)

    async def test_none_when_everything_is_too_big(self):
        big = media.EMOJI_MAX_BYTES + 1
        self.assertIsNone(await media.avatar_emoji_bytes(self._member([big] * 4)))


class ReconnectTests(unittest.TestCase):
    def setUp(self):
        self._saved = discord.client.ExponentialBackoff

    def tearDown(self):
        discord.client.ExponentialBackoff = self._saved

    def test_cap_is_installed(self):
        with self.assertLogs("utils.reconnect", level="INFO"):
            reconnect.cap_reconnect_backoff(4)
        backoff = discord.client.ExponentialBackoff()
        for _ in range(30):
            backoff.delay()
        self.assertLessEqual(backoff._exp, 4)

    def test_missing_attribute_falls_back_to_stock(self):
        del discord.client.ExponentialBackoff
        try:
            with self.assertLogs("utils.reconnect", level="WARNING"):
                reconnect.cap_reconnect_backoff(4)
            self.assertFalse(hasattr(discord.client, "ExponentialBackoff"))
        finally:
            discord.client.ExponentialBackoff = self._saved

    def test_uncapped_base_class_is_rejected(self):
        class NoCap:
            def __init__(self, base=1, *, integral=False):
                self._exp = 0

            def delay(self):
                self._exp += 1

        with patch("utils.reconnect.discord.backoff.ExponentialBackoff", NoCap), \
                self.assertLogs("utils.reconnect", level="WARNING"):
            reconnect.cap_reconnect_backoff(4)
        self.assertIs(discord.client.ExponentialBackoff, self._saved)


class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_registration_ignored(self):
        s = IntervalScheduler(bot=None)
        s.register("k", 1, AsyncMock())
        s.register("k", 2, AsyncMock())
        self.assertEqual(len(s._tasks), 1)

    async def test_start_runs_due_tasks_then_ignores_a_second_start(self):
        s = IntervalScheduler(bot=None)
        coro = AsyncMock()
        s.register("k", 1, coro)

        async def stop(_):
            raise asyncio.CancelledError

        with patch("utils.scheduler.database.run", new=AsyncMock(return_value=None)), \
                patch("utils.scheduler.asyncio.sleep", new=stop):
            with self.assertRaises(asyncio.CancelledError):
                await s.start()
            await s.start()  # already running: returns immediately
        coro.assert_awaited_once()


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self._saved = config._config
        config._config = None
        self._env = {k: os.environ.pop(k) for k in list(os.environ) if k.upper().startswith("DISCORDSERVERAUDIT_")}

    def tearDown(self):
        config._config = self._saved
        for k in [k for k in os.environ if k.upper().startswith("DISCORDSERVERAUDIT_")]:
            del os.environ[k]
        os.environ.update(self._env)

    def test_missing_file_uses_empty_config(self):
        with self.assertLogs("config", level="WARNING"):
            cfg = config.load_config(os.path.join(tempfile.gettempdir(), "definitely-missing-cfg.yaml"))
        self.assertEqual(cfg, {})
        self.assertEqual(config.get("a.b", "dflt"), "dflt")

    def test_env_overrides_are_applied_and_nested(self):
        os.environ["DiscordServerAudit_LOG_CHANNEL_ID"] = "42"
        os.environ["DiscordServerAudit_GEMINI_KEY"] = "secret"
        os.environ["DiscordServerAudit_FACTCHECK_EMOJI"] = "🔍"
        with self.assertLogs("config", level="INFO") as cm:
            config.load_config()
        self.assertEqual(config.get("log_channel_id"), 42)
        self.assertEqual(config.get("factcheck.emoji"), "🔍")
        self.assertNotIn("secret", "\n".join(cm.output))

    def test_get_through_a_non_dict_returns_default(self):
        config._config = {"a": 1}
        self.assertEqual(config.get("a.b", "d"), "d")


if __name__ == "__main__":
    unittest.main()

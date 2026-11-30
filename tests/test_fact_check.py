"""Fact-check cog (cogs/fact_check.py): helpers, content extraction, context, Gemini call, listener."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import numpy as np

import database
from cogs import fact_check as fc
from cogs.fact_check import (ContentBundle, ContextMessage, ContextWindow, FactCheck, GroundingSource,
                             SemanticSettings)
from utils.vector_index import VectorIndex

from tests.db_case import AsyncTempDBTestCase
from tests.fakes import http_error, override_config

EMOJI = "\U0001F50D"


def _cog(**bot_attrs):
    bot = MagicMock()
    for k, v in bot_attrs.items():
        setattr(bot, k, v)
    return FactCheck(bot)


def _row(id_, message_id, channel_id=10, content="text", recorded_at="2026-01-01T00:00:00", author="al"):
    return {"id": id_, "message_id": message_id, "channel_id": channel_id, "content": content,
            "recorded_at": recorded_at, "author_name": author}


class PureHelperTests(unittest.TestCase):
    def test_time_helpers_and_uri_host(self):
        self.assertRegex(fc._iso_hours_ago(1), r"^\d{4}-\d\d-\d\dT")
        self.assertLess(fc._iso_days_ago(1), fc._iso_hours_ago(1))
        self.assertEqual(fc._uri_host("https://example.com/a"), "example.com")
        self.assertEqual(fc._uri_host("not a url"), "not a url")
        with patch("cogs.fact_check.urllib.parse.urlparse", side_effect=ValueError):
            self.assertEqual(fc._uri_host("x"), "x")

    def test_dataclass_properties(self):
        self.assertFalse(ContentBundle().has_content)
        self.assertTrue(ContentBundle(text="hi").has_content)
        self.assertTrue(ContentBundle(images=[(b"", "image/png", "x")]).has_content)
        self.assertTrue(ContentBundle(embed_text="e").has_content)
        self.assertTrue(ContextWindow().is_empty)
        msg = ContextMessage("a", 1, True, "c", "t", "recency")
        self.assertFalse(ContextWindow(recency=[msg]).is_empty)

    def test_semantic_settings_load(self):
        with override_config({"factcheck.context.semantic.max_messages": "3",
                              "factcheck.context.semantic.min_similarity": "0.5"}):
            s = SemanticSettings.load()
        self.assertEqual((s.max_messages, s.min_similarity), (3, 0.5))

    def test_match_emoji(self):
        cog = _cog()
        with override_config({"factcheck.emoji": EMOJI}):
            self.assertTrue(cog._match_emoji(SimpleNamespace(name=EMOJI)))
            self.assertFalse(cog._match_emoji(SimpleNamespace(name="👍")))

    def test_extract_embed_text(self):
        e = discord.Embed(title="T", description="D")
        e.set_author(name="Auth")
        e.add_field(name="F", value="V")
        e.set_footer(text="Foot")
        text = FactCheck._extract_embed_text([e, discord.Embed()])
        self.assertEqual(text, "T\nAuthor: Auth\nD\nF: V\nFoot")
        self.assertEqual(FactCheck._extract_embed_text([e, e]).count("---"), 1)

    def test_history_query_terms(self):
        q = FactCheck._history_query_terms
        self.assertIsNone(q(""))
        self.assertIsNone(q("a is the"))
        self.assertEqual(q('He said "moon landing" was fake fake'), '"moon landing" OR "moon" OR "landing" OR "fake"')
        self.assertEqual(q("alpha beta gamma delta", max_terms=2), '"alpha" OR "beta"')

    def test_chan_label(self):
        cog = _cog()
        cog.bot.get_channel.return_value = SimpleNamespace(name="general")
        self.assertEqual(cog._chan_label(1), "[#general]")
        cog.bot.get_channel.return_value = None
        self.assertEqual(cog._chan_label(1), "[channel 1]")

    def test_format_context_block(self):
        cog = _cog()
        cog.bot.get_channel.return_value = None
        self.assertEqual(cog._format_context_block(ContextWindow()), "")
        rec = ContextMessage("al", 1, True, "hello", "t", "recency")
        rel = ContextMessage("bo", 2, False, "older", "t", "relevance")
        block = cog._format_context_block(ContextWindow(recency=[rec], relevance=[rel]))
        self.assertIn("[channel 1] al: hello", block)
        self.assertIn("Possibly-related", block)
        self.assertTrue(block.endswith("---"))
        only_rel = cog._format_context_block(ContextWindow(relevance=[rel]))
        self.assertNotIn("Prior conversation", only_rel)

    def test_build_content_parts(self):
        bundle = ContentBundle(text="claim", images=[(b"\x89PNG", "image/png", "pic")], embed_text="preview",
                               reply_context="parent")
        parts = FactCheck._build_content_parts(bundle, context_block="CTX", grounding=True)
        text = parts[0]
        for needle in ("If the content includes images", "Google Search", 'Original message being replied to:\n"parent"',
                       "CTX", 'Message text:\n"claim"', "Embedded content (link previews):\npreview"):
            self.assertIn(needle, text)
        self.assertEqual(parts[1], "Attached image 1 (pic):")
        self.assertEqual(len(parts), 3)
        plain = FactCheck._build_content_parts(ContentBundle(text="x"))
        self.assertEqual(len(plain), 1)
        self.assertNotIn("Google Search", plain[0])

    def test_extract_sources(self):
        def chunk(uri, title=None):
            return SimpleNamespace(web=SimpleNamespace(uri=uri, title=title))

        meta = SimpleNamespace(grounding_chunks=[chunk("https://a", "A"), chunk("https://a"), chunk(None),
                                                 SimpleNamespace(web=None), chunk("https://b")])
        resp = SimpleNamespace(candidates=[SimpleNamespace(grounding_metadata=meta)])
        self.assertEqual(FactCheck._extract_sources(resp),
                         [GroundingSource("A", "https://a"), GroundingSource(None, "https://b")])
        self.assertEqual(FactCheck._extract_sources(SimpleNamespace(candidates=[])), [])
        self.assertEqual(FactCheck._extract_sources(SimpleNamespace(candidates=[SimpleNamespace()])), [])

        class Exploding:
            @property
            def candidates(self):
                raise RuntimeError

        self.assertEqual(FactCheck._extract_sources(Exploding()), [])

    def test_grounding_config(self):
        self.assertIsNotNone(FactCheck._grounding_config())
        with patch("cogs.fact_check.genai_types.GenerateContentConfig", side_effect=ValueError), \
                self.assertLogs("cogs.fact_check", level="WARNING"):
            self.assertIsNone(FactCheck._grounding_config())

    def test_negative_guardrail(self):
        g = FactCheck._apply_negative_guardrail
        r = g({"verdict": "Mostly False", "analysis": "nope"}, [], 1, 2)
        self.assertEqual((r["verdict"], r["confidence"]), ("Unverifiable", "Low"))
        self.assertTrue(r["analysis"].startswith("nope\n\nDowngraded"))
        r = g({"verdict": "Mostly False"}, [], 1, 2)
        self.assertTrue(r["analysis"].startswith("Downgraded"))
        r = g({"verdict": "Mostly False"}, [GroundingSource(None, "u")], 1, 2)
        self.assertEqual(r["verdict"], "Mostly False")
        with override_config({"factcheck.grounding.require_source_for_negative": False}):
            self.assertEqual(g({"verdict": "Mostly False"}, [], 1, 2)["verdict"], "Mostly False")

    def test_build_embed_short_and_split_claims_and_sources(self):
        embed = FactCheck._build_embed({"verdict": "Mostly True", "confidence": "High", "analysis": "ok",
                                        "claims": [{"claim": "c", "assessment": "True", "explanation": "e"}]})
        self.assertEqual(embed.title, "✅  Fact-Check: Mostly True")
        self.assertEqual([f.name for f in embed.fields], ["Claims Breakdown", "Details"])
        self.assertNotIn("Google", embed.footer.text)

        claims = [{"claim": "x" * 400, "assessment": "Weird", "explanation": "y"} for _ in range(4)]
        sources = [GroundingSource("t" * 300, f"https://site{i}.com/{'p' * 100}") for i in range(5)]
        sources.append(GroundingSource("   ", "https://blank.com"))
        embed = FactCheck._build_embed({"verdict": "Odd", "claims": claims}, sources)
        names = [f.name for f in embed.fields]
        self.assertIn("Claims Breakdown (2)", names)
        self.assertEqual(names[-1], "Sources")
        self.assertTrue(embed.fields[-1].value.endswith("…"))
        self.assertTrue(embed.footer.text.endswith("+ Google"))
        self.assertTrue(embed.title.startswith("❓"))
        blank = FactCheck._build_embed({}, [GroundingSource(" ", "https://blank.com/x")])
        self.assertIn("[blank.com](https://blank.com/x)", blank.fields[-1].value)

    def test_cooldown_and_rate_limit(self):
        cog = _cog()
        with override_config({"factcheck.cooldown_seconds": 300, "factcheck.rate_limit": 2}):
            self.assertFalse(cog._is_on_cooldown(1))
            cog._record_check(1, 9)
            self.assertTrue(cog._is_on_cooldown(1))
            cog._checked_messages[2] = -1e9  # long expired
            self.assertFalse(cog._is_on_cooldown(3))
            self.assertNotIn(2, cog._checked_messages)
            self.assertFalse(cog._is_rate_limited(9))
            cog._record_check(4, 9)
            self.assertTrue(cog._is_rate_limited(9))
            cog._user_limits[9] = [-1e9, -1e9]
            self.assertFalse(cog._is_rate_limited(9))
        self.assertEqual(cog._session_check_count, 2)


class _Resp:
    def __init__(self, status=200, content_type="image/png", content_length=None, data=b"img"):
        self.status = status
        self.content_type = content_type
        self.content_length = content_length
        self._data = data

    async def read(self):
        return self._data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class DownloadTests(unittest.IsolatedAsyncioTestCase):
    async def _dl(self, resp=None, error=None, **kw):
        session = MagicMock()
        if error:
            session.get.side_effect = error
        else:
            session.get.return_value = resp
        return await _cog()._download_image(session, "https://img", **kw)

    async def test_success(self):
        self.assertEqual(await self._dl(_Resp()), (b"img", "image/png"))

    async def test_rejections(self):
        with self.assertLogs("cogs.fact_check", level="WARNING"):
            self.assertIsNone(await self._dl(_Resp(status=404)))
        self.assertIsNone(await self._dl(_Resp(content_type="text/html")))
        with self.assertLogs("cogs.fact_check", level="WARNING"):
            self.assertIsNone(await self._dl(_Resp(content_length=100), max_bytes=10))
        with self.assertLogs("cogs.fact_check", level="WARNING"):
            self.assertIsNone(await self._dl(_Resp(data=b"x" * 20), max_bytes=10))
        with self.assertLogs("cogs.fact_check", level="WARNING"):
            self.assertIsNone(await self._dl(error=asyncio.TimeoutError()))
        with self.assertLogs("cogs.fact_check", level="WARNING"):
            self.assertIsNone(await self._dl(error=RuntimeError("dns")))


class ReplyContextTests(unittest.IsolatedAsyncioTestCase):
    def _msg(self, ref):
        return SimpleNamespace(reference=ref, channel=SimpleNamespace(fetch_message=AsyncMock()))

    async def test_variants(self):
        cog = _cog()
        self.assertIsNone(await cog._fetch_reply_context(self._msg(None)))
        self.assertIsNone(await cog._fetch_reply_context(self._msg(SimpleNamespace(message_id=None))))

        parent = MagicMock(spec=discord.Message)
        parent.configure_mock(id=5, content="parent text")
        msg = self._msg(SimpleNamespace(message_id=5, resolved=parent))
        self.assertEqual(await cog._fetch_reply_context(msg), "parent text")

        msg = self._msg(SimpleNamespace(message_id=5, resolved=None))
        msg.channel.fetch_message.return_value = SimpleNamespace(id=5, content="fetched")
        self.assertEqual(await cog._fetch_reply_context(msg), "fetched")

        msg.channel.fetch_message.return_value = SimpleNamespace(id=5, content="   ")
        self.assertIsNone(await cog._fetch_reply_context(msg))

        msg.channel.fetch_message.side_effect = http_error(discord.NotFound, 404)
        self.assertIsNone(await cog._fetch_reply_context(msg))
        msg.channel.fetch_message.side_effect = RuntimeError("boom")
        self.assertIsNone(await cog._fetch_reply_context(msg))


class ExtractContentTests(unittest.IsolatedAsyncioTestCase):
    def _message(self):
        big = SimpleNamespace(content_type="image/png", filename="big.png", proxy_url=None,
                              read=AsyncMock(return_value=b"x" * 50))
        bad = SimpleNamespace(content_type="image/jpeg", filename="bad.jpg", proxy_url=None,
                              read=AsyncMock(side_effect=RuntimeError("io")))
        good = SimpleNamespace(content_type="image/png", filename=None, proxy_url=None,
                               read=AsyncMock(return_value=b"ok"))
        video = SimpleNamespace(content_type="video/mp4", filename="clip.mp4", proxy_url="https://vid", read=AsyncMock())
        sticker = SimpleNamespace(format=discord.StickerFormatType.png, url="https://sticker", name="wave")
        lottie = SimpleNamespace(format=discord.StickerFormatType.lottie, url="https://l", name="no")
        e_img = discord.Embed(title="Link")
        e_img.set_image(url="https://embed-img")
        e_thumb = discord.Embed()
        e_thumb.set_thumbnail(url="https://embed-thumb")
        return SimpleNamespace(content="claim", attachments=[big, bad, good, video], stickers=[sticker, lottie],
                               embeds=[e_img, e_thumb, discord.Embed()], reference=None)

    async def _extract(self, fast, max_images=10, downloads_ok=True):
        cog = _cog()

        async def download(session, url, *a, **kw):
            return (url.encode(), "image/png") if downloads_ok else None

        cog._download_image = download
        cfg = {"performance.fast_factcheck.enabled": fast, "factcheck.max_images": max_images,
               "factcheck.max_image_bytes": 10}
        with override_config(cfg), patch("cogs.fact_check.aiohttp.ClientSession", return_value=MagicMock()), \
                self.assertLogs("cogs.fact_check", level="WARNING"):
            return await cog._extract_content(self._message())

    async def test_both_paths_produce_the_same_bundle(self):
        slow = await self._extract(fast=False)
        fast = await self._extract(fast=True)
        self.assertEqual(slow, fast)
        labels = [label for _, _, label in fast.images]
        self.assertEqual(labels, ["attachment", "wave", "clip.mp4 (thumbnail)", "embed image", "embed thumbnail"])
        self.assertEqual(fast.text, "claim")
        self.assertEqual(fast.embed_text, "Link")

    async def test_max_images_respected_on_both_paths(self):
        for fast in (False, True):
            bundle = await self._extract(fast=fast, max_images=2)
            self.assertEqual([lbl for *_, lbl in bundle.images], ["attachment", "wave"])
        for fast in (False, True):
            bundle = await self._extract(fast=fast, max_images=1)
            self.assertEqual(len(bundle.images), 1)

    async def test_failed_downloads_are_skipped(self):
        for fast in (False, True):
            bundle = await self._extract(fast=fast, downloads_ok=False)
            self.assertEqual([lbl for *_, lbl in bundle.images], ["attachment"])

    async def test_no_image_tasks(self):
        cog = _cog()
        msg = SimpleNamespace(content=None, attachments=[], stickers=[], embeds=[], reference=None)
        with override_config({"performance.fast_factcheck.enabled": True}), \
                patch("cogs.fact_check.aiohttp.ClientSession", return_value=MagicMock()):
            bundle = await cog._extract_content(msg)
        self.assertFalse(bundle.has_content)


class CaptureContextTests(AsyncTempDBTestCase):
    def _message(self, content="hello world", bot=False, guild=True, channel_id=10, user_id=20, mid=1):
        return SimpleNamespace(
            guild=SimpleNamespace(id=1) if guild else None, content=content, id=mid,
            author=SimpleNamespace(id=user_id, bot=bot, display_name="Al"), channel=SimpleNamespace(id=channel_id))

    async def test_gates(self):
        cog = _cog()
        with override_config({"factcheck.context.enabled": False}):
            await cog.capture_context_message(self._message())
        with override_config({"factcheck.context.excluded_channels": [10],
                              "factcheck.context.excluded_users": [99]}):
            for m in (self._message(guild=False), self._message(bot=True), self._message(content="  "),
                      self._message(), self._message(channel_id=11, user_id=99)):
                await cog.capture_context_message(m)
        self.assertEqual(database.count_message_context(1), 0)

    async def test_direct_write_and_amortized_prune(self):
        cog = _cog()
        cog._prune_context_store = AsyncMock()
        cog._context_insert_count = fc._PRUNE_EVERY - 1
        await cog.capture_context_message(self._message())
        self.assertEqual(database.count_message_context(1), 1)
        cog._prune_context_store.assert_awaited_once()
        self.assertEqual(cog._context_insert_count, 0)

    async def test_buffered_write(self):
        cog = _cog()
        cog._context_buffer = MagicMock()
        await cog.capture_context_message(self._message())
        row = cog._context_buffer.enqueue.call_args.args[0]
        self.assertEqual(row[:6], (1, 10, 1, 20, "Al", "hello world"))

    async def test_storage_failure_is_logged(self):
        cog = _cog()
        cog._context_buffer = MagicMock()
        cog._context_buffer.enqueue.side_effect = RuntimeError("full")
        with self.assertLogs("cogs.fact_check", level="WARNING"):
            await cog.capture_context_message(self._message())

    async def test_prune_context_store(self):
        cog = _cog()
        with patch("cogs.fact_check.database.run", new=AsyncMock()) as run:
            await cog._prune_context_store()  # nothing configured: no-op
            run.assert_not_awaited()
        cog._vector_index = VectorIndex(4)
        cog._load_index_vectors = AsyncMock(side_effect=RuntimeError("resync"))
        with override_config({"factcheck.context.storage_retention_days": 1}), \
                patch("cogs.fact_check.database.run", new=AsyncMock(return_value=3)), \
                self.assertLogs("cogs.fact_check", level="WARNING"):
            await cog._prune_context_store()
        cog._load_index_vectors.assert_awaited_once()


class ContextWindowTests(AsyncTempDBTestCase):
    def setUp(self):
        super().setUp()
        now = database._now()
        database.bulk_log_context_messages([
            (1, 10, 100, 5, "al", "earlier same channel", now),
            (1, 11, 101, 6, "bo", "other channel", now),
            (1, 10, 102, 5, "al", "the trigger", now),
        ])

    def _message(self, content="moon landing", mid=102):
        return SimpleNamespace(guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=10), id=mid,
                               content=content, reference=None)

    async def test_disabled(self):
        with override_config({"factcheck.context.enabled": False}):
            self.assertTrue((await _cog()._build_context_window(self._message())).is_empty)

    async def test_fast_and_slow_paths_match(self):
        cog = _cog()
        windows = []
        for fast in (True, False):
            with override_config({"performance.fast_factcheck.enabled": fast}), \
                    patch("cogs.fact_check.database.fts5_available", return_value=True), \
                    patch("database.factcheck.get_relevant_history", return_value=[]), \
                    patch("cogs.fact_check.database.get_relevant_history", return_value=[]):
                windows.append(await cog._build_context_window(self._message()))
        self.assertEqual(windows[0], windows[1])
        self.assertEqual([m.content for m in windows[0].recency], ["earlier same channel", "other channel"])
        self.assertEqual([m.is_same_channel for m in windows[0].recency], [True, False])

    async def test_slow_path_caps_and_includes_relevance(self):
        cog = _cog()
        rel = [_row(9, 50, channel_id=12, content="old relevant")]
        with override_config({"performance.fast_factcheck.enabled": False,
                              "factcheck.context.max_context_messages": 1}), \
                patch("cogs.fact_check.database.fts5_available", return_value=True), \
                patch("cogs.fact_check.database.get_relevant_history", return_value=rel) as rh:
            window = await cog._build_context_window(self._message())
        self.assertEqual(len(window.recency), 1)
        self.assertEqual([m.content for m in window.relevance], ["old relevant"])
        self.assertIn(102, rh.call_args.args[3])

    async def test_query_failures_degrade_to_empty(self):
        cog = _cog()
        for fast in (True, False):
            with override_config({"performance.fast_factcheck.enabled": fast,
                                  "factcheck.context.history_relevance.lookback_days": 3}), \
                    patch("cogs.fact_check.database.fts5_available", return_value=True), \
                    patch("cogs.fact_check.database.get_two_tier_context", side_effect=RuntimeError), \
                    patch("cogs.fact_check.database.get_recent_context", side_effect=RuntimeError), \
                    patch("cogs.fact_check.database.get_relevant_history", side_effect=RuntimeError), \
                    self.assertLogs("cogs.fact_check", level="WARNING"):
                self.assertTrue((await cog._build_context_window(self._message())).is_empty)

    async def test_semantic_fusion_used_and_failure_falls_back(self):
        cog = _cog()
        cog._vector_index = VectorIndex(4)
        fused = [_row(77, 777, content="semantic hit")]
        cog._fuse_relevance = AsyncMock(return_value=fused)
        with patch("utils.embeddings.embed_available", return_value=True):
            window = await cog._build_context_window(self._message())
            self.assertEqual([m.content for m in window.relevance], ["semantic hit"])
            cog._fuse_relevance.side_effect = RuntimeError("embed down")
            with self.assertLogs("cogs.fact_check", level="WARNING"):
                window = await cog._build_context_window(self._message())
        self.assertEqual(window.relevance, [])


class SemanticFusionTests(AsyncTempDBTestCase):
    def _message(self, content="query", parent=None):
        ref = SimpleNamespace(resolved=parent) if parent is not None else None
        return SimpleNamespace(guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=10), id=1,
                               content=content, reference=ref)

    def test_build_semantic_query(self):
        cog = _cog()
        parent = MagicMock(spec=discord.Message)
        parent.content = "parent claim"
        settings = SemanticSettings(10, 0.0, 0, 60, 2)
        rec = [_row(1, 11, content="same a"), _row(2, 12, channel_id=99, content="elsewhere"),
               _row(3, 13, content="  "), _row(4, 14, content="same b"), _row(5, 15, content="same c")]
        q = cog._build_semantic_query(self._message("is this true?", parent), rec, settings)
        self.assertEqual(q, "is this true?\nparent claim\nsame a")
        self.assertIsNone(cog._build_semantic_query(self._message(""), [], settings))

    async def test_fuse_relevance(self):
        recent = database._now()
        database.bulk_log_context_messages([
            (1, 10, 500, 5, "al", "semantic one", recent),
            (1, 10, 501, 5, "al", "already in recency", recent),
            (1, 10, 502, 5, "al", "too old", "2000-01-01T00:00:00"),
            (2, 10, 503, 5, "al", "other guild", recent),
        ])
        ids = {r["message_id"]: r["id"] for r in self.execute("SELECT id, message_id FROM message_context")}
        cog = _cog()
        index = VectorIndex(2)
        index.load([(ids[m], np.array([1, 0], dtype="<f4")) for m in ids])
        cog._vector_index = index
        bm25 = [_row(999, 900, content="keyword hit")]
        rec = [{"message_id": 501, "channel_id": 10, "content": "already in recency"}]
        cfg = {"factcheck.context.semantic.lookback_days": 30}
        with override_config(cfg), patch("utils.embeddings.embed_query",
                                         new=AsyncMock(return_value=np.array([1, 0], dtype="<f4"))):
            fused = await cog._fuse_relevance(self._message(), rec, bm25, trigger_id=1, arch_max=5)
        contents = {r["content"] for r in fused}
        self.assertEqual(contents, {"keyword hit", "semantic one"})

    async def test_fuse_relevance_fallbacks(self):
        cog = _cog()
        cog._vector_index = VectorIndex(2)
        bm25 = [_row(1, 1)]
        with patch("utils.embeddings.embed_query", new=AsyncMock(return_value=None)):
            self.assertIs(await cog._fuse_relevance(self._message(), [], bm25, 1, 5), bm25)
        self.assertIs(await cog._fuse_relevance(self._message(""), [], bm25, 1, 5), bm25)
        with patch("utils.embeddings.embed_query", new=AsyncMock(return_value=np.array([1, 0], dtype="<f4"))):
            self.assertIs(await cog._fuse_relevance(self._message(), [], bm25, 1, 5), bm25)  # empty index
            cog._vector_index.load([(12345, np.array([1, 0], dtype="<f4"))])  # id with no stored row
            self.assertIs(await cog._fuse_relevance(self._message(), [], bm25, 1, 5), bm25)


class GeminiCallTests(unittest.IsolatedAsyncioTestCase):
    def _client(self, **kw):
        return SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock(**kw))))

    async def test_no_client(self):
        with patch("cogs.fact_check.get_client", return_value=None):
            self.assertEqual(await _cog()._call_gemini(["x"]), (None, []))

    async def test_success_grounded_and_ungrounded(self):
        meta = SimpleNamespace(grounding_chunks=[SimpleNamespace(web=SimpleNamespace(uri="https://s", title="S"))])
        resp = SimpleNamespace(text='```json\n{"verdict": "Mixed", "claims": []}\n```',
                               candidates=[SimpleNamespace(grounding_metadata=meta)])
        client = self._client(return_value=resp)
        with patch("cogs.fact_check.get_client", return_value=client):
            result, sources = await _cog()._call_gemini(["x"], grounding_config="cfg")
            self.assertEqual(result["verdict"], "Mixed")
            self.assertEqual(sources, [GroundingSource("S", "https://s")])
            self.assertEqual(client.aio.models.generate_content.await_args.kwargs["config"], "cfg")
            _, sources = await _cog()._call_gemini(["x"])
            self.assertEqual(sources, [])

    async def test_failures(self):
        cases = [(dict(side_effect=asyncio.TimeoutError()), "WARNING"),
                 (dict(return_value=SimpleNamespace(text="not json")), "ERROR"),
                 (dict(side_effect=RuntimeError("500")), "ERROR")]
        for kw, level in cases:
            with self.subTest(level=level), patch("cogs.fact_check.get_client", return_value=self._client(**kw)), \
                    self.assertLogs("cogs.fact_check", level=level):
                self.assertEqual(await _cog()._call_gemini(["x"]), (None, []))


class ReactionListenerTests(unittest.IsolatedAsyncioTestCase):
    def _payload(self, **kw):
        base = dict(guild_id=1, member=SimpleNamespace(bot=False), emoji=SimpleNamespace(name=EMOJI),
                    message_id=50, user_id=9, channel_id=10)
        base.update(kw)
        return SimpleNamespace(**base)

    def _setup(self, message=None, fetch_error=None):
        reply = SimpleNamespace(edit=AsyncMock())
        message = message or SimpleNamespace(reply=AsyncMock(return_value=reply))
        channel = SimpleNamespace(name="general", fetch_message=AsyncMock(return_value=message, side_effect=fetch_error),
                                  send=AsyncMock(return_value=SimpleNamespace(delete=AsyncMock())))
        cog = _cog()
        cog.bot.get_channel.return_value = channel
        cog._extract_content = AsyncMock(return_value=ContentBundle(text="claim"))
        cog._build_context_window = AsyncMock(return_value=ContextWindow(
            recency=[ContextMessage("a", 10, True, "c", "t", "recency")]))
        return cog, channel, message, reply

    async def _fire(self, cog, payload=None, cfg=None):
        with override_config({"factcheck.emoji": EMOJI, **(cfg or {})}), \
                patch("cogs.fact_check.get_client", return_value=object()), \
                patch("cogs.fact_check.asyncio.sleep", new=AsyncMock()):
            await cog.on_raw_reaction_add(payload or self._payload())

    async def test_gates_return_silently(self):
        cog, channel, *_ = self._setup()
        await self._fire(cog, cfg={"factcheck.enabled": False})
        await self._fire(cog, self._payload(guild_id=None))
        await self._fire(cog, self._payload(member=SimpleNamespace(bot=True)))
        await self._fire(cog, self._payload(emoji=SimpleNamespace(name="👍")))
        with override_config({"factcheck.emoji": EMOJI}), patch("cogs.fact_check.get_client", return_value=None):
            await cog.on_raw_reaction_add(self._payload())
        cog._checked_messages[50] = float("inf")
        await self._fire(cog)
        channel.fetch_message.assert_not_awaited()

    async def test_rate_limited_user_gets_a_notice(self):
        cog, channel, *_ = self._setup()
        cog._is_rate_limited = MagicMock(return_value=True)
        await self._fire(cog)
        channel.send.assert_awaited_once()
        channel.send.return_value.delete.assert_awaited_once()
        channel.send.side_effect = RuntimeError("no perms")
        await self._fire(cog)  # swallowed
        cog.bot.get_channel.return_value = None
        await self._fire(cog)

    async def test_fetch_failures(self):
        for err, logs in ((http_error(discord.NotFound, 404), False), (RuntimeError("x"), True)):
            cog, *_ = self._setup(fetch_error=err)
            if logs:
                with self.assertLogs("cogs.fact_check", level="ERROR"):
                    await self._fire(cog)
            else:
                await self._fire(cog)
            cog._extract_content.assert_not_awaited()
        cog, *_ = self._setup()
        cog.bot.get_channel.side_effect = [None]
        await self._fire(cog)
        cog._extract_content.assert_not_awaited()

    async def test_empty_content_and_placeholder_failure(self):
        cog, _, message, _ = self._setup()
        cog._extract_content.return_value = ContentBundle()
        await self._fire(cog)
        message.reply.assert_not_awaited()
        cog, _, message, _ = self._setup()
        message.reply.side_effect = RuntimeError("perm")
        with self.assertLogs("cogs.fact_check", level="ERROR"):
            await self._fire(cog)
        cog._build_context_window.assert_not_awaited()

    async def test_gemini_failure_edits_to_error(self):
        cog, _, message, reply = self._setup()
        cog._extract_content.return_value = ContentBundle(text="t", images=[(b"", "image/png", "i")])
        cog._call_gemini = AsyncMock(return_value=(None, []))
        await self._fire(cog)
        self.assertIn("Checking", message.reply.await_args.kwargs["embed"].title)
        self.assertIn("1 image(s)", message.reply.await_args.kwargs["embed"].description)
        self.assertEqual(reply.edit.await_args.kwargs["embed"].title, "❌  Fact-Check Failed")
        reply.edit.side_effect = RuntimeError
        await self._fire(cog)  # swallowed

    async def test_success_applies_guardrail_and_records(self):
        cog, _, _, reply = self._setup()
        cog._call_gemini = AsyncMock(return_value=({"verdict": "Mostly False", "claims": []}, []))
        await self._fire(cog)
        self.assertIn("Unverifiable", reply.edit.await_args.kwargs["embed"].title)
        self.assertIn(50, cog._checked_messages)
        self.assertEqual(cog._session_check_count, 1)

    async def test_ungrounded_skips_guardrail_and_edit_failure_skips_record(self):
        cog, _, _, reply = self._setup()
        cog._call_gemini = AsyncMock(return_value=({"verdict": "Mostly False"}, []))
        await self._fire(cog, cfg={"factcheck.grounding.enabled": False})
        self.assertIn("Mostly False", reply.edit.await_args.kwargs["embed"].title)
        self.assertIsNone(cog._call_gemini.await_args.kwargs["grounding_config"])
        cog, _, _, reply = self._setup()
        cog._call_gemini = AsyncMock(return_value=({"verdict": "Mixed"}, []))
        reply.edit.side_effect = RuntimeError
        with self.assertLogs("cogs.fact_check", level="ERROR"):
            await self._fire(cog)
        self.assertEqual(cog._session_check_count, 0)


if __name__ == "__main__":
    unittest.main()

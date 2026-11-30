"""Fact-check cog lifecycle, embedding reconciler, and the /factcheck + /factcheckrefresh commands."""
import asyncio
import datetime
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import numpy as np

import database
from cogs.fact_check import FactCheck
from utils.vector_index import VectorIndex

from tests.db_case import AsyncTempDBTestCase
from tests.fakes import aiter, http_error, override_config


def _cog():
    return FactCheck(MagicMock())


class LifecycleTests(AsyncTempDBTestCase):
    async def test_cog_load_starts_buffer_and_unload_stops_it(self):
        cog = _cog()
        with patch("utils.embeddings.embed_available", return_value=False):
            await cog.cog_load()
        self.assertIsNotNone(cog._context_buffer)
        cog.bot.register_write_buffer.assert_called_once_with(cog._context_buffer)
        self.assertIsNone(cog._vector_index)
        buf = cog._context_buffer
        await cog.cog_unload()
        cog.bot.unregister_write_buffer.assert_called_once_with(buf)
        self.assertIsNone(cog._context_buffer)

    async def test_cog_load_without_batching(self):
        cog = _cog()
        with override_config({"performance.batch_writes.enabled": False}), \
                patch("utils.embeddings.embed_available", return_value=False):
            await cog.cog_load()
        self.assertIsNone(cog._context_buffer)
        await cog.cog_unload()

    async def test_init_semantic_preloads_vectors_and_starts_reconciler(self):
        database.log_context_message(1, 10, 1, 2, "a", "hello")
        database.upsert_embeddings([(1, "m", 2, np.array([1, 0], dtype="<f4").tobytes())])
        cog = _cog()
        with patch("utils.embeddings.embed_available", return_value=True), \
                patch("utils.embeddings.model_name", return_value="m"), \
                patch("utils.embeddings.dimensions", return_value=2), \
                patch.object(FactCheck, "_embed_reconciler_loop", new=AsyncMock()):
            await cog._init_semantic()
            self.assertEqual(len(cog._vector_index), 1)
            self.assertIsNotNone(cog._reconciler_task)
            await cog.cog_unload()
        self.assertIsNone(cog._reconciler_task)

    async def test_init_semantic_failure_disables(self):
        cog = _cog()
        with patch("utils.embeddings.embed_available", return_value=True), \
                patch("utils.embeddings.dimensions", return_value=2), \
                patch.object(FactCheck, "_load_index_vectors", side_effect=RuntimeError("db")), \
                self.assertLogs("cogs.fact_check", level="ERROR"):
            await cog._init_semantic()
        self.assertIsNone(cog._vector_index)

    async def test_unload_tolerates_a_reconciler_that_died(self):
        cog = _cog()

        async def boom():
            raise RuntimeError("dead")

        cog._reconciler_task = asyncio.ensure_future(boom())
        await asyncio.sleep(0)
        await cog.cog_unload()
        self.assertIsNone(cog._reconciler_task)


class ReconcilerTests(AsyncTempDBTestCase):
    def _patches(self, vectors):
        return [patch("utils.embeddings.model_name", return_value="m"),
                patch("utils.embeddings.dimensions", return_value=2),
                patch("utils.embeddings.embed_documents", new=AsyncMock(side_effect=vectors))]

    async def test_embeds_pending_rows_in_batches(self):
        for i in range(5):
            database.log_context_message(1, 10, i, 2, "a", f"msg {i}")
        cog = _cog()
        cog._vector_index = VectorIndex(2)

        async def embed(texts):
            return [np.array([1, 0], dtype="<f4") for _ in texts]

        with patch("utils.embeddings.model_name", return_value="m"), \
                patch("utils.embeddings.dimensions", return_value=2), \
                patch("utils.embeddings.embed_documents", new=embed), \
                override_config({"factcheck.context.semantic.embed_batch_size": 2,
                                 "factcheck.context.semantic.max_pending_per_sweep": 10}), \
                self.assertLogs("cogs.fact_check", level="INFO"):
            self.assertTrue(await cog._embed_pending_once())
        self.assertEqual(database.count_embeddings(1, "m", 2), 5)
        self.assertEqual(len(cog._vector_index), 5)

    async def test_failed_batch_reports_unhealthy(self):
        database.log_context_message(1, 10, 1, 2, "a", "msg")
        cog = _cog()
        with patch("utils.embeddings.model_name", return_value="m"), \
                patch("utils.embeddings.dimensions", return_value=2), \
                patch("utils.embeddings.embed_documents", new=AsyncMock(return_value=None)), \
                self.assertLogs("cogs.fact_check", level="WARNING"):
            self.assertFalse(await cog._embed_pending_once())

    async def test_nothing_pending_is_healthy(self):
        with patch("utils.embeddings.model_name", return_value="m"), \
                patch("utils.embeddings.dimensions", return_value=2):
            self.assertTrue(await _cog()._embed_pending_once())

    async def test_loop_backs_off_on_failure_and_resets_on_success(self):
        cog = _cog()
        cog._vector_index = VectorIndex(2)
        cog._embed_pending_once = AsyncMock(side_effect=[False, RuntimeError("x"), True])
        delays = []

        async def fake_sleep(d):
            delays.append(d)
            if len(delays) > 4:
                raise asyncio.CancelledError

        avail = iter([False, True, True, True])
        with patch("cogs.fact_check.asyncio.sleep", new=fake_sleep), \
                patch("utils.embeddings.embed_available", side_effect=lambda: next(avail, True)), \
                override_config({"factcheck.context.semantic.embed_interval_seconds": 10,
                                 "factcheck.context.semantic.embed_backoff_max_seconds": 1000}), \
                self.assertLogs("cogs.fact_check", level="WARNING"):
            with self.assertRaises(asyncio.CancelledError):
                await cog._embed_reconciler_loop()
        self.assertEqual(delays, [10, 10, 20, 40, 10])


def _status_ctx():
    status = SimpleNamespace(edit=AsyncMock())
    ctx = SimpleNamespace(guild=None, author="admin", send=AsyncMock(return_value=status))
    return ctx, status


class FactcheckStatusTests(AsyncTempDBTestCase):
    async def _fields(self, cfg=None, **patches):
        cog = _cog()
        ctx, _ = _status_ctx()
        ctx.guild = SimpleNamespace(id=1)
        with override_config(cfg or {}), patch("cogs.fact_check.database.fts5_available",
                                               return_value=patches.get("fts", True)), \
                patch("utils.embeddings.embed_available", return_value=patches.get("sem", False)), \
                patch("utils.embeddings.model_name", return_value="m"), \
                patch("utils.embeddings.dimensions", return_value=2):
            if "count_error" in patches:
                with patch("cogs.fact_check.database.count_embeddings", side_effect=RuntimeError), \
                        self.assertLogs("cogs.fact_check", level="WARNING"):
                    await cog.factcheck_cmd.callback(cog, ctx)
            else:
                await cog.factcheck_cmd.callback(cog, ctx)
        return {f.name: f.value for f in ctx.send.await_args.kwargs["embed"].fields}

    async def test_status_semantic_off_and_unavailable(self):
        fields = await self._fields({"factcheck.context.semantic.enabled": False}, fts=False)
        self.assertEqual(fields["Semantic retrieval"], "Off")
        self.assertEqual(fields["History relevance"], "unavailable (no FTS5)")
        fields = await self._fields({"factcheck.context.history_relevance.lookback_days": 7,
                                     "factcheck.context.storage_retention_days": 30})
        self.assertEqual(fields["Semantic retrieval"], "unavailable (no key/deps)")
        self.assertIn("lookback 7d", fields["History relevance"])
        self.assertIn("storage 30d", fields["Context awareness"])

    async def test_status_semantic_on(self):
        database.log_context_message(1, 10, 1, 2, "a", "x")
        database.log_context_message(1, 10, 2, 2, "a", "y")
        database.upsert_embeddings([(1, "m", 2, b"\0" * 8)])
        fields = await self._fields(sem=True)
        self.assertEqual(fields["Semantic retrieval"], "On · m d2 · 1/2 embedded (1 pending)")
        self.assertEqual(fields["Context store"], "2 msgs")
        fields = await self._fields(sem=True, count_error=True)
        self.assertEqual(fields["Semantic retrieval"], "On · m d2 · ? embedded")

    async def test_store_size_failure(self):
        with patch("cogs.fact_check.database.count_message_context", side_effect=RuntimeError):
            fields = await self._fields()
        self.assertEqual(fields["Context store"], "? msgs")


def _msg(mid, content="hello there", bot=False, author_id=5):
    return SimpleNamespace(id=mid, content=content, author=SimpleNamespace(bot=bot, id=author_id, display_name="Al"),
                           created_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc))


def _scan_channel(cid, messages=(), can_read=True, error=None, parent_id=None, name=None):
    def history(limit, after):
        if error:
            raise error
        return aiter(messages)
    perms = SimpleNamespace(read_message_history=can_read)
    return SimpleNamespace(id=cid, name=name or f"c{cid}", parent_id=parent_id, history=history,
                           permissions_for=lambda me: perms)


class FactcheckRefreshTests(AsyncTempDBTestCase):
    async def test_disabled(self):
        cog = _cog()
        ctx, _ = _status_ctx()
        with override_config({"factcheck.context.enabled": False}):
            await cog.factcheck_refresh.callback(cog, ctx)
        self.assertIn("disabled", ctx.send.await_args.args[0])

    async def test_backfill_scans_and_reports(self):
        many = [_msg(1000 + i) for i in range(205)]
        channels = [
            _scan_channel(1, many + [_msg(1, bot=True), _msg(2, content=" "), _msg(3, author_id=99)]),
            _scan_channel(2, [_msg(4)]),   # excluded channel
            _scan_channel(3, [_msg(5)], parent_id=2),  # thread under an excluded channel
            _scan_channel(4, can_read=False),
            _scan_channel(5, error=http_error(discord.Forbidden, 403)),
            _scan_channel(6, error=RuntimeError("boom")),
        ]
        guild = SimpleNamespace(id=1, me=object(), text_channels=channels[:2], voice_channels=channels[2:3],
                                stage_channels=channels[3:4], threads=channels[4:])
        cog = _cog()
        ctx, status = _status_ctx()
        ctx.guild = guild
        cfg = {"factcheck.context.excluded_channels": [2], "factcheck.context.excluded_users": [99],
               "factcheck.context.backfill_channel_delay": 0, "factcheck.context.storage_retention_days": 3650,
               "factcheck.context.backfill_messages_per_channel": 0}
        clock = iter(range(0, 10000, 3))
        fake_time = SimpleNamespace(monotonic=lambda: next(clock), perf_counter=time.perf_counter)
        with override_config(cfg), patch("cogs.fact_check.time", fake_time), \
                self.assertLogs("cogs.fact_check", level="WARNING"):
            await cog.factcheck_refresh.callback(cog, ctx)
        done = status.edit.await_args.kwargs["embed"]
        self.assertEqual(done.title, "✅  Context refresh complete")
        fields = {f.name: f.value for f in done.fields}
        self.assertEqual(fields["Stored (has text)"], "205")
        self.assertEqual(fields["New rows"], "205")
        self.assertEqual(fields["Skipped"], "1 bot · 1 no-text (image/embed) · 1 excluded-user")
        self.assertIn("Scanned **3/6** channels (1 no read-history perm, 2 excluded)", done.description)
        self.assertGreater(status.edit.await_count, 2)  # live progress edits
        self.assertEqual(self.execute("SELECT task_type FROM bulk_task_log")[0][0], "factcheck_backfill")

    async def test_final_edit_failure_falls_back_to_send_and_db_errors_tolerated(self):
        cog = _cog()
        ctx, status = _status_ctx()
        ctx.guild = SimpleNamespace(id=1, me=object(), text_channels=[], voice_channels=[], stage_channels=[], threads=[])
        status.edit.side_effect = RuntimeError("deleted")
        cog._prune_context_store = AsyncMock(side_effect=RuntimeError("prune"))
        with override_config({"factcheck.context.backfill_channel_delay": 0}), \
                patch("cogs.fact_check.database.count_message_context", side_effect=RuntimeError), \
                patch("cogs.fact_check.database.log_bulk_task", side_effect=RuntimeError), \
                self.assertLogs("cogs.fact_check", level="WARNING"):
            await cog.factcheck_refresh.callback(cog, ctx)
        self.assertEqual(ctx.send.await_args.kwargs["embed"].title, "✅  Context refresh complete")


if __name__ == "__main__":
    unittest.main()

"""Context store writes/reads and schema migrations (database/factcheck.py, database/schema.py)."""
import unittest
from unittest.mock import patch

import database
from database import connection, schema

from tests.db_case import TempDBTestCase


class ContextWriteTests(TempDBTestCase):
    def test_log_truncates_and_is_idempotent(self):
        database.log_context_message(1, 10, 500, 2, "bob", "x" * 50, max_stored_chars=10)
        database.log_context_message(1, 10, 500, 2, "bob", "different")
        rows = self.execute("SELECT content, recorded_at FROM message_context")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], "x" * 10)
        self.assertTrue(rows[0]["recorded_at"])

    def test_bulk_log_truncates_and_skips_empty_batches(self):
        database.bulk_log_context_messages([])
        database.bulk_log_context_messages([
            (1, 10, 1, 2, "a", "y" * 30, None),
            (1, 10, 2, 2, "a", "short", "2026-01-01T00:00:00"),
            (1, 10, 2, 2, "a", "dup", "2026-01-01T00:00:00"),
        ], max_stored_chars=20)
        rows = {r["message_id"]: r["content"] for r in self.execute("SELECT * FROM message_context")}
        self.assertEqual(rows, {1: "y" * 20, 2: "short"})
        self.assertEqual(database.count_message_context(1), 2)
        self.assertEqual(database.count_message_context(2), 0)

    def test_upsert_empty_is_zero(self):
        self.assertEqual(database.upsert_embeddings([]), 0)

    def test_pending_with_zero_limit_is_empty(self):
        database.log_context_message(1, 10, 1, 2, "a", "hello")
        self.assertEqual(database.get_pending_context_rows(0, "m", 4), [])

    def test_count_embeddings_across_all_guilds(self):
        database.log_context_message(1, 10, 1, 2, "a", "hello")
        database.upsert_embeddings([(1, "m", 4, b"\0" * 16)])
        self.assertEqual(database.count_embeddings(None, "m", 4), 1)
        self.assertEqual(database.count_embeddings(None, "other", 4), 0)


class RecencyTierTests(TempDBTestCase):
    def setUp(self):
        super().setUp()
        database.bulk_log_context_messages([
            (1, 10, 1, 2, "a", "old same channel", "2026-01-01T00:00:00"),
            (1, 10, 2, 2, "a", "new same channel", "2026-01-03T00:00:00"),
            (1, 11, 3, 2, "a", "other channel", "2026-01-02T00:00:00"),
            (1, 10, 4, 2, "a", "too old", "2025-01-01T00:00:00"),
            (2, 10, 5, 2, "a", "other guild", "2026-01-03T00:00:00"),
        ])

    def test_recent_context_same_channel_first_then_wide(self):
        rows = database.get_recent_context(1, 10, 5, 5, "2025-12-01T00:00:00")
        self.assertEqual([r["message_id"] for r in rows], [2, 1, 2, 3, 1])

    def test_two_tier_dedupes_excludes_trigger_and_caps(self):
        recency, relevance = database.get_two_tier_context(
            1, 10, 5, 2, "2025-12-01T00:00:00", trigger_id=2,
            match_query=None, arch_max=5, rel_since=None, min_score=0.0)
        self.assertEqual([r["message_id"] for r in recency], [1, 3])
        self.assertEqual(relevance, [])

    def test_two_tier_passes_seen_ids_to_relevance(self):
        with patch("database.factcheck.get_relevant_history", return_value=["hit"]) as rel:
            _, relevance = database.get_two_tier_context(
                1, 10, 5, 5, "2025-12-01T00:00:00", trigger_id=99,
                match_query='"word"', arch_max=3, rel_since="x", min_score=1.5)
        self.assertEqual(relevance, ["hit"])
        args = rel.call_args.args
        self.assertEqual(args[0:2], (1, '"word"'))
        self.assertEqual(args[3], {99, 1, 2, 3})
        self.assertEqual(args[4:], ("x", 1.5))


class RelevanceTierTests(TempDBTestCase):
    def test_no_query_or_no_fts_is_empty(self):
        self.assertEqual(database.get_relevant_history(1, "", 5), [])
        with patch("database.factcheck.fts5_available", return_value=False):
            self.assertEqual(database.get_relevant_history(1, "word", 5), [])

    @unittest.skipUnless(connection.fts5_available(), "SQLite build lacks FTS5")
    def test_bm25_search_with_filters(self):
        database.bulk_log_context_messages([
            (1, 10, 1, 2, "a", "the moon landing was real", "2026-01-01T00:00:00"),
            (1, 10, 2, 2, "a", "moon moon moon", "2026-01-02T00:00:00"),
            (1, 10, 3, 2, "a", "unrelated chatter", "2026-01-03T00:00:00"),
            (2, 10, 4, 2, "a", "moon in another guild", "2026-01-03T00:00:00"),
        ])
        rows = database.get_relevant_history(1, "moon", 5)
        self.assertEqual(sorted(r["message_id"] for r in rows), [1, 2])
        rows = database.get_relevant_history(1, "moon", 5, exclude_ids={2})
        self.assertEqual([r["message_id"] for r in rows], [1])
        rows = database.get_relevant_history(1, "moon", 5, since_iso="2026-01-02T00:00:00")
        self.assertEqual([r["message_id"] for r in rows], [2])
        self.assertEqual(len(database.get_relevant_history(1, "moon", 1)), 1)
        self.assertEqual(database.get_relevant_history(1, "moon", 5, min_score=1e9), [])

    @unittest.skipUnless(connection.fts5_available(), "SQLite build lacks FTS5")
    def test_malformed_match_query_is_swallowed(self):
        self.assertEqual(database.get_relevant_history(1, 'AND OR "', 5), [])


class SchemaMigrationTests(TempDBTestCase):
    def test_init_db_is_idempotent(self):
        database.init_db()
        self.assertEqual(self.execute("PRAGMA user_version")[0][0], schema._SCHEMA_VERSION)

    def test_migrations_backfill_words_and_strip_timezones(self):
        with database.get_conn() as conn:
            conn.execute("PRAGMA user_version = 0")
            conn.execute("INSERT INTO message_events (guild_id, channel_id, user_id, recorded_at, word_count) "
                         "VALUES (1, 10, 100, '2026-01-01T10:00:00+00:00', 7)")
            conn.execute("INSERT INTO scheduler_state (key, last_run) VALUES ('k', '2026-01-01T00:00:00Z')")
            conn.execute("INSERT INTO user_activity_daily (guild_id, user_id, date, message_count, total_words) "
                         "VALUES (1, 100, '2026-01-01', 1, 0)")
            conn.execute("INSERT INTO channel_activity_daily (guild_id, channel_id, date, message_count, "
                         "unique_users, total_words) VALUES (1, 10, '2026-01-01', 1, 1, 0)")
        with self.assertLogs("database.schema", level="INFO"):
            schema._run_migrations()
        self.assertEqual(self.execute("SELECT recorded_at FROM message_events")[0][0], "2026-01-01T10:00:00")
        self.assertEqual(self.execute("SELECT last_run FROM scheduler_state")[0][0], "2026-01-01T00:00:00")
        self.assertEqual(self.execute("SELECT total_words FROM user_activity_daily")[0][0], 7)
        self.assertEqual(self.execute("SELECT total_words FROM channel_activity_daily")[0][0], 7)
        self.assertEqual(self.execute("PRAGMA user_version")[0][0], schema._SCHEMA_VERSION)

    def test_timestamp_migration_with_nothing_to_do(self):
        schema._migrate_timestamps()

    def test_fts_init_is_a_noop_without_fts5(self):
        with patch("database.schema.fts5_available", return_value=False):
            schema._init_message_context_fts()

    @unittest.skipUnless(connection.fts5_available(), "SQLite build lacks FTS5")
    def test_fts_index_rebuilt_over_existing_rows(self):
        database.log_context_message(1, 10, 1, 2, "a", "pre-existing moon text")
        with database.get_conn() as conn:
            conn.executescript("DROP TRIGGER message_context_ai; DROP TRIGGER message_context_ad; "
                               "DROP TABLE message_context_fts;")
        schema._init_message_context_fts()
        self.assertEqual(len(database.get_relevant_history(1, "moon", 5)), 1)

    def test_init_failure_is_logged_and_raised(self):
        with patch("database.schema._init_message_context_fts", side_effect=RuntimeError("bad")), \
                self.assertLogs("database.schema", level="CRITICAL"):
            with self.assertRaises(RuntimeError):
                database.init_db()


if __name__ == "__main__":
    unittest.main()

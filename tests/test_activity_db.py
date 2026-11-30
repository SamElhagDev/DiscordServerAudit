"""Stats write path, audit runs, and scheduler state against a real temporary database."""
import datetime
import unittest
from unittest.mock import patch

import database
from database import common

from tests.db_case import TempDBTestCase


def _iso(dt: datetime.datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


class CommonHelperTests(unittest.TestCase):
    def test_now_and_today_formats(self):
        self.assertRegex(common._now(), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        self.assertRegex(common._today(), r"^\d{4}-\d\d-\d\d$")

    def test_cutoffs_are_in_the_past(self):
        self.assertLess(common._cutoff_datetime(1), common._now())
        self.assertLess(common._cutoff_date(1), common._today())
        self.assertIs(common._days_ago, common._cutoff_datetime)

    def test_gini_edge_cases(self):
        self.assertEqual(common._gini([]), 0.0)
        self.assertEqual(common._gini([5]), 0.0)
        self.assertEqual(common._gini([0, 0, 0]), 0.0)
        self.assertEqual(common._gini([3, 3, 3]), 0.0)

    def test_gini_unequal(self):
        self.assertGreater(common._gini([0, 0, 100]), 0.5)


class MessageAndMemberEventTests(TempDBTestCase):
    def test_log_message_event_and_clear_recent(self):
        database.log_message_event(1, 10, 100, 5)
        database.log_member_event(1, 100, "join")
        self.assertEqual(len(self.execute("SELECT * FROM message_events")), 1)
        self.assertEqual(len(self.execute("SELECT * FROM member_events")), 1)

        database.clear_recent_events(1, "2000-01-01T00:00:00")

        self.assertEqual(self.execute("SELECT * FROM message_events"), [])
        self.assertEqual(self.execute("SELECT * FROM member_events"), [])

    def test_clear_recent_keeps_older_events_and_other_guilds(self):
        database.bulk_log_message_events([
            (1, 10, 100, "2020-01-01T00:00:00", 1),
            (1, 10, 100, "2030-01-01T00:00:00", 1),
            (2, 20, 200, "2030-01-01T00:00:00", 1),
        ])
        database.clear_recent_events(1, "2025-01-01T00:00:00")
        rows = self.execute("SELECT guild_id, recorded_at FROM message_events ORDER BY guild_id")
        self.assertEqual([(r[0], r[1]) for r in rows],
                         [(1, "2020-01-01T00:00:00"), (2, "2030-01-01T00:00:00")])

    def test_bulk_member_events(self):
        database.bulk_log_member_events([
            (1, 100, "join", "2026-01-01T00:00:00"),
            (1, 101, "leave", "2026-01-02T00:00:00"),
        ])
        self.assertEqual(len(self.execute("SELECT * FROM member_events")), 2)

    def test_member_snapshot(self):
        database.save_member_snapshot(1, 50, 10, 2, 3, 1)
        row = self.execute("SELECT * FROM member_snapshots")[0]
        self.assertEqual((row["total_members"], row["online_members"], row["bot_count"],
                          row["boost_count"], row["boost_tier"]), (50, 10, 2, 3, 1))


class ReactionTests(TempDBTestCase):
    def _row(self, user_id):
        rows = self.execute(
            "SELECT reactions_given, reactions_received FROM user_activity_daily WHERE user_id = ?",
            (user_id,))
        return tuple(rows[0]) if rows else None

    def test_increment_counts_given_and_received(self):
        database.increment_reaction(1, 100, 200, "2026-01-01")
        database.increment_reaction(1, 100, 200, "2026-01-01")
        self.assertEqual(self._row(100), (2, 0))
        self.assertEqual(self._row(200), (0, 2))

    def test_self_reaction_is_not_received(self):
        database.increment_reaction(1, 100, 100, "2026-01-01")
        self.assertEqual(self._row(100), (1, 0))

    def test_missing_author_only_counts_given(self):
        database.increment_reaction(1, 100, None)
        self.assertEqual(self._row(100), (1, 0))

    def test_decrement_never_goes_negative(self):
        database.increment_reaction(1, 100, 200, "2026-01-01")
        database.decrement_reaction(1, 100, 200, "2026-01-01")
        database.decrement_reaction(1, 100, 200, "2026-01-01")
        self.assertEqual(self._row(100), (0, 0))
        self.assertEqual(self._row(200), (0, 0))

    def test_decrement_without_prior_row(self):
        database.decrement_reaction(1, 100, 200)
        self.assertEqual(self._row(100), (0, 0))
        self.assertEqual(self._row(200), (0, 0))

    def test_bulk_reactions_received_upserts(self):
        database.bulk_log_reactions_received(1, {(100, "2026-01-01"): 3})
        database.bulk_log_reactions_received(1, {(100, "2026-01-01"): 7})
        self.assertEqual(self._row(100), (0, 7))


class VoiceSessionTests(TempDBTestCase):
    def test_start_then_end_records_duration(self):
        database.start_voice_session(1, 10, 100)
        database.end_voice_session(1, 100)
        row = self.execute("SELECT left_at, duration_seconds FROM voice_sessions")[0]
        self.assertIsNotNone(row["left_at"])
        self.assertGreaterEqual(row["duration_seconds"], 0)

    def test_end_without_open_session_is_a_noop(self):
        database.end_voice_session(1, 100)
        self.assertEqual(self.execute("SELECT * FROM voice_sessions"), [])

    def test_orphans_are_closed_and_long_ones_capped(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        with database.get_conn() as conn:
            conn.execute("INSERT INTO voice_sessions (guild_id, channel_id, user_id, joined_at) VALUES (1, 10, 100, ?)",
                         (_iso(now - datetime.timedelta(minutes=5)),))
            conn.execute("INSERT INTO voice_sessions (guild_id, channel_id, user_id, joined_at) VALUES (1, 10, 101, ?)",
                         (_iso(now - datetime.timedelta(days=2)),))
        database.close_orphaned_voice_sessions()
        rows = {r["user_id"]: r["duration_seconds"]
                for r in self.execute("SELECT user_id, duration_seconds FROM voice_sessions")}
        self.assertLess(rows[100], 600)
        self.assertEqual(rows[101], database._MAX_ORPHAN_DURATION)

    def test_no_orphans_is_quiet(self):
        database.close_orphaned_voice_sessions()
        self.assertEqual(self.execute("SELECT * FROM voice_sessions"), [])


class RollupAndPruneTests(TempDBTestCase):
    def test_rollups_aggregate_messages_words_and_voice(self):
        database.bulk_log_message_events([
            (1, 10, 100, "2026-01-01T10:00:00", 3),
            (1, 10, 100, "2026-01-01T11:00:00", 4),
            (1, 11, 101, "2026-01-01T12:00:00", 5),
        ])
        with database.get_conn() as conn:
            conn.execute("INSERT INTO voice_sessions (guild_id, channel_id, user_id, joined_at, left_at, duration_seconds) "
                         "VALUES (1, 50, 100, '2026-01-01T09:00:00', '2026-01-01T10:00:00', 3600)")
        database.rollup_user_activity(1, "2026-01-01")
        database.rollup_channel_activity(1, "2026-01-01")

        users = {r["user_id"]: (r["message_count"], r["total_words"], r["voice_minutes"])
                 for r in self.execute("SELECT * FROM user_activity_daily")}
        self.assertEqual(users[100], (2, 7, 60))
        self.assertEqual(users[101], (1, 5, 0))
        chans = {r["channel_id"]: (r["message_count"], r["unique_users"], r["total_words"])
                 for r in self.execute("SELECT * FROM channel_activity_daily")}
        self.assertEqual(chans[10], (2, 1, 7))
        self.assertEqual(chans[11], (1, 1, 5))

    def test_rollup_is_idempotent(self):
        database.bulk_log_message_events([(1, 10, 100, "2026-01-01T10:00:00", 3)])
        database.rollup_user_activity(1, "2026-01-01")
        database.rollup_user_activity(1, "2026-01-01")
        self.assertEqual(self.execute("SELECT message_count FROM user_activity_daily")[0][0], 1)

    def test_prune_old_events(self):
        database.bulk_log_message_events([
            (1, 10, 100, "2000-01-01T00:00:00", 1),
            (1, 10, 100, database._now(), 1),
        ])
        with database.get_conn() as conn:
            conn.execute("INSERT INTO voice_sessions (guild_id, channel_id, user_id, joined_at, left_at, duration_seconds) "
                         "VALUES (1, 50, 100, '2000-01-01T00:00:00', '2000-01-01T01:00:00', 3600)")
            conn.execute("INSERT INTO voice_sessions (guild_id, channel_id, user_id, joined_at) "
                         "VALUES (1, 50, 101, '2000-01-01T00:00:00')")
        database.prune_old_events(30)
        self.assertEqual(len(self.execute("SELECT * FROM message_events")), 1)
        # The still-open session survives so it can be closed properly.
        self.assertEqual([r["user_id"] for r in self.execute("SELECT user_id FROM voice_sessions")], [101])


class AuditStoreTests(TempDBTestCase):
    def test_audit_run_findings_roundtrip(self):
        run_id = database.start_audit_run("security", 1, "tester")
        database.add_finding(run_id, "high", "perm", "too many admins")
        database.add_finding(run_id, "low", "roles", "unused role")
        database.finalize_audit_run(run_id, 2)

        findings = database.get_recent_findings(1, "security")
        self.assertEqual(sorted(f["description"] for f in findings), ["too many admins", "unused role"])
        self.assertEqual(self.execute("SELECT finding_count FROM audit_runs")[0][0], 2)
        self.assertEqual(database.get_recent_findings(1, "server"), [])
        self.assertEqual(database.get_recent_findings(2, "security"), [])

    def test_recent_findings_limit(self):
        run_id = database.start_audit_run("server", 1)
        for i in range(5):
            database.add_finding(run_id, "low", "c", f"d{i}")
        self.assertEqual(len(database.get_recent_findings(1, "server", limit=3)), 3)

    def test_bulk_task_log(self):
        database.log_bulk_task("purge", "alice", 1, "deleted 5")
        row = self.execute("SELECT task_type, performed_by, details FROM bulk_task_log")[0]
        self.assertEqual(tuple(row), ("purge", "alice", "deleted 5"))

    def test_last_run_roundtrip(self):
        self.assertIsNone(database.get_last_run("k"))
        database.set_last_run("k")
        ts = database.get_last_run("k")
        self.assertIsNotNone(ts.tzinfo)
        database.set_last_run("k")  # upsert
        self.assertEqual(len(self.execute("SELECT * FROM scheduler_state")), 1)

    def test_last_run_tz_aware_value_kept(self):
        with database.get_conn() as conn:
            conn.execute("INSERT INTO scheduler_state (key, last_run) VALUES ('k', '2026-01-01T00:00:00+00:00')")
        self.assertEqual(database.get_last_run("k"),
                         datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc))


class ConnectionTests(TempDBTestCase):
    def test_get_conn_rolls_back_on_error(self):
        with self.assertRaises(RuntimeError), self.assertLogs("database.connection", level="ERROR"):
            with database.get_conn() as conn:
                conn.execute("INSERT INTO scheduler_state (key, last_run) VALUES ('x', 'y')")
                raise RuntimeError("boom")
        self.assertEqual(self.execute("SELECT * FROM scheduler_state"), [])

    def test_close_db_twice_is_safe(self):
        database.close_db()
        database.close_db()

    def test_fts5_probe_failure_is_cached_false(self):
        from database import connection
        orig = connection._fts5_available
        try:
            connection._fts5_available = None
            with patch("database.connection.sqlite3.connect", side_effect=RuntimeError("no fts")), \
                    self.assertLogs("database.connection", level="WARNING"):
                self.assertFalse(connection.fts5_available())
            self.assertFalse(connection.fts5_available())
        finally:
            connection._fts5_available = orig


class RunHelperTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_executes_in_thread(self):
        self.assertEqual(await database.run(lambda a, b=0: a + b, 2, b=3), 5)


if __name__ == "__main__":
    unittest.main()

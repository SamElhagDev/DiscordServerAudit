"""Analytics read queries (database/stats_read.py) against seeded temporary data."""
import datetime
import unittest

import database

from tests.db_case import TempDBTestCase

G = 1
ALICE, BOB, CAROL = 100, 101, 102
GENERAL, RANDOM, VOICE = 10, 11, 50


def _ago(days=0, hours=0, minutes=0):
    dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days, hours=hours, minutes=minutes)
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def seed_guild():
    """Seed guild G: Alice posts daily in #general, Bob occasionally in #random, Carol is in voice."""
    events = []
    # Alice: 2 messages/day for the last 6 days (today included), 5 words each.
    for d in range(6):
        events += [(G, GENERAL, ALICE, _ago(days=d, minutes=1), 5),
                   (G, GENERAL, ALICE, _ago(days=d, minutes=2), 5)]
    # Bob: one message 3 and 20 days ago (inside the 30-day window, split across halves).
    events += [(G, RANDOM, BOB, _ago(days=3, minutes=3), 10),
               (G, RANDOM, BOB, _ago(days=20, minutes=3), 10)]
    # Another guild's activity must never leak in.
    events += [(2, 99, 999, _ago(minutes=5), 50)]
    database.bulk_log_message_events(events)

    with database.get_conn() as conn:
        for user, mins, days in ((ALICE, 3, 1), (ALICE, 10, 2), (BOB, 20, 2), (ALICE, 45, 3),
                                 (BOB, 90, 4), (ALICE, 180, 5)):
            conn.execute(
                "INSERT INTO voice_sessions (guild_id, channel_id, user_id, joined_at, left_at, duration_seconds) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (G, VOICE, user, _ago(days=days, hours=1), _ago(days=days), mins * 60))
        # An open session (Carol is in voice right now).
        conn.execute("INSERT INTO voice_sessions (guild_id, channel_id, user_id, joined_at) VALUES (?, ?, ?, ?)",
                     (G, VOICE, CAROL, _ago(minutes=30)))

    database.bulk_log_member_events([
        (G, ALICE, "join", _ago(days=10)),
        (G, BOB, "join", _ago(days=9)),
        (G, CAROL, "join", _ago(days=2)),
        (G, 103, "leave", _ago(days=1)),
        (G, 104, "ban", _ago(days=1)),
    ])
    with database.get_conn() as conn:
        conn.execute("INSERT INTO member_snapshots (guild_id, recorded_at, total_members, online_members, "
                     "bot_count, boost_count, boost_tier) VALUES (?, ?, 20, 5, 1, 0, 0)", (G, _ago(days=2)))
        conn.execute("INSERT INTO member_snapshots (guild_id, recorded_at, total_members, online_members, "
                     "bot_count, boost_count, boost_tier) VALUES (?, ?, 22, 6, 1, 0, 0)", (G, _ago(days=1)))

    for d in range(25):
        date = _ago(days=d)[:10]
        database.rollup_user_activity(G, date)
        database.rollup_channel_activity(G, date)
    database.increment_reaction(G, BOB, ALICE)
    database.increment_reaction(G, BOB, ALICE)


class EmptyGuildTests(TempDBTestCase):
    """Every read must cope with a guild that has no data at all."""

    def test_all_reads_return_zero_shaped_results(self):
        self.assertEqual(database.get_server_stats_summary(G, 30),
                         {"messages": 0, "voice_seconds": 0, "active_users": 0,
                          "active_channels": 0, "reactions": 0})
        self.assertEqual(database.get_top_users(G, 30), [])
        self.assertEqual(database.get_top_channels(G, 30), [])
        self.assertEqual(database.get_peak_hours(G, 30), [])
        self.assertEqual(database.get_daily_activity(G, 30), [])
        us = database.get_user_stats(G, ALICE, 30)
        self.assertEqual((us["message_count"], us["voice_minutes"], us["top_channel_id"]), (0, 0, None))
        cs = database.get_channel_stats(G, GENERAL, 30)
        self.assertEqual((cs["message_count"], cs["unique_users"], cs["peak_hour"]), (0, 0, None))
        self.assertEqual(database.get_voice_leaderboard(G, 30), [])
        self.assertEqual(database.get_voice_channel_stats(G, 30), [])
        self.assertEqual(database.get_member_growth(G, 30), [])
        self.assertEqual(database.get_member_events_summary(G, 30), {"joins": 0, "leaves": 0, "daily": []})
        self.assertEqual(database.get_dau_wau_mau(G, 30),
                         {"dau": 0, "wau": 0, "mau": 0, "dau_wau": 0, "dau_mau": 0})
        self.assertEqual(database.get_server_word_stats(G, 30), {"total_words": 0, "avg_words_per_msg": 0})
        self.assertEqual(database.get_weekday_weekend_split(G, 30),
                         {"weekday_msgs": 0, "weekend_msgs": 0, "ratio": 0})
        self.assertEqual(database.get_channel_growth_trends(G, 30), [])
        self.assertEqual(database.get_activity_diversity(G, 30), {"gini": 0, "top3_share": 0})
        self.assertEqual(database.get_message_velocity(G, 30),
                         {"current_rate": 0, "prior_rate": 0, "change_pct": 0})
        self.assertEqual(database.get_user_word_stats(G, ALICE, 30), {"total_words": 0, "avg_words": 0})
        self.assertEqual(sum(h["count"] for h in database.get_user_active_hours(G, ALICE, 30)), 0)
        self.assertEqual(database.get_user_streaks(G, ALICE, 30),
                         {"current": 0, "longest": 0, "active_days": 0, "total_days": 30})
        self.assertEqual(database.get_user_weekday_split(G, ALICE, 30), {"weekday": 0, "weekend": 0})
        self.assertEqual(database.get_user_rank(G, ALICE, 30), {"msg_rank": 0, "voice_rank": 0, "total_users": 0})
        self.assertEqual(database.get_user_dormancy(G, ALICE), {"days_since_last": -1, "last_date": None})
        self.assertEqual(database.get_user_engagement_ratios(G, ALICE, 30),
                         {"reaction_per_msg": 0, "received_per_msg": 0})
        self.assertEqual(database.get_channel_word_stats(G, GENERAL, 30), {"total_words": 0, "avg_words": 0})
        self.assertEqual(len(database.get_channel_hourly_heatmap(G, GENERAL, 30)), 24)
        self.assertEqual(database.get_channel_user_concentration(G, GENERAL, 30), {"top3_share": 0, "gini": 0})
        self.assertEqual(database.get_channel_weekday_split(G, GENERAL, 30), {"weekday": 0, "weekend": 0})
        self.assertEqual(database.get_channel_density(G, GENERAL, 30), {"msgs_per_user": 0})
        self.assertEqual(database.get_channel_growth(G, GENERAL, 30),
                         {"current": 0, "previous": 0, "change_pct": 0})
        self.assertEqual(database.get_voice_session_distribution(G, 30)["count"], 0)
        self.assertEqual(len(database.get_voice_day_of_week(G, 30)), 7)
        self.assertEqual(len(database.get_voice_peak_hours(G, 30)), 24)
        self.assertEqual(database.get_user_voice_session_count(G, ALICE, 30), 0)
        self.assertEqual(database.get_churn_metrics(G, 30), {"churn_rate": 0, "ban_rate": 0, "turnover": 0})
        self.assertEqual(sum(d["count"] for d in database.get_join_day_distribution(G, 30)), 0)
        self.assertEqual(database.get_per_channel_peak_hours(G, 30), [])
        hw = database.get_hourly_weekday_weekend(G, 30)
        self.assertEqual(len(hw["weekday"]), 24)
        self.assertEqual(len(hw["weekend"]), 24)
        for cat in ("messages", "voice", "social", "engagement", "bogus"):
            self.assertEqual(database.get_leaderboard(G, 30, cat), [])


class SeededGuildTests(TempDBTestCase):
    """A small guild: Alice posts daily in #general, Bob occasionally in #random, Carol is quiet."""

    def setUp(self):
        super().setUp()
        seed_guild()

    def test_server_summary(self):
        s = database.get_server_stats_summary(G, 30)
        self.assertEqual(s["messages"], 14)
        self.assertEqual(s["active_users"], 2)
        self.assertEqual(s["active_channels"], 2)
        self.assertEqual(s["reactions"], 2)
        self.assertEqual(s["voice_seconds"], (3 + 10 + 20 + 45 + 90 + 180) * 60)

    def test_top_users_and_channels(self):
        self.assertEqual([tuple(r) for r in database.get_top_users(G, 30)], [(ALICE, 12), (BOB, 2)])
        self.assertEqual([tuple(r) for r in database.get_top_channels(G, 30, limit=1)], [(GENERAL, 12)])

    def test_peak_and_daily(self):
        self.assertEqual(sum(r["count"] for r in database.get_peak_hours(G, 30)), 14)
        daily = database.get_daily_activity(G, 30)
        self.assertEqual(sum(r["messages"] for r in daily), 14)

    def test_user_stats(self):
        s = database.get_user_stats(G, ALICE, 30)
        self.assertEqual(s["message_count"], 12)
        self.assertEqual(s["top_channel_id"], GENERAL)
        self.assertEqual(s["channel_breakdown"], [(GENERAL, 12)])
        self.assertEqual(s["reactions_received"], 2)
        self.assertGreaterEqual(s["voice_minutes"], 3 + 10 + 45 + 180)
        carol = database.get_user_stats(G, CAROL, 30)
        self.assertGreaterEqual(carol["voice_minutes"], 29)  # counted from the open session

    def test_channel_stats(self):
        s = database.get_channel_stats(G, GENERAL, 30)
        self.assertEqual(s["message_count"], 12)
        self.assertEqual(s["unique_users"], 1)
        self.assertEqual(s["top_users"], [(ALICE, 12)])
        self.assertIsNotNone(s["peak_hour"])

    def test_voice_reads(self):
        lb = database.get_voice_leaderboard(G, 30)
        self.assertEqual(lb[0]["user_id"], ALICE)
        self.assertEqual(database.get_voice_channel_stats(G, 30)[0]["channel_id"], VOICE)
        dist = database.get_voice_session_distribution(G, 30)
        self.assertEqual(dist["count"], 6)
        self.assertEqual(dist["buckets"], {"<5m": 1, "5-15m": 1, "15-30m": 1, "30-60m": 1, "1-2h": 1, "2h+": 1})
        self.assertEqual(dist["max"], 180 * 60)
        self.assertEqual(sum(d["sessions"] for d in database.get_voice_day_of_week(G, 30)), 6)
        self.assertEqual(sum(h["sessions"] for h in database.get_voice_peak_hours(G, 30)), 6)
        self.assertEqual(database.get_user_voice_session_count(G, ALICE, 30), 4)

    def test_member_reads(self):
        self.assertEqual([r["total_members"] for r in database.get_member_growth(G, 30)], [20, 22])
        summary = database.get_member_events_summary(G, 30)
        self.assertEqual((summary["joins"], summary["leaves"]), (3, 1))
        self.assertTrue(summary["daily"])
        churn = database.get_churn_metrics(G, 30)
        self.assertEqual(churn["turnover"], 2)
        self.assertEqual(churn["ban_rate"], 50.0)
        self.assertEqual(churn["churn_rate"], round(2 / 22 * 100, 1))
        self.assertEqual(sum(d["count"] for d in database.get_join_day_distribution(G, 30)), 3)

    def test_engagement_reads(self):
        dau = database.get_dau_wau_mau(G, 30)
        # Bob's reactions today give him a row, so both users count as active today.
        self.assertEqual(dau["dau"], 2)
        self.assertEqual(dau["wau"], 2)
        self.assertEqual(dau["mau"], 2)
        self.assertEqual(dau["dau_wau"], 1.0)
        words = database.get_server_word_stats(G, 30)
        self.assertEqual(words["total_words"], 12 * 5 + 2 * 10)
        split = database.get_weekday_weekend_split(G, 30)
        self.assertEqual(split["weekday_msgs"] + split["weekend_msgs"], 14)
        div = database.get_activity_diversity(G, 30)
        self.assertEqual(div["top3_share"], 100.0)
        self.assertGreater(div["gini"], 0)
        # Two-day window: 4 messages in the last day vs 2 in the day before.
        vel = database.get_message_velocity(G, 2)
        self.assertEqual(vel, {"current_rate": 0.2, "prior_rate": 0.1, "change_pct": 100.0})

    def test_growth_trends_sorted_by_change(self):
        trends = database.get_channel_growth_trends(G, 30)
        self.assertEqual({t["channel_id"] for t in trends}, {GENERAL, RANDOM})
        self.assertEqual(trends, sorted(trends, key=lambda t: t["change_pct"], reverse=True))
        # #random has one message in each half: 0% change.
        self.assertEqual(next(t for t in trends if t["channel_id"] == RANDOM)["change_pct"], 0.0)
        # A zero-day window collapses both halves.
        self.assertIsInstance(database.get_channel_growth_trends(G, 1), list)

    def test_user_profile_reads(self):
        self.assertEqual(database.get_user_word_stats(G, ALICE, 30), {"total_words": 60, "avg_words": 5.0})
        self.assertEqual(sum(h["count"] for h in database.get_user_active_hours(G, ALICE, 30)), 12)
        streaks = database.get_user_streaks(G, ALICE, 30)
        self.assertEqual(streaks["current"], 6)
        self.assertEqual(streaks["longest"], 6)
        self.assertEqual(streaks["active_days"], 6)
        split = database.get_user_weekday_split(G, ALICE, 30)
        self.assertEqual(split["weekday"] + split["weekend"], 12)
        rank = database.get_user_rank(G, ALICE, 30)
        self.assertEqual(rank["msg_rank"], 1)
        self.assertEqual(rank["total_users"], 2)
        self.assertEqual(database.get_user_rank(G, BOB, 30)["msg_rank"], 2)
        self.assertEqual(database.get_user_dormancy(G, ALICE)["days_since_last"], 0)
        self.assertEqual(database.get_user_dormancy(G, BOB)["days_since_last"], 3)
        ratios = database.get_user_engagement_ratios(G, ALICE, 30)
        self.assertEqual(ratios["received_per_msg"], round(2 / 12, 2))
        self.assertEqual(database.get_user_engagement_ratios(G, BOB, 30)["reaction_per_msg"], 1.0)

    def test_streak_counts_from_yesterday_when_today_is_quiet(self):
        # Bob was active only 3 and 20 days ago: no current streak.
        self.assertEqual(database.get_user_streaks(G, BOB, 30)["current"], 0)
        self.assertEqual(database.get_user_streaks(G, BOB, 30)["longest"], 1)

    def test_channel_profile_reads(self):
        self.assertEqual(database.get_channel_word_stats(G, GENERAL, 30), {"total_words": 60, "avg_words": 5.0})
        self.assertEqual(sum(h["count"] for h in database.get_channel_hourly_heatmap(G, GENERAL, 30)), 12)
        conc = database.get_channel_user_concentration(G, GENERAL, 30)
        self.assertEqual(conc, {"top3_share": 100.0, "gini": 0.0})
        split = database.get_channel_weekday_split(G, GENERAL, 30)
        self.assertEqual(split["weekday"] + split["weekend"], 12)
        self.assertEqual(database.get_channel_density(G, GENERAL, 30), {"msgs_per_user": 2.0})
        growth = database.get_channel_growth(G, GENERAL, 30)
        self.assertEqual((growth["current"], growth["previous"], growth["change_pct"]), (12, 0, 100.0))
        rnd = database.get_channel_growth(G, RANDOM, 30)
        self.assertEqual(rnd["change_pct"], 0.0)

    def test_per_channel_peaks_and_hour_split(self):
        peaks = database.get_per_channel_peak_hours(G, 30)
        self.assertEqual([p["channel_id"] for p in peaks], [GENERAL, RANDOM])
        self.assertEqual(peaks[0]["total_msgs"], 12)
        hw = database.get_hourly_weekday_weekend(G, 30)
        self.assertEqual(sum(h["count"] for h in hw["weekday"]) + sum(h["count"] for h in hw["weekend"]), 14)

    def test_leaderboards(self):
        self.assertEqual(database.get_leaderboard(G, 30, "messages")[0], {"user_id": ALICE, "value": 12})
        self.assertEqual(database.get_leaderboard(G, 30, "voice")[0]["user_id"], ALICE)
        self.assertEqual(database.get_leaderboard(G, 30, "social")[0], {"user_id": BOB, "value": 2})
        eng = database.get_leaderboard(G, 30, "engagement")
        self.assertEqual(eng[0]["user_id"], ALICE)
        self.assertEqual(database.get_leaderboard(G, 30, "unknown"), [])


if __name__ == "__main__":
    unittest.main()

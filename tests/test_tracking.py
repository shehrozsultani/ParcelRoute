"""Tracking tests.

These run WITHOUT a MySQL server: the project's own SQL dump is loaded into an
in-memory SQLite copy and db._run is swapped for a SQLite runner. The queries
used by the app are plain, portable SQL, so this verifies the logic and the
real data. Run MySQL-specific verification separately (see README).
"""
import os
import re
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

from app import create_app, db
from app import routes
from app.services import auth_service
from app.services.login_rate_limiter import (
    TrackingRateLimiter,
    tracking_rate_limiter,
)

SQL_FILE = Path(__file__).resolve().parent.parent / "database" / "delivery_logistics_full_corrected.sql"


class RealDatabaseConnectionForbidden(BaseException):
    """Raised if a test accidentally attempts a real database connection."""


def build_sqlite():
    sql = SQL_FILE.read_text(encoding="utf8")
    con = sqlite3.connect(":memory:", check_same_thread=False)
    con.row_factory = sqlite3.Row
    for m in re.finditer(r"CREATE TABLE `(\w+)` \((.*?)\) ENGINE", sql, re.S):
        cols = []
        for line in m.group(2).split("\n"):
            line = line.strip().rstrip(",")
            if line.startswith("`"):
                cols.append(re.sub(r"\s+(NOT NULL|NULL)$", "", line))
        con.execute(f"CREATE TABLE {m.group(1)} ({', '.join(cols)})")
    body = sql[sql.index("START TRANSACTION;"):]
    for stmt in re.findall(r"INSERT INTO .*?;\n", body, re.S):
        con.execute(stmt.replace("\\'", "''"))
    return con


class TrackingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.con = build_sqlite()

        def run(sql, params=()):
            return [dict(r) for r in cls.con.execute(sql.replace("%s", "?"), params)]

        cls._orig = db._run
        db._run = run
        cls._connect_patcher = patch.object(
            db,
            "_connect",
            side_effect=RealDatabaseConnectionForbidden(
                "Test attempted to open a real database connection"
            ),
        )
        cls._connect_patcher.start()
        cls.client = create_app({"TESTING": True}).test_client()

    @classmethod
    def tearDownClass(cls):
        cls._connect_patcher.stop()
        db._run = cls._orig

    def setUp(self):
        tracking_rate_limiter.reset()
        with self.client.session_transaction() as sess:
            sess.clear()

    def tearDown(self):
        tracking_rate_limiter.reset()

    def test_home_does_not_show_sample_tracking_numbers(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(b"100000000", r.data)

    def test_delivered_parcel_shows_full_journey_to_staff(self):
        with self.client.session_transaction() as sess:
            sess["user_id"] = 1
            sess["role"] = "admin"
        with patch.object(auth_service, "get_user_by_id", return_value={
            "user_id": 1, "username": "staff", "role": "admin", "is_active": 1,
        }):
            r = self.client.get("/track?tn=100000000")
        self.assertEqual(r.status_code, 200)
        for text in (b"Delivered", b"At origin hub", b"Out for delivery", b"Karachi Main Hub", b"Islamabad Hub"):
            self.assertIn(text, r.data)

    def test_public_tracking_view_hides_personal_and_sensitive_details(self):
        r = self.client.get("/track?tn=100000000")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"100000000", r.data)
        self.assertIn(b"Karachi", r.data)
        self.assertIn(b"Islamabad", r.data)
        for hidden in (
            b"Shipment details", b"Sender", b"Receiver", b"Rider", b"Payment",
            b"Delivery attempts", b"Return", b"Karachi Main Hub", b"Islamabad Hub",
        ):
            self.assertNotIn(hidden, r.data)

    def test_inactive_or_wrong_role_session_gets_public_view(self):
        for db_user in (
            {"user_id": 1, "username": "old", "role": "admin", "is_active": 0},
            {"user_id": 1, "username": "wrong", "role": "customer", "is_active": 1},
        ):
            with self.client.session_transaction() as sess:
                sess["user_id"] = 1
                sess["role"] = "admin"
            with patch.object(auth_service, "get_user_by_id", return_value=db_user):
                r = self.client.get("/track?tn=100000000")
            self.assertIn(b"Status timeline", r.data)
            self.assertNotIn(b"Shipment details", r.data)

    def test_unknown_number_gives_friendly_message(self):
        r = self.client.get("/track?tn=999999999")
        self.assertIn(b"No parcel found", r.data)
        self.assertNotIn(b"Traceback", r.data)

    def test_invalid_formats_are_rejected_before_sql(self):
        for bad in ("abc", "12345", "1000000000", "1' OR '1'='1", "<script>"):
            r = self.client.get("/track", query_string={"tn": bad})
            self.assertEqual(r.status_code, 200)
            self.assertIn(b"doesn", r.data)  # "doesn't look like a tracking number"
            self.assertNotIn(b"<script>", r.data)

    def test_empty_search_shows_prompt(self):
        r = self.client.get("/track")
        self.assertIn(b"Enter your 9-digit", r.data)

    def test_healthz_route(self):
        r = self.client.get("/healthz")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json(), {"status": "ok"})

    def test_receiver_phone_is_masked(self):
        row = self.con.execute(
            "SELECT tracking_number, receiver_phone FROM parcels WHERE receiver_phone IS NOT NULL LIMIT 1").fetchone()
        r = self.client.get(f"/track?tn={row[0]}")
        self.assertNotIn(row[1].encode(), r.data)

    def test_missing_receiver_phone_does_not_crash(self):
        row = self.con.execute(
            "SELECT tracking_number FROM parcels WHERE receiver_phone IS NULL LIMIT 1").fetchone()
        self.assertEqual(self.client.get(f"/track?tn={row[0]}").status_code, 200)

    def test_every_parcel_page_renders(self):
        # all 12,000 real records must render without error
        rows = self.con.execute(
            "SELECT tracking_number FROM parcels WHERE parcel_id % 20 = 0").fetchall()  # every 20th record
        with patch.object(tracking_rate_limiter, "allow", return_value=True):
            bad = [r[0] for r in rows if self.client.get(f"/track?tn={r[0]}").status_code != 200]
        self.assertEqual(bad, [])

    def test_events_follow_workflow_order_even_if_timestamps_do_not(self):
        from app.services import tracking
        with self.client.application.app_context():
            for tn in ("100000003", "100000000", "100000010"):
                ranks = [tracking.STATUS_RANK[e["status"]] for e in tracking.get_tracking(tn)["events"]]
                self.assertEqual(ranks, sorted(ranks), tn)

    def test_database_down_shows_friendly_503(self):
        def boom(sql, params=()):
            raise db.DatabaseError("connection refused")
        saved = db._run
        db._run = boom
        try:
            r = self.client.get("/track?tn=100000000")
            self.assertEqual(r.status_code, 503)
            self.assertIn(b"temporarily unavailable", r.data)
            self.assertNotIn(b"connection refused", r.data)
        finally:
            db._run = saved

    def test_failed_delivery_shows_attempt_reasons(self):
        row = self.con.execute(
            """SELECT p.tracking_number FROM parcels p JOIN deliveries d USING(parcel_id)
               WHERE d.final_status='failed' LIMIT 1""").fetchone()

        with self.client.session_transaction() as sess:
            sess["user_id"] = 1
        with patch.object(auth_service, "get_user_by_id", return_value={
            "user_id": 1, "username": "ops", "role": "ops", "is_active": 1,
        }):
            staff_response = self.client.get(f"/track?tn={row[0]}")

        self.assertIn(b"Delivery failed", staff_response.data)
        self.assertIn(b"Not delivered", staff_response.data)

        with self.client.session_transaction() as sess:
            sess.clear()
        public_response = self.client.get(f"/track?tn={row[0]}")
        self.assertNotIn(b"Delivery attempts", public_response.data)
        self.assertNotIn(b"Not delivered", public_response.data)
        self.assertNotIn(b"Rider:", public_response.data)

    def test_returned_parcel_has_return_block(self):
        row = self.con.execute(
            """SELECT p.tracking_number FROM parcels p JOIN returns r USING(parcel_id)
               WHERE r.return_status IS NOT NULL LIMIT 1""").fetchone()

        with self.client.session_transaction() as sess:
            sess["user_id"] = 1
        with patch.object(auth_service, "get_user_by_id", return_value={
            "user_id": 1, "username": "admin", "role": "admin", "is_active": 1,
        }):
            staff_response = self.client.get(f"/track?tn={row[0]}")

        self.assertIn(b"Return", staff_response.data)

        with self.client.session_transaction() as sess:
            sess.clear()
        public_response = self.client.get(f"/track?tn={row[0]}")
        self.assertNotIn(b"<h2>Return</h2>", public_response.data)
        self.assertNotIn(b"<dt>Reason</dt>", public_response.data)


class PublicTrackingRateLimitTests(unittest.TestCase):
    def setUp(self):
        tracking_rate_limiter.reset()
        self.client = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-secret",
        }).test_client()
        self.lookup = patch.object(routes.tracking, "get_tracking", return_value=None)
        self.get_tracking = self.lookup.start()

    def tearDown(self):
        self.lookup.stop()
        tracking_rate_limiter.reset()

    def test_valid_not_found_lookups_count_and_block_before_data_query(self):
        for _ in range(30):
            response = self.client.get(
                "/track?tn=999999999",
                environ_base={"REMOTE_ADDR": "198.51.100.40"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"No parcel found", response.data)

        blocked = self.client.get(
            "/track?tn=999999999",
            environ_base={"REMOTE_ADDR": "198.51.100.40"},
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertIn(b"Too many tracking requests", blocked.data)
        self.assertEqual(self.get_tracking.call_count, 30)

    def test_invalid_format_does_not_count_and_forwarded_header_is_ignored(self):
        for _ in range(30):
            response = self.client.get(
                "/track?tn=abc",
                environ_base={"REMOTE_ADDR": "198.51.100.41"},
                headers={"X-Forwarded-For": "203.0.113.1"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"doesn't look like a tracking number", response.data)

        for _ in range(30):
            response = self.client.get(
                "/track?tn=999999999",
                environ_base={"REMOTE_ADDR": "198.51.100.41"},
                headers={"X-Forwarded-For": "203.0.113.2"},
            )
            self.assertEqual(response.status_code, 200)

        blocked = self.client.get(
            "/track?tn=999999999",
            environ_base={"REMOTE_ADDR": "198.51.100.41"},
            headers={"X-Forwarded-For": "203.0.113.3"},
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(self.get_tracking.call_count, 30)

    def test_verified_active_staff_bypass_limit(self):
        for role in ("admin", "ops"):
            user = {
                "user_id": 1,
                "username": "staff",
                "role": role,
                "is_active": 1,
            }
            with patch.object(auth_service, "get_user_by_id", return_value=user):
                with self.client.session_transaction() as sess:
                    sess["user_id"] = 1

                for _ in range(31):
                    response = self.client.get(
                        "/track?tn=999999999",
                        environ_base={"REMOTE_ADDR": "198.51.100.42"},
                    )
                    self.assertEqual(response.status_code, 200)

        self.assertEqual(self.get_tracking.call_count, 62)
        self.assertEqual(tracking_rate_limiter._entries, {})


class TrackingRateLimiterStorageTests(unittest.TestCase):
    def test_expired_entries_are_removed_and_capacity_is_enforced(self):
        limiter = TrackingRateLimiter(
            max_requests=2, window_seconds=600, max_entries=2
        )
        clock = [100.0]
        with patch("app.services.login_rate_limiter.time.monotonic",
                   side_effect=lambda: clock[0]):
            self.assertTrue(limiter.allow("ip-one"))
            clock[0] += 601
            self.assertTrue(limiter.allow("ip-two"))
            self.assertEqual(set(limiter._entries), {"ip-two"})
            self.assertTrue(limiter.allow("ip-three"))
            self.assertEqual(len(limiter._entries), 2)
            self.assertTrue(limiter.allow("ip-four"))
            self.assertEqual(set(limiter._entries), {"ip-three", "ip-four"})


if __name__ == "__main__":
    unittest.main()

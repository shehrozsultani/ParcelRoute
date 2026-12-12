import unittest
from unittest.mock import patch

from app import create_app
from app.services import auth_service
from app.services import login_rate_limiter as rate_limiter_module
from app.services.login_rate_limiter import LoginRateLimiter


class LoginRateLimitTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app({
            "TESTING": True,
            "APP_ENV": "production",
            "SECRET_KEY": "x" * 48,
        })
        self.client = self.app.test_client()
        rate_limiter_module.login_rate_limiter.reset()
        self.auth_patcher = patch.object(
            auth_service, "authenticate_user", return_value=None
        )
        self.authenticate = self.auth_patcher.start()

    def tearDown(self):
        self.auth_patcher.stop()
        rate_limiter_module.login_rate_limiter.reset()

    def _post_login(self, username="alice", password="wrong-password",
                    remote_addr="198.51.100.10", forwarded_for=None):
        self.client.get("/login")
        with self.client.session_transaction() as sess:
            csrf_token = sess["csrf_token"]
        headers = {}
        if forwarded_for is not None:
            headers["X-Forwarded-For"] = forwarded_for
        return self.client.post(
            "/login",
            data={
                "csrf_token": csrf_token,
                "username": username,
                "password": password,
            },
            environ_base={"REMOTE_ADDR": remote_addr},
            headers=headers,
        )

    def test_sixth_attempt_is_blocked_without_authentication(self):
        for _ in range(5):
            self.assertEqual(self._post_login().status_code, 401)

        response = self._post_login()
        self.assertEqual(response.status_code, 429)
        self.assertIn(b"Too many login attempts", response.data)
        self.assertEqual(self.authenticate.call_count, 5)

    def test_username_is_case_insensitive_and_forwarded_header_is_ignored(self):
        for index in range(4):
            self.assertEqual(
                self._post_login(
                    "Alice", forwarded_for=f"203.0.113.{index + 1}"
                ).status_code,
                401,
            )

        self.assertEqual(
            self._post_login("Alice", remote_addr="198.51.100.11").status_code,
            401,
        )
        self.assertEqual(
            self._post_login(
                "ALICE", forwarded_for="192.0.2.99"
            ).status_code,
            401,
        )
        response = self._post_login(
            "aLiCe", forwarded_for="192.0.2.100"
        )
        self.assertEqual(response.status_code, 429)
        self.assertEqual(self.authenticate.call_count, 6)

    def test_successful_login_clears_failure_counter(self):
        for _ in range(4):
            self.assertEqual(self._post_login().status_code, 401)

        self.authenticate.return_value = {
            "user_id": 1,
            "username": "alice",
            "role": "admin",
        }
        self.assertEqual(self._post_login(password="correct-password").status_code, 302)

        self.authenticate.return_value = None
        for _ in range(5):
            self.assertEqual(self._post_login().status_code, 401)
        self.assertEqual(self._post_login().status_code, 429)

    def test_expired_failures_and_block_are_removed(self):
        clock = [100.0]
        with patch.object(
            rate_limiter_module.time, "monotonic", side_effect=lambda: clock[0]
        ):
            for _ in range(4):
                self.assertEqual(self._post_login().status_code, 401)

            clock[0] += 15 * 60 + 1
            for _ in range(4):
                self.assertEqual(self._post_login().status_code, 401)
            self.assertEqual(self._post_login().status_code, 401)
            self.assertEqual(self._post_login().status_code, 429)

            clock[0] += 15 * 60
            self.assertEqual(self._post_login().status_code, 401)


class LoginRateLimiterStorageTests(unittest.TestCase):
    def test_eviction_prefers_oldest_non_blocked_entry(self):
        limiter = LoginRateLimiter(max_failures=2, max_entries=2)
        limiter.record_failure("blocked", "198.51.100.1")
        limiter.record_failure("blocked", "198.51.100.1")
        limiter.record_failure("unblocked", "198.51.100.1")
        self.assertTrue(limiter.is_blocked("blocked", "198.51.100.1"))

        limiter.record_failure("new", "198.51.100.1")
        limiter.record_failure("unblocked", "198.51.100.1")

        self.assertFalse(limiter.is_blocked("unblocked", "198.51.100.1"))
        self.assertTrue(limiter.is_blocked("blocked", "198.51.100.1"))
        self.assertLessEqual(len(limiter._entries), 2)

    def test_eviction_falls_back_to_oldest_when_all_entries_are_blocked(self):
        limiter = LoginRateLimiter(max_failures=1, max_entries=2)
        limiter.record_failure("oldest", "198.51.100.1")
        limiter.record_failure("newer", "198.51.100.1")
        limiter.record_failure("new", "198.51.100.1")

        self.assertFalse(limiter.is_blocked("oldest", "198.51.100.1"))
        self.assertTrue(limiter.is_blocked("newer", "198.51.100.1"))
        self.assertTrue(limiter.is_blocked("new", "198.51.100.1"))
        self.assertLessEqual(len(limiter._entries), 2)

    def test_very_long_username_uses_fixed_size_hash_key(self):
        limiter = LoginRateLimiter(max_failures=1, max_entries=2)
        username = "LongUser" * 125_000

        key = limiter._key(username, "198.51.100.1")
        limiter.record_failure(username, "198.51.100.1")

        self.assertEqual(len(key[0]), 32)
        self.assertTrue(limiter.is_blocked(username, "198.51.100.1"))
        self.assertEqual(len(limiter._entries), 1)


if __name__ == "__main__":
    unittest.main()
"""Renewing a Bambu Cloud login with its refresh token."""

import base64
import json
import time
import unittest
from unittest.mock import MagicMock

from pybambu.bambu_cloud import BambuCloud, BambuUrl


def _response(status_code, body):
    response = MagicMock()
    response.status_code = status_code
    response.text = json.dumps(body)
    response.json.return_value = body
    return response


class FakeBambuCloud(BambuCloud):
    """Answers POST requests from a table; each access token names its account."""

    def __init__(self, answers, **kwargs):
        super().__init__("Europe", "user@example.com", "u_1", "old-access", **kwargs)
        self.answers = answers
        self.requests = []

    def _post(self, urlenum, json, headers=None, return400=False):
        self.requests.append((urlenum, json))
        response = self.answers[urlenum]
        self._test_response(response, return400)
        return response

    def _get_username_from_authentication_token(self):
        return {"old-access": "u_1", "new-access": "u_1", "other-access": "u_2"}.get(
            self._auth_token
        )


class TestLoginKeepsRefreshToken(unittest.TestCase):
    def test_password_login_keeps_refresh_token_and_expiry(self):
        cloud = FakeBambuCloud(
            {
                BambuUrl.LOGIN: _response(
                    200,
                    {
                        "accessToken": "old-access",
                        "refreshToken": "refresh-1",
                        "expiresIn": 7776000,
                    },
                )
            }
        )
        before = time.time()
        cloud.login("Europe", "user@example.com", "password")
        self.assertEqual(cloud.refresh_token, "refresh-1")
        self.assertGreaterEqual(cloud.token_expires_at, before + 7776000)

    def test_expiry_falls_back_to_the_token_exp_claim(self):
        payload = base64.urlsafe_b64encode(json.dumps({"exp": 2000000000}).encode())
        token = "e30." + payload.decode().rstrip("=") + ".sig"
        cloud = FakeBambuCloud({BambuUrl.LOGIN: _response(200, {"accessToken": token})})
        cloud._get_username_from_authentication_token = lambda: "u_1"
        cloud.login("Europe", "user@example.com", "password")
        self.assertEqual(cloud.token_expires_at, 2000000000.0)

    def test_login_without_lifetime_leaves_it_unknown(self):
        cloud = FakeBambuCloud(
            {BambuUrl.LOGIN: _response(200, {"accessToken": "old-access"})}
        )
        cloud.login("Europe", "user@example.com", "password")
        self.assertIsNone(cloud.refresh_token)
        self.assertIsNone(cloud.token_expires_at)


class TestRefreshAuthentication(unittest.TestCase):
    def test_refresh_swaps_in_new_tokens(self):
        cloud = FakeBambuCloud(
            {
                BambuUrl.REFRESH_TOKEN: _response(
                    200,
                    {
                        "accessToken": "new-access",
                        "refreshToken": "refresh-2",
                        "expiresIn": 3600,
                    },
                )
            },
            refresh_token="refresh-1",
        )
        cloud.refresh_authentication()
        self.assertEqual(
            cloud.requests, [(BambuUrl.REFRESH_TOKEN, {"refreshToken": "refresh-1"})]
        )
        self.assertEqual(cloud.auth_token, "new-access")
        self.assertEqual(cloud.refresh_token, "refresh-2")
        self.assertIsNotNone(cloud.token_expires_at)

    def test_refresh_keeps_old_refresh_token_when_none_is_sent(self):
        cloud = FakeBambuCloud(
            {BambuUrl.REFRESH_TOKEN: _response(200, {"accessToken": "new-access"})},
            refresh_token="refresh-1",
        )
        cloud.refresh_authentication()
        self.assertEqual(cloud.auth_token, "new-access")
        self.assertEqual(cloud.refresh_token, "refresh-1")

    def test_refresh_without_refresh_token_sends_nothing(self):
        cloud = FakeBambuCloud({})
        with self.assertRaises(PermissionError):
            cloud.refresh_authentication()
        self.assertEqual(cloud.requests, [])

    def test_rejected_refresh_keeps_the_old_login(self):
        cloud = FakeBambuCloud(
            {BambuUrl.REFRESH_TOKEN: _response(400, {"code": 1})},
            refresh_token="refresh-1",
        )
        with self.assertRaises(PermissionError):
            cloud.refresh_authentication()
        self.assertEqual(cloud.auth_token, "old-access")
        self.assertEqual(cloud.refresh_token, "refresh-1")

    def test_token_for_another_account_is_refused(self):
        cloud = FakeBambuCloud(
            {
                BambuUrl.REFRESH_TOKEN: _response(
                    200, {"accessToken": "other-access", "refreshToken": "refresh-x"}
                )
            },
            refresh_token="refresh-1",
            token_expires_at=123.0,
        )
        with self.assertRaises(PermissionError):
            cloud.refresh_authentication()
        self.assertEqual(cloud.auth_token, "old-access")
        self.assertEqual(cloud.refresh_token, "refresh-1")
        self.assertEqual(cloud.token_expires_at, 123.0)

    def test_refresh_reply_is_not_logged(self):
        cloud = FakeBambuCloud(
            {
                BambuUrl.REFRESH_TOKEN: _response(
                    200, {"accessToken": "new-access", "refreshToken": "refresh-2"}
                )
            },
            refresh_token="refresh-1",
        )
        with self.assertLogs("pybambu", level="DEBUG") as logs:
            cloud.refresh_authentication()
        self.assertNotIn("new-access", "\n".join(logs.output))
        self.assertNotIn("refresh-2", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()

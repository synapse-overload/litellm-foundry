"""The Azure requests themselves, against a transport that never opens a socket."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
from typing import Any, override
import unittest
from unittest import mock

from azure.core.credentials import AccessToken
from azure.core.exceptions import ClientAuthenticationError
from azure.core.pipeline.transport import RequestsTransport
from azure.identity import (
    AzureCliCredential,
    EnvironmentCredential,
    ManagedIdentityCredential,
)
import requests

from foundry_local_proxy import foundry, foundry_azure, foundry_login, paths

SUB = "12345678-1234-1234-1234-123456789abc"
GROUP = f"/subscriptions/{SUB}/resourceGroups/rg"
API = foundry_azure.RESOURCES_API


def answer(status=200, body: Any = None, headers=None, content: bytes = b""):
    """One HTTP response, as the requests library returns it."""
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers or {})
    if body is not None:
        content = json.dumps(body).encode()
    response._content = content
    response.raw = io.BytesIO(content)
    return response


class FakeSession(requests.Session):
    """Replays answers, or raises them, and records what was sent."""

    def __init__(self, answers):
        super().__init__()
        self.answers = list(answers)
        self.sent: list[Any] = []

    @override
    def request(self, method, url, **options):  # type: ignore[override]
        self.sent.append((method, url, options))
        reply = self.answers.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class RequestTests(unittest.TestCase):
    @override
    def setUp(self):
        foundry_azure._pipeline.cache_clear()
        self.addCleanup(foundry_azure._pipeline.cache_clear)
        self.credential = mock.Mock(spec=["get_token"])
        self.credential.get_token.return_value = AccessToken("the-token", 2**40)
        self.enterContext(
            mock.patch.object(foundry_login, "credential", return_value=self.credential)
        )
        self.enterContext(mock.patch("time.sleep"))

    def azure(self, *answers):
        """Use the real pipeline with a fake session underneath it."""
        session = FakeSession(answers)
        transport = RequestsTransport(session=session, session_owner=False)
        self.enterContext(
            mock.patch(
                "azure.core.pipeline.transport.RequestsTransport",
                return_value=transport,
            )
        )
        return session

    def read(self, path=GROUP, method="GET", **options):
        return foundry_azure.request(method, path, API, action="read it", **options)

    def test_a_request_is_authorized_versioned_and_escaped(self):
        session = self.azure(answer(body={"name": "rg"}))

        result = self.read(GROUP + " x", query={"filter": "a&b"})

        ((method, url, options),) = session.sent
        self.assertEqual(result, {"name": "rg"})
        self.assertEqual(method, "GET")
        self.assertEqual(
            url,
            f"https://management.azure.com{GROUP}%20x?api-version={API}&filter=a%26b",
        )
        self.assertEqual(options["headers"]["Authorization"], "Bearer the-token")
        self.assertFalse(options["allow_redirects"])
        foundry_login.credential.assert_called_once_with(SUB)  # type: ignore[attr-defined]

    def test_reads_are_retried_and_writes_never_are(self):
        for status in (429, 500, 503, 504):
            with self.subTest(status=status):
                foundry_azure._pipeline.cache_clear()
                session = self.azure(answer(status), answer(body={"ok": True}))
                self.assertEqual(self.read(), {"ok": True})
                self.assertEqual(len(session.sent), 2)

            for method in ("POST", "PATCH", "PUT"):
                with self.subTest(status=status, method=method):
                    foundry_azure._pipeline.cache_clear()
                    session = self.azure(answer(status), answer())
                    with self.assertRaises(foundry_azure.AzureError) as error:
                        self.read(method=method, body={})
                    self.assertEqual(error.exception.status, status)
                    self.assertEqual(len(session.sent), 1)

    def test_a_write_is_not_repeated_after_a_lost_connection(self):
        session = self.azure(requests.ConnectionError("SECRET"), answer())

        with self.assertRaisesRegex(foundry.FoundryError, "Could not reach") as error:
            self.read(method="POST")

        self.assertEqual(len(session.sent), 1)
        self.assertNotIn("SECRET", str(error.exception))

    def test_a_redirect_is_refused_rather_than_followed(self):
        session = self.azure(
            answer(302, headers={"Location": "https://example.com/"}), answer()
        )

        with self.assertRaisesRegex(foundry_azure.AzureError, "HTTP 302"):
            self.read()

        self.assertEqual(len(session.sent), 1)

    def test_errors_show_the_codes_unless_the_response_is_sensitive(self):
        body = {"error": {"code": "Denied", "message": "secret-key"}}

        self.azure(answer(403, body))
        with self.assertRaises(foundry_azure.AzureError) as error:
            self.read()
        self.assertEqual(
            str(error.exception), "Azure could not read it: (Denied) secret-key"
        )

        foundry_azure._pipeline.cache_clear()
        self.azure(answer(403, body))
        with self.assertRaises(foundry_azure.AzureError) as error:
            self.read(sensitive=True)
        self.assertIn("HTTP 403", str(error.exception))
        self.assertNotIn("secret-key", str(error.exception))
        self.assertEqual(error.exception.entries, ())

    def test_unreadable_responses_are_errors(self):
        self.azure(answer(content=b"<html>"))
        with self.assertRaisesRegex(foundry.FoundryError, "invalid JSON"):
            self.read()

        foundry_azure._pipeline.cache_clear()
        self.azure(answer(400, content=b"<html>"))
        with self.assertRaisesRegex(foundry_azure.AzureError, "HTTP 400"):
            self.read()

    def test_an_expired_sign_in_says_what_to_run(self):
        self.credential.get_token.side_effect = ClientAuthenticationError("SECRET")
        session = self.azure()

        with self.assertRaisesRegex(
            foundry.FoundryError, "foundry-local-proxy login"
        ) as error:
            self.read()

        self.assertEqual(session.sent, [])
        self.assertNotIn("SECRET", str(error.exception))

    def test_existence_is_only_decided_by_found_or_not_found(self):
        for status, expected in ((204, True), (404, False)):
            foundry_azure._pipeline.cache_clear()
            self.azure(answer(status))
            self.assertIs(
                foundry_azure.exists(GROUP, API, action="check", method="HEAD"),
                expected,
            )

        foundry_azure._pipeline.cache_clear()
        self.azure(answer(403))
        with self.assertRaises(foundry_azure.AzureError):
            foundry_azure.exists(GROUP, API, action="check", method="HEAD")

    def test_a_list_follows_its_pages(self):
        for host in ("management.azure.com", "management.azure.com:443"):
            foundry_azure._pipeline.cache_clear()
            link = f"https://{host}{GROUP}?api-version=x&$skiptoken=a%2Bb"
            session = self.azure(
                answer(body={"value": [{"n": 1}], "nextLink": link}),
                answer(body={"value": [{"n": 2}]}),
            )

            found = foundry_azure.listing(GROUP, API, action="list", query={"q": "1"})

            self.assertEqual(found, [{"n": 1}, {"n": 2}])
            self.assertEqual(session.sent[1][1], link)

    def test_a_next_page_elsewhere_never_receives_the_token(self):
        for link in (
            "https://example.com/next",
            "http://management.azure.com/next",
            "https://management.azure.com@example.com/next",
            "https://management.azure.com.example.com/next",
            "https://management.azure.com:8443/next",
            "//example.com/next",
        ):
            with self.subTest(link=link):
                foundry_azure._pipeline.cache_clear()
                session = self.azure(answer(body={"value": [], "nextLink": link}))
                with contextlib.suppress(foundry.FoundryError, IndexError):
                    foundry_azure.listing(GROUP, API, action="list")
                    self.fail("the link was accepted")

                for _, url, _ in session.sent:
                    self.assertTrue(url.startswith("https://management.azure.com/"))

    def test_malformed_or_endless_lists_are_refused(self):
        link = f"https://management.azure.com{GROUP}?page=2"
        repeated = answer(body={"value": [], "nextLink": link})

        for answers in (
            [answer(body=[])],
            [answer(body={"value": None})],
            [answer(body={"value": ["text"]})],
            [answer(body={"value": [], "nextLink": 7})],
            [repeated, repeated],
        ):
            foundry_azure._pipeline.cache_clear()
            self.azure(*answers)
            with self.assertRaisesRegex(foundry.FoundryError, "invalid list"):
                foundry_azure.listing(GROUP, API, action="list")

    def test_waiting_needs_a_reported_state(self):
        self.azure(answer(body={"properties": {}}))

        with self.assertRaisesRegex(foundry.FoundryError, "did not report the state"):
            foundry_azure.wait_until_finished(GROUP, API, action="wait")


TOKEN = {"access_token": "access", "expires_in": 3600}


class LoginTests(unittest.TestCase):
    @override
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            mock.patch.object(paths, "state_root", return_value=self.root)
        )
        kept = {k: v for k, v in os.environ.items() if not k.startswith("AZURE_")}
        self.enterContext(mock.patch.dict(os.environ, kept, clear=True))

        self.application = mock.Mock()
        self.enterContext(
            mock.patch("msal.PublicClientApplication", return_value=self.application)
        )

    def cli(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = foundry.main(list(args))
        return status, output.getvalue()

    def test_a_device_code_sign_in_is_saved_privately_and_removed(self):
        self.application.initiate_device_flow.return_value = {"message": "Enter ABC"}
        self.application.acquire_token_by_device_flow.return_value = {
            **TOKEN,
            "id_token_claims": {"preferred_username": "someone@example.com"},
        }

        status, output = self.cli("login")

        self.assertEqual(status, 0, output)
        self.assertIn("Enter ABC", output)
        self.assertIn("Signed in to Azure as someone@example.com.", output)
        self.assertNotIn("access", output)
        if os.name != "nt":
            self.assertEqual(foundry_login.login_path().stat().st_mode & 0o777, 0o600)

        self.assertIsInstance(foundry_login.credential(None), foundry_login.SavedLogin)

        self.assertIn("Removed", self.cli("logout")[1])
        self.assertFalse(foundry_login.login_path().exists())
        self.assertIn("No saved", self.cli("logout")[1])

    def test_a_browser_sign_in_uses_the_given_tenant(self):
        self.application.acquire_token_interactive.return_value = TOKEN

        status, output = self.cli(
            "login", "--method", "browser", "--tenant", "contoso.example"
        )

        self.assertEqual(status, 0, output)
        saved = json.loads(foundry_login.login_path().read_bytes())
        self.assertEqual(
            (saved["method"], saved["tenant"]), ("browser", "contoso.example")
        )

        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            foundry.main(["login", "--tenant", "../elsewhere"])
        with self.assertRaises(argparse.ArgumentTypeError):
            foundry_login.tenant_value("a/b")

    def test_a_refused_sign_in_is_explained_without_its_details_or_a_file(self):
        refusal = {
            "error": "access_denied",
            "error_codes": [53003],
            "error_description": "PRIVATE request details",
        }
        self.application.initiate_device_flow.side_effect = [
            refusal,
            {"message": "Enter ABC"},
        ]
        self.application.acquire_token_by_device_flow.return_value = refusal

        for _ in range(2):
            status, output = self.cli("login")

            self.assertEqual(status, 1)
            self.assertIn("access_denied, AADSTS53003", output)
            self.assertIn("another --method", output)
            self.assertNotIn("PRIVATE", output)
            self.assertFalse(foundry_login.login_path().exists())

    def test_a_saved_sign_in_supplies_tokens_and_saves_a_refreshed_one(self):
        login = foundry_login.SavedLogin("organizations", "device-code")
        self.application.get_accounts.return_value = [{"username": "someone"}]
        self.application.acquire_token_silent.return_value = TOKEN

        self.assertEqual(login.get_token(foundry_login.SCOPE).token, "access")
        self.assertFalse(foundry_login.login_path().exists())

        login._cache.has_state_changed = True
        login.get_token(foundry_login.SCOPE)
        self.assertTrue(foundry_login.login_path().exists())

        # An expired or revoked sign-in, then one without any account.
        self.application.acquire_token_silent.return_value = None
        with self.assertRaises(ClientAuthenticationError):
            login.get_token(foundry_login.SCOPE)
        self.application.get_accounts.return_value = []
        with self.assertRaises(ClientAuthenticationError):
            login.get_token(foundry_login.SCOPE)

    def test_the_configured_sign_in_is_chosen_in_the_documented_order(self):
        cli = foundry_login.credential(SUB)
        assert isinstance(cli, AzureCliCredential)
        self.assertEqual(cli.subscription, SUB)

        self.assertEqual(self.cli("login", "--method", "managed-identity")[0], 0)
        self.assertIsInstance(foundry_login.credential(SUB), ManagedIdentityCredential)

        principal = {
            "AZURE_CLIENT_ID": SUB,
            "AZURE_TENANT_ID": SUB,
            "AZURE_CLIENT_SECRET": "test-only",
        }
        with mock.patch.dict(os.environ, principal):
            self.assertIsInstance(foundry_login.credential(SUB), EnvironmentCredential)
            output = self.cli("login", "--method", "managed-identity")[1]
            self.assertIn("still takes precedence", output)

    def test_an_unreadable_saved_sign_in_is_not_ignored(self):
        path = foundry_login.login_path()
        path.parent.mkdir()
        for text in ("not json", "[]", '{"method": "device-code"}'):
            path.write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(
                foundry.FoundryError, "run 'foundry-local-proxy login'"
            ):
                foundry_login.credential(SUB)


if __name__ == "__main__":
    unittest.main()

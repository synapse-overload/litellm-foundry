"""A redirect must never carry Azure credentials to another origin."""

from collections.abc import Callable
from typing import override
import unittest
from unittest.mock import patch

import httpx
from httpx import _client

from foundry_local_proxy import foundry_redirects
from foundry_local_proxy.foundry_redirects import CREDENTIAL_HEADERS
from tests.test_foundry_routes import (
    ROUTES,
    LoopbackAzure,
    ProxyRouteCase,
    rate_limits,
)

SECRETS = {
    "API-Key": "placeholder",
    "authorization": "placeholder",
    "X-API-KEY": "placeholder",
    "ocp-apim-subscription-key": "placeholder",
    "Content-Type": "application/json",
}


LOWERCASE = frozenset(name.lower() for name in CREDENTIAL_HEADERS)


def pristine() -> Callable[..., httpx.Headers]:
    """httpx's own method, whether or not this process already guarded it."""
    method = _client.BaseClient._redirect_headers
    while hasattr(method, "__wrapped__"):
        method = method.__wrapped__
    return method


def redirected(client: httpx.Client, origin: str, location: str) -> httpx.Headers:
    request = httpx.Request("POST", origin, headers=SECRETS, content=b"{}")
    response = httpx.Response(307, headers={"Location": location}, request=request)
    return client._build_redirect_request(request, response).headers


class GuardTests(unittest.TestCase):
    @override
    def setUp(self):
        self.enterContext(
            patch.object(
                _client.BaseClient,
                "_redirect_headers",
                foundry_redirects.guard(pristine()),
            )
        )
        self.client = self.enterContext(httpx.Client(trust_env=False))

    def test_every_credential_header_is_removed_on_another_origin(self):
        for origin, location in (
            ("https://one.example/a", "https://two.example/b"),
            ("https://one.example/a", "https://one.example:8443/b"),
            ("https://one.example/a", "http://one.example/b"),
            ("http://one.example:8080/a", "http://one.example:8081/b"),
            # httpx itself keeps Authorization on this upgrade.
            ("http://one.example/a", "https://one.example/b"),
        ):
            with self.subTest(origin=origin, location=location):
                headers = redirected(self.client, origin, location)
                for name in CREDENTIAL_HEADERS:
                    self.assertNotIn(name, headers)
                    self.assertNotIn(name.upper(), headers)
                self.assertEqual(headers["content-type"], "application/json")
                self.assertEqual(headers["host"], httpx.URL(location).netloc.decode())

    def test_httpx_alone_would_leak_the_key(self):
        """The reason for the guard; a failure here means httpx changed."""
        with patch.object(_client.BaseClient, "_redirect_headers", pristine()):
            headers = redirected(
                self.client, "https://one.example/a", "https://two.example/b"
            )
        self.assertIn("api-key", headers)
        self.assertNotIn("authorization", headers)

    def test_a_same_origin_redirect_keeps_every_header(self):
        for location in (
            "https://one.example/b",
            "https://ONE.example:443/b",
            "/relative",
        ):
            with self.subTest(location=location):
                headers = redirected(self.client, "https://one.example/a", location)
                for name in CREDENTIAL_HEADERS:
                    self.assertIn(name, headers)

    def test_the_async_client_is_guarded_too(self):
        client = httpx.AsyncClient(trust_env=False)
        headers = redirected(client, "https://one.example/a", "https://two.example/b")  # type: ignore[arg-type]
        self.assertNotIn("api-key", headers)

    def test_guarding_twice_wraps_once(self):
        once = foundry_redirects.guard(pristine())
        self.assertIs(foundry_redirects.guard(once), once)
        self.assertIs(once.__wrapped__, pristine())  # type: ignore[attr-defined]


class InstallTests(unittest.TestCase):
    @override
    def setUp(self):
        self.enterContext(
            patch.object(_client.BaseClient, "_redirect_headers", pristine())
        )

    def test_install_guards_the_clients_and_is_idempotent(self):
        foundry_redirects.install()
        installed = _client.BaseClient._redirect_headers
        foundry_redirects.install()
        self.assertIs(_client.BaseClient._redirect_headers, installed)
        self.assertIs(installed.__wrapped__, pristine())  # type: ignore[attr-defined]
        with httpx.Client(trust_env=False) as client:
            headers = redirected(
                client, "https://one.example/a", "https://two.example/b"
            )
        self.assertNotIn("api-key", headers)

    def test_install_refuses_a_changed_signature(self):
        def changed(self, request, url):  # no method
            return request.headers

        with (
            patch.object(_client.BaseClient, "_redirect_headers", changed),
            self.assertRaisesRegex(RuntimeError, "changed"),
        ):
            foundry_redirects.install()

    def test_install_refuses_a_missing_method(self):
        class Replacement:
            pass

        with (
            patch.object(_client, "BaseClient", Replacement),
            self.assertRaisesRegex(RuntimeError, "no _redirect_headers"),
        ):
            foundry_redirects.install()

    def test_install_refuses_a_client_that_bypasses_the_guard(self):
        def own(self, request, url, method):
            return httpx.Headers(request.headers)

        with (
            patch.object(httpx.AsyncClient, "_redirect_headers", own, create=True),
            self.assertRaisesRegex(RuntimeError, "not guarded"),
        ):
            foundry_redirects.install()


class RouteRedirectTests(ProxyRouteCase):
    """The real adapter, router and transport, with two loopback origins."""

    def path(self, name, route):
        return (
            f"/openai/deployments/{name}/chat/completions"
            if route == "native"
            else "/openai/v1/responses"
        )

    def target(self, name, route):
        """A second server on another port: another origin."""
        other = LoopbackAzure()
        self.addCleanup(other.close)
        other.usage[name] = (25, 7)
        other.headers[name] = rate_limits(100_000, 99_975)
        if route == "native":
            other.events[name] = other.finished_chat(name, "stop", False)
        return other

    def redirect(self, name, route, location):
        self.azure.header_names.clear()
        self.azure.failures[name] = [307]
        self.azure.headers[name] = {"Location": location + self.path(name, route)}
        if route == "native":
            self.azure.events[name] = self.azure.finished_chat(name, "stop", False)

    async def test_the_key_is_not_sent_to_another_origin(self):
        for route in ROUTES:
            with self.subTest(route):
                name = f"{route}-cross-origin"
                self.enterContext(
                    patch.object(
                        _client.BaseClient,
                        "_redirect_headers",
                        foundry_redirects.guard(pristine()),
                    )
                )
                self.configure(name, route)
                other = self.target(name, route)
                self.assertNotEqual(self.azure.url, other.url)
                self.redirect(name, route, other.url)

                response = await self.post(name, route)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(self.azure.header_names), 1)
                # Native Chat goes through the OpenAI client, which sends a bearer
                # token; the others send api-key.
                self.assertTrue(self.azure.header_names[0] & LOWERCASE)
                self.assertEqual(len(other.header_names), 1)
                leaked = other.header_names[0] & LOWERCASE
                self.assertFalse(
                    leaked, f"Credential headers reached: {sorted(leaked)}"
                )

    async def test_without_the_guard_the_second_origin_gets_the_key(self):
        """Proves the test above can fail: this is what the pinned httpx does."""
        name = "responses-unguarded"
        self.enterContext(
            patch.object(_client.BaseClient, "_redirect_headers", pristine())
        )
        self.configure(name, "responses")
        other = self.target(name, "responses")
        self.redirect(name, "responses", other.url)

        response = await self.post(name, "responses")

        self.assertEqual(response.status_code, 200)
        self.assertIn("api-key", other.header_names[0])

    async def test_a_same_origin_redirect_still_carries_the_key(self):
        for route in ROUTES:
            with self.subTest(route):
                name = f"{route}-same-origin"
                self.enterContext(
                    patch.object(
                        _client.BaseClient,
                        "_redirect_headers",
                        foundry_redirects.guard(pristine()),
                    )
                )
                self.configure(name, route)
                self.redirect(name, route, self.azure.url)

                response = await self.post(name, route)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(self.azure.header_names), 2)
                for names in self.azure.header_names:
                    self.assertTrue(names & LOWERCASE)


if __name__ == "__main__":
    unittest.main()

"""Exercise the real loopback listener and JWT validation, with no remote I/O."""

from base64 import urlsafe_b64encode
from dataclasses import asdict
import hashlib
from http.client import HTTPConnection
import io
import json
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

from cryptography.hazmat.primitives.asymmetric import rsa
import jwt

from voice_input import plan_auth as auth


_HOST = "urn:uuid:00000000-0000-4000-8000-000000000001"
_CLIENT = "oaiapp_test"
_SUB = "test-subject"
_SCOPE = "openid email profile offline_access resource.invoke chatgpt.tokens.use.direct"
_ISSUER = "https://auth.openai.com"
_TOKEN = _ISSUER + "/api/accounts/oauth/token"
_JWKS = _ISSUER + "/.well-known/jwks.json"


def _fields(query):
    return {key: values[0] for key, values in parse_qs(query, keep_blank_values=True).items()}


def _callback(params, query, host=None, path=None):
    uri = urlsplit(params["redirect_uri"])
    conn = HTTPConnection(uri.hostname, uri.port, timeout=2)
    try:
        conn.request("GET", (path or uri.path) + "?" + urlencode(query, doseq=True),
                     headers={"Host": host or uri.netloc})
        response = conn.getresponse()
        return response.status, response.read().decode()
    finally:
        conn.close()


class SignInTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(cls.key.public_key()))
        cls.jwk.update(kid="key", alg="RS256", use="sig")

    def setUp(self):
        self.cancel = threading.Event()
        self.params = []
        self.posts = []
        self.callbacks = []
        self.query = {"code": "private-code", "client_id": _CLIENT}
        self.response = dict(access_token="private-access", refresh_token="private-refresh",
                             token_type="Bearer", scope=_SCOPE, expires_in=3600)
        self.claims = {}
        self.enterContext(patch.object(auth, "_jwks_cache", (0, [])))
        self.http = self.enterContext(patch.object(auth, "HTTPSConnection"))
        self.conn = self.http.return_value
        self.conn.getresponse.side_effect = self.https

    def signed(self, **updates):
        now = int(time.time())
        payload = dict(iss=_ISSUER, aud=_CLIENT, sub=_SUB, email="user@example.invalid",
                       iat=now, exp=now + 3600, nonce=self.params[-1]["nonce"] if self.params else "n")
        payload.update(updates)
        return jwt.encode(payload, self.key, algorithm="RS256", headers={"kid": "key"})

    def https(self):
        self.http.assert_called_with("auth.openai.com", timeout=10)
        method, path, body, headers = self.conn.request.call_args.args
        if _ISSUER + path == _JWKS:
            self.assertEqual(method, "GET")
            return self.result({"keys": [self.jwk]})
        self.assertEqual((_ISSUER + path, method), (_TOKEN, "POST"))
        self.assertEqual(headers.get("Content-Type"), "application/x-www-form-urlencoded")
        fields = _fields(body.decode())
        self.posts.append(fields)
        data = self.response.copy()
        if fields["grant_type"] == "authorization_code" and "id_token" not in data:
            data["id_token"] = self.signed(**self.claims)
        return self.result(data)

    @staticmethod
    def result(payload, status=200, headers=None):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        resp = io.BytesIO(raw)
        resp.status = status
        resp.headers = headers or {}
        return resp

    def browser(self, url):
        parsed = urlsplit(url)
        params = _fields(parsed.query)
        self.params.append(params)
        self.callbacks.append(_callback(params, {"state": params["state"], **self.query}))
        return True

    def login(self, previous=None):
        return auth.sign_in(_HOST, previous, self.cancel, self.browser)

    def expect(self, code, action, *args, **kwargs):
        with self.assertRaises(auth.AuthError) as raised:
            action(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)
        self.assertEqual(str(raised.exception), code)

    def test_dynamic_registration_pkce_round_trip_and_redaction(self):
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            session = self.login()
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(self.callbacks[0][0], 200)
        self.assertNotIn("private-code", self.callbacks[0][1])
        self.assertEqual(session, auth.Session(**json.loads(json.dumps(asdict(session)))))
        self.assertTrue(session.enabled)
        self.assertEqual((session.sub, session.email), (_SUB, "user@example.invalid"))
        self.assertAlmostEqual(session.expires_at, time.time() + 3600, delta=5)
        self.assertNotIn("private-", repr(session))
        self.assertNotIn(session.id_token, repr(session))
        p, post = self.params[0], self.posts[0]
        self.assertEqual(p["client_id"], "dynamic_agent_client")
        self.assertEqual(p["agent_name_hint"], "声笺")
        self.assertEqual(p["ext_agent_host_id"], _HOST)
        self.assertEqual(p["resource"], "https://api.openai.com/v1")
        self.assertEqual(set(p["scope"].split()), set(_SCOPE.split()))
        self.assertRegex(p["redirect_uri"], r"^http://127\.0\.0\.1:\d+/auth/callback$")
        self.assertNotEqual(p["nonce"], p["state"])
        self.assertEqual(p["code_challenge_method"], "S256")
        digest = hashlib.sha256(post["code_verifier"].encode()).digest()
        self.assertEqual(p["code_challenge"], urlsafe_b64encode(digest).decode().rstrip("="))
        self.assertEqual(post, dict(grant_type="authorization_code", code="private-code",
                                    client_id=_CLIENT, resource=p["resource"], redirect_uri=p["redirect_uri"],
                                    code_verifier=post["code_verifier"]))

    def test_server_lifetime_can_exceed_one_day(self):
        self.response["expires_in"] = 172800
        self.assertAlmostEqual(self.login().expires_at, time.time() + 172800, delta=5)
        for lifetime in (0, False, -1, 10**400):
            self.response["expires_in"] = lifetime
            self.expect("invalid", self.login)

    def test_malformed_saved_session_cannot_supply_a_fake_scope_or_unbounded_expiry(self):
        for overrides in [{"scope": [_SCOPE]}, {"expires_at": float("nan")},
                          {"expires_at": "0"}, {"access_token": 1}]:
            with self.assertRaises(ValueError):
                auth.Session(_CLIENT, _SUB, **overrides)

    def test_callback_scope_is_ignored_reconsent_and_saved_registration(self):
        self.query["scope"] = _SCOPE
        self.response["scope"] = "openid chatgpt.tokens.use.direct.extra"
        first = self.login()
        self.assertFalse(first.enabled)
        del self.query["client_id"]
        self.response["scope"] = _SCOPE
        second = self.login(first)
        self.assertTrue(second.enabled)
        self.assertEqual(self.params[-1]["prompt"], "consent")
        self.assertNotIn("id_token_hint", self.params[-1])
        for secret in (first.id_token, first.access_token, first.refresh_token, first.email):
            self.assertNotIn(secret, str(self.params[-1]))
        self.assertNotIn("agent_name_hint", self.params[-1])
        self.assertEqual(self.params[-1]["client_id"], first.client_id)
        for key in ("state", "nonce", "code_challenge"):
            self.assertNotEqual(self.params[0][key], self.params[1][key])
        signed_out = second.without_tokens()
        self.assertEqual(signed_out, auth.Session(_CLIENT, _SUB, first.email))
        self.login(signed_out)
        self.assertNotIn("id_token_hint", self.params[-1])
        self.assertNotIn("prompt", self.params[-1])

    def test_wrong_state_host_and_path_do_not_consume_the_callback(self):
        results = []

        def browser(url):
            params = _fields(urlsplit(url).query)
            query = dict(self.query, state=params["state"])
            results.append(_callback(params, dict(query, state="wrong"))[0])
            results.append(_callback(params, query, host="untrusted.invalid")[0])
            results.append(_callback(params, query, path="/callback")[0])
            results.append(_callback(params, dict(query, state=[params["state"]] * 2))[0])
            return self.browser(url)

        session = auth.sign_in(_HOST, None, self.cancel, browser)
        self.assertTrue(session.enabled)
        self.assertEqual(results, [400] * 4)
        self.assertEqual(len(self.posts), 1)

    def test_denial_missing_duplicate_and_swapped_clients_never_exchange(self):
        for extra, previous, code in [
            ({"error": "access_denied"}, None, "denied"),
            ({}, None, "invalid"),
            ({"client_id": "dynamic_agent_client"}, None, "invalid"),
            ({"client_id": [_CLIENT, _CLIENT]}, None, "invalid"),
            ({"client_id": "other"}, auth.Session(_CLIENT, _SUB), "invalid"),
        ]:
            with self.subTest(extra=extra):
                self.query = dict(extra, code="private-code")
                self.expect(code, self.login, previous)
        self.assertEqual(self.posts, [])

    def test_sign_in_again_after_denial_keeps_account_and_rechecks_permission(self):
        self.response["scope"] = "openid"
        saved = self.login()
        self.query = {"error": "access_denied"}
        self.expect("denied", self.login, saved)
        self.assertFalse(saved.enabled)
        self.query = {"code": "second-private-code"}
        self.response["scope"] = _SCOPE
        self.assertTrue(self.login(saved).enabled)
        self.assertEqual(self.params[-1]["client_id"], saved.client_id)
        self.assertEqual(self.params[-1]["prompt"], "consent")
        self.assertEqual(len(self.posts), 2)

    def test_invalid_id_tokens_and_changed_subject_fail_closed(self):
        for claims in [
            {"nonce": "wrong"}, {"nonce": None}, {"aud": "other"}, {"iss": "other"},
            {"exp": 1}, {"iat": int(time.time()) + 600}, {"sub": ""}, {"sub": "new-subject"},
            {"azp": "other"}, {"aud": [_CLIENT, "other"]},
        ]:
            with self.subTest(claims=claims):
                self.claims = claims
                self.expect("invalid", self.login, auth.Session(_CLIENT, _SUB))
        for token in ["garbage", self.signed(nonce="n")[:-40] + "z" * 40,
                      jwt.encode({"sub": _SUB}, b"x" * 32, algorithm="HS256", headers={"kid": "key"})]:
            self.expect("invalid", auth._identity, token, _CLIENT, "n", renewing=False)

    def test_jwks_refresh_on_unknown_kid_and_rejection_of_ambiguous_or_non_signing_keys(self):
        with patch.object(auth, "_jwks_cache", (time.monotonic() + 60, [dict(self.jwk, kid="old")])):
            claims = auth._identity(self.signed(), _CLIENT, "n", renewing=False)
            self.assertEqual(claims["sub"], _SUB)
            self.conn.request.assert_called_once()
        for keys in [[self.jwk, self.jwk], [dict(self.jwk, use="enc")], [dict(self.jwk, alg="HS256")]]:
            with patch.object(auth, "_jwks_cache", (time.monotonic() + 60, keys)):
                self.expect("invalid", auth._identity, self.signed(), _CLIENT, "n", renewing=False)

    def test_cancellation_browser_failure_and_timeout(self):
        browser = Mock(side_effect=RuntimeError("private-browser-url"))
        self.expect("browser", auth.sign_in, _HOST, None, self.cancel, browser)
        self.expect("browser", auth.sign_in, _HOST, None, self.cancel, lambda _: False)
        with patch.object(auth, "_LOGIN_TIMEOUT", 0.05):
            self.expect("timeout", auth.sign_in, _HOST, None, self.cancel, lambda _: True)
        self.cancel.set()
        self.expect("cancelled", self.login)
        self.assertEqual(self.posts, [])

    def test_in_flight_cancellation_stops_exchange_and_discards_late_token(self):
        def cancel_after_callback(url):
            self.browser(url)
            self.cancel.set()
            return True

        self.expect("cancelled", auth.sign_in, _HOST, None, self.cancel, cancel_after_callback)
        self.assertEqual(self.posts, [])
        self.cancel.clear()

        def cancel_after_exchange():
            self.cancel.set()
            return self.https()

        self.conn.getresponse.side_effect = cancel_after_exchange
        self.expect("cancelled", self.login)
        self.assertEqual(len(self.posts), 1)
        self.conn.close.assert_called_once()

    def test_spent_code_retries_with_same_issued_client_and_fresh_state(self):
        original = self.https
        responses = [self.result({"error": "invalid_grant"}, 400)]

        def https():
            return responses.pop() if responses else original()

        self.conn.getresponse.side_effect = https
        self.assertTrue(self.login().enabled)
        self.assertEqual(len(self.params), 2)
        self.assertEqual(self.params[-1]["client_id"], _CLIENT)
        self.assertNotIn("agent_name_hint", self.params[-1])
        self.assertNotEqual(self.params[0]["state"], self.params[1]["state"])

    def test_repeat_spent_code_is_bounded_and_does_not_mark_old_tokens_as_expired(self):
        self.conn.getresponse.side_effect = [self.result({"error": "invalid_grant"}, 400) for _ in range(2)]
        self.expect("invalid", self.login, auth.Session(_CLIENT, _SUB, access_token="still-valid"))
        self.assertEqual(len(self.params), 2)

    def test_rotation_checks_fresh_identity_and_replaces_grants(self):
        first = self.login()
        self.response.update(access_token="next-access", refresh_token="next-refresh", scope="openid")
        second = auth.refresh(first)
        self.assertEqual(self.posts[-1], dict(grant_type="refresh_token", client_id=_CLIENT,
                                              refresh_token=first.refresh_token, resource="https://api.openai.com/v1"))
        self.assertEqual(second.id_token, first.id_token)
        self.assertFalse(second.enabled)
        self.assertEqual(second.refresh_token, "next-refresh")
        self.assertEqual(second.access_token, "next-access")
        self.expect("invalid", auth.refresh, second)
        self.response["refresh_token"] = "third-refresh"
        for overrides in [{"sub": "other"}, {"aud": "other"}, {"nonce": "other"}]:
            self.response["id_token"] = self.signed(**overrides)
            self.expect("invalid", auth.refresh, second)
        self.response["id_token"] = self.signed()
        self.assertEqual(auth.refresh(second).sub, _SUB)
        self.expect("expired", auth.refresh, second.without_tokens())

    def test_terminal_errors_network_failures_and_redirects(self):
        session = auth.Session(_CLIENT, _SUB, refresh_token="secret")
        for raw, status, code in [
            ({"error": "invalid_grant"}, 400, "expired"),
            ({"error": {"code": "refresh_token_reused"}}, 401, "expired"),
            ({"error": "invalid_client"}, 400, "invalid"),
            (b"bad json with private content", 200, "invalid"),
            (b"gateway failure", 503, "network"),
            (b"", 302, "invalid"),
        ]:
            with self.subTest(status=status):
                self.http.reset_mock()
                self.conn.getresponse.side_effect = [self.result(raw, status, {"location": "https://other.invalid/"})]
                self.expect(code, auth.refresh, session)
                self.http.assert_called_once_with("auth.openai.com", timeout=10)
                self.conn.close.assert_called_once()
        self.conn.getresponse.side_effect = TimeoutError("secret")
        self.expect("network", auth.refresh, session)
        self.expect("network", self.login)

    def test_sign_out_discovers_revocation_retries_and_rejects_other_origins(self):
        session = auth.Session(_CLIENT, _SUB, refresh_token="secret")
        config = {"issuer": _ISSUER, "revocation_endpoint": _ISSUER + "/revoke"}
        responses = [self.result(b"", 503), self.result(config), self.result(b"")]
        self.conn.getresponse.side_effect = responses
        with patch("time.sleep"):
            self.assertTrue(auth.revoke(session))
            method, path, body, _ = self.conn.request.call_args.args
            self.assertEqual((method, path), ("POST", "/revoke"))
            self.assertEqual(_fields(body.decode()), dict(token="secret", token_type_hint="refresh_token",
                                                         client_id=_CLIENT))
        config["revocation_endpoint"] = "https://auth.openai.com.invalid/path"
        self.http.reset_mock()
        self.conn.getresponse.side_effect = [self.result(config)]
        self.assertFalse(auth.revoke(session))
        self.http.assert_called_once()

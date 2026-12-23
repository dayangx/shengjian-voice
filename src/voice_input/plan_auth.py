"""Sign in with ChatGPT for 声笺. The caller owns protected storage and serialization."""

from base64 import urlsafe_b64encode
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
from http.client import HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from queue import Empty, Queue
import secrets
import socket
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import jwt


_HOST = "auth.openai.com"
_ISSUER = "https://" + _HOST
_AUTHORIZE = _ISSUER + "/api/accounts/authorize"
_TOKEN = _ISSUER + "/api/accounts/oauth/token"
_JWKS = _ISSUER + "/.well-known/jwks.json"
_RESOURCE = "https://api.openai.com/v1"
_DYNAMIC = "dynamic_agent_client"
_DIRECT = "chatgpt.tokens.use.direct"
_SCOPE = "openid profile email offline_access resource.invoke " + _DIRECT
_CALLBACK = "/auth/callback"
_LOGIN_TIMEOUT = 180
_MAX_BYTES = 256 * 1024
_TERMINAL = {
    "invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
    "refresh_token_invalidated", "refresh_token_reused",
}


class AuthError(Exception):
    """Only a fixed local error code may reach the UI."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, repr=False)
class Session:
    client_id: str
    sub: str
    email: str = ""
    access_token: str = ""
    expires_at: float = 0
    refresh_token: str = ""
    id_token: str = ""
    scope: str = ""
    nonce: str = ""

    def __post_init__(self):
        # Reject malformed saved records at load time, before displaying or using them.
        if (not all(isinstance(field, str) for field in (
                self.client_id, self.sub, self.email, self.access_token,
                self.refresh_token, self.id_token, self.scope, self.nonce))
                or not self.client_id.strip() or self.client_id == _DYNAMIC or not self.sub.strip()
                or type(self.expires_at) not in (int, float) or not 0 <= self.expires_at < float("inf")):
            raise ValueError("invalid session")

    @property
    def enabled(self) -> bool:
        return bool(self.access_token) and _DIRECT in self.scope.split()

    def without_tokens(self) -> "Session":
        return Session(self.client_id, self.sub, self.email)


def _request(url: str, form: dict | None = None, *, empty: bool = False) -> dict:
    """Direct authenticated TLS to a fixed origin. Never follow redirects."""
    if not url.startswith(_ISSUER + "/"):
        raise AuthError("invalid")
    try:
        body = None
        headers = {"Accept": "application/json"}
        if form is not None:
            body = urlencode(form).encode("ascii")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        conn = HTTPSConnection(_HOST, timeout=10)
        try:
            conn.request("POST" if form is not None else "GET", url[len(_ISSUER):], body, headers)
            with conn.getresponse() as response:
                if response.status == 429 or response.status >= 500:
                    raise AuthError("network")
                if 300 <= response.status < 400:
                    raise AuthError("invalid")
                raw = response.read(_MAX_BYTES + 1)
        finally:
            conn.close()
        if len(raw) > _MAX_BYTES:
            raise AuthError("invalid")
        if empty and response.status == 200 and not raw:
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise AuthError("invalid")
        if response.status != 200 or "error" in data or empty:
            code = data.get("error", data.get("code"))
            if isinstance(code, dict):
                code = code.get("code")
            if isinstance(code, str) and code in _TERMINAL:
                raise AuthError("expired")
            if code == "access_denied":
                raise AuthError("denied")
            raise AuthError("invalid")
        return data
    except (OSError, HTTPException):
        raise AuthError("network") from None
    except (ValueError, RecursionError):
        raise AuthError("invalid") from None


def _text(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AuthError("invalid")
    return value


def _issued(value) -> str:
    if _text(value) == _DYNAMIC or any(char.isspace() for char in value):
        raise AuthError("invalid")
    return value


_jwks_cache = (0.0, [])


def _signing_key(kid: str):
    # Cache public keys only. A new kid can appear before the cache expires.
    global _jwks_cache
    expires, keys = _jwks_cache
    if expires <= time.monotonic() or not any(key.get("kid") == kid for key in keys):
        keys = _request(_JWKS).get("keys")
        if not isinstance(keys, list) or not all(isinstance(key, dict) for key in keys):
            raise AuthError("invalid")
        _jwks_cache = (time.monotonic() + 300, keys)
    matches = [key for key in keys if key.get("kid") == kid]
    if len(matches) != 1:
        raise AuthError("invalid")
    key = matches[0]
    if (key.get("kty") != "RSA" or key.get("alg", "RS256") != "RS256"
            or key.get("use", "sig") != "sig"):
        raise AuthError("invalid")
    return jwt.PyJWK.from_dict(key, algorithm="RS256").key


def _identity(token: str, client_id: str, nonce: str, *, renewing: bool) -> dict:
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256":
            raise AuthError("invalid")
        key = _signing_key(_text(header.get("kid")))
        claims = jwt.decode(
            token, key, algorithms=["RS256"], issuer=_ISSUER, audience=client_id,
            options={"require": ["iss", "aud", "exp", "iat", "sub"]}, leeway=5,
        )
        # OIDC allows a refresh response to omit nonce. If present it must still match.
        if not renewing or "nonce" in claims:
            if not secrets.compare_digest(_text(claims.get("nonce")), nonce):
                raise AuthError("invalid")
        if claims.get("azp", client_id) != client_id or claims["aud"] not in (client_id, [client_id]):
            raise AuthError("invalid")
        _text(claims["sub"])
        return claims
    except AuthError:
        raise
    except Exception:
        # Neither JWT parser diagnostics nor token fragments belong in a traceback.
        raise AuthError("invalid") from None


def _session(data: dict, client_id: str, nonce: str, previous: Session | None,
             *, renewing: bool) -> Session:
    lifetime = data.get("expires_in")
    if type(lifetime) is not int or lifetime <= 0:
        raise AuthError("invalid")
    try:
        expires_at = time.time() + lifetime
    except OverflowError:
        raise AuthError("invalid") from None
    if (_text(data.get("token_type")).lower() != "bearer"
            or data.get("client_id", client_id) != client_id):
        raise AuthError("invalid")
    old = previous if renewing else None
    access = _text(data.get("access_token"))
    scope = data.get("scope", old.scope if old else "")
    replacement = data.get("refresh_token", "")
    if not isinstance(scope, str) or not isinstance(replacement, str):
        raise AuthError("invalid")
    if old or "offline_access" in scope.split():
        _text(replacement)
    if old and replacement == old.refresh_token:
        raise AuthError("invalid")
    if old and "id_token" not in data:
        token, sub, email = old.id_token, old.sub, old.email
    else:
        token = _text(data.get("id_token"))
        claims = _identity(token, client_id, nonce, renewing=renewing)
        sub = claims["sub"]
        email = claims.get("email", previous.email if previous else "")
        if not isinstance(email, str):
            raise AuthError("invalid")
    if previous and (previous.client_id, previous.sub) != (client_id, sub):
        raise AuthError("invalid")
    return Session(client_id, sub, email, access, expires_at, replacement, token, scope, nonce)


class _Loopback(ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        # Disconnected browser tabs must not print callback URLs to stderr.
        pass


def _callback_handler(state: str, received: Queue):
    class Handler(BaseHTTPRequestHandler):
        timeout = 1

        def log_message(self, *args):
            pass

        def do_GET(self):
            valid = False
            try:
                url = urlsplit(self.path)
                query = parse_qs(url.query, keep_blank_values=True, max_num_fields=32)
                valid = (
                    self.headers.get_all("Host") == [f"127.0.0.1:{self.server.server_port}"]
                    and not (url.scheme or url.netloc or url.fragment)
                    and url.path == _CALLBACK and len(query.get("state", [])) == 1
                    and secrets.compare_digest(query["state"][0], state)
                )
            except (TypeError, ValueError):
                pass
            if valid:
                received.put_nowait(query)
            message = "请返回声笺查看登录结果，可以关闭此页面。" if valid else "无效的登录请求。"
            body = message.encode("utf-8")
            self.send_response(200 if valid else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'")
            self.end_headers()
            self.wfile.write(body)

    return Handler


def _check(cancel: threading.Event, deadline: float) -> None:
    if cancel.is_set():
        raise AuthError("cancelled")
    if time.monotonic() >= deadline:
        raise AuthError("timeout")


def _authorize(params: dict, cancel: threading.Event, deadline: float,
               open_browser: Callable[[str], bool]) -> tuple[str, str]:
    received = Queue(maxsize=1)
    handler = _callback_handler(params["state"], received)
    try:
        server = _Loopback(("127.0.0.1", 0), handler)
    except OSError:
        raise AuthError("network") from None
    with server:
        params["redirect_uri"] = f"http://127.0.0.1:{server.server_port}{_CALLBACK}"
        listener = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        listener.start()
        try:
            _check(cancel, deadline)
            try:
                opened = open_browser(_AUTHORIZE + "?" + urlencode(params))
            except Exception:
                raise AuthError("browser") from None
            if not opened:
                raise AuthError("browser")
            while True:
                _check(cancel, deadline)
                try:
                    query = received.get(timeout=0.1)
                    break
                except Empty:
                    continue
        finally:
            server.shutdown()
            listener.join()
    _check(cancel, deadline)
    if any(len(values) != 1 for values in query.values()) or query.get("iss", [_ISSUER]) != [_ISSUER]:
        raise AuthError("invalid")
    if "error" in query:
        raise AuthError("denied" if query["error"] == ["access_denied"] else "invalid")
    requested = params["client_id"]
    issued = _issued(query.get("client_id", [requested])[0])
    if requested != _DYNAMIC and requested != issued:
        raise AuthError("invalid")
    return issued, _text(query.get("code", [""])[0])


def sign_in(host_id: str, previous: Session | None, cancel: threading.Event,
            open_browser: Callable[[str], bool]) -> Session:
    """Run interactive OAuth on a worker thread, without modifying the active session."""
    deadline = time.monotonic() + _LOGIN_TIMEOUT
    client_id = _issued(previous.client_id) if previous else _DYNAMIC
    for attempt in range(2):
        _check(cancel, deadline)
        verifier = secrets.token_urlsafe(64)
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        params = {
            "client_id": client_id, "ext_agent_host_id": _text(host_id),
            "response_type": "code", "resource": _RESOURCE, "scope": _SCOPE,
            "state": secrets.token_urlsafe(32), "nonce": secrets.token_urlsafe(32),
            "code_challenge_method": "S256",
            "code_challenge": urlsafe_b64encode(digest).decode("ascii").rstrip("="),
        }
        if client_id == _DYNAMIC:
            params["agent_name_hint"] = "声笺"
        elif previous and previous.access_token and not previous.enabled:
            params["prompt"] = "consent"
        # The issued client ID binds the workspace. Keep all tokens out of browser URLs.
        client_id, code = _authorize(params, cancel, deadline, open_browser)
        try:
            data = _request(_TOKEN, {
                "grant_type": "authorization_code", "code": code, "client_id": client_id,
                "code_verifier": verifier, "redirect_uri": params["redirect_uri"], "resource": _RESOURCE,
            })
        except AuthError as error:
            # Keep the issued client on retry. A spent code never invalidates an older session.
            if error.code != "expired":
                raise
            continue
        _check(cancel, deadline)
        session = _session(data, client_id, params["nonce"], previous, renewing=False)
        _check(cancel, deadline)
        return session
    raise AuthError("invalid")


def refresh(session: Session) -> Session:
    """The caller must serialize read/refresh/atomic save for this registration."""
    if not session.refresh_token:
        raise AuthError("expired")
    data = _request(_TOKEN, {
        "grant_type": "refresh_token", "client_id": _issued(session.client_id),
        "refresh_token": session.refresh_token, "resource": _RESOURCE,
    })
    return _session(data, session.client_id, session.nonce, session, renewing=True)


def revoke(session: Session) -> bool:
    """Best effort. Always clear local credentials afterwards, including on failure."""
    if not session.refresh_token:
        return True
    for attempt in range(2):
        try:
            config = _request(_ISSUER + "/.well-known/openid-configuration")
            if config.get("issuer") != _ISSUER:
                return False
            _request(_text(config.get("revocation_endpoint")), {
                "token": session.refresh_token, "token_type_hint": "refresh_token",
                "client_id": _issued(session.client_id),
            }, empty=True)
            return True
        except AuthError as error:
            if attempt or error.code != "network":
                return False
            time.sleep(0.5)
    return False

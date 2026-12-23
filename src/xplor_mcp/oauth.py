"""OAuth 2.1 provider bridging MCP auth to Xplor's own login.

Completing the OAuth authorization flow *is* logging into Xplor: the
`/authorize` redirect lands on our own email+code form instead of a
third-party identity provider. Each issued token carries the Xplor
member's own user id as its `subject`, so tools can look up the right
member's Xplor tokens instead of a single shared one (see `server.py`).
Transaction/code/token bookkeeping is in-memory and resets on server
restart; only registered DCR clients and each member's Xplor tokens are
persisted to disk (`store.py`).
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

from anyio.to_thread import run_sync
from fastmcp.server.auth.auth import (
    AccessToken,
    AuthorizationCode,
    ClientRegistrationOptions,
    OAuthClientInformationFull,
    OAuthProvider,
)
from fastmcp.server.auth.auth import (
    RefreshToken as RefreshTokenModel,
)
from mcp.server.auth.provider import (
    AuthorizationParams,
    RegistrationError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthToken
from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.templating import Jinja2Templates

from xplor_mcp.client import TokenSet, XplorClient, XplorError
from xplor_mcp.ratelimit import RateLimiter
from xplor_mcp.store import device_id, load_clients, save, save_client

_templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

ACCESS_TOKEN_TTL = 3600
AUTH_CODE_TTL = 300
LOGIN_TTL = 600
MAX_CODE_ATTEMPTS = 5

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}
_UNSAFE_SCHEMES = {"about", "blob", "data", "file", "javascript", "vbscript"}

_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


@dataclass
class _PendingXplorLogin:
    request_id: str
    secret: str
    email: str
    attempts: int = 0


@dataclass
class _PendingAuthorization:
    client: OAuthClientInformationFull
    params: AuthorizationParams
    login: _PendingXplorLogin | None = None
    expires_at: float = field(default_factory=lambda: time.time() + LOGIN_TTL)


def _redirect_uri_allowed(uri: AnyUrl) -> bool:
    """HTTPS anywhere, plain HTTP on loopback only, and native-app schemes."""
    if uri.scheme == "http":
        return uri.host in _LOOPBACK_HOSTS
    return uri.scheme not in _UNSAFE_SCHEMES


def _destination(uri: AnyUrl) -> str:
    """Where the member is sent after login: the one thing a client cannot make up."""
    if uri.host in _LOOPBACK_HOSTS:
        return "an app on this device"
    if uri.scheme == "https":
        return uri.host or str(uri)
    return f"the app that opens {uri.scheme}: links"


class XplorOAuthProvider(OAuthProvider):
    """Our own OAuth authorization server; the login screen is Xplor's."""

    def __init__(self, base_url: str) -> None:
        super().__init__(
            base_url=base_url,
            client_registration_options=ClientRegistrationOptions(enabled=True),
        )
        self._clients: dict[str, OAuthClientInformationFull] = load_clients()
        self._pending_auth: dict[str, _PendingAuthorization] = {}
        self._codes_per_email = RateLimiter(limit=5, window=3600)
        self._codes_per_address = RateLimiter(limit=20, window=3600)
        self._auth_codes: dict[str, AuthorizationCode] = {}
        self._access_tokens: dict[str, AccessToken] = {}
        self._refresh_tokens: dict[str, RefreshTokenModel] = {}

    # -- dynamic client registration --------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not all(_redirect_uri_allowed(uri) for uri in client_info.redirect_uris or []):
            raise RegistrationError(
                "invalid_redirect_uri", "redirect URIs must use https, or http on localhost"
            )
        self._clients[client_info.client_id] = client_info
        save_client(client_info)

    # -- authorization: hand off to our Xplor login page -------------------

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        now = time.time()
        for old in [t for t, pending in self._pending_auth.items() if pending.expires_at < now]:
            del self._pending_auth[old]
        txn = secrets.token_urlsafe(32)
        self._pending_auth[txn] = _PendingAuthorization(client=client, params=params)
        return f"{str(self.base_url).rstrip('/')}/xplor/login?txn={txn}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        code = self._auth_codes.get(authorization_code)
        if code is None or code.client_id != client.client_id:
            return None
        return code

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        del self._auth_codes[authorization_code.code]  # one-time use
        return self._issue_tokens(
            client.client_id, authorization_code.scopes, authorization_code.subject
        )

    # -- tokens -------------------------------------------------------

    async def load_access_token(self, token: str) -> AccessToken | None:
        access = self._access_tokens.get(token)
        if access is None or (access.expires_at and access.expires_at < time.time()):
            return None
        return access

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshTokenModel | None:
        token = self._refresh_tokens.get(refresh_token)
        if token is None or token.client_id != client.client_id:
            return None
        return token

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshTokenModel,
        scopes: list[str],
    ) -> OAuthToken:
        del self._refresh_tokens[refresh_token.token]
        return self._issue_tokens(client.client_id, scopes, refresh_token.subject)

    async def revoke_token(self, token: AccessToken | RefreshTokenModel) -> None:
        self._access_tokens.pop(token.token, None)
        self._refresh_tokens.pop(token.token, None)

    def _issue_tokens(self, client_id: str, scopes: list[str], subject: str | None) -> OAuthToken:
        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(32)
        self._access_tokens[access_token] = AccessToken(
            token=access_token,
            client_id=client_id,
            scopes=scopes,
            expires_at=int(time.time() + ACCESS_TOKEN_TTL),
            subject=subject,
        )
        self._refresh_tokens[refresh_token] = RefreshTokenModel(
            token=refresh_token, client_id=client_id, scopes=scopes, subject=subject
        )
        return OAuthToken(
            access_token=access_token,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL,
            refresh_token=refresh_token,
            scope=" ".join(scopes),
        )

    # -- the Xplor login form itself -----------------------------------

    def _pending(self, txn: str) -> _PendingAuthorization | None:
        pending = self._pending_auth.get(txn)
        if pending is None or pending.expires_at < time.time():
            return None
        return pending

    def _page(
        self,
        request: Request,
        template: str,
        txn: str,
        pending: _PendingAuthorization,
        *,
        error: str | None = None,
        status_code: int = 200,
    ) -> Response:
        context = {
            "txn": txn,
            "client_name": (pending.client.client_name or "An unnamed app")[:80],
            "destination": _destination(pending.params.redirect_uri),
            "email": pending.login.email if pending.login else "",
            "error": error,
        }
        return _templates.TemplateResponse(
            request, template, context, status_code=status_code, headers=_PAGE_HEADERS
        )

    def _expired_page(self, request: Request) -> Response:
        return _templates.TemplateResponse(
            request, "expired.html", {}, status_code=400, headers=_PAGE_HEADERS
        )

    async def login_page(self, request: Request) -> Response:
        txn = request.query_params.get("txn", "")
        pending = self._pending(txn)
        if pending is None:
            return self._expired_page(request)
        return self._page(request, "login_email.html", txn, pending)

    async def login_start(self, request: Request) -> Response:
        form = await request.form()
        txn = str(form.get("txn", ""))
        email = str(form.get("email", "")).strip()
        pending = self._pending(txn)
        if pending is None:
            return self._expired_page(request)

        def retry(error: str, status_code: int) -> Response:
            return self._page(
                request, "login_email.html", txn, pending, error=error, status_code=status_code
            )

        if "@" not in email or len(email) > 254:
            return retry("Enter a valid email address.", 400)
        # uvicorn resolves request.client from X-Forwarded-For when behind a local proxy.
        address = request.client.host if request.client else "unknown"
        if not self._codes_per_address.allow(address) or not self._codes_per_email.allow(
            email.lower()
        ):
            return retry("Too many codes requested. Try again in an hour.", 429)

        def request_code() -> tuple[str, str]:
            with XplorClient(device_id=device_id()) as client:
                return client.request_login_code(email)

        try:
            request_id, secret = await run_sync(request_code)
        except XplorError as e:
            if e.rejected:
                return retry("Xplor did not accept this email address.", 400)
            return retry("Xplor is not responding. Try again in a moment.", 502)
        pending.login = _PendingXplorLogin(request_id, secret, email)
        return self._page(request, "login_code.html", txn, pending)

    async def login_confirm(self, request: Request) -> Response:
        form = await request.form()
        txn = str(form.get("txn", ""))
        code = str(form.get("code", "")).strip()
        pending = self._pending(txn)
        if pending is None or pending.login is None:
            return self._expired_page(request)
        login = pending.login

        login.attempts += 1
        if login.attempts > MAX_CODE_ATTEMPTS:
            self._pending_auth.pop(txn, None)
            return self._expired_page(request)

        def confirm_code() -> TokenSet:
            with XplorClient(device_id=device_id()) as client:
                return client.confirm_login_code(login.request_id, login.secret, code, login.email)

        try:
            tokens = await run_sync(confirm_code)
        except XplorError as e:
            if e.rejected:
                error, status_code = "That code is not valid. Check it and try again.", 400
            else:
                error, status_code = "Xplor is not responding. Try again in a moment.", 502
            return self._page(
                request, "login_code.html", txn, pending, error=error, status_code=status_code
            )

        # A double submit or a cancellation may have ended this login in the meantime.
        if self._pending_auth.pop(txn, None) is None:
            return self._expired_page(request)
        save(tokens)

        params = pending.params
        auth_code = secrets.token_urlsafe(32)
        self._auth_codes[auth_code] = AuthorizationCode(
            code=auth_code,
            scopes=params.scopes or [],
            expires_at=time.time() + AUTH_CODE_TTL,
            client_id=pending.client.client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            subject=tokens.user_id,
        )
        return self._redirect_to_client(params, code=auth_code)

    async def login_cancel(self, request: Request) -> Response:
        form = await request.form()
        pending = self._pending_auth.pop(str(form.get("txn", "")), None)
        if pending is None:
            return self._expired_page(request)
        return self._redirect_to_client(pending.params, error="access_denied")

    @staticmethod
    def _redirect_to_client(params: AuthorizationParams, **query: str) -> Response:
        url = construct_redirect_uri(str(params.redirect_uri), **query, state=params.state)
        return RedirectResponse(url=url, status_code=303, headers={"Cache-Control": "no-store"})

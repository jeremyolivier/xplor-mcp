"""The login pages: consent, email, then the one-time code Xplor sends.

Logins in progress live in memory and are lost on restart, which only means
starting the connection again.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from anyio.to_thread import run_sync
from fastmcp.server.auth.auth import OAuthClientInformationFull
from mcp.server.auth.provider import AuthorizationParams, construct_redirect_uri
from starlette.requests import Request
from starlette.responses import FileResponse, RedirectResponse, Response
from starlette.templating import Jinja2Templates

from xplor_mcp.client import TokenSet, XplorClient, XplorError
from xplor_mcp.ratelimit import RateLimiter
from xplor_mcp.redirects import describe
from xplor_mcp.store import device_id, save

LOGIN_TTL = 600
MAX_CODE_ATTEMPTS = 5

_LOGO_PATH = Path(__file__).parent / "static" / "xplor-active.png"
_templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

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
class _SentCode:
    request_id: str
    secret: str
    email: str
    attempts: int = 0


@dataclass
class PendingAuthorization:
    client: OAuthClientInformationFull
    params: AuthorizationParams
    login: _SentCode | None = None
    expires_at: float = field(default_factory=lambda: time.time() + LOGIN_TTL)


# Creates the authorization code for a member who has just logged in.
IssueCode = Callable[[OAuthClientInformationFull, AuthorizationParams, str], str]


class LoginPages:
    """Turns an OAuth authorization request into an Xplor login."""

    def __init__(self, issue_code: IssueCode, site: str) -> None:
        """`site` is the public host name, shown so members know where they are."""
        self._site = site
        self._issue_code = issue_code
        self._authorizations: dict[str, PendingAuthorization] = {}
        self.codes_per_email = RateLimiter(limit=5, window=3600)
        self.codes_per_address = RateLimiter(limit=20, window=3600)

    def open(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """Remember an authorization request and return its transaction id."""
        now = time.time()
        for old in [t for t, pending in self._authorizations.items() if pending.expires_at < now]:
            del self._authorizations[old]
        txn = secrets.token_urlsafe(32)
        self._authorizations[txn] = PendingAuthorization(client=client, params=params)
        return txn

    def _pending(self, txn: str) -> PendingAuthorization | None:
        pending = self._authorizations.get(txn)
        if pending is None or pending.expires_at < time.time():
            return None
        return pending

    def _render(
        self,
        request: Request,
        template: str,
        txn: str,
        pending: PendingAuthorization,
        *,
        error: str | None = None,
        status_code: int = 200,
    ) -> Response:
        context = {
            "txn": txn,
            "site": self._site,
            "client_name": (pending.client.client_name or "An unnamed app")[:80],
            "destination": describe(pending.params.redirect_uri),
            "email": pending.login.email if pending.login else "",
            "error": error,
        }
        return _templates.TemplateResponse(
            request, template, context, status_code=status_code, headers=_PAGE_HEADERS
        )

    def _expired_page(self, request: Request) -> Response:
        return _templates.TemplateResponse(
            request, "expired.html", {"site": self._site}, status_code=400, headers=_PAGE_HEADERS
        )

    async def logo(self, request: Request) -> Response:
        return FileResponse(_LOGO_PATH, headers={"Cache-Control": "public, max-age=86400"})

    async def page(self, request: Request) -> Response:
        txn = request.query_params.get("txn", "")
        pending = self._pending(txn)
        if pending is None:
            return self._expired_page(request)
        return self._render(request, "login_email.html", txn, pending)

    async def start(self, request: Request) -> Response:
        form = await request.form()
        txn = str(form.get("txn", ""))
        email = str(form.get("email", "")).strip()
        pending = self._pending(txn)
        if pending is None:
            return self._expired_page(request)

        def retry(error: str, status_code: int) -> Response:
            return self._render(
                request, "login_email.html", txn, pending, error=error, status_code=status_code
            )

        if "@" not in email or len(email) > 254:
            return retry("Enter a valid email address.", 400)
        # uvicorn resolves request.client from X-Forwarded-For when behind a local proxy.
        address = request.client.host if request.client else "unknown"
        if not self.codes_per_address.allow(address) or not self.codes_per_email.allow(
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
        pending.login = _SentCode(request_id, secret, email)
        return self._render(request, "login_code.html", txn, pending)

    async def confirm(self, request: Request) -> Response:
        form = await request.form()
        txn = str(form.get("txn", ""))
        code = str(form.get("code", "")).strip()
        pending = self._pending(txn)
        if pending is None or pending.login is None:
            return self._expired_page(request)
        login = pending.login

        login.attempts += 1
        if login.attempts > MAX_CODE_ATTEMPTS:
            self._authorizations.pop(txn, None)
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
            return self._render(
                request, "login_code.html", txn, pending, error=error, status_code=status_code
            )

        # A double submit or a cancellation may have ended this login in the meantime.
        if self._authorizations.pop(txn, None) is None:
            return self._expired_page(request)
        save(tokens)
        code = self._issue_code(pending.client, pending.params, tokens.user_id)
        return self._redirect_to_client(pending.params, code=code)

    async def cancel(self, request: Request) -> Response:
        form = await request.form()
        pending = self._authorizations.pop(str(form.get("txn", "")), None)
        if pending is None:
            return self._expired_page(request)
        return self._redirect_to_client(pending.params, error="access_denied")

    @staticmethod
    def _redirect_to_client(params: AuthorizationParams, **query: str) -> Response:
        url = construct_redirect_uri(str(params.redirect_uri), **query, state=params.state)
        return RedirectResponse(url=url, status_code=303, headers={"Cache-Control": "no-store"})

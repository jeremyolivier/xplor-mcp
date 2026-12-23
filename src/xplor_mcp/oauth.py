"""OAuth 2.1 provider bridging MCP auth to Xplor's own login.

Completing the OAuth authorization flow *is* logging into Xplor: the
`/authorize` redirect lands on our own email+code form (`login_pages.py`)
instead of a third-party identity provider. Each issued token carries the Xplor
member's own user id as its `subject`, so tools can look up the right
member's Xplor tokens instead of a single shared one (see `server.py`).
Registered DCR clients, hashes of the tokens we issue and each member's Xplor tokens are
persisted to disk (`store.py`), so members stay connected across restarts.
"""

from __future__ import annotations

import secrets
import time
from urllib.parse import urlsplit

from fastmcp.server.auth.auth import (
    AccessToken,
    AuthorizationCode,
    ClientRegistrationOptions,
    OAuthClientInformationFull,
    OAuthProvider,
    RevocationOptions,
    TokenError,
)
from fastmcp.server.auth.auth import (
    RefreshToken as RefreshTokenModel,
)
from mcp.server.auth.provider import (
    AuthorizationParams,
    RegistrationError,
)
from mcp.shared.auth import OAuthToken

from xplor_mcp.login_pages import LoginPages
from xplor_mcp.redirects import is_allowed
from xplor_mcp.store import (
    OAuthGrant,
    consume_oauth_token,
    load_clients,
    load_oauth_token,
    revoke_oauth_grant,
    save_client,
    save_oauth_token,
)

ACCESS_TOKEN_TTL = 3600
REFRESH_TOKEN_TTL = 60 * 24 * 3600  # renewed at each use
AUTH_CODE_TTL = 300


class XplorOAuthProvider(OAuthProvider):
    """Our own OAuth authorization server; the login screen is Xplor's."""

    def __init__(self, base_url: str) -> None:
        super().__init__(
            base_url=base_url,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        )
        self._clients: dict[str, OAuthClientInformationFull] = load_clients()
        self.login = LoginPages(self._issue_code, site=urlsplit(base_url).hostname or base_url)
        self._auth_codes: dict[str, AuthorizationCode] = {}

    # -- dynamic client registration --------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not all(is_allowed(uri) for uri in client_info.redirect_uris or []):
            raise RegistrationError(
                "invalid_redirect_uri", "redirect URIs must use https, or http on localhost"
            )
        self._clients[client_info.client_id] = client_info
        save_client(client_info)

    # -- authorization: hand off to our Xplor login page -------------------

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        txn = self.login.open(client, params)
        return f"{str(self.base_url).rstrip('/')}/xplor/login?txn={txn}"

    def _issue_code(
        self, client: OAuthClientInformationFull, params: AuthorizationParams, user_id: str
    ) -> str:
        now = time.time()
        for old in [c for c, code in self._auth_codes.items() if code.expires_at < now]:
            del self._auth_codes[old]
        code = secrets.token_urlsafe(32)
        self._auth_codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or [],
            expires_at=now + AUTH_CODE_TTL,
            client_id=client.client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            subject=user_id,
        )
        return code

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
        if self._auth_codes.pop(authorization_code.code, None) is None:  # one-time use
            raise TokenError("invalid_grant", "authorization code already used")
        return self._issue_tokens(
            secrets.token_hex(16),
            client.client_id,
            authorization_code.scopes,
            authorization_code.subject,
        )

    # -- tokens -------------------------------------------------------

    async def load_access_token(self, token: str) -> AccessToken | None:
        grant = load_oauth_token(token, "access")
        if grant is None:
            return None
        return AccessToken(
            token=token,
            client_id=grant.client_id,
            scopes=grant.scopes,
            expires_at=grant.expires_at,
            subject=grant.subject,
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshTokenModel | None:
        grant = load_oauth_token(refresh_token, "refresh")
        if grant is None or grant.client_id != client.client_id:
            return None
        return RefreshTokenModel(
            token=refresh_token,
            client_id=grant.client_id,
            scopes=grant.scopes,
            expires_at=grant.expires_at,
            subject=grant.subject,
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshTokenModel,
        scopes: list[str],
    ) -> OAuthToken:
        grant = load_oauth_token(refresh_token.token, "refresh")
        if grant is None or not consume_oauth_token(refresh_token.token):
            raise TokenError("invalid_grant", "refresh token already used")
        return self._issue_tokens(grant.grant_id, client.client_id, scopes, grant.subject)

    async def revoke_token(self, token: AccessToken | RefreshTokenModel) -> None:
        revoke_oauth_grant(token.token)

    def _issue_tokens(
        self, grant_id: str, client_id: str, scopes: list[str], subject: str | None
    ) -> OAuthToken:
        now = int(time.time())
        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(32)
        save_oauth_token(
            access_token,
            "access",
            OAuthGrant(grant_id, client_id, scopes, subject, now + ACCESS_TOKEN_TTL),
        )
        save_oauth_token(
            refresh_token,
            "refresh",
            OAuthGrant(grant_id, client_id, scopes, subject, now + REFRESH_TOKEN_TTL),
        )
        return OAuthToken(
            access_token=access_token,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL,
            refresh_token=refresh_token,
            scope=" ".join(scopes),
        )

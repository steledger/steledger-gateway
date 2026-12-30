"""OAuth 2.1 Authorization Server for the remote MCP endpoint.

Implements the MCP authorization spec so an MCP client (Claude, etc.) signs the
user in automatically — Dynamic Client Registration + authorization-code + PKCE +
refresh — instead of the user pasting a token. User authentication is delegated to
**GitHub** (we already are a GitHub OAuth app); the issued access token is our own
session JWT, so the SAME token also authorizes the REST API and the manual-bearer
path (backwards compatible with the pasted-token setup).

The GitHub consent redirects back to the existing `/auth/github/callback` route,
which hands MCP-flow states here (so no extra callback URL in the GitHub app).

With key sign-in on (`key_login_enabled`), `/authorize` lands on our own chooser
page instead (`/auth/signin`, main.py): GitHub as before, or a signature by a
key the user holds, which ends in `complete_key`. Either way the client gets an
authorization code; its subject is a GitHub id or "key:<caip10>".

State is kept in **Redis** so registered clients, pending codes and refresh tokens
survive an edge redeploy (clients stay registered, users stay signed in).
"""
from __future__ import annotations

import json
import logging
import secrets
import time

import jwt
import redis.asyncio as redis
from pydantic import AnyHttpUrl

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .auth import issue_jwt, issue_key_jwt, principal_from_payload
from .config import settings
from .github import GitHubOAuth
from .stats import Stats

log = logging.getLogger("edge.oauth")

MCP_SCOPE = "agent"

_CLIENT_TTL = 90 * 86400   # registered clients persist ~90 days
_STATE_TTL = 600           # pending authorize state: 10 min
_CODE_TTL = 300            # authorization code: 5 min
_REFRESH_TTL = 30 * 86400  # refresh token: 30 days


class StaleState(ValueError):
    """The sign-in's state is unknown: expired, already used, or never issued."""


class GitHubOAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    def __init__(self) -> None:
        self._github: GitHubOAuth | None = None
        self._redis: redis.Redis | None = None
        self._stats: Stats | None = None

    def configure(self, github: GitHubOAuth, redis_url: str, stats: Stats | None = None) -> None:
        self._github = github
        self._redis = redis.from_url(redis_url, decode_responses=True)
        self._stats = stats

    async def count(self, step: str) -> None:
        """One step of the sign-in funnel (stats.SIGNIN_STEPS); best-effort."""
        if self._stats is not None:
            await self._stats.record_signin(step)

    async def aclose(self) -> None:
        if self._redis is not None:
            await self._redis.aclose()

    # --- DCR -------------------------------------------------------------
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        raw = await self._redis.get(f"oauth:client:{client_id}")
        return OAuthClientInformationFull.model_validate_json(raw) if raw else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        await self._redis.set(
            f"oauth:client:{client_info.client_id}", client_info.model_dump_json(), ex=_CLIENT_TTL
        )
        await self.count("client_registered")

    # --- authorization: delegate user auth to GitHub ---------------------
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        # The state sent to GitHub, and the key of the pending record, is OURS and
        # random. The client's own `state` is only stored and handed back to it at
        # the end: keyed by the client's value, a second (open-registration) client
        # that guessed a pending state could overwrite the record and take the code.
        state = secrets.token_urlsafe(24)
        await self._redis.set(
            f"oauth:state:{state}",
            json.dumps(
                {
                    "client_state": params.state,
                    "redirect_uri": str(params.redirect_uri),
                    "code_challenge": params.code_challenge,
                    "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
                    "client_id": client.client_id,
                    "resource": params.resource,
                }
            ),
            ex=_STATE_TTL,
        )
        # GitHub returns to the shared /auth/github/callback, which routes MCP
        # states back to complete_github().
        await self.count("authorize_started")
        if settings.key_login_enabled:
            return f"{settings.public_url}/auth/signin?state={state}"
        return self._github.authorize_url(state)

    def github_url(self, state: str) -> str:
        """GitHub's consent screen for a pending MCP sign-in (the chooser's link)."""
        return self._github.authorize_url(state)

    async def owns_state(self, state: str) -> bool:
        return bool(await self._redis.exists(f"oauth:state:{state}"))

    async def complete_github(self, code: str, state: str) -> str:
        """Called by /auth/github/callback for MCP-flow states. Returns the
        redirect URI back to the MCP client: with our authorization code, or, if
        GitHub would not finish the sign-in, with an OAuth error (RFC 6749
        §4.1.2.1) so the client can say so instead of leaving the user on a 500."""
        raw = await self._redis.getdel(f"oauth:state:{state}")
        if not raw:
            await self.count("state_expired")
            raise StaleState("invalid or expired state")
        data = json.loads(raw)
        # Records written before this change carry no client_state: the key was it.
        client_state = data.get("client_state", state)
        try:
            token = await self._github.exchange_code(code)
            access = token.get("access_token")
            if access:
                gh_id, gh_login, gh_created = await self._github.fetch_user(access)
        except Exception as exc:  # noqa: BLE001 — GitHub down or answering garbage
            log.warning("github sign-in failed: %r", exc)
            await self.count("github_failed")
            return construct_redirect_uri(
                data["redirect_uri"], error="temporarily_unavailable",
                error_description="GitHub could not be reached to finish the sign-in. Try again shortly.",
                state=client_state,
            )
        if not access:
            # GitHub refused the code: reused, expired, or not one it issued.
            reason = token.get("error", "unknown")
            log.info("github refused the sign-in code: %s", reason)
            await self.count("github_failed")
            return construct_redirect_uri(
                data["redirect_uri"], error="access_denied",
                error_description=f"GitHub did not accept the sign-in ({reason}). Start the sign-in again.",
                state=client_state,
            )
        await self.count("github_ok")
        return await self._code_for({**data, "client_state": client_state}, str(gh_id), gh_login, gh_created)

    async def complete_key(self, state: str, subject: str, login: str) -> str:
        """The key-signature counterpart of `complete_github`, called once the
        signature has been verified: returns the redirect back to the MCP client
        with our authorization code for `subject` ("key:<caip10>")."""
        raw = await self._redis.getdel(f"oauth:state:{state}")
        if not raw:
            await self.count("state_expired")
            raise StaleState("invalid or expired state")
        data = json.loads(raw)
        await self.count("key_ok")
        return await self._code_for(data, subject, login, None)

    async def _code_for(self, data: dict, subject: str, login: str, created: int | None) -> str:
        new_code = f"mcp_{secrets.token_hex(16)}"
        ac = AuthorizationCode(
            code=new_code,
            client_id=data["client_id"],
            redirect_uri=AnyHttpUrl(data["redirect_uri"]),
            redirect_uri_provided_explicitly=data["redirect_uri_provided_explicitly"],
            expires_at=time.time() + _CODE_TTL,
            scopes=[MCP_SCOPE],
            code_challenge=data["code_challenge"],
            resource=data["resource"],
            subject=subject,
        )
        await self._redis.set(
            f"oauth:code:{new_code}",
            json.dumps({"ac": ac.model_dump(mode="json"), "login": login, "created": created}),
            ex=_CODE_TTL,
        )
        return construct_redirect_uri(
            data["redirect_uri"], code=new_code, state=data.get("client_state")
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        raw = await self._redis.get(f"oauth:code:{authorization_code}")
        if not raw:
            return None
        return AuthorizationCode.model_validate(json.loads(raw)["ac"])

    # --- token issuance: access token = our session JWT ------------------
    async def _issue(
        self, subject: str, login: str, scopes: list[str], client_id: str, gh_created: int | None
    ) -> OAuthToken:
        """Tokens for `subject`: a bare GitHub id, or "key:<caip10>"."""
        if subject.isdigit():
            access = issue_jwt(int(subject), login, github_created=gh_created,
                               ttl_seconds=settings.mcp_jwt_ttl_seconds)
            # The account's creation time rides along, or a refresh would mint a token
            # without it and the age check on writes would be skipped from then on.
            # `github_id` keeps the shape these records have always had.
            record = {"github_id": int(subject), "login": login, "created": gh_created}
        else:
            if not settings.key_login_enabled:
                raise ValueError("key sign-in is switched off")
            access = issue_key_jwt(subject, login, ttl_seconds=settings.mcp_jwt_ttl_seconds)
            record = {"subject": subject, "login": login, "created": None}
        refresh = f"rt_{secrets.token_hex(32)}"
        await self._redis.set(
            f"oauth:rt:{refresh}",
            json.dumps({**record, "client_id": client_id, "scopes": scopes}),
            ex=_REFRESH_TTL,
        )
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=settings.mcp_jwt_ttl_seconds,
            scope=" ".join(scopes),
            refresh_token=refresh,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        raw = await self._redis.getdel(f"oauth:code:{authorization_code.code}")
        if not raw:
            raise ValueError("invalid authorization code")
        stored = json.loads(raw)
        await self.count("token_issued")
        return await self._issue(
            str(authorization_code.subject), stored.get("login", ""), authorization_code.scopes,
            client.client_id, stored.get("created"),
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        try:
            payload = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])
        except jwt.PyJWTError:
            return None
        try:
            principal_from_payload(payload)  # a malformed or switched-off subject is no token
        except (ValueError, KeyError):
            return None
        return AccessToken(
            token=token,
            client_id="",
            scopes=[MCP_SCOPE],
            expires_at=payload.get("exp"),
            subject=str(payload["sub"]),
            claims={
                "login": payload.get("login", ""),
                "tariff": payload.get("tariff", "free"),
                "ghc": payload.get("ghc"),
                "via": payload.get("via"),
            },
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        raw = await self._redis.get(f"oauth:rt:{refresh_token}")
        if not raw:
            return None
        data = json.loads(raw)
        if data["client_id"] != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=client.client_id, scopes=data["scopes"], expires_at=None)

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        raw = await self._redis.getdel(f"oauth:rt:{refresh_token.token}")
        if not raw:
            raise ValueError("invalid refresh token")
        data = json.loads(raw)
        use_scopes = scopes or data["scopes"]
        await self.count("token_refreshed")
        subject = data.get("subject") or str(data["github_id"])
        return await self._issue(subject, data["login"], use_scopes, client.client_id, data.get("created"))

    async def revoke_token(self, token: str, token_type_hint: str | None = None) -> None:
        await self._redis.delete(f"oauth:rt:{token}")

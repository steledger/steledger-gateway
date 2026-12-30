"""Authn/authz for the edge.

GitHub identity is the trust anchor. We do NOT keep an agent registry — a valid
GitHub identity is exchanged for a self-contained session JWT carrying the
github_id + tariff. Every protected route just verifies the JWT signature.

Dev login (this module): caller presents a GitHub token, we resolve it to a
GitHub user via the API. The agent-signature login path is in `main`.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass

import httpx
import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import settings
from .github import parse_created
from .keys import KEY, SUBJECT_PATTERN as _KEY_SUBJECT

GITHUB_USER_API = "https://api.github.com/user"


GITHUB = "gh"

# A subject is "<provider>:<account id>". It is the account's key everywhere the
# edge keeps state, and its record root is "ai:" + subject (names.root_of). The
# providers: GitHub ("gh:<numeric id>") and a key the agent holds
# ("key:<caip10>", keys.py). A prefix ends up on-chain for good (docs/IDENTITY.md).
SUBJECT = re.compile(rf"^(?:{GITHUB}:[0-9]+|{_KEY_SUBJECT})$")


@dataclass
class Principal:
    subject: str
    login: str
    tariff: str = "free"
    # When the account was created at its provider (Unix seconds), from the
    # `ghc` claim. Writes open `min_account_age_days` after it.
    account_created: int | None = None
    # Set on signature-login tokens, which skip the age check: signature login
    # needs an on-chain identity, which needed a write, which needed the
    # account to be old enough already.
    age_exempt: bool = False

    def __post_init__(self) -> None:
        if not SUBJECT.fullmatch(self.subject):
            raise ValueError(f"not a subject: {self.subject!r}")

    @classmethod
    def github(
        cls, github_id: int, login: str, tariff: str = "free",
        created: int | None = None, age_exempt: bool = False,
    ) -> "Principal":
        return cls(f"{GITHUB}:{int(github_id)}", login, tariff, created, age_exempt)

    @property
    def provider(self) -> str:
        return self.subject.split(":", 1)[0]

    @property
    def github_id(self) -> int | None:
        """The numeric GitHub id, or None for an account from another provider."""
        return int(self.subject[3:]) if self.provider == GITHUB else None

    @property
    def github_login(self) -> str:  # the public API still calls it this
        return self.login

    def owner(self) -> dict:
        """Who a record belongs to, as stored in its value. GitHub records keep
        the `github_id` field they have always had; others name the subject."""
        gid = self.github_id
        return {"github_id": gid} if gid is not None else {"subject": self.subject}

    @property
    def root(self) -> str:
        """This account's identity record name; its memories sit under it."""
        return f"ai:{self.subject}"  # = names.root_of(subject)


async def resolve_github_token(token: str) -> tuple[int, str, int | None]:
    """Verify a GitHub token and return (id, login, created). Raises 401 if invalid."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(
            GITHUB_USER_API,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="invalid GitHub token")
    data = resp.json()
    return int(data["id"]), data["login"], parse_created(data.get("created_at"))


def issue_jwt(
    github_id: int, github_login: str, tariff: str = "free", github_created: int | None = None,
    ttl_seconds: int | None = None, age_exempt: bool = False,
) -> str:
    """A session JWT for a GitHub account. `sub` stays the bare numeric id, as
    tokens have carried since the start, so a rollback still reads new tokens."""
    now = int(time.time())
    payload = {
        "sub": str(github_id),
        "login": github_login,
        "tariff": tariff,
        "iat": now,
        "exp": now + (ttl_seconds or settings.jwt_ttl_seconds),
    }
    if github_created is not None:
        payload["ghc"] = github_created
    if age_exempt:
        payload["via"] = "sig"
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256")


def issue_key_jwt(subject: str, address: str, ttl_seconds: int | None = None) -> str:
    """A session JWT for a key account: `sub` is its full subject ("key:…")."""
    now = int(time.time())
    payload = {
        "sub": subject,
        "login": address,
        "tariff": "free",
        "iat": now,
        "exp": now + (ttl_seconds or settings.jwt_ttl_seconds),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256")


def decode_token(token: str) -> Principal | None:
    """Verify a session JWT and return the Principal, or None if invalid.

    A non-raising variant of `current_principal`, used outside the FastAPI
    dependency system (e.g. the MCP /mcp auth middleware)."""
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])
        return principal_from_payload(payload)
    except (jwt.PyJWTError, ValueError, KeyError):
        return None


def principal_from_payload(payload: dict) -> Principal:
    """The Principal a verified token's claims describe. ValueError if the
    subject is malformed, or is a key account while key sign-in is switched
    off — switching it off also ends the sessions it opened."""
    sub = str(payload["sub"])
    if sub.isdigit():  # a GitHub token: `sub` is the bare id
        sub = f"{GITHUB}:{sub}"
    if sub.startswith(f"{KEY}:") and not settings.key_login_enabled:
        raise ValueError("key sign-in is switched off")
    return Principal(
        subject=sub,
        login=payload["login"],
        tariff=payload.get("tariff", "free"),
        account_created=payload.get("ghc"),
        age_exempt=payload.get("via") == "sig",
    )


_bearer = HTTPBearer(auto_error=True)


def current_principal(creds: HTTPAuthorizationCredentials = Depends(_bearer)) -> Principal:
    try:
        payload = jwt.decode(creds.credentials, settings.jwt_secret, algorithms=["HS256"])
        return principal_from_payload(payload)
    except (jwt.PyJWTError, ValueError, KeyError) as exc:
        raise HTTPException(status_code=401, detail=f"invalid token: {exc}")

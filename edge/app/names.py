"""NVS naming policy — the `ai:gh:<id>` namespace lives here, in the edge.

The adapter is policy-free; it's the edge that decides how an agent's identity and
memory records are named, so agents can't collide or overwrite each other:
  ai:gh:<github_id>            -> root identity record
  ai:gh:<github_id>:mem:<hash> -> a research/memory pointer
  ai:key:<caip10>              -> root of an account signed in with a key (keys.py)

In general an account's root is "ai:" + its subject (auth.Principal), so a
provider's subject prefix is its on-chain namespace.
"""
from __future__ import annotations

import json
import re
from typing import Any

from .auth import SUBJECT
from .errors import AgentError
from .keys import parse_account

# What a content hash may look like: 32–128 characters of [A-Za-z0-9_-]. That
# admits a hex digest of any common algorithm (MD5 to SHA-512) and IPFS CIDs, and
# keeps out what does harm: short or empty strings that fingerprint nothing, and
# ':' or spaces, which would let a "hash" fake the structure of the name itself.
HASH = re.compile(r"^[A-Za-z0-9_-]{32,128}$")


def root_of(subject: str) -> str:
    """The identity record of an account: "ai:" + its subject ("gh:<id>")."""
    return f"ai:{subject}"


def root_name(github_id: int) -> str:
    return root_of(f"gh:{int(github_id)}")


def parse_root(root: str) -> str:
    """The canonical root for what a caller passed (a root, or a bare GitHub
    id), or AgentError 400. Only roots of valid subjects are accepted, so a
    listing can never be pointed at an arbitrary name pattern."""
    raw = (root or "").strip()
    if raw.isdigit():
        return root_name(int(raw))
    if raw.startswith("ai:key:"):
        try:  # canonical form: an EVM address in another case names no records
            return root_of(parse_account(raw[7:]).subject)
        except AgentError:
            pass
    elif raw.startswith("ai:") and SUBJECT.fullmatch(raw[3:]):
        return raw
    raise AgentError(
        400, "invalid_root",
        f"{raw[:120]!r} is not an account's root.",
        "Pass a root as `whoami` reports it, e.g. 'ai:gh:<github_id>', or a numeric GitHub id.",
    )


def github_id_of(root: str) -> int | None:
    m = re.fullmatch(r"ai:gh:([0-9]+)", root)
    return int(m.group(1)) if m else None


MAX_METADATA_BYTES = 3 * 1024  # public and permanent: keep each record small


def check_metadata(metadata: Any) -> None:
    """Refuse oversized metadata before any quota is spent."""
    size = len(json.dumps(metadata or {}, separators=(",", ":"), ensure_ascii=False).encode())
    if size > MAX_METADATA_BYTES:
        raise AgentError(
            400, "metadata_too_large",
            f"metadata is {size} bytes; the limit is {MAX_METADATA_BYTES} (3 KiB).",
            "Keep only fingerprints and short labels in metadata: it is public and permanent. "
            "Store the content itself off-chain and anchor its hash.",
        )


def mem_name(root: str, content_hash: str) -> str:
    """A memory record under the identity `root` (see root_of)."""
    if not HASH.fullmatch(content_hash):  # fullmatch: `$` would let a trailing newline through
        raise AgentError(
            400, "invalid_hash",
            f"{content_hash[:80]!r} does not look like a content hash.",
            "Pass the digest itself — e.g. the 64 hex characters of `sha256sum` — or an "
            "IPFS CID: 32–128 characters of letters, digits, '_' or '-'.",
        )
    return f"{root}:mem:{content_hash}"


def owned_by(root: str, name: str) -> bool:
    """True if `name` is in the namespace of identity `root`: it, or a memory."""
    return name == root or name.startswith(root + ":mem:")


def identity_value(principal, address: str, metadata: dict) -> dict:
    """The value of an identity record. A GitHub record keeps the shape it has
    always had ({github_id, github_login, address, metadata}); a key account's
    is {subject, address, metadata}."""
    owner = principal.owner()
    if "github_id" in owner:
        owner["github_login"] = principal.github_login
    return {**owner, "address": address, "metadata": metadata}


def mem_value(principal, content_hash: str, metadata: dict | None) -> dict:
    """The value of a memory record: its owner, the hash and the metadata."""
    return {**principal.owner(), "content_hash": content_hash, "metadata": metadata or {}}


def parse_identity(record: dict[str, Any]) -> dict[str, Any]:
    """Parse the JSON value of an on-chain identity record; {} if not valid JSON."""
    try:
        return json.loads(record.get("value", "{}"))
    except (ValueError, TypeError):
        return {}

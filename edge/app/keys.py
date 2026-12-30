"""Sign-in with a key the agent holds (docs/IDENTITY.md §3.1).

An account here is a CAIP-10 id, and its subject is "key:" + that id, so its
records are `ai:key:<caip10>` and `ai:key:<caip10>:mem:<hash>`. Two families:

  - Emercoin: `bip122:00000000bcccd459d036a588d1008fce:<address>` (CAIP-2 for
    bip122 is the first 32 hex characters of the genesis block hash). The
    address kinds the node's `signmessage` signs with: P2PKH (`E…`) and P2WPKH
    (`em1q…`, lower case). The node verifies.
  - EVM: `eip155:0:0x…` with the EIP-55 checksum. Chain 0 is CAIP-10's "an
    externally owned account on no particular chain": one key is one account
    whatever network its wallet is on. Verified here (EIP-191 personal_sign).
    Contract wallets (EIP-1271) are not supported: they have no key to recover.

The text to sign follows CAIP-122; for EVM that is exactly EIP-4361 (SIWE), so
wallets recognise it and show it as a sign-in request.

These names go on-chain for good: the canonical forms above must never change.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone

from coincurve import PublicKey
from Crypto.Hash import keccak

from .errors import AgentError

KEY = "key"

EMERCOIN_CHAIN = "bip122:00000000bcccd459d036a588d1008fce"
EVM_ANY_CHAIN = "eip155:0"

_EMC_ADDRESS = r"(?:E[1-9A-HJ-NP-Za-km-z]{33}|em1q[02-9ac-hj-np-z]{38})"
_EVM_ADDRESS = r"0x[0-9a-fA-F]{40}"

# The subjects this module can produce, for auth.SUBJECT.
SUBJECT_PATTERN = (
    rf"{KEY}:{EMERCOIN_CHAIN}:{_EMC_ADDRESS}"
    rf"|{KEY}:{EVM_ANY_CHAIN}:{_EVM_ADDRESS}"
)


@dataclass(frozen=True)
class KeyAccount:
    caip10: str
    family: str  # "emercoin" or "evm"
    address: str

    @property
    def subject(self) -> str:
        return f"{KEY}:{self.caip10}"


def keccak256(data: bytes) -> bytes:
    return keccak.new(digest_bits=256, data=data).digest()


def evm_checksum(address: str) -> str:
    """EIP-55 mixed-case form of a 0x-prefixed 40-hex-digit address."""
    hexpart = address[2:].lower()
    digest = keccak256(hexpart.encode()).hex()
    return "0x" + "".join(c.upper() if int(digest[i], 16) >= 8 else c for i, c in enumerate(hexpart))


def _invalid(raw: str, why: str) -> AgentError:
    return AgentError(
        400, "invalid_account",
        f"{raw[:120]!r} is not an account this service can sign in: {why}",
        "Pass an Emercoin address (E… or em1q…), an EVM address (0x…), or either as a CAIP-10 id: "
        f"'{EMERCOIN_CHAIN}:E…' or 'eip155:<chain>:0x…'.",
    )


def parse_account(raw: str) -> KeyAccount:
    """The canonical account for an address or CAIP-10 id, or AgentError 400."""
    raw = (raw or "").strip()
    if raw.startswith("eip155:"):
        parts = raw.split(":")
        if len(parts) != 3 or not parts[1].isdigit():
            raise _invalid(raw, "expected eip155:<chain id>:0x<address>.")
        raw = parts[2]  # any EVM chain: an EOA is the same account on all of them
    elif raw.startswith("bip122:"):
        prefix, _, raw = raw.rpartition(":")
        if prefix != EMERCOIN_CHAIN:
            raise _invalid(prefix, f"the only bip122 chain here is Emercoin, {EMERCOIN_CHAIN}.")

    if re.fullmatch(_EVM_ADDRESS, raw):
        canonical = evm_checksum(raw)
        mixed = raw[2:] != raw[2:].lower() and raw[2:] != raw[2:].upper()
        if mixed and raw != canonical:  # a checksum that fails is a typo, not a case choice
            raise _invalid(raw, "its EIP-55 checksum does not match.")
        return KeyAccount(f"{EVM_ANY_CHAIN}:{canonical}", "evm", canonical)
    if re.fullmatch(r"EM1Q[02-9AC-HJ-NP-Z]{38}", raw):
        raw = raw.lower()  # bech32 is case-insensitive; upper case is for QR codes
    if re.fullmatch(_EMC_ADDRESS, raw):
        return KeyAccount(f"{EMERCOIN_CHAIN}:{raw}", "emercoin", raw)
    raise _invalid(raw, "not an Emercoin address that can sign (E… or em1q…) or an EVM address.")


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


STATEMENT = (
    "Sign in to Steledger. Signing proves you hold this key; "
    "it sends no transaction and costs nothing."
)


def sign_in_message(
    account: KeyAccount, domain: str, uri: str, nonce: str, issued: float, ttl: int
) -> str:
    """The CAIP-122 text the holder signs (EIP-4361 for EVM)."""
    if account.family == "evm":
        # EIP-4361 wants the "Ethereum" header (wallets match it) and a numeric
        # EIP-155 chain id; 1 by convention, the account itself is chain-agnostic.
        network, chain_id = "Ethereum", "1"
    else:
        network, chain_id = "Emercoin", EMERCOIN_CHAIN.split(":", 1)[1]
    return (
        f"{domain} wants you to sign in with your {network} account:\n"
        f"{account.address}\n"
        f"\n"
        f"{STATEMENT}\n"
        f"\n"
        f"URI: {uri}\n"
        f"Version: 1\n"
        f"Chain ID: {chain_id}\n"
        f"Nonce: {nonce}\n"
        f"Issued At: {_iso(issued)}\n"
        f"Expiration Time: {_iso(issued + ttl)}"
    )


def recover_evm(message: str, signature: str) -> str | None:
    """The EIP-55 address that personal_sign-ed `message`, or None if the
    signature is malformed. 65 bytes r‖s‖v, v in {27, 28} or {0, 1}."""
    try:
        sig = bytes.fromhex(signature.removeprefix("0x"))
    except ValueError:
        return None
    if len(sig) != 65:
        return None
    v = sig[64] - 27 if sig[64] >= 27 else sig[64]
    if v not in (0, 1):
        return None
    data = message.encode()
    digest = keccak256(b"\x19Ethereum Signed Message:\n" + str(len(data)).encode() + data)
    try:
        pub = PublicKey.from_signature_and_message(sig[:64] + bytes([v]), digest, hasher=None)
    except Exception:  # coincurve raises plain Exception on an unrecoverable signature
        return None
    return evm_checksum("0x" + keccak256(pub.format(compressed=False)[1:])[-20:].hex())

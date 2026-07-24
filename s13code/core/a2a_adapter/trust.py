"""Agent Card signing and verification seam.

The A2A card signature is a detached JWS: the protected header and signature
are stored in ``card.signatures`` while the canonicalised card is the payload.
This intentionally keeps trust outside discovery and task execution.
"""

from __future__ import annotations

import base64
import json
import os
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding


class CardTrustError(ValueError):
    """A discovered card did not meet the caller's trust policy."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def canonical_card(card: Mapping[str, object]) -> bytes:
    """Return the deterministic payload used by this S13Core implementation.

    Agent Cards contain no numbers in this implementation, so Python's compact
    sorted JSON is equivalent to the relevant RFC 8785/JCS form.  Production
    adapters should swap this function for a full RFC 8785 implementation.
    """

    payload = deepcopy(dict(card))
    payload.pop("signatures", None)
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sign_card(card: Mapping[str, object], private_key_pem: bytes, *, kid: str) -> dict:
    """Return a card with a detached RS256 JWS signature."""

    signed = deepcopy(dict(card))
    header = {"alg": "RS256", "kid": kid, "typ": "JOSE"}
    protected = _b64(json.dumps(header, sort_keys=True, separators=(",", ":")).encode())
    payload = _b64(canonical_card(signed))
    key = serialization.load_pem_private_key(private_key_pem, password=None)
    signature = key.sign(f"{protected}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256())
    signed["signatures"] = [{"protected": protected, "signature": _b64(signature)}]
    return signed


KeyResolver = Callable[[str], bytes | None]


def key_resolver_from_env(env_var: str = "S13_A2A_TRUSTED_KEYS") -> tuple[KeyResolver, bool]:
    """Build a KeyResolver from '<kid>=<path-to-pub.pem>[,<kid2>=<path2>]'.

    Returns ``(resolver, require_signature)``; ``require_signature`` is True iff at
    least one trusted key is configured. Malformed entries or unreadable key files
    raise ``ValueError`` immediately — this is security config, so fail fast rather
    than silently trusting nothing.
    """

    raw = os.getenv(env_var, "").strip()
    if not raw:
        return (lambda _kid: None), False
    registry: dict[str, bytes] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if "=" not in entry:
            raise ValueError(f"{env_var}: invalid entry (expected kid=path): {entry!r}")
        kid, _, path = entry.partition("=")
        kid, path = kid.strip(), path.strip()
        if not kid or not path:
            raise ValueError(f"{env_var}: invalid entry (expected kid=path): {entry!r}")
        try:
            registry[kid] = Path(path).read_bytes()
        except OSError as error:
            raise ValueError(f"{env_var}: cannot read key for kid={kid!r} at {path!r}: {error}") from error
    return (lambda kid: registry.get(kid)), True


@dataclass(frozen=True)
class AgentCardTrustPolicy:
    """Caller-owned trust decision.  Discovery alone is never authorization."""

    key_resolver: KeyResolver
    require_signature: bool = True
    allowed_algorithms: frozenset[str] = frozenset({"RS256"})

    def verify(self, card: Mapping[str, object]) -> None:
        signatures = card.get("signatures", [])
        if not signatures:
            if self.require_signature:
                raise CardTrustError("Agent Card is unsigned")
            return
        payload = _b64(canonical_card(card))
        errors: list[str] = []
        for item in signatures:
            try:
                protected = str(item["protected"])
                header = json.loads(_unb64(protected))
                algorithm, kid = header.get("alg"), header.get("kid")
                if algorithm not in self.allowed_algorithms or not kid:
                    raise CardTrustError("unacceptable signature algorithm or missing kid")
                public_pem = self.key_resolver(kid)
                if not public_pem:
                    raise CardTrustError(f"no trusted key for kid={kid}")
                public_key = serialization.load_pem_public_key(public_pem)
                public_key.verify(
                    _unb64(str(item["signature"])),
                    f"{protected}.{payload}".encode(),
                    padding.PKCS1v15(),
                    hashes.SHA256(),
                )
                return
            except (KeyError, ValueError, InvalidSignature, TypeError, CardTrustError) as error:
                errors.append(str(error))
        raise CardTrustError("No Agent Card signature could be verified: " + "; ".join(errors))

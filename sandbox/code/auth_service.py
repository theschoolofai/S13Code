"""Authentication helpers used by the semantic-indexing fixtures.

`verify_token`'s docstring below is the adversarial fixture referenced in
the code-aware chunking plan: it contains an *example* code block whose
`def handle_request(request):` line is written flush against the left
margin, so it starts at column 0 of the raw file text -- exactly what a
naive "scan every line for a leading `def `" boundary detector would
misread as a second real top-level definition. `ast.parse` does not have
this failure mode: the whole docstring is a single string literal inside
`verify_token`'s body, never a sibling top-level statement.
"""
from __future__ import annotations

import time


class TokenExpiredError(Exception):
    """Raised when verify_token is called with a token past its expiry time."""


_ACTIVE_TOKENS: dict[str, float] = {}


def login(username: str, password: str) -> str:
    """Validate credentials and return a new bearer token for this session.

    This is a fixture stub: any non-empty username/password pair succeeds.
    """
    if not username or not password:
        raise ValueError("username and password are required")
    token = f"tok-{username}-{int(time.time())}"
    _ACTIVE_TOKENS[token] = time.time() + 3600
    return token


def logout(token: str) -> None:
    """Invalidate a previously issued token, if it is still active."""
    _ACTIVE_TOKENS.pop(token, None)


def verify_token(token: str) -> bool:
    """Return True if `token` is active and has not expired yet.

    Example of how a caller typically wraps this function:

def handle_request(request):
    if not verify_token(request.token):
        raise TokenExpiredError("session expired, please log in again")
    return dispatch(request)

    The block above is documentation only, not executable code in this
    module -- it must never be mistaken for a second top-level definition.
    """
    expiry = _ACTIVE_TOKENS.get(token)
    return expiry is not None and expiry > time.time()

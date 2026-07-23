"""Part 3 adversarial test: late Go-peer completion after local cancel.

Claim under attack
------------------
Once S13 has cancelled a Go A2A task locally, a late remote ``completed`` artifact
must not become usable evidence.

Before the fix
--------------
``GoPeerClient(accept_late_completions=True)`` trusts whatever ``tasks/get``
returns after a local cancel. The attack below then leaks the late artifact.

After the fix (default)
-----------------------
The same attack sets ``discarded_late_completion`` and returns empty text /
canceled state — even if the remote peer never heard the cancel and still
finished (``notify_remote_cancel=False``).
"""
from __future__ import annotations

import pytest

from go_peer_util import running_go_peer
from s13code.go_peer import GoPeerClient


def _leaked_late_artifact(result: dict) -> bool:
    state = str((result.get("status") or {}).get("state", ""))
    text = str(result.get("text") or "")
    return state == "completed" and "late-leak" in text and not result.get("discarded_late_completion")


@pytest.mark.go_peer
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "accept_late_completions, expect_leak",
    [
        pytest.param(True, True, id="before_fix_leaks"),
        pytest.param(False, False, id="after_fix_discards"),
    ],
)
async def test_part3_late_completion_after_cancel_before_and_after_fix(
    accept_late_completions: bool,
    expect_leak: bool,
):
    """Same attack twice: buggy acceptor leaks; cancel fence discards."""
    with running_go_peer() as base:
        client = GoPeerClient(base, accept_late_completions=accept_late_completions)
        # Local fence only: peer keeps running and completes with an artifact.
        result = await client.run(
            "slow 250ms late-leak payload",
            cancel_after=0.05,
            notify_remote_cancel=False,
        )
        leaked = _leaked_late_artifact(result)
        assert leaked is expect_leak, result
        if not expect_leak:
            assert result.get("discarded_late_completion") is True
            assert result.get("text", "") == ""
            assert str((result.get("status") or {}).get("state")) == "canceled"
        else:
            assert "late-leak" in result.get("text", "")
            assert str((result.get("status") or {}).get("state")) == "completed"


@pytest.mark.go_peer
@pytest.mark.asyncio
async def test_part3_fixed_client_never_returns_late_artifact_text():
    with running_go_peer() as base:
        fixed = GoPeerClient(base, accept_late_completions=False)
        result = await fixed.run(
            "slow 200ms late-leak must vanish",
            cancel_after=0.04,
            notify_remote_cancel=False,
        )
        assert result.get("discarded_late_completion") is True
        assert "late-leak" not in (result.get("text") or "")
        assert (result.get("artifacts") or []) == []

from __future__ import annotations

import pytest

from go_peer_util import running_go_peer


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch, tmp_path):
    monkeypatch.setenv("S13_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("S13_A2A_GRPC_ENABLED", "0")
    monkeypatch.setenv("S13_SANDBOX_ROOT", str(tmp_path / "sandbox"))
    (tmp_path / "sandbox").mkdir()


@pytest.fixture
def app_client():
    from fastapi.testclient import TestClient
    from s13code.main import app

    with TestClient(app) as client:
        yield client


@pytest.fixture(scope="module")
def go_peer_base_url():
    with running_go_peer() as base:
        yield base


@pytest.fixture(scope="module")
def go_peer_authed_base_url():
    with running_go_peer(GO_PEER_BEARER="go-peer-test-token") as base:
        yield base


@pytest.fixture
def go_peer_push_base_url():
    with running_go_peer(GO_PEER_PUSH_SIGNING_SECRET="webhook-secret") as base:
        yield base

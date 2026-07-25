"""Unit tests for the env-configured trusted-key registry (key_resolver_from_env)."""
from __future__ import annotations

import pytest

from s13code.core.a2a_adapter.trust import key_resolver_from_env


def test_unset_env_var_yields_null_resolver_and_no_signature_requirement(monkeypatch):
    monkeypatch.delenv("S13_A2A_TRUSTED_KEYS", raising=False)
    resolver, require_signature = key_resolver_from_env()
    assert require_signature is False
    assert resolver("anything") is None


def test_single_kid_resolves_and_unknown_kid_does_not(monkeypatch, tmp_path):
    key_path = tmp_path / "pub.pem"
    key_path.write_bytes(b"-----BEGIN PUBLIC KEY-----\nfake\n-----END PUBLIC KEY-----\n")
    monkeypatch.setenv("S13_A2A_TRUSTED_KEYS", f"trusted-1={key_path}")
    resolver, require_signature = key_resolver_from_env()
    assert require_signature is True
    assert resolver("trusted-1") == key_path.read_bytes()
    assert resolver("unknown-kid") is None


def test_multiple_entries_resolve_independently(monkeypatch, tmp_path):
    path_a, path_b = tmp_path / "a.pem", tmp_path / "b.pem"
    path_a.write_bytes(b"pem-a")
    path_b.write_bytes(b"pem-b")
    monkeypatch.setenv("S13_A2A_TRUSTED_KEYS", f"kid-a={path_a},kid-b={path_b}")
    resolver, require_signature = key_resolver_from_env()
    assert require_signature is True
    assert resolver("kid-a") == b"pem-a"
    assert resolver("kid-b") == b"pem-b"
    assert resolver("kid-c") is None


def test_malformed_entry_without_equals_raises(monkeypatch):
    monkeypatch.setenv("S13_A2A_TRUSTED_KEYS", "not-a-kid-path-pair")
    with pytest.raises(ValueError, match="invalid entry"):
        key_resolver_from_env()


def test_entry_with_nonexistent_path_raises(monkeypatch, tmp_path):
    missing = tmp_path / "does-not-exist.pem"
    monkeypatch.setenv("S13_A2A_TRUSTED_KEYS", f"kid-x={missing}")
    with pytest.raises(ValueError, match="cannot read key"):
        key_resolver_from_env()

"""Launch helpers for examples/a2a-peer-go integration tests."""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
GO_PEER_DIR = ROOT / "examples" / "a2a-peer-go"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def running_go_peer(**env_extra: str) -> Iterator[str]:
    """Start the Go peer; yield base URL. Skip if ``go`` is missing unless required."""
    if shutil.which("go") is None:
        if os.getenv("S13_REQUIRE_GO_PEER", "").lower() in {"1", "true", "yes"}:
            pytest.fail("go toolchain required but not found on PATH")
        pytest.skip("go toolchain not on PATH")

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["GO_PEER_ADDR"] = f"127.0.0.1:{port}"
    env["GO_PEER_BASE_URL"] = base
    for key, value in env_extra.items():
        if value is not None:
            env[key] = value
    proc = subprocess.Popen(
        ["go", "run", "./cmd/peer"],
        cwd=GO_PEER_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.time() + 45
        last_error = None
        while time.time() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=1)
                pytest.fail(f"go peer exited early\nstdout:\n{out}\nstderr:\n{err}")
            try:
                response = httpx.get(f"{base}/healthz", timeout=0.5)
                if response.status_code == 200:
                    break
            except httpx.HTTPError as error:
                last_error = error
            time.sleep(0.1)
        else:
            proc.terminate()
            out, err = proc.communicate(timeout=5)
            pytest.fail(f"go peer did not become ready: {last_error}\nstdout:\n{out}\nstderr:\n{err}")
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

"""Integration-test fixtures.

The suite drives a *running* server over HTTP — it is the integration slice
each client step runs against its own stack (see gha-build.md). The target URL
comes from ``SERVER_URL`` so the client step can point it at its deterministic
in-cluster DNS name. Locally it defaults to a port-forwarded server.
"""

import os
import time

import httpx
import pytest


@pytest.fixture(scope="session")
def server_url() -> str:
    return os.environ.get("SERVER_URL", "http://localhost:8000").rstrip("/")


@pytest.fixture(scope="session", autouse=True)
def require_server_stably_ready(server_url: str):
    """Every test slice depends on its stack being healthy.

    Gate the slice on the server being *stably* Ready — `/readyz` returning 200
    on several consecutive polls. A single 200 is not enough: a server flapping
    under memory pressure (OOM → restart → OOM) can briefly answer 200, which
    would let a faulted stack pass. Requiring consecutive successes makes the
    build outcome robustly reflect stack health for every injected fault, not
    just the ones that take the server fully down.

    This is the contract that makes the demo honest: with the build-medic
    deployed, a recoverable fault is fixed and the gate passes; an unrecoverable
    fault leaves the stack unhealthy and the gate fails (alongside the agent's
    escalation).
    """
    need = int(os.environ.get("READY_CONSECUTIVE", "4"))
    deadline = time.monotonic() + float(os.environ.get("READY_TIMEOUT_S", "60"))
    consecutive = 0
    last = "no attempt"
    with httpx.Client(base_url=server_url, timeout=5.0) as c:
        while time.monotonic() < deadline:
            try:
                r = c.get("/readyz")
                ok = r.status_code == 200
                last = f"{r.status_code} {r.text[:100]}"
            except Exception as exc:  # noqa: BLE001
                ok = False
                last = f"unreachable: {exc!r}"
            consecutive = consecutive + 1 if ok else 0
            if consecutive >= need:
                return
            time.sleep(2)
    pytest.fail(
        f"server not stably ready: needed {need} consecutive /readyz=200; last response: {last}"
    )


@pytest.fixture
async def client(server_url: str):
    async with httpx.AsyncClient(base_url=server_url, timeout=10.0) as c:
        yield c

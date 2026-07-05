"""Integration suite driven against a live stack.

Split across client steps with pytest-split (``--splits N --group k``); each
client runs its slice against its own dedicated server + database. The suite is
sized so every client gets several **full-stack** tests — each does a real
round-trip through the server *and* its Postgres (create → read back / list),
so a faulted stack fails that client's slice. Tests are independent and
order-free (each uses unique names), so any split is valid and slices can run
in parallel against different servers.
"""

import uuid

import pytest


def _name() -> str:
    return f"item-{uuid.uuid4().hex[:12]}"


async def _create(client, name: str) -> dict:
    r = await client.post("/items", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()


# ---- liveness / readiness (cheap; the conftest gate also enforces readiness) --


async def test_healthz(client):
    r = await client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


async def test_readyz(client):
    r = await client.get("/readyz")
    assert r.status_code == 200
    assert r.json()["status"] == "ready"


# ---- full-stack: create → persist → read back (each hits server + DB) ---------


async def test_create_returns_201_and_int_id(client):
    item = await _create(client, _name())
    assert isinstance(item["id"], int) and item["id"] > 0


async def test_create_then_get_roundtrip(client):
    created = await _create(client, _name())
    fetched = await client.get(f"/items/{created['id']}")
    assert fetched.status_code == 200
    assert fetched.json() == created


async def test_created_item_appears_in_list(client):
    created = await _create(client, _name())
    listed = await client.get("/items")
    assert listed.status_code == 200
    assert any(i["id"] == created["id"] for i in listed.json())


async def test_create_preserves_name(client):
    name = _name()
    created = await _create(client, name)
    assert created["name"] == name
    fetched = (await client.get(f"/items/{created['id']}")).json()
    assert fetched["name"] == name


async def test_multiple_creates_get_distinct_ids(client):
    ids = {(await _create(client, _name()))["id"] for _ in range(3)}
    assert len(ids) == 3


async def test_list_grows_after_create(client):
    before = len((await client.get("/items")).json())
    await _create(client, _name())
    after = len((await client.get("/items")).json())
    assert after == before + 1


async def test_two_items_are_independent(client):
    a = await _create(client, _name())
    b = await _create(client, _name())
    assert a["id"] != b["id"]
    assert (await client.get(f"/items/{a['id']}")).json()["name"] == a["name"]
    assert (await client.get(f"/items/{b['id']}")).json()["name"] == b["name"]


async def test_item_persists_across_repeated_reads(client):
    created = await _create(client, _name())
    for _ in range(3):
        r = await client.get(f"/items/{created['id']}")
        assert r.status_code == 200 and r.json() == created


@pytest.mark.parametrize(
    "name",
    [
        "ascii-simple",
        "with spaces and 123",
        "unicode-café-déjà-vu-🚀",
        "x" * 200,  # long name, exercises the column width
    ],
)
async def test_create_various_names_roundtrip(client, name):
    created = await _create(client, f"{name}-{uuid.uuid4().hex[:6]}")
    fetched = await client.get(f"/items/{created['id']}")
    assert fetched.status_code == 200
    assert fetched.json()["name"] == created["name"]


async def test_list_ordered_by_id(client):
    a = await _create(client, _name())
    b = await _create(client, _name())
    items = (await client.get("/items")).json()
    ids = [i["id"] for i in items]
    # ids are monotonic in the DB; our two appear in ascending order
    assert ids.index(a["id"]) < ids.index(b["id"])


# ---- error paths (still hit the live server) ---------------------------------


@pytest.mark.parametrize("missing_id", [10_000_001, 10_000_002, 999_999_999])
async def test_get_missing_item_404(client, missing_id):
    r = await client.get(f"/items/{missing_id}")
    assert r.status_code == 404


async def test_create_missing_name_422(client):
    r = await client.post("/items", json={})
    assert r.status_code == 422

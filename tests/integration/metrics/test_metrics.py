import asyncio
from collections.abc import AsyncIterator

import pytest
from httpx import AsyncClient
from prometheus_client.parser import text_string_to_metric_families


async def scrape(client: AsyncClient) -> dict[tuple[str, frozenset[tuple[str, str]]], float]:
    response = await client.get("/metrics")
    assert response.status_code == 200
    return {
        (sample.name, frozenset(sample.labels.items())): sample.value
        for family in text_string_to_metric_families(response.text)
        for sample in family.samples
    }


@pytest.mark.case(id="METRICS-002")
async def test_cancel_before_headers(client: AsyncClient, caplog: pytest.LogCaptureFixture) -> None:
    path = "/api/v1/auth/login"
    reading = asyncio.Event()

    async def body() -> AsyncIterator[bytes]:
        reading.set()
        await asyncio.Event().wait()
        yield b"{}"

    before = await scrape(client)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        task = tasks.create_task(client.post(path, content=body()))
        await reading.wait()
        task.cancel()
    assert task.cancelled()
    assert any(getattr(record, "event", None) == "http.cancelled" for record in caplog.records)
    after = await scrape(client)
    for status, delta in (("cancelled", 1), ("500", 0)):
        labels = frozenset({("method", "POST"), ("path", path), ("status", status)})
        key = ("http_requests_total", labels)
        assert after.get(key, 0) == before.get(key, 0) + delta


@pytest.mark.case(id="METRICS-001")
async def test_metrics_count_requests_by_route_and_errors_by_code(client: AsyncClient) -> None:
    request = (
        "http_requests_total",
        frozenset({("method", "GET"), ("path", "/api/v1/auth/me"), ("status", "401")}),
    )
    error = (
        "app_errors_total",
        frozenset(
            {
                ("layer", "core"),
                ("code", "security.not_authenticated"),
                ("status", "401"),
                ("untranslated", "false"),
            }
        ),
    )
    before = await scrape(client)

    assert (await client.get("/api/v1/auth/me")).status_code == 401
    await client.get("/health")

    after = await scrape(client)
    assert after[request] == before.get(request, 0) + 1
    assert after[error] == before.get(error, 0) + 1
    assert not any(dict(labels).get("path") in {"/health", "/metrics"} for _, labels in after)

    unknown = "/api/v1/auth/me/unknown-user"
    assert (await client.get(unknown)).status_code == 404
    labels = frozenset({("method", "GET"), ("path", "unmatched"), ("status", "404")})
    key = ("http_requests_total", labels)
    updated = await scrape(client)
    assert updated[key] == after.get(key, 0) + 1
    assert not any(dict(tags).get("path") == unknown for _, tags in updated)

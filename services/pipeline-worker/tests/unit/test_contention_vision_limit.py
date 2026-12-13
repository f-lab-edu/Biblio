from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from tools.contention import limited_vision
from tools.contention.limited_vision import (
    GEMINI_LIMIT,
    GeminiBudgetExceeded,
    LimitedGeminiTransport,
    reserve_attempt,
)


def test_concurrent_attempts_share_one_persistent_limit(tmp_path):
    ledger = tmp_path / "calls.log"

    def reserve(_):
        try:
            return reserve_attempt(ledger)
        except GeminiBudgetExceeded:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(reserve, range(60)))
    assert sorted(n for n in outcomes if n) == list(range(1, 51))
    assert outcomes.count(None) == 10
    with pytest.raises(GeminiBudgetExceeded):
        reserve_attempt(ledger)


def test_invalid_counter_blocks_transmission(tmp_path):
    ledger = tmp_path / "calls.log"
    ledger.write_bytes(b"1\n3\n")
    with pytest.raises(GeminiBudgetExceeded):
        reserve_attempt(ledger)


@pytest.mark.asyncio
async def test_timeout_consumes_last_slot_and_retry_cannot_reach_network(tmp_path, monkeypatch):
    ledger = tmp_path / "calls.log"
    ledger.write_text("".join(f"{n}\n" for n in range(1, GEMINI_LIMIT)))
    monkeypatch.setattr(limited_vision, "LEDGER", ledger)
    monkeypatch.setattr(limited_vision, "checked", lambda path: path)
    endpoint = "https://example.invalid/generateContent"
    attempts = []

    async def timeout(self, request):
        attempts.append(request.url)
        raise httpx.ReadTimeout("timeout")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", timeout)
    transport = LimitedGeminiTransport(endpoint, lambda *args: None)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx.ReadTimeout):
            await client.post(endpoint)
        with pytest.raises(GeminiBudgetExceeded):
            await client.post(endpoint)
    assert attempts == [httpx.URL(endpoint)]
    assert len(ledger.read_text().splitlines()) == 50

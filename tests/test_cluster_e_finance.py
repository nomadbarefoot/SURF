from datetime import date, timedelta
from unittest.mock import AsyncMock

import pytest

from services import finance_service as finance


@pytest.fixture(autouse=True)
def isolated_stale_cache(monkeypatch):
    monkeypatch.setattr(finance, "_ERP_STALE_CACHE", {})


async def test_search_extract_accepts_public_content_and_rejects_errors():
    search = AsyncMock()
    search.search.return_value = {
        "success": True, "results": [{"url": "https://example.com", "snippet": ""}]
    }
    search.deep_extract.return_value = {"results": [
        {"content": "target $999", "error": "failed"},
        {"content": "target $125; 12 analysts"},
        {"content": ""},
    ]}
    data, _ = await finance.LadderWalker(None, search)._search_rung(
        {"query": "{symbol} targets"}, "abc", ["pt_mean", "analyst_count"]
    )
    assert data == {"pt_mean": "$125", "analyst_count": "12"}


@pytest.mark.parametrize("endpoint,market,required", [
    ("insider", "IN", "transactions"),
    ("insider", "US", "transactions"),
    ("corp_actions", "IN", "actions"),
])
async def test_unsupported_fallback_removed(endpoint, market, required):
    walker = finance.LadderWalker(None, None)
    walker._fetch_rung = AsyncMock(return_value=({}, None))
    walker._search_rung = AsyncMock()
    with pytest.raises(finance.LadderExhausted) as exc:
        await walker.walk(endpoint, market, "ABC", [required])
    assert "search_fallback" not in exc.value.tried
    walker._search_rung.assert_not_awaited()


async def test_walk_passes_market_and_extra_selectors(monkeypatch):
    rung = {"name": "direct", "url": "https://example.com"}
    monkeypatch.setattr(finance, "_SOURCES", {"example": {"US": [rung]}})
    walker = finance.LadderWalker(None, None)
    walker._fetch_rung = AsyncMock(return_value=({"price": "123"}, None))
    extra = {"price": {"type": "regex", "pattern": "(123)"}}
    await walker.walk("example", "US", "ABC", ["price"], extra)
    walker._fetch_rung.assert_awaited_once_with(rung, "ABC", extra, market="US")


async def test_us_erp_matching_html():
    fetch = AsyncMock()
    fetch.request.return_value = {
        "status": 200,
        "text": "<tr><td>United States</td><td>Aaa</td><td>0</td>"
                "<td>0.00%</td><td>4.33%</td></tr> January 2026",
    }
    service = finance.FinanceService(fetch, None, AsyncMock())
    service._cache.get.return_value = None
    result = await service.erp(home="US")
    assert "| ERP home | 4.33% |" in result["markdown"]
    assert "| ERP mature market | 4.33% |" in result["markdown"]
    assert "ladder exhausted" not in result["markdown"]


@pytest.mark.parametrize("endpoint", [
    "consensus", "insider", "corp_actions", "macro", "erp", "snapshot_us",
])
@pytest.mark.parametrize("exhausted", [True, False])
async def test_cache_ttl(endpoint, exhausted):
    cache = AsyncMock()
    cache.get.return_value = None
    service = finance.FinanceService(None, None, cache)
    data = {
        "_source": "example.com", "_as_of": "2026-01-01",
        "pt_mean": "100", "analyst_count": "12", "transactions": "purchase",
        "actions": "dividend", "yield_10y": "4", "erp_country": "4",
        "erp_mature": "4", "default_spread": "0", "price": "100",
    }
    service._walker = AsyncMock()
    for method in (service._walker.walk, service._walker.walk_merge):
        if exhausted:
            method.side_effect = finance.LadderExhausted(endpoint, "ABC", ["direct"])
        else:
            method.return_value = (data, "direct", "medium")
    args = () if endpoint in ("macro", "erp") else ("ABC",)
    result = await getattr(service, endpoint)(*args)
    assert result["success"] is True
    assert ("ladder exhausted" in result["markdown"]) == exhausted
    ttl = finance.NEGATIVE_CACHE_TTL if exhausted else finance.CACHE_TTL[endpoint]
    assert cache.set.await_args.kwargs["ttl"] == ttl


def test_future_as_of_is_medium():
    future = (date.today() + timedelta(days=1)).isoformat()
    assert finance._confidence("direct", future, 7) == "medium"
    assert finance._confidence("direct", date.today().isoformat(), 7) == "high"


async def test_stale_erp_cache_evicts_oldest():
    cache = AsyncMock()
    cache.get.return_value = None
    service = finance.FinanceService(None, None, cache)
    service._walker = AsyncMock()
    service._walker.walk.return_value = (
        {"erp_country": "4", "_source": "example.com", "_as_of": None},
        "direct", "medium",
    )
    for i in range(finance.ERP_STALE_CACHE_MAX_SIZE + 1):
        await service.erp(home=f"HOME{i}")
    assert len(finance._ERP_STALE_CACHE) == finance.ERP_STALE_CACHE_MAX_SIZE
    assert "HOME0:US" not in finance._ERP_STALE_CACHE
    assert "HOME1:US" in finance._ERP_STALE_CACHE


async def test_snapshot_us_always_marked_degraded_by_design():
    cache = AsyncMock()
    cache.get.return_value = None
    service = finance.FinanceService(None, None, cache)
    data = {
        "price": "100", "mktcap": "1B", "pct_off_52w": "125",
        "pe_ratio": "20", "shares_outstanding": "10M",
        "_source": "example.com", "_as_of": None,
    }
    service._walker = AsyncMock()
    service._walker.walk.return_value = (data, "direct", "medium")
    result = await service.snapshot_us("ABC")
    assert "degraded: true" in result["markdown"]

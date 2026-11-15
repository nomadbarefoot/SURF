"""Shared test configuration."""
import pytest


@pytest.fixture
def deny_private_networks(monkeypatch):
    """Pin the egress guard closed.

    Security assertions must hold regardless of the operator's .env, which may
    enable SURF_OUTBOUND_ALLOW_PRIVATE_NETWORKS for local UI testing.
    """
    from config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "outbound_allow_private_networks", False)
    from services.outbound_policy import get_outbound_policy

    get_outbound_policy()._dns_cache.clear()


@pytest.fixture
def allow_private_networks(monkeypatch):
    """Allow tests to reach local fixture servers."""
    from config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "outbound_allow_private_networks", True)
    # Wipe any DNS cache entries that may have been resolved before patching.
    from services.outbound_policy import get_outbound_policy

    policy = get_outbound_policy()
    policy._dns_cache.clear()


@pytest.fixture(autouse=True)
def loopback_test_client(monkeypatch):
    """Make TestClient look like a real loopback caller.

    The Host allowlist rejects Starlette's default ``testserver`` authority and
    keyless web access requires a loopback peer, so default to 127.0.0.1 for
    both unless a test passes its own values.
    """
    from starlette.testclient import TestClient

    original = TestClient.__init__

    def init(self, app, base_url="http://127.0.0.1:17777", *args, **kwargs):
        kwargs.setdefault("client", ("127.0.0.1", 50000))
        original(self, app, base_url, *args, **kwargs)

    monkeypatch.setattr(TestClient, "__init__", init)

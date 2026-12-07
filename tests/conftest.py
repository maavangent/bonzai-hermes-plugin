import pytest


@pytest.fixture(autouse=True)
def _never_restart_the_real_gateway(monkeypatch):
    """Installer tests must not restart the developer's running Hermes gateway."""
    monkeypatch.setenv("BONZAI_SKIP_GATEWAY_RESTART", "1")

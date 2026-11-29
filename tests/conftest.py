import pytest

from market_intel.storage import db


@pytest.fixture(autouse=True)
def no_real_claude_key(monkeypatch):
    """Tests never call the real Claude API, even when a developer's .env has a key:
    an empty env var wins over .env (load_dotenv doesn't override)."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")


@pytest.fixture(autouse=True)
def no_real_agents(monkeypatch):
    """Tests never start the real Claude Code (it may be installed and logged in) and
    never ask Yahoo for earnings dates. Tests with a fake `claude` delete the variable."""
    from market_intel.collectors import calendar
    from market_intel.research import runner

    monkeypatch.setenv(runner.DISABLE_ENV_VAR, "1")

    def offline(symbol):
        raise RuntimeError("no network in tests")

    monkeypatch.setattr(calendar, "yfinance_calendar", offline)


@pytest.fixture
def con():
    connection = db.connect(":memory:")
    db.init_schema(connection)
    yield connection
    connection.close()


@pytest.fixture(autouse=True)
def real_code_status(monkeypatch):
    """The CLI checks whether this copy is behind GitHub main (a git fetch). Tests stay
    offline; the real check is yielded for test_export, which runs it on a local remote."""
    from market_intel.delivery import export

    real = export.code_status
    monkeypatch.setattr(export, "code_status", lambda repo, **kw: {"commit": None})
    return real

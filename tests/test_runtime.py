"""A run that is cut short still delivers what was finished, and leaves a log."""

import json
import logging
import os
import stat
import sys

import pytest

from market_intel import cli, runtime
from market_intel.research import packet, runner

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake CLI is a shell script")


@pytest.fixture
def run_dir(tmp_path, monkeypatch):
    path = tmp_path / "data" / "research" / "2026-12-22"
    (path / "reports").mkdir(parents=True)
    tickers = [{"symbol": s} for s in ("KO", "AAPL", "NVDA")]
    (path / "index.json").write_text(json.dumps({"tickers": tickers}))
    monkeypatch.delenv(runner.DISABLE_ENV_VAR)
    return path


def run(tmp_path, monkeypatch, run_dir, script, **cfg):
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text(f"#!/bin/sh\ncd {run_dir}\n{script}\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    return runner.run_agents(run_dir, tmp_path, {"timeout_minutes": 1, **cfg})


def write(name, text='{"headline": "x"}'):
    return f"echo '{text}' > reports/{name}.json"


DONE = "echo '{\"is_error\": false}'"


def test_finished_files_become_the_final_report(tmp_path, monkeypatch, run_dir):
    script = [write(f"item_{s}") for s in ("KO", "AAPL", "NVDA")]
    script += [write("overview", '{"brief": {"changed": "c"}}'), DONE]
    res = run(tmp_path, monkeypatch, run_dir, "\n".join(script))
    final = json.loads((run_dir / "reports" / "final.json").read_text())
    assert res.ok and res.unfinished == ""
    assert [i["ticker"] for i in final["items"]] == ["KO", "AAPL", "NVDA"]
    assert final["brief"] == {"changed": "c"}


def test_time_limit_keeps_the_finished_cards(tmp_path, monkeypatch, run_dir):
    # AAPL was being written when time ran out, so its file is cut off.
    script = "\n".join([write("item_KO"), write("item_AAPL", '{"headl'), "exec sleep 30"])
    res = run(tmp_path, monkeypatch, run_dir, script, timeout_minutes=1 / 30)
    final = json.loads((run_dir / "reports" / "final.json").read_text())
    assert res.ok and [i["ticker"] for i in final["items"]] == ["KO"]
    assert "the cards for AAPL, NVDA and the opening summary" in res.unfinished


def test_an_earlier_runs_card_is_not_used(tmp_path, monkeypatch, run_dir):
    old = run_dir / "reports" / "item_KO.json"
    old.write_text('{"headline": "old"}')
    os.utime(old, (1, 1))
    res = run(tmp_path, monkeypatch, run_dir, "exec sleep 30", timeout_minutes=1 / 30)
    assert not res.ok and "no stock's card was" in res.reason


def test_retry_continues_after_a_lost_connection(tmp_path, monkeypatch, run_dir):
    monkeypatch.setattr(runner, "_online", lambda: True)
    error = '{"is_error": true, "result": "API Error: Unable to connect to API"}'
    rest = "; ".join(
        [write("item_AAPL"), write("item_NVDA"), write("overview", '{"summary": "s"}')]
    )
    script = f"""echo "$2" >> prompts
if [ -f reports/item_KO.json ]; then {rest}; {DONE}; exit 0; fi
{write("item_KO")}
echo '{error}'; exit 1"""
    res = run(tmp_path, monkeypatch, run_dir, script)
    final = json.loads((run_dir / "reports" / "final.json").read_text())
    assert res.ok and res.unfinished == "" and len(final["items"]) == 3
    first, second = (run_dir / "prompts").read_text().splitlines()
    assert "keep them" not in first and "data/research/2026-12-22/reports are finished" in second


def test_a_new_run_sets_the_earlier_reports_aside(tmp_path):
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "final.json").write_text("{}")
    (tmp_path / "claude_stream.jsonl").write_text("")
    packet._set_aside_earlier_run(tmp_path)
    assert not list((tmp_path / "reports").iterdir())
    moved = {p.name for p in (tmp_path / "previous").iterdir()}
    assert moved == {"final.json", "claude_stream.jsonl"}


# -------------------------------------------------------------------- log and sleep
def test_scheduled_run_leaves_a_log(tmp_path, monkeypatch):
    def fake_run(args):
        logging.getLogger("market_intel.cli").info("Digest sent to Telegram (1 message)")
        logging.getLogger("urllib3").debug("POST /botSECRET/sendMessage")
        return 1

    logging.getLogger().setLevel(logging.DEBUG)
    monkeypatch.setattr(cli, "cmd_run_daily", fake_run)
    assert cli.main(["-v", "run-daily", "--db", str(tmp_path / "x.duckdb")]) == 1
    (path,) = (tmp_path / "logs").glob("*_run-daily.log")
    text = path.read_text()
    assert "Digest sent to Telegram" in text and "exit code 1" in text and "SECRET" not in text


def test_a_crash_is_in_the_log(tmp_path, monkeypatch):
    def crash(args):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(cli, "cmd_run_daily", crash)
    with pytest.raises(RuntimeError):
        cli.main(["run-daily", "--db", str(tmp_path / "x.duckdb")])
    assert "database is locked" in next((tmp_path / "logs").glob("*.log")).read_text()


def test_pc_may_sleep_again_after_the_run(monkeypatch):
    calls = []
    monkeypatch.setattr(runtime.sys, "platform", "win32")
    monkeypatch.setattr(runtime, "_set_execution_state", lambda f: calls.append(f) or True)
    with pytest.raises(ValueError), runtime.keep_awake():
        raise ValueError
    assert calls == [0x80000001, 0x80000000]

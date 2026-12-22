"""Run the research agents with Claude Code, headless, under the Claude subscription.

``claude -p`` starts a Claude Code session without a window. Its main session is the
Chief Intelligence Officer (instructions in ``.claude/commands/research.md``) and it
calls the specialist subagents defined in ``.claude/agents/``. Nothing here calls the
Claude API, so with Claude Code logged in to Luka's subscription the run is free (it
counts toward the plan's usage limits).

Claude Code streams every step to ``claude_stream.jsonl`` in the run folder, so a run that
hits the time limit still shows where the time went. A run that loses the internet
connection (Wi-Fi drops, the PC wakes from sleep) waits for it to come back and starts again.

Safety: ``ANTHROPIC_API_KEY`` is removed from the session's environment, because Claude
Code bills the API instead of the subscription when that variable is set. Tools are
limited to reading files, calling subagents and writing inside the run's ``reports/``
folder.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

PAID_ENV_VARS = ("ANTHROPIC_API_KEY",)
STREAM_FILE = "claude_stream.jsonl"
# Set by the test suite so no test can start the real Claude Code by accident.
DISABLE_ENV_VAR = "MARKET_INTEL_NO_AGENTS"
CLAUDE_HOST = ("api.anthropic.com", 443)
PROBE_SECONDS = 30
# How Claude Code words a lost connection, after its own retries (about 3 minutes) ran out.
CONNECTION_ERRORS = (
    "unable to connect",
    "connection error",
    "connectionrefused",
    "econnrefused",
    "econnreset",
    "enotfound",
    "etimedout",
    "fetch failed",
)


@dataclass
class AgentRun:
    ok: bool
    reason: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    connection_lost: bool = False
    unfinished: str = ""  # what is missing when only part of the report could be used


def allowed_tools(rel_run_dir: str) -> list[str]:
    reports = f"./{rel_run_dir}/reports/**"
    return ["Read", "Glob", "Grep", "Task", "Agent", f"Write({reports})", f"Edit({reports})"]


DAILY_PROMPT = (
    "You are the Chief Intelligence Officer of the Berisho research desk. Read "
    ".claude/commands/research.md and follow it exactly for the run directory {run_dir}."
)
WEEKLY_PROMPT = (
    "You are the Chief Intelligence Officer of the Berisho research desk, writing the "
    "Sunday deep dive. Read .claude/commands/weekly.md and follow it exactly for the run "
    "directory {run_dir}."
)


CONTINUE_PROMPT = (
    " An earlier attempt lost its connection. The files already in {run_dir}/reports are "
    "finished work from this run: keep them, read what you need and write only what is missing. "
    "A full-depth ticker's card without bull and bear points is still its short version."
)


def build_command(
    exe: str, rel_run_dir: str, cfg: dict[str, Any], prompt: str = DAILY_PROMPT
) -> list[str]:
    prompt = prompt.format(run_dir=rel_run_dir)
    cmd = [
        exe,
        "-p",
        prompt,
        "--allowedTools",
        ",".join(allowed_tools(rel_run_dir)),
        "--output-format",
        "stream-json",
        "--verbose",  # required by stream-json with -p
        "--max-turns",
        str(int(cfg.get("max_turns", 80))),
    ]
    if cfg.get("model"):
        cmd += ["--model", str(cfg["model"])]
    if cfg.get("effort"):
        cmd += ["--effort", str(cfg["effort"])]
    return cmd


def clean_env(env: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if env is None else env)
    for var in PAID_ENV_VARS:
        if env.pop(var, None):
            log.info(
                "Removed %s from the agents' environment (keeps the run on the "
                "subscription, not the paid API)",
                var,
            )
    # Wait for the specialists inside the turn instead of running them in the background.
    env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
    return env


def _kill_tree(proc: subprocess.Popen) -> None:
    """Stop Claude Code and anything it started. On Windows killing only the launcher would
    leave the real process running (and using the plan) after we gave up on it."""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False
        )
    proc.kill()
    proc.wait()


def _last_result(stream: Path) -> dict[str, Any]:
    """The final ``result`` event of the stream, or {} when the run never got there."""
    for line in reversed(stream.read_text(encoding="utf-8", errors="replace").splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type", "result") == "result":
            return event
    return {}


def _progress(run_dir: Path, started: float) -> str:
    """What a timed-out run had finished, from the report files it wrote."""
    written = [p for p in (run_dir / "reports").glob("*_analyst_*.json")]
    done = sum(p.stat().st_mtime >= started for p in written)
    return f"{done} analyst report(s) were done, but no stock's card was; see {STREAM_FILE}"


def _final_written(run_dir: Path, started: float) -> bool:
    """Whether this run (not an earlier one today) left a complete final report."""
    for name in ("final.json", "weekly.json"):
        path = run_dir / "reports" / name
        try:
            if path.stat().st_mtime >= started and json.loads(path.read_text(encoding="utf-8")):
                return True
        except (OSError, ValueError):
            continue
    return False


def _read_json(path: Path, started: float) -> dict[str, Any] | None:
    """A report file this run wrote, or None when it is missing, old or cut off."""
    try:
        if path.stat().st_mtime < started:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def assemble_final(run_dir: Path, started: float) -> tuple[bool, str]:
    """Put the CIO's files (one per stock, then the overview) together as ``final.json``.
    Returns (whether there is anything to use, what is missing)."""
    try:
        manifest = json.loads((run_dir / "index.json").read_text(encoding="utf-8"))
        wanted = [t["symbol"] for t in manifest["tickers"]]
    except (OSError, ValueError, KeyError):
        return False, ""
    reports = run_dir / "reports"
    items, missing = [], []
    for sym in wanted:
        item = _read_json(reports / f"item_{sym}.json", started)
        if item is None:
            missing.append(sym)
        else:
            items.append({**item, "ticker": sym})
    if not items:
        return False, ""
    overview = _read_json(reports / "overview.json", started)
    final = {**(overview or {}), "items": items}
    (reports / "final.json").write_text(
        json.dumps(final, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    gaps = [f"the cards for {', '.join(missing)}"] if missing else []
    gaps += [] if overview else ["the opening summary"]
    if not gaps:
        return True, ""
    return True, (
        f"Claude was cut short before finishing {' and '.join(gaps)} today; the rest of "
        "the report is complete."
    )


def _online() -> bool:
    if os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy"):
        return True  # a direct probe says nothing about a proxied connection
    try:
        socket.create_connection(CLAUDE_HOST, timeout=10).close()
    except OSError:
        return False
    return True


def _wait_for_connection(minutes: float) -> bool:
    """Wait until Claude's servers answer. Counts probes instead of clock time, so the hours
    a PC spends asleep don't use up the wait."""
    for _ in range(max(1, int(minutes * 60 / PROBE_SECONDS))):
        if _online():
            return True
        time.sleep(PROBE_SECONDS)
    return _online()


def run_agents(
    run_dir: Path, repo_root: Path, cfg: dict[str, Any], prompt: str = DAILY_PROMPT
) -> AgentRun:
    """Run the agents; after a lost connection, wait for it and start again. Whatever the
    agents finished is used, even when the run as a whole didn't get to the end."""
    started = time.time() - 2  # file timestamps can be coarser than the clock
    result = _run_with_retries(run_dir, repo_root, cfg, prompt)
    if _final_written(run_dir, started):
        return result
    usable, unfinished = assemble_final(run_dir, started)
    if usable:
        if not result.ok:
            log.warning("%s. Using the finished part of the report.", result.reason)
        return AgentRun(True, "", result.meta, unfinished=unfinished)
    return result


def _run_with_retries(run_dir: Path, repo_root: Path, cfg: dict[str, Any], prompt: str) -> AgentRun:
    retries = int(cfg.get("connection_retries", 1))
    wait = float(cfg.get("connection_wait_minutes", 15))
    result = _run_once(run_dir, repo_root, cfg, prompt)
    for attempt in range(1, retries + 1):
        if not result.connection_lost:
            break
        log.warning("%s. Waiting up to %g min for the connection.", result.reason, wait)
        if not _wait_for_connection(wait):
            result.reason += f"; still offline after waiting {wait:g} minutes"
            break
        log.info("Connected. Starting the agents again (retry %d of %d)", attempt, retries)
        # Keep the failed attempt's log next to the new one.
        (run_dir / STREAM_FILE).replace(run_dir / f"claude_stream.failed{attempt}.jsonl")
        result = _run_once(run_dir, repo_root, cfg, prompt + CONTINUE_PROMPT)
    return result


def _run_once(run_dir: Path, repo_root: Path, cfg: dict[str, Any], prompt: str) -> AgentRun:
    if os.environ.get(DISABLE_ENV_VAR):
        return AgentRun(False, f"agents disabled ({DISABLE_ENV_VAR} is set)")
    exe = shutil.which(str(cfg.get("claude_command", "claude")))
    if not exe:
        return AgentRun(False, "Claude Code (the `claude` command) isn't installed or not on PATH")
    try:
        rel = run_dir.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return AgentRun(False, f"run directory {run_dir} must be inside the repo")
    cmd = build_command(exe, rel, cfg, prompt)
    timeout = int(float(cfg.get("timeout_minutes", 20)) * 60)
    log.info("Starting the research agents (Claude Code, up to %d min)", timeout // 60)
    stream, errors = run_dir / STREAM_FILE, run_dir / "claude_stderr.txt"
    started = time.time() - 2  # file timestamps can be coarser than the clock
    with stream.open("w", encoding="utf-8") as out_file, errors.open("w") as err_file:
        proc = subprocess.Popen(
            cmd,
            cwd=repo_root,
            env=clean_env(),
            stdin=subprocess.DEVNULL,
            stdout=out_file,
            stderr=err_file,
        )
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            if _final_written(run_dir, started):
                log.warning("Claude Code hit the time limit after writing the final report")
                return AgentRun(True)
            minutes = timeout // 60
            return AgentRun(
                False,
                f"the agents took longer than {minutes} minutes: {_progress(run_dir, started)}",
            )
    stderr = errors.read_text(encoding="utf-8", errors="replace")
    if not stderr:
        errors.unlink()
    out = _last_result(stream)
    (run_dir / "claude_output.json").write_text(json.dumps(out) + "\n", encoding="utf-8")
    meta: dict[str, Any] = {
        k: out.get(k) for k in ("num_turns", "duration_ms", "is_error", "subtype", "total_cost_usd")
    }
    if meta.get("total_cost_usd") is not None:
        log.info(
            "Agents finished: %s turns, %.1f min. Claude Code reports an API-equivalent "
            "cost of $%.2f; on the subscription this isn't billed.",
            meta.get("num_turns"),
            (meta.get("duration_ms") or 0) / 60000,
            meta["total_cost_usd"],
        )
    if proc.returncode != 0 or out.get("is_error"):
        text = (out.get("result") or stderr).strip()[:300]
        if any(e in text.lower() for e in CONNECTION_ERRORS):
            if _final_written(run_dir, started):
                log.warning("The connection dropped after the final report was written")
                return AgentRun(True, "", meta)
            reason = f"Claude Code lost its internet connection: {text}"
            return AgentRun(False, reason, meta, connection_lost=True)
        if "limit" in text.lower():
            return AgentRun(False, f"Claude usage limit reached: {text}", meta)
        return AgentRun(False, f"Claude Code exited with an error: {text or proc.returncode}", meta)
    return AgentRun(True, "", meta)

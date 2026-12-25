"""keepalive-prediction.yml goes red when the pre-UFC block is being served degraded.

Phase 4: if fight_history_espn fails to load, the service still answers 200 and
serves every corner's block as "unknown" (see service._get_dataframes). /health
says so in ``preUfc.state`` and the keep-alive, which already polls /health, turns
that into a failed run (and notify-on-failure into an Issue). Nobody reads /health
by hand, so without this the degradation would be silent.

The check runs on every pass (it reads the body the ping already fetched, from the
service's memory, at no cost to Neon), AFTER the heartbeat step, so the panel still
records that the service answered. The cadence does not change.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "keepalive-prediction.yml"


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _steps() -> list[dict]:
    return _workflow()["jobs"]["ping"]["steps"]


def _ping() -> dict:
    (ping,) = [step for step in _steps() if step.get("id") == "ping"]
    return ping


def _curl_line() -> str:
    lines = _ping()["run"].splitlines()
    return next(line for line in lines if "curl -fsS" in line).strip()


def _check_step() -> dict:
    matches = [step for step in _steps() if "preUfc" in step.get("run", "")]
    assert len(matches) == 1, "exactly one step must check preUfc"
    return matches[0]


def _check_script() -> str:
    """The Python the check step feeds to python3 through a quoted heredoc."""
    match = re.search(r"<<'PY'\n(.*?)\nPY\b", _check_step()["run"], re.DOTALL)
    assert match, "the check is a python3 heredoc (<<'PY' ... PY)"
    return match.group(1)


def test_cadence_is_unchanged():
    workflow = _workflow()
    # PyYAML reads the bare key `on` as the boolean True.
    triggers = workflow.get("on", workflow.get(True))
    assert [entry["cron"] for entry in triggers["schedule"]] == [
        "*/10 * * * *",
        "5 * * * *",
    ]


def test_ping_keeps_the_body_without_a_pipe():
    """The body is written to a file by curl itself: a pipe would hand the step
    the exit code of the last command and hide a failed curl."""
    ping = _ping()["run"]
    assert "curl -fsS" in ping
    assert '-o "$RUNNER_TEMP/health.json"' in ping
    assert "|" not in ping.replace("||", "")


def test_the_curl_line_has_single_spaces():
    """A lost line continuation left a run of spaces in the middle of the curl
    command: bash still runs it, but it reads like a broken command."""
    assert "  " not in _curl_line(), _curl_line()


def test_a_bad_answer_from_render_does_not_fail_the_run():
    """s36: a red run mails the owner through notify-on-failure, and most bad
    answers were blips. The alert is now monitor.yml's, after one hour."""
    assert _ping()["continue-on-error"] is True
    last = _steps()[-1]
    assert last["if"] == "steps.ping.outcome == 'failure'"
    assert "::warning" in last["run"] and "exit" not in last["run"]


def _database_step() -> dict:
    (step,) = [s for s in _steps() if s["name"] == "Distinguir a Render de su base"]
    return step


def test_render_without_its_database_still_fails_the_run():
    """/health answers 503 with ?deep=true if Neon does not answer from Render, and
    monitor.yml only asks for the shallow one: nobody else would raise it."""
    step = _database_step()
    assert step["if"] == "env.PROFUNDO == 'true' && steps.ping.outcome == 'failure'"
    assert "continue-on-error" not in step


def test_a_pass_does_not_cancel_the_one_running():
    """notify-on-failure opens an Issue for a cancelled run: a false alarm."""
    assert _workflow()["concurrency"] == {
        "group": "keepalive-prediction", "cancel-in-progress": False,
    }


def test_the_heartbeat_needs_a_good_ping():
    """With continue-on-error the later steps run even if the ping failed: without
    this condition /estado would record a heartbeat of a dead service."""
    heartbeat = next(step for step in _steps() if step["name"] == "Anotar el latido")
    assert heartbeat["if"] == "env.PROFUNDO == 'true' && steps.ping.outcome == 'success'"


def test_an_empty_secret_still_fails_the_run():
    """continue-on-error would hide it, so it is checked before the ping."""
    first = _steps()[0]
    assert first["name"] == "Comprobar que hay direccion"
    assert "continue-on-error" not in first and "if" not in first
    assert _steps()[1]["id"] == "ping"


def test_the_retries_fit_in_the_job():
    """--max-time is per attempt. curl starts no retry past --retry-max-time (a
    longer Retry-After makes it give up), so the worst case is that, plus one
    delay, plus one full attempt. A job timeout would open a cron-failure Issue."""
    curl = _curl_line()

    def value(option: str) -> int:
        return int(re.search(rf"{option} (\d+)", curl).group(1))

    assert value("--retry") == 3
    worst = value("--retry-max-time") + value("--retry-delay") + value("--max-time")
    # Then the step that tells Render from its database: two single attempts.
    database = int(re.search(r"--max-time (\d+)", _database_step()["run"]).group(1))
    assert worst + 2 * database + 30 <= _workflow()["jobs"]["ping"]["timeout-minutes"] * 60
    # A cold start takes ~50 s, and a slow first attempt still gets a second one.
    assert value("--max-time") + value("--retry-delay") <= value("--retry-max-time")
    assert "MMAStatusBot/1.0 (+https://mmastatus.app)" in curl


def test_check_runs_after_the_heartbeat():
    names = [step["name"] for step in _steps()]
    assert names.index(_check_step()["name"]) > names.index("Anotar el latido")
    # On every pass that got an answer, shallow and deep.
    assert _check_step()["if"] == "steps.ping.outcome == 'success'"
    assert '"$RUNNER_TEMP/health.json"' in _check_step()["run"]


@pytest.mark.parametrize(
    ("body", "exit_code"),
    [
        ({"status": "ok", "preUfc": {"needed": True, "state": "unavailable"}}, 1),
        ({"status": "ok", "preUfc": {"needed": True, "state": "ok"}}, 0),
        ({"status": "ok", "preUfc": {"needed": True, "state": "not_loaded"}}, 0),
        ({"status": "ok", "preUfc": {"needed": False, "state": "not_needed"}}, 0),
        # A service from before phase 4: no preUfc at all.
        ({"status": "ok", "db": "skipped"}, 0),
        ("<html>not json</html>", 0),
    ],
    ids=["unavailable", "ok", "not-loaded", "not-needed", "old-service", "not-json"],
)
def test_check_fails_only_when_the_block_is_needed_and_unavailable(
    tmp_path, body, exit_code
):
    health = tmp_path / "health.json"
    text = body if isinstance(body, str) else json.dumps(body)
    health.write_text(text, encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-c", _check_script(), str(health)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == exit_code, result.stdout + result.stderr
    if exit_code:
        assert "::error::" in result.stdout

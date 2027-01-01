"""The nightly check, with a stand-in for the Rhesis command and for GitHub's issues."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "rhesis_drift.py"
SHA = "a" * 40
FIRST, LATER = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
# Plays the verdicts in `plan`, one per run, and writes down what it was asked.
RHESIS = """
import json, sys
from pathlib import Path
here = Path(__file__).parent
plan = json.loads((here / "plan").read_text())
runs = here / "runs"
args = sys.argv[1:]
with open(here / "calls", "a") as calls:
    calls.write(json.dumps(args) + "\\n")
number = len(runs.read_text()) if runs.exists() else 0
if args[0] == "run":
    runs.write_text("x" * (number + 1))
    status = "failed" if plan["verdicts"][number] == "crash" else "completed"
    print(json.dumps({"run": {"id": f"run-{number + 1}", "status": status}, "url": "https://r/run"}))
    sys.exit(status == "failed")
asked = json.loads(args[3])
if args[1] == "get_test_run":
    print(json.dumps({"test_configuration": {"test_set": {"id": "ts"}, "endpoint": {"name": "chat"}}}))
elif args[1] == "list_test_runs":
    print(json.dumps({"results": [{"id": plan["first"] or asked_id} for asked_id in ["run-1"]]}))
elif asked["baseline"] == plan.get("gone"):
    sys.exit("No baseline run")
else:
    print(json.dumps({
        "verdict": plan["verdicts"][number - 1], "tests_matched": 6, "url": "https://r/compare",
        "baseline": {"id": asked["baseline"], "code": {"sha": plan.get("sha", "aaaaaaa")}},
        "metrics": [{"name": "Right answer", "before": 1, "after": 0, "noise": 0.5,
                     "verdict": plan["verdicts"][number - 1]}],
    }))
"""


@pytest.fixture
def github():
    class Handler(BaseHTTPRequestHandler):
        def _answer(self, body, status=200):
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _body(self):
            return json.loads(self.rfile.read(int(self.headers["Content-Length"])))

        def do_GET(self):
            self._answer(server.issues[::-1], 403 if server.refuses else 200)

        def do_POST(self):
            if self.path.endswith("/comments"):
                server.comments.append(self._body()["body"])
                return self._answer({}, 201)
            number = len(server.issues) + 1
            url = f"https://github.example/{number}"
            new = {"number": number, "state": "open", "html_url": url, **self._body()}
            server.issues.append(new)
            self._answer(new, 201)

        def do_PATCH(self):
            server.issues[int(self.path.rsplit("/", 1)[1]) - 1].update(self._body())
            self._answer({})

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.issues, server.comments, server.refuses = [], [], False
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    ).start()
    yield server
    server.shutdown()


@pytest.fixture
def night(tmp_path, github):
    """One night: the exit code, the outputs and the log."""
    (tmp_path / "rhesis.py").write_text(RHESIS)

    def run(*verdicts, first=FIRST, event="schedule", **plan):
        for name in ("runs", "calls", "out"):
            (tmp_path / name).unlink(missing_ok=True)
        (tmp_path / "plan").write_text(json.dumps({"verdicts": verdicts, "first": first, **plan}))
        env = {
            "PATH": os.environ["PATH"],
            "GITHUB_API_URL": f"http://127.0.0.1:{github.server_port}",
            "GITHUB_REPOSITORY": "acme/shop",
            "GITHUB_SHA": SHA,
            "GITHUB_EVENT_NAME": event,
            "GITHUB_OUTPUT": str(tmp_path / "out"),
            "INPUT_AGENT": "app:chat",
            "INPUT_COMMAND": f"{sys.executable} {tmp_path / 'rhesis.py'}",
            "INPUT_GITHUB_TOKEN": "t",
            "RHESIS_API_KEY": "k",
            "RHESIS_PROJECT_ID": "p",
        }
        done = subprocess.run(
            [sys.executable, "-I", str(SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        out = tmp_path / "out"
        lines = out.read_text().splitlines() if out.exists() else []
        calls = tmp_path / "calls"
        run.calls = (
            [json.loads(c) for c in calls.read_text().splitlines()] if calls.exists() else []
        )
        return (
            done.returncode,
            dict(line.split("=", 1) for line in lines),
            done.stdout + done.stderr,
        )

    return run


def test_the_first_run_of_a_commit_is_what_later_ones_are_compared_with(night, github):
    code, out, _ = night("worse", first=None)
    assert (code, out["verdict"], github.issues) == (0, "no_baseline", [])
    [_, _, listing] = night.calls
    asked = json.loads(listing[3])
    assert f"code_version/git_sha eq '{SHA}'" in asked["$filter"]
    assert "test_configuration/test_set_id eq 'ts'" in asked["$filter"]
    assert "test_configuration/endpoint/name eq 'chat'" in asked["$filter"]
    assert (asked["sort_order"], asked["limit"]) == ("asc", 1)


def test_worse_twice_opens_an_issue_and_the_next_night_updates_it(night, github):
    code, out, _ = night("worse", "worse")
    [issue] = github.issues
    assert (code, out["verdict"], out["issue-url"]) == (0, "worse", issue["html_url"])
    assert issue["labels"] == ["agent-drift"]
    assert "app:chat" in issue["title"]
    assert "still commit aaaaaaa" in issue["body"]
    assert "| Right answer | 100% | 0% | ±50% | worse |" in issue["body"]

    night("worse")
    assert len(github.issues) == 1


def test_worse_only_once_is_chance(night, github):
    code, out, _ = night("worse", "not_distinguishable")
    assert (code, out["verdict"], github.issues) == (0, "unclear", [])


def test_the_issue_closes_when_two_runs_are_not_worse(night, github):
    night("worse", "worse")
    assert night("not_distinguishable", "worse")[1]["verdict"] == "unclear"
    assert github.issues[0]["state"] == "open"

    assert night("not_distinguishable", "better")[1]["verdict"] == "not_worse"
    assert github.issues[0]["state"] == "closed"
    assert "as good as before" in github.comments[0]

    night("worse", "worse")
    assert [i["state"] for i in github.issues] == ["closed", "open"]


def test_an_open_issue_keeps_its_baseline_after_a_merge(night, github):
    night("worse", "worse")
    night("worse", first=LATER, sha="bbbbbbb")
    asked = [json.loads(c[3])["baseline"] for c in night.calls if c[1] == "compare_runs"]
    assert asked == [FIRST]
    assert "started on commit bbbbbbb" in github.issues[0]["body"]


def test_a_baseline_that_was_deleted_is_replaced(night, github):
    night("worse", "worse")
    night("worse", first=LATER, gone=FIRST)
    assert f"<!-- baseline {LATER} -->" in github.issues[0]["body"]


def test_accepted_results_stay_quiet_until_the_code_changes(night, github):
    night("worse", "worse")
    github.issues[0].update(state="closed", state_reason="not_planned")
    assert night("worse")[1]["verdict"] == "worse"
    assert len(github.issues) == 1

    night("worse", "worse", first=LATER)
    assert len(github.issues) == 2


@pytest.mark.parametrize("verdicts", [("crash",), ("worse", "crash")])
def test_a_run_that_breaks_fails_the_job_and_leaves_the_issues(night, github, verdicts):
    code, out, _ = night(*verdicts)
    assert (code, out["verdict"], github.issues) == (1, "failed", [])


def test_a_missing_permission_is_named_before_any_test_runs(night, github):
    github.refuses = True
    code, out, log = night("worse")
    assert (code, out["verdict"], night.calls) == (1, "failed", [])
    assert "issues: write" in log


def test_it_refuses_pull_requests(night):
    code, _, log = night("worse", event="pull_request")
    assert code == 1 and "for a schedule" in log

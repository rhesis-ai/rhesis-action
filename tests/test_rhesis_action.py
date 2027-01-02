"""The whole script, with a stand-in for the Rhesis command and for GitHub's API."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "rhesis_action.py"
REPO = "acme/shop"
COMPARISON = {
    "verdict": "worse",
    "url": "https://rhesis.example/compare",
    "baseline": {"id": "r-0", "kind": "previous", "branch": "main"},
    "tests_matched": 6,
    "metrics": [
        {"name": "Refund policy", "before": 0.94, "after": 0.5, "noise": 0.2, "verdict": "worse"}
    ],
    "flipped": {
        "to_fail": [{"test": "Asks @bob", "before": "3/3", "after": "0/3"}],
        "more_to_fail": 3,
        "to_pass": 1,
    },
    "explanation": {
        "differences": [
            {
                "what": "`search_policy` ended with an error",
                "failing": "3 of 3",
                "passing": "0 of 3",
                "example": "t-1",
            }
        ],
        "model": {"differences": [{"what": "Ann lives in Kiel", "failing": "3 of 3"}]},
    },
    "cost_usd_per_conversation": {"before": 0.002, "after": 0.003, "verdict": "worse"},
}
ANSWER = {
    "run": {"id": "r-1", "status": "completed"},
    "url": "https://rhesis.example/r-1",
    "metrics": [{"name": "Refund policy", "passed": 9, "of": 18}],
}


@pytest.fixture
def github():
    """Keeps the comments of pull request 7."""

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
            if self.path == "/user":
                return self._answer({"login": server.me}, 200 if server.me else 403)
            page = int(self.path.rsplit("page=", 1)[1])
            self._answer(server.comments[(page - 1) * 100 : page * 100])

        def do_POST(self):
            if server.refuses:
                return self._answer({}, 403)
            new = {"id": len(server.comments) + 1, "user": {"type": "Bot"}, **self._body()}
            server.comments.append(new)
            self._answer(new, 201)

        def do_PATCH(self):
            server.comments[int(self.path.rsplit("/", 1)[1]) - 1].update(self._body())
            self._answer({})

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.comments, server.refuses, server.me = [], False, None
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    ).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def act(github, tmp_path):
    def run(answer=ANSWER, code=0, pull_request=True, source=REPO, user="ann", **env):
        fake = tmp_path / "fake.py"
        out = answer if isinstance(answer, str) else json.dumps(answer)
        fake.write_text(
            "import json, os, sys\n"
            f"json.dump([sys.argv[1:], dict(os.environ)], open({str(tmp_path / 'call')!r}, 'w'))\n"
            f"print({out!r})\nsys.exit({code})\n"
        )
        event = {"pull_request": {"number": 7, "user": {"login": user}}} if pull_request else {}
        if pull_request:
            repo = {"full_name": source} if source else None
            event["pull_request"]["head"] = {"repo": repo, "sha": "abc1234def"}
        (tmp_path / "event").write_text(json.dumps(event))
        for name in ("call", "output", "summary"):
            (tmp_path / name).unlink(missing_ok=True)
        full = {
            "PATH": os.environ["PATH"],
            "GITHUB_API_URL": f"http://127.0.0.1:{github.server_address[1]}",
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_EVENT_PATH": str(tmp_path / "event"),
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
            "INPUT_AGENT": "shop.agent:chat",
            "INPUT_FAIL_ON": "worse",
            "INPUT_COMMAND": f"'{sys.executable}' '{fake}'",
            "INPUT_GITHUB_TOKEN": "gh-token",
            "RHESIS_API_KEY": "key",
            "RHESIS_PROJECT_ID": "project",
            **env,
        }
        done = subprocess.run(
            [sys.executable, "-I", str(SCRIPT)],
            env=full,
            capture_output=True,
            text=True,
            check=False,
        )
        read = lambda n: (tmp_path / n).read_text() if (tmp_path / n).exists() else None
        call = json.loads(read("call")) if read("call") else None
        return done, call, read("output"), read("summary")

    return run


def test_a_worse_pull_request_fails_and_says_what_got_worse(act, github):
    done, (args, env), output, summary = act({**ANSWER, "comparison": COMPARISON}, code=2)

    assert done.returncode == 2
    assert args == [
        "run",
        "shop.agent:chat",
        "--json",
        "--trials",
        "3",
        "--fail-on",
        "worse",
        "--dev",
        "--baseline",
        "default-branch",
    ]
    assert "INPUT_GITHUB_TOKEN" not in env
    [comment] = github.comments
    assert "Rhesis: Worse than main" in comment["body"]
    assert "| Refund policy | 94% | 50% | ±20% | worse |" in comment["body"]
    assert "@\u200bbob (3/3 to 0/3)" in comment["body"] and "@bob" not in comment["body"]
    assert "- and 3 more" in comment["body"]
    assert "| search\\_policy ended with an error | 3 of 3 | 0 of 3 |" in comment["body"]
    assert "Kiel" not in comment["body"] + summary + done.stdout + done.stderr
    assert "0.002 to 0.003 USD" in comment["body"]
    assert "Worse than main" in summary
    assert output == "verdict=worse\nrun-url=https://rhesis.example/r-1\n"


def test_the_next_push_updates_the_comment(act, github):
    github.comments += [{"id": n + 1, "user": {"type": "User"}, "body": "Hi"} for n in range(120)]
    act({**ANSWER, "comparison": COMPARISON}, code=2)
    done, *_ = act({**ANSWER, "comparison": {**COMPARISON, "verdict": "better", "flipped": {}}})
    assert done.returncode == 0
    assert len(github.comments) == 121
    assert "Better than main" in github.comments[-1]["body"]
    assert "Now failing" not in github.comments[-1]["body"]


def test_two_agents_have_a_comment_each(act, github):
    act()
    act(INPUT_AGENT="shop.returns:chat")
    act(INPUT_WORKING_DIRECTORY="services/returns")
    assert len(github.comments) == 3


def test_a_personal_token_updates_its_own_comment(act, github):
    github.me = "release-helper"
    act()
    github.comments[0]["user"] = {"type": "User", "login": "release-helper"}
    act()
    assert len(github.comments) == 1
    assert "For commit abc1234." in github.comments[0]["body"]


def test_a_person_quoting_the_comment_keeps_theirs(act, github):
    act()
    github.comments[0]["user"]["type"] = "User"
    act()
    assert len(github.comments) == 2


def test_the_default_branch_makes_a_regular_run(act, github):
    done, (args, _), output, summary = act(
        {**ANSWER, "not_compared": {"code": "no_baseline", "message": "First."}},
        pull_request=False,
    )
    assert done.returncode == 0
    assert "--dev" not in args and "--baseline" not in args
    assert github.comments == []
    assert "First run" in summary and "9 of 18" in summary
    assert output.startswith("verdict=no_baseline\n")


@pytest.mark.parametrize(
    "source, user", [("bob/shop", "bob"), (None, "x"), (REPO, "dependabot[bot]")]
)
def test_without_secrets_the_tests_are_skipped(act, github, source, user):
    done, call, output, _ = act(source=source, user=user, RHESIS_API_KEY="")
    assert done.returncode == 0 and call is None
    assert "::notice::The agent tests were skipped." in done.stdout
    assert output.startswith("verdict=skipped\n")


@pytest.mark.parametrize("empty", ["RHESIS_API_KEY", "RHESIS_PROJECT_ID"])
def test_a_forgotten_setting_fails(act, empty):
    done, call, *_ = act(**{empty: ""})
    assert done.returncode == 1 and call is None
    assert "::error::Empty input:" in done.stdout


def test_a_crash_fails_the_check_and_says_so(act, github):
    done, *_ = act("Traceback", code=1)
    assert done.returncode == 1 and "Traceback" in done.stdout
    assert "did not run" in github.comments[0]["body"]


def test_a_failed_comparison_says_that_the_tests_ran(act, github):
    why = {"code": "comparison_failed", "message": "No comparison: Internal error"}
    done, _, output, _ = act({**ANSWER, "not_compared": why}, code=1)
    assert done.returncode == 1 and output.startswith("verdict=not_compared\n")
    assert "could not be compared" in github.comments[0]["body"]
    assert "9 of 18" in github.comments[0]["body"]


def test_an_unfinished_run_shows_the_reason(act, github):
    why = {"code": "run_not_completed", "message": "No comparison: the run did not complete."}
    policy = [{"what": f"Policy {n}", "count": 9, "metric": "Refund policy"} for n in range(3)]
    broken = {"errors": 1, "failures": [*policy, {"what": "KeyError: 'order'", "count": 1}]}
    done, _, output, _ = act({**ANSWER, **broken, "not_compared": why}, code=1)
    assert "1 conversation ended with an error." in github.comments[0]["body"]
    assert "KeyError: 'order' (1 time)" in github.comments[0]["body"]
    assert done.returncode == 1 and output.startswith("verdict=failed\n")
    assert "did not complete" in github.comments[0]["body"]


def test_worse_on_held_out_tests_only_shows_their_count(act, github):
    held_out = {"tests": 8, "before": 0.9, "after": 0.4, "verdict": "worse"}
    comparison = {**COMPARISON, "verdict": "better", "flipped": {}, "held_out": held_out}
    _, _, output, _ = act({**ANSWER, "comparison": comparison}, code=2)
    assert output.startswith("verdict=worse\n")
    assert "Held-out tests (8): worse." in github.comments[0]["body"]
    assert "40%" not in github.comments[0]["body"]


def test_runs_without_a_test_in_common_give_no_verdict(act, github):
    comparison = {"verdict": "too_few_tests", "tests_matched": 0, "url": "https://x"}
    act({**ANSWER, "comparison": comparison})
    assert "no test in common" in github.comments[0]["body"]


def test_a_comment_that_is_refused_does_not_change_the_result(act, github):
    github.refuses = True
    done, *_ = act()
    assert done.returncode == 0
    assert "::warning::" in done.stdout and "pull-requests: write" in done.stdout


def test_no_comment_when_switched_off(act, github):
    act(INPUT_COMMENT="false")
    assert github.comments == []


def test_never_still_fails_when_the_run_breaks(act):
    done, (args, _), *_ = act("", code=1, INPUT_FAIL_ON="never")
    assert "--fail-on" not in args and done.returncode == 1


def test_inputs_reach_the_command_as_they_are(act):
    _, (args, env), *_ = act(
        INPUT_TEST_SET="a b; $(id)", INPUT_TRIALS="5", INPUT_BASE_URL="https://rhesis.acme"
    )
    assert args[args.index("--test-set") + 1] == "a b; $(id)"
    assert args[args.index("--trials") + 1] == "5"
    assert env["RHESIS_BASE_URL"] == "https://rhesis.acme"


def test_a_missing_command_says_what_to_install(act):
    done, *_ = act(INPUT_COMMAND="no-such-rhesis")
    assert done.returncode == 1 and "Install rhesis-sdk" in done.stdout

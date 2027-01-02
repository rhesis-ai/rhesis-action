"""The release report, with a stand-in for the Rhesis command, its API and GitHub's releases."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "rhesis_release_report.py"
# Answers as `plan` says and writes down what it was asked.
RHESIS = """
import json, os, sys
from pathlib import Path
here = Path(__file__).parent
plan = json.loads((here / "plan").read_text())
args = sys.argv[1:]
if "INPUT_GITHUB_TOKEN" in os.environ:
    sys.exit("The GitHub token is none of this command's business")
with open(here / "calls", "a") as calls:
    calls.write(json.dumps(args) + "\\n")
def answer(value, code=0):
    print(json.dumps(value))
    sys.exit(code)
if args[0] == "sync":
    if not plan["files"]:
        sys.exit("No test sets in .rhesis/test-sets/.")
    answer([{"key": key, "tests": 2} for key in plan["files"]])
if args[0] == "run":
    name = args[args.index("--test-set") + 1]
    status = plan["status"].get(name, "completed")
    run = {"id": f"run-{name}", "status": status}
    answer({"run": run, "url": f"https://app/test-runs/run-{name}", "errors": 2 * (status == "failed")}, status != "completed")
asked = json.loads(args[3])
if args[1] == "get_test_run":
    answer({"test_configuration": {"endpoint": {"id": "ep", "name": "it's chat"}}})
if args[1] == "list_test_results":
    run = asked["$filter"].split("'")[1]
    tests = [{"requirement": {"id": f"req-{run}"}}, {"requirement": {"id": "req-both"}}]
    tests += [{"id": "t", "requirement": None}] * plan.get("without", 0)
    answer({"results": [{"test": test} for test in tests]})
if args[1] == "list_reports":
    answer({"results": [{"id": plan["published"]}] if plan["published"] else []})
if args[1] == "create_report":
    if plan.get("refused"):
        answer({"detail": "no"}, 1)
    answer({"id": "rep"})
compared = bool(plan["published"])
row = {"name": "Orders | returns", "tests": 4, "failed": 1, "pass_rate": 75.0, "pass_rate_delta": -25.0 if compared else None}
untested = {"name": "Parent", "tests": 0, "failed": 0, "pass_rate": None, "pass_rate_delta": None}
answer({"id": "rep", "metrics": {
    "totals": {"results": 4, "passed": 3, "pass_rate": 75.0, "errored": plan.get("errored", 0), "inconclusive": 0},
    "requirements": [row, untested],
    "comparison": {"baseline": {"title": "shop v1"}, "pass_rate_delta": plan.get("delta", -25.0)} if compared else None,
}})
"""


@pytest.fixture
def web():
    """Rhesis's API and GitHub's in one server."""

    class Handler(BaseHTTPRequestHandler):
        def _answer(self, body, status=200):
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _seen(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            token = self.headers["Authorization"].removeprefix("Bearer ")
            server.seen.append((self.command, self.path, token, body))

        def do_GET(self):
            self._seen()
            if self.path.startswith("/reports/"):
                if server.no_pdf:
                    return self._answer(b"{}", 403)
                return self._answer(b"%PDF")
            if server.no_release:
                return self._answer(b"{}", 404)
            base = f"http://localhost:{server.server_port}"
            old = [
                {"name": "shop-v2-app-chat-report.pdf", "url": f"{base}/old"},
                {"name": "x", "url": "-"},
            ]
            release = {"upload_url": f"{base}/upload{{?name,label}}", "assets": old}
            self._answer(json.dumps(release).encode())

        def do_DELETE(self):
            self._seen()
            self._answer(b"", 204)

        def do_POST(self):
            self._seen()
            self._answer(b"{}", 201)

        def log_message(self, *_):
            pass

    server = HTTPServer(("localhost", 0), Handler)
    server.seen, server.no_release, server.no_pdf = [], False, False
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()


@pytest.fixture
def run(tmp_path, web):
    def start(files=("orders", "rules"), status=None, published=None, inputs=None, **plan):
        plan = {"files": files, "status": status or {}, "published": published, **plan}
        (tmp_path / "plan").write_text(json.dumps(plan))
        fake = tmp_path / "rhesis.py"
        fake.write_text(RHESIS)
        address = f"http://localhost:{web.server_port}"
        env = {
            "PATH": os.environ["PATH"],
            "INPUT_COMMAND": f"{sys.executable} {fake}",
            "INPUT_AGENT": "app:chat",
            "INPUT_BASE_URL": f"{address}/",
            "INPUT_GITHUB_TOKEN": "github",
            "RHESIS_API_KEY": "key",
            "RHESIS_PROJECT_ID": "project",
            "GITHUB_API_URL": address,
            "GITHUB_REPOSITORY": "acme/shop",
            "GITHUB_REF_NAME": "v2",
            "GITHUB_EVENT_NAME": "release",
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
            **(inputs or {}),
        }
        done = subprocess.run(
            [sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True, check=False
        )
        calls = tmp_path / "calls"
        done.calls = (
            [json.loads(c) for c in calls.read_text().splitlines()] if calls.exists() else []
        )
        done.runs = [c for c in done.calls if c[0] == "run"]
        done.created = [json.loads(c[3]) for c in done.calls if c[1] == "create_report"]
        for name in ("output", "summary"):
            file = tmp_path / name
            setattr(done, name, file.read_text() if file.exists() else "")
        return done

    return start


def test_one_draft_from_every_test_set(run, web):
    done = run()
    assert done.returncode == 0, done.stdout
    assert [c[c.index("--test-set") + 1] for c in done.runs] == ["orders", "rules"]
    assert all("--dev" not in c for c in done.runs)
    assert done.created == [
        {
            "title": "shop v2 (app:chat)",
            "endpoint_id": "ep",
            "test_run_ids": ["run-orders", "run-rules"],
            "requirement_ids": ["req-both", "req-run-orders", "req-run-rules"],
            "is_release": True,
        }
    ]
    assert done.output == "report-url=https://app/reports/rep\n"
    assert "3 of 4 tests passed" in done.summary
    assert "| Orders \\| returns | 4 | 1 | 75% |\n" in done.summary
    assert "Parent" not in done.summary and "Change" not in done.summary
    assert web.seen == []


def test_compared_with_the_last_published_report(run):
    done = run(published="old")
    assert done.created[0]["baseline_report_id"] == "old"
    asked = next(json.loads(c[3]) for c in done.calls if c[1] == "list_reports")
    assert "endpoint/name eq 'it''s chat'" in asked["$filter"]
    assert "Pass rate 75%, compared with shop v1: -25 points." in done.summary
    assert "| 75% | -25 points |" in done.summary


@pytest.mark.parametrize("delta, text", [(0.2, "no change"), (1.0, "+1 point.")])
def test_the_change_reads_well(run, delta, text):
    assert text in run(published="old", delta=delta).summary


def test_no_sentence_without_a_change_to_name(run):
    assert "compared with" not in run(published="old", delta=None).summary


def test_one_test_set_by_name(run):
    done = run(inputs={"INPUT_TEST_SET": "Made on Rhesis"})
    assert [c[c.index("--test-set") + 1] for c in done.runs] == ["Made on Rhesis"]
    assert not any(c[0] == "sync" for c in done.calls)


def test_a_test_without_a_requirement_still_counts(run):
    done = run(without=2)
    assert done.created[0]["requirement_ids"] == []
    assert "::warning::1 test without a requirement" in done.stdout


def test_trials_that_ended_with_an_error_are_counted(run):
    done = run(status={"orders": "partial"}, errored=1)
    assert done.returncode == 0
    assert "1 test ended with an error." in done.summary


def test_no_report_without_one_of_the_test_sets(run):
    done = run(status={"orders": "failed"})
    assert done.returncode == 1
    assert len(done.runs) == 1 and not done.created
    assert "No report, orders did not run to the end" in done.summary
    assert "2 conversations ended with an error." in done.summary
    assert done.output == "report-url=\n"


@pytest.mark.parametrize("problem", [{"files": ()}, {"refused": True}])
def test_says_when_the_report_could_not_be_made(run, problem):
    done = run(**problem)
    assert done.returncode == 1
    assert "::error::The report could not be made" in done.stdout
    assert "The report could not be made" in done.summary


def test_attaches_the_pdf_in_place_of_an_earlier_one(run, web):
    done = run(inputs={"INPUT_ATTACH_PDF": "true"})
    assert done.returncode == 0 and "::warning::" not in done.stdout
    assert web.seen == [
        ("GET", "/reports/rep/pdf", "key", b""),
        ("GET", "/repos/acme/shop/releases/tags/v2", "github", b""),
        ("DELETE", "/old", "github", b""),
        ("POST", "/upload?name=shop-v2-app-chat-report.pdf", "github", b"%PDF"),
    ]


def test_a_missing_release_is_a_warning(run, web):
    web.no_release = True
    done = run(inputs={"INPUT_ATTACH_PDF": "true"})
    assert done.returncode == 0
    assert (
        "::warning::The PDF could not be attached. Is there a published GitHub release"
        in done.stdout
    )


def test_a_refused_pdf_is_not_blamed_on_github(run, web):
    web.no_pdf = True
    done = run(inputs={"INPUT_ATTACH_PDF": "true"})
    assert done.returncode == 0
    assert "::warning::Rhesis did not give out the PDF." in done.stdout
    assert "contents: write" not in done.stdout


def test_names_what_was_tested_and_the_tag_given(run, web):
    inputs = {"INPUT_TAG": "v3/rc", "INPUT_TEST_SET": "orders", "INPUT_WORKING_DIRECTORY": "shop"}
    done = run(inputs={**inputs, "INPUT_ATTACH_PDF": "true"})
    assert done.created[0]["title"] == "shop v3/rc (app:chat, orders, shop)"
    assert web.seen[1][1] == "/repos/acme/shop/releases/tags/v3%2Frc"
    assert web.seen[-1][1] == "/upload?name=shop-v3-rc-app-chat-orders-shop-report.pdf"


def test_not_for_pull_requests(run):
    done = run(inputs={"GITHUB_EVENT_NAME": "pull_request"})
    assert done.returncode == 1 and not done.calls


def test_names_an_empty_input(run):
    done = run(inputs={"RHESIS_API_KEY": ""})
    assert done.returncode == 1 and "api-key" in done.stdout and not done.calls

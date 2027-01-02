"""Runs the agent's test sets on a release and drafts a release report on Rhesis from the runs.

Standard library only, like ``rhesis_action``.
"""

import http.client
import os
import re
import sys
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rhesis_action as action
import rhesis_drift as drift
import rhesis_red_team as red_team

DEFAULT_API = "https://api.rhesis.ai"
MAX_TITLE = 200
# Partial: some trials ended with an error. The report counts them.
ENDED = ("completed", "partial")


def test_sets(env):
    """The names of the test sets to run: the one asked for, or every file in the repository."""
    if one := env.get("INPUT_TEST_SET"):
        return [one]
    files, _ = action.run_tests([*drift.rhesis(env), "sync", "--check", "--json"], env)
    if not files:
        raise drift.Refused("There is no valid test set file in .rhesis/test-sets/.")
    return [file["key"] for file in files]


def run_all(env):
    """One run per test set. A report without one of them would look complete, so all must end."""
    answers = []
    for test_set in test_sets(env):
        print(f"Running {test_set}.", flush=True)
        answer, _ = drift.run_once({**env, "INPUT_TEST_SET": test_set})
        if ((answer or {}).get("run") or {}).get("status") not in ENDED:
            return answers, (test_set, answer or {})
        answers.append(answer)
    return answers, None


def requirements(env, runs):
    """The ids of the requirements that the runs tested. None of them when a test has none: a
    report with requirements leaves such tests out, and one without counts every test."""
    tests = [
        one.get("test") or {} for run in runs for one in red_team.results(env, run, select="test")
    ]
    if without := {test.get("id") for test in tests if not test.get("requirement")}:
        text = (
            f"{action.count(len(without), 'test')} without a requirement, so the report lists none."
        )
        action.notice("warning", f"{text} Give every test one in its test set file.")
        return []
    return sorted({test["requirement"]["id"] for test in tests})


def last_published(env, endpoint):
    """The id of this agent's newest published release report. Every job has an endpoint of its
    own, named after the agent function."""
    name = endpoint["name"].replace("'", "''")
    where = [
        "status eq 'published'",
        "is_release eq true",
        f"endpoint/name eq '{name}'",
        "endpoint/connection_type eq 'SDK'",
    ]
    asked = {"$filter": " and ".join(where), "sort_by": "published_at", "limit": 1}
    found = drift.call_tool(env, "list_reports", **asked)["results"]
    return found[0]["id"] if found else None


def tag(env):
    return env.get("INPUT_TAG") or env["GITHUB_REF_NAME"]


def title(env):
    """Names what was tested, since a release can have a report for each of several agents."""
    folder = env.get("INPUT_WORKING_DIRECTORY", ".")
    tested = [env["INPUT_AGENT"], env.get("INPUT_TEST_SET"), folder if folder != "." else None]
    repository = env["GITHUB_REPOSITORY"].split("/")[-1]
    return f"{repository} {tag(env)} ({', '.join(filter(None, tested))})"[:MAX_TITLE]


def create_report(env, answers):
    runs = [answer["run"]["id"] for answer in answers]
    run = drift.call_tool(env, "get_test_run", test_run_id=runs[0])
    endpoint = run["test_configuration"]["endpoint"]
    asked = {
        "title": title(env),
        "endpoint_id": endpoint["id"],
        "test_run_ids": runs,
        "requirement_ids": requirements(env, runs),
        "is_release": True,
    }
    if baseline := last_published(env, endpoint):
        asked["baseline_report_id"] = baseline
    made = drift.call_tool(env, "create_report", **asked)
    return drift.call_tool(env, "get_report", report_id=made["id"])


def rate(row):
    return "-" if row.get("pass_rate") is None else action.percent(row["pass_rate"] / 100)


def change(row):
    """In percentage points."""
    delta = row.get("pass_rate_delta")
    if delta is None:
        return "-"
    points = round(delta)
    return f"{points:+} point{'' if abs(points) == 1 else 's'}" if points else "no change"


def requirements_table(metrics):
    tested = [row for row in metrics["requirements"] if row["tests"]]
    if not tested:
        return []
    compared = bool(metrics.get("comparison"))
    rows = ["| Requirement | Tests | Failed | Pass rate |", "| --- | --- | --- | --- |"]
    if compared:
        rows = [f"{rows[0]} Change |", f"{rows[1]} --- |"]
    for row in tested:
        line = f"| {action.plain(row['name'])} | {row['tests']} | {row['failed']} | {rate(row)} |"
        rows.append(f"{line} {change(row)} |" if compared else line)
    return rows


def describe(report, url):
    """The summary of the job."""
    metrics = report["metrics"]
    totals, comparison = metrics["totals"], metrics.get("comparison")
    lines = []
    if comparison and comparison["pass_rate_delta"] is not None:
        earlier = action.plain(comparison["baseline"]["title"])
        lines.append(f"Pass rate {rate(totals)}, compared with {earlier}: {change(comparison)}.")
    if errored := totals.get("errored"):
        lines.append(f"{action.count(errored, 'test')} ended with an error.")
    if inconclusive := totals.get("inconclusive"):
        lines.append(f"{action.count(inconclusive, 'test')} ended as Inconclusive.")
    return action.sections(
        f"{totals['passed']} of {action.count(totals['results'], 'test')} passed",
        [" ".join(lines)] if lines else [],
        requirements_table(metrics),
        [f"[Open the draft]({url}) to add a recommendation and publish it."],
    )


def send(method, url, token, data=None, **headers):
    headers = {"Authorization": f"Bearer {token}", **headers}
    request = urllib.request.Request(url, method=method, data=data, headers=headers)
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read()


def read_pdf(env, report):
    api = (action.child_env(env).get("RHESIS_BASE_URL") or DEFAULT_API).rstrip("/")
    project = {"X-Project-ID": env["RHESIS_PROJECT_ID"]}
    return send("GET", f"{api}/reports/{report['id']}/pdf", env["RHESIS_API_KEY"], **project)


def attach(env, pdf):
    """Puts the PDF on the GitHub release, in place of the one from an earlier attempt."""
    github = action.GitHub(env)
    release = github.call("GET", f"/releases/tags/{urllib.parse.quote(tag(env), safe='')}")
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", title(env)).strip("-") + "-report.pdf"
    for asset in release.get("assets") or []:
        if asset["name"] == name:
            send("DELETE", asset["url"], github.token)
    upload = f"{release['upload_url'].split('{')[0]}?name={name}"
    send("POST", upload, github.token, pdf, **{"Content-Type": "application/pdf"})


def add_pdf(env, report):
    """Only warns when it fails: the report is there, and its PDF can be downloaded on Rhesis."""
    failed = (OSError, LookupError, ValueError, http.client.HTTPException)
    try:
        pdf = read_pdf(env, report)
    except failed as error:
        return action.notice("warning", f"Rhesis did not give out the PDF. ({error})")
    try:
        attach(env, pdf)
    except failed as error:
        hints = {
            403: "The job needs `permissions: contents: write`. ",
            404: f"Is there a published GitHub release for the tag {tag(env)}? ",
        }
        hint = hints.get(getattr(error, "code", None), "")
        action.notice("warning", f"The PDF could not be attached. {hint}({error})")


def finish(env, text, url=""):
    print(text, flush=True)
    action.append(env, "GITHUB_OUTPUT", f"report-url={url}\n")
    action.append(env, "GITHUB_STEP_SUMMARY", text)


def check(env):
    answers, broken = run_all(env)
    if broken:
        name, answer = broken
        link = [f"[Open on Rhesis]({answer['url']})"] if answer.get("url") else []
        headline = f"No report, {action.plain(name)} did not run to the end"
        finish(env, action.sections(headline, action.what_went_wrong(answer), link))
        return 1
    report = create_report(env, answers)
    url = f"{answers[0]['url'].split('/test-runs/')[0]}/reports/{report['id']}"
    finish(env, describe(report, url), url)
    if env.get("INPUT_ATTACH_PDF", "").lower() == "true":
        add_pdf(env, report)
    return 0


def main(env):
    if env.get("GITHUB_EVENT_NAME") == action.PULL_REQUEST:
        action.notice("error", "This is for a release. Use rhesis-ai/rhesis-action here.")
        return 1
    if empty := action.missing_inputs(env):
        action.notice("error", empty)
        return 1
    try:
        return check(env)
    except (drift.Refused, LookupError, OSError, ValueError) as error:
        action.notice("error", f"The report could not be made: {error}")
    finish(env, action.sections("The report could not be made"))
    return 1


if __name__ == "__main__":
    sys.exit(main(dict(os.environ)))

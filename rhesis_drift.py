"""Runs the agent's tests on code nobody changed and keeps one issue while they are worse than before.

Standard library only, like ``rhesis_action``.
"""

import json
import os
import re
import subprocess
import sys
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rhesis_action as action

LABEL = "agent-drift"
BASELINE = re.compile(r"<!-- baseline ([0-9a-f-]{36}) -->")
ABOUT = (
    "Two runs in a row were worse. This issue is updated by every check and closes when the "
    "tests are as good as before. Close it as not planned to accept the new results."
)
TITLE = "Agent tests got worse without a code change"


def rhesis(env):
    return action.shlex.split(env.get("INPUT_COMMAND") or "rhesis")


def call_tool(env, name, **arguments):
    """The answer of a Rhesis tool, None when it refused. The reason goes to the log."""
    args = [*rhesis(env), "tool", name, "--args", json.dumps(arguments)]
    done = subprocess.run(
        args, env=action.child_env(env), stdout=subprocess.PIPE, text=True, check=False
    )
    if done.returncode:
        print(done.stdout, flush=True)
        return None
    return json.loads(done.stdout)


def run_once(env):
    """One run of the tests. Returns Rhesis's answer, or None when they did not complete."""
    args = [*rhesis(env), "run", env["INPUT_AGENT"], "--json"]
    args += ["--repeats", env.get("INPUT_REPEATS") or "3"]
    if test_set := env.get("INPUT_TEST_SET"):
        args += ["--test-set", test_set]
    answer, _ = action.run_tests(args, env)
    completed = ((answer or {}).get("run") or {}).get("status") == "completed"
    return answer, completed


def first_run_of_this_code(env, run_id):
    """The id of the first run of the same commit, test set and agent function. None when that
    is the run itself."""
    run = call_tool(env, "get_test_run", test_run_id=run_id)
    if run is None:
        raise LookupError("The run could not be read.")
    setup = run["test_configuration"]
    where = [
        f"code_version/git_sha eq '{env['GITHUB_SHA']}'",
        f"test_configuration/test_set_id eq '{setup['test_set']['id']}'",
        f"test_configuration/endpoint/name eq '{setup['endpoint']['name']}'",
        "status/name eq 'Completed'",
        "origin eq 'cli'",
    ]
    found = call_tool(
        env,
        "list_test_runs",
        **{"$filter": " and ".join(where), "$select": "id", "sort_order": "asc", "limit": 1},
    )
    if found is None:
        raise LookupError("The earlier runs could not be read.")
    runs = found["results"]
    return runs[0]["id"] if runs and runs[0]["id"] != run_id else None


def compare(env, answer, baseline):
    """The comparison with ``baseline``, None when Rhesis could not make one."""
    found = call_tool(env, "compare_runs", test_run_id=answer["run"]["id"], baseline=baseline)
    return found if found and found.get("tests_matched") else None


def is_worse(comparison):
    held_out = (comparison.get("held_out") or {}).get("verdict")
    return "worse" in (comparison["verdict"], held_out)


class Issues:
    """The one issue this use of the action keeps."""

    def __init__(self, env):
        self.github = action.GitHub(env)
        self.mark = action.marker(env)

    def latest(self):
        found = self.github.call(
            "GET", f"/issues?state=all&labels={LABEL}&sort=created&direction=desc&per_page=100"
        )
        ours = (i for i in found if (i.get("body") or "").startswith(self.mark))
        return next(ours, None)

    def body(self, baseline, text):
        return f"{self.mark}\n<!-- baseline {baseline} -->\n{text}"

    def open(self, title, baseline, text):
        body = {"title": title, "body": self.body(baseline, text), "labels": [LABEL]}
        return self.github.call("POST", "/issues", body)

    def update(self, issue, baseline, text):
        body = {"body": self.body(baseline, text)}
        return self.github.call("PATCH", f"/issues/{issue['number']}", body)

    def close(self, issue, text):
        number = issue["number"]
        self.github.call("POST", f"/issues/{number}/comments", {"body": text})
        self.github.call("PATCH", f"/issues/{number}", {"state": "closed"})


def baseline_of(issue):
    found = BASELINE.search((issue or {}).get("body") or "")
    return found[1] if found else None


def was_accepted(issue, baseline):
    """Whether someone closed the issue as not planned, for the code these tests still run on."""
    return (issue or {}).get("state_reason") == "not_planned" and baseline_of(issue) == baseline


def describe(env, comparison):
    """The issue's text."""
    base = ((comparison.get("baseline") or {}).get("code") or {}).get("sha") or ""
    commit = env["GITHUB_SHA"]
    if base[:7] == commit[:7]:
        why = (
            f"The code is still commit {commit[:7]}, so something around the agent changed: "
            "the model behind it, a service it calls or its data."
        )
    else:
        why = (
            f"This started on commit {action.plain(base)[:7]}. The code has changed since, to "
            f"{commit[:7]}, and the tests are still worse than before it started."
        )
    intro = [
        why,
        "",
        ABOUT,
    ]
    link = [f"[Compare on Rhesis]({comparison['url']})"] if comparison.get("url") else []
    parts = (
        intro,
        action.metrics_table(comparison),
        action.failing_tests(comparison),
        action.details(comparison),
        link,
    )
    return "\n\n".join("\n".join(p) for p in parts if p) + "\n"


def finish(env, verdict, text, answer=None, issue=None):
    url = (answer or {}).get("url") or ""
    action.finish(env, verdict, action.sections(text), url)
    action.append(env, "GITHUB_OUTPUT", f"issue-url={(issue or {}).get('html_url') or ''}\n")


def check(env):
    issues = Issues(env)
    issue = issues.latest()
    is_open = issue is not None and issue["state"] == "open"
    answer, completed = run_once(env)
    if not completed:
        finish(env, "failed", "The tests did not run to the end", answer)
        return 1
    # An open issue keeps its baseline: a later merge must not make the worse results normal.
    baseline = baseline_of(issue) if is_open else None
    comparison = compare(env, answer, baseline) if baseline else None
    if comparison is None:
        baseline = first_run_of_this_code(env, answer["run"]["id"])
        if baseline is None:
            finish(
                env, "no_baseline", "First run of this code, nothing to compare with yet", answer
            )
            return 0
        comparison = compare(env, answer, baseline)
    if comparison is None:
        finish(env, "not_compared", "The runs could not be compared", answer)
        return 1
    worse = is_worse(comparison)
    if worse and not is_open and was_accepted(issue, baseline):
        finish(env, "worse", "Still worse, which was accepted in the closed issue", answer, issue)
        return 0
    if worse != is_open:
        # Chance alone makes a run look different now and then, so a second one has to agree.
        print("The result changed. Running the tests once more to confirm it.", flush=True)
        again, completed = run_once(env)
        second = compare(env, again, baseline) if completed else None
        if second is None:
            finish(env, "failed", "The second run did not complete", again)
            return 1
        if is_worse(second) != worse:
            finish(env, "unclear", "Two runs disagree, so nothing was changed", again, issue)
            return 0
        answer, comparison = again, second
    if not worse:
        if is_open:
            link = f" [Compare on Rhesis]({comparison['url']})" if comparison.get("url") else ""
            issues.close(
                issue, f"The tests are as good as before again, in two runs in a row.{link}"
            )
        finish(env, "not_worse", "Not worse than before", answer, issue if is_open else None)
        return 0
    text = describe(env, comparison)
    if is_open:
        issues.update(issue, baseline, text)
    else:
        names = [env["INPUT_AGENT"], env.get("INPUT_TEST_SET")]
        issue = issues.open(f"{TITLE} ({', '.join(filter(None, names))})", baseline, text)
    finish(env, "worse", "Worse than before, without a code change", answer, issue)
    return 0


def main(env):
    if env.get("GITHUB_EVENT_NAME") == action.PULL_REQUEST:
        action.notice("error", "This check is for a schedule. Use rhesis-ai/rhesis-action here.")
        return 1
    if empty := action.missing_inputs(env):
        action.notice("error", empty)
        return 1
    try:
        return check(env)
    except urllib.error.HTTPError as error:
        fix = " The job needs `permissions: issues: write`." if error.code in (403, 404) else ""
        action.notice("error", f"GitHub refused to read or write the issue.{fix} ({error})")
    except (LookupError, OSError, ValueError) as error:
        action.notice("error", f"The check could not finish: {error}")
    finish(env, "failed", "The check could not finish")
    return 1


if __name__ == "__main__":
    sys.exit(main(dict(os.environ)))

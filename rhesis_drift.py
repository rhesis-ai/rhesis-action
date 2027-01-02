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
HELD_OUT = "<!-- held-out tests were worse -->"
WORSE, FINE, UNKNOWN = "worse", "not_worse", "too_few_tests"
BASELINE = re.compile(r"<!-- baseline ([0-9a-f-]{36}) -->")
ABOUT = (
    "Two runs in a row were worse. This issue is updated by every check and closes when the "
    "tests are as good as before. Close it as not planned to accept the new results."
)
TITLE = "Agent tests got worse without a code change"


NO_SUCH_RUN = '"run_not_found"'


class Refused(Exception):
    """Rhesis did not answer a question the check depends on."""


def rhesis(env):
    return action.shlex.split(env.get("INPUT_COMMAND") or "rhesis")


def call_tool(env, name, /, quiet=False, **arguments):
    """The answer of a Rhesis tool. Raises Refused with its reason, unless ``quiet``."""
    args = [*rhesis(env), "tool", name, "--args", json.dumps(arguments)]
    try:
        done = subprocess.run(
            args,
            env=action.child_env(env),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL if quiet else None,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        raise Refused(action.no_command(args)) from None
    if done.returncode:
        reason = "" if quiet else f" {done.stdout.strip()[:500]}"
        raise Refused(f"Rhesis refused {name}.{reason}")
    return json.loads(done.stdout)


def run_once(env, quiet=False):
    """One run of the tests: Rhesis's answer, and whether they completed."""
    args = [*rhesis(env), "run", env["INPUT_AGENT"], "--json"]
    args += ["--trials", env.get("INPUT_TRIALS") or "3"]
    if test_set := env.get("INPUT_TEST_SET"):
        args += ["--test-set", test_set]
    answer, _ = action.run_tests(args, env, quiet)
    completed = ((answer or {}).get("run") or {}).get("status") == "completed"
    return answer, completed


def checked_out_commit():
    """What was tested. GITHUB_SHA is another commit when the workflow checks out a branch."""
    done = subprocess.run(
        ["git", "rev-parse", "HEAD"], stdout=subprocess.PIPE, text=True, check=False
    )
    if done.returncode:
        raise Refused("The folder is no git checkout.")
    return done.stdout.strip()


def same_setup(env, answer, *conditions, order, statuses=("Completed",), quiet=False):
    """The ids of the first (``asc``) or last (``desc``) two runs of this run's test set and agent
    function that ended with one of ``statuses`` and meet ``conditions``. May include the run."""
    this = call_tool(env, "get_test_run", quiet=quiet, test_run_id=answer["run"]["id"])
    setup = this["test_configuration"]
    function = setup["endpoint"]["name"].replace("'", "''")
    # Uncommitted changes are other code, such as a run on someone's own machine.
    dirty = bool((answer["run"].get("code") or {}).get("dirty"))
    ended = " or ".join(f"status/name eq '{status}'" for status in statuses)
    where = [
        *conditions,
        f"code_version/dirty eq {str(dirty).lower()}",
        f"test_configuration/test_set_id eq '{setup['test_set']['id']}'",
        f"test_configuration/endpoint/name eq '{function}'",
        f"({ended})",
        "origin eq 'cli'",
    ]
    asked = {"$filter": " and ".join(where), "$select": "id", "sort_order": order, "limit": 2}
    return [run["id"] for run in call_tool(env, "list_test_runs", quiet=quiet, **asked)["results"]]


def first_run_of_this_code(env, answer):
    """The id of the first run of the same commit. None when that is the run itself."""
    same_commit = f"code_version/git_sha eq '{checked_out_commit()}'"
    runs = same_setup(env, answer, same_commit, order="asc")
    return runs[0] if runs and runs[0] != answer["run"]["id"] else None


def compare(env, answer, baseline):
    """The comparison with ``baseline``, None when that run was deleted."""
    try:
        return call_tool(env, "compare_runs", test_run_id=answer["run"]["id"], baseline=baseline)
    except Refused as error:
        if NO_SUCH_RUN in str(error):
            return None
        raise


def held_out_verdict(comparison):
    return (comparison.get("held_out") or {}).get("verdict")


def outcome(comparison, opened):
    """WORSE, FINE, or UNKNOWN when too few tests are left to compare."""
    verdicts = [comparison["verdict"]]
    held_out = held_out_verdict(comparison)
    if WORSE in (*verdicts, held_out):
        return WORSE
    # A few held-out tests never say much. They matter when they are what got worse.
    if opened and HELD_OUT in (opened.get("body") or ""):
        verdicts.append(held_out)
    return FINE if all(v in ("better", "not_distinguishable") for v in verdicts) else UNKNOWN


class Issues:
    """The one issue this use of the action keeps."""

    def __init__(self, env):
        self.github = action.GitHub(env)
        self.mark = action.marker(env)

    def latest(self):
        """The open one, else the newest closed one."""
        me, page, closed = self.github.own_name(), 1, None
        while True:
            found = self.github.call(
                "GET",
                f"/issues?state=all&labels={LABEL}&sort=created&direction=desc"
                f"&per_page=100&page={page}",
            )
            for issue in found:
                if self.github.is_ours(issue, me) and self.mark in (issue.get("body") or ""):
                    if issue["state"] == "open":
                        return issue
                    closed = closed or issue
            if len(found) < 100:
                return closed
            page += 1

    def body(self, baseline, text):
        return f"{self.mark}\n<!-- baseline {baseline} -->\n{commit_mark()}\n{text}"

    def open(self, title, baseline, text):
        body = {"title": title, "body": self.body(baseline, text), "labels": [LABEL]}
        return self.github.call("POST", "/issues", body)

    def update(self, issue, baseline, text):
        body = {"body": self.body(baseline, text)}
        return self.github.call("PATCH", f"/issues/{issue['number']}", body)

    def close(self, issue, text):
        number = issue["number"]
        body = f"{issue['body']}\n{commit_mark()}"
        self.github.call("POST", f"/issues/{number}/comments", {"body": text})
        self.github.call("PATCH", f"/issues/{number}", {"state": "closed", "body": body})


def commit_mark():
    return f"<!-- commit {checked_out_commit()} -->"


def baseline_of(issue):
    found = BASELINE.search((issue or {}).get("body") or "")
    return found[1] if found else None


def was_accepted(issue, baseline):
    """Whether someone closed the issue as not planned, for the code these tests still run on."""
    return (issue or {}).get("state_reason") == "not_planned" and baseline_of(issue) == baseline


def describe(comparison):
    """The issue's text."""
    base = ((comparison.get("baseline") or {}).get("code") or {}).get("sha") or ""
    commit = checked_out_commit()
    why = (
        "The results got worse while the code stayed the same, so something around the agent "
        "changed: the model behind it, a service it calls or its data."
    )
    if base[:7] != commit[:7]:
        why += (
            f" The last good results are from commit {action.plain(base)[:7]}, and the code is now "
            f"commit {commit[:7]}."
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
        action.in_common(comparison),
        action.details(comparison),
        link,
    )
    return "\n\n".join("\n".join(p) for p in parts if p) + "\n"


def finish(env, verdict, headline, answer=None, issue=None, comparison=None):
    answer = answer or {}
    parts = (
        [
            action.metrics_table(comparison),
            action.failing_tests(comparison),
            action.in_common(comparison),
        ]
        if comparison
        else []
    )
    if verdict == "failed":
        parts = [action.what_went_wrong(answer), action.counts_table(answer)]
    link = [f"[Issue]({issue['html_url']})"] if issue else []
    text = action.sections(headline, *parts, link)
    print(text, flush=True)
    action.finish(env, verdict, text, answer.get("url") or "")
    action.append(env, "GITHUB_OUTPUT", f"issue-url={(issue or {}).get('html_url') or ''}\n")


def check(env):
    issues = Issues(env)
    issue = issues.latest()
    opened = issue if issue and issue["state"] == "open" else None
    answer, completed = run_once(env)
    if not completed:
        finish(env, "failed", "The tests did not run to the end", answer, opened)
        return 1
    # An open issue keeps its baseline: a later merge must not make the worse results normal.
    # So does a closed one for the same commit, whose own first run may be one of the worse ones.
    same_code = issue is not None and commit_mark() in (issue.get("body") or "")
    baseline = baseline_of(issue) if opened or same_code else None
    comparison = compare(env, answer, baseline) if baseline else None
    replaced = opened is not None and comparison is None
    if comparison is None:
        baseline = first_run_of_this_code(env, answer)
        comparison = compare(env, answer, baseline) if baseline else None
    if comparison is None:
        headline = "First run of this code, nothing to compare with yet"
        finish(env, "no_baseline", headline, answer, opened)
        return 0
    found = outcome(comparison, opened)
    if found == UNKNOWN or (replaced and found == FINE):
        # Neither says that the agent recovered, so an open issue stays for a person to close.
        headline = "Too few tests in common with the earlier run to tell"
        if found == FINE:
            headline = "The run from before the problem was deleted, so a recovery can't be shown"
        finish(
            env, UNKNOWN if found == UNKNOWN else "unclear", headline, answer, opened, comparison
        )
        return 0
    if found == WORSE and not opened and was_accepted(issue, baseline):
        headline = "Still worse, which was accepted in the closed issue"
        finish(env, WORSE, headline, answer, issue, comparison)
        return 0
    if (found == WORSE) != (opened is not None):
        # Chance alone makes a run look different now and then, so a second one has to agree.
        print("The result changed. Running the tests once more to confirm it.", flush=True)
        answer, completed = run_once(env)
        if not completed:
            finish(env, "failed", "The second run did not complete", answer, opened)
            return 1
        comparison = compare(env, answer, baseline)
        if comparison is None or outcome(comparison, opened) != found:
            headline = "Two runs disagree, so nothing was changed"
            finish(env, "unclear", headline, answer, opened, comparison)
            return 0
    if found == FINE:
        if opened:
            link = f" [Compare on Rhesis]({comparison['url']})" if comparison.get("url") else ""
            text = f"The tests are as good as before again, in two runs in a row.{link}"
            issues.close(opened, text)
        finish(env, FINE, "Not worse than before", answer, opened, comparison)
        return 0
    text = describe(comparison)
    if held_out_verdict(comparison) == WORSE or HELD_OUT in ((opened or {}).get("body") or ""):
        text = f"{HELD_OUT}\n{text}"
    if opened:
        # Also when that run was deleted: a later one may already have the problem.
        issues.update(opened, baseline_of(opened), text)
    else:
        names = [env["INPUT_AGENT"], env.get("INPUT_TEST_SET")]
        opened = issues.open(f"{TITLE} ({', '.join(filter(None, names))})", baseline, text)
    finish(env, WORSE, "Worse than before", answer, opened, comparison)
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
    except (Refused, LookupError, OSError, ValueError) as error:
        action.notice("error", f"The check could not finish: {error}")
    finish(env, "failed", "The check could not finish")
    return 1


if __name__ == "__main__":
    sys.exit(main(dict(os.environ)))

"""Runs the agent's tests with the Rhesis command and reports the result on the pull request.

Standard library only: it runs beside the agent's own packages and must not add to them.
"""

import json
import os
import shlex
import subprocess
import sys
import urllib.error
import urllib.request

PULL_REQUEST = "pull_request"
NEVER = "never"
FAIL_ON = ("worse", "not-better", NEVER)
MAX_TESTS = 10
MAX_FAILURES = 3
MAX_TEXT = 300

HEADLINES = {
    "better": "Better than {baseline}",
    "worse": "Worse than {baseline}",
    "not_distinguishable": "No difference that stands out from the noise",
    "too_few_tests": "Too few tests for a verdict",
    "no_baseline": "First run, nothing to compare with yet",
}
VERDICTS = {
    "better": "better",
    "worse": "worse",
    "not_distinguishable": "no clear difference",
    "too_few_tests": "too few tests",
}


def plain(text):
    """Text from tests and agents, so that it can't format the comment or notify anyone."""
    text = " ".join(str(text).split())
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT] + "…"
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    for sign in "\\`*_[]|~#!":
        text = text.replace(sign, "\\" + sign)
    return text.replace("@", "@\u200b").replace("://", ":\u200b//")


def percent(rate):
    return f"{rate * 100:.0f}%"


def count(number, noun):
    return f"{number} {noun}{'' if number == 1 else 's'}"


def marker(env):
    """Tells this use of the action from others in the same pull request."""
    names = [env.get(f"INPUT_{n}") or "" for n in ("WORKING_DIRECTORY", "AGENT", "TEST_SET")]
    return f"<!-- rhesis-action {' '.join(names).replace('--', '')} -->"


def metrics_table(comparison):
    metrics = comparison.get("metrics") or []
    if not metrics:
        return []
    rows = ["| Metric | Before | Now | Noise | |", "| --- | --- | --- | --- | --- |"]
    for m in metrics:
        rows.append(
            f"| {plain(m['name'])} | {percent(m['before'])} | {percent(m['after'])} "
            f"| ±{percent(m['noise'])} | {VERDICTS.get(m['verdict'], plain(m['verdict']))} |"
        )
    if more := comparison.get("more_metrics"):
        rows += ["", f"And {count(more, 'more metric')}."]
    return rows


def failing_tests(comparison):
    flipped = comparison.get("flipped") or {}
    tests = flipped.get("to_fail") or []
    if not tests:
        return []
    lines = ["**Now failing**", ""]
    lines += [f"- {plain(t['test'])} ({t['before']} to {t['after']})" for t in tests[:MAX_TESTS]]
    if more := len(tests[MAX_TESTS:]) + flipped.get("more_to_fail", 0):
        lines.append(f"- and {more} more")
    return lines


def in_common(comparison):
    """What failing trials share, as counted from the traces. What a model noticed can quote a
    conversation, so that stays on Rhesis."""
    found = (comparison.get("explanation") or {}).get("differences") or []
    if not found:
        return []
    rows = ["| What happened | In failing trials | In passing trials |", "| --- | --- | --- |"]
    for d in found:
        what = plain(d["what"].replace("`", ""))
        rows.append(f"| {what} | {plain(d['failing'])} | {plain(d['passing'])} |")
    return rows


def details(comparison):
    lines = []
    if held_out := comparison.get("held_out"):
        verdict = VERDICTS.get(held_out["verdict"], plain(held_out["verdict"]))
        lines.append(f"Held-out tests ({held_out['tests']}): {verdict}.")
    if passing := (comparison.get("flipped") or {}).get("to_pass"):
        lines.append(f"{count(passing, 'test')} now passing.")
    if only_one := comparison.get("tests_only_in_one"):
        lines.append(f"{count(only_one, 'test')} ran on one side only and can't be compared.")
    if cost := comparison.get("cost_usd_per_conversation"):
        lines.append(f"Agent cost per conversation: {cost['before']} to {cost['after']} USD.")
    if needed := comparison.get("runs_needed"):
        lines.append(plain(needed))
    return lines


def counts_table(answer):
    metrics = answer.get("metrics") or []
    if not metrics:
        return []
    rows = ["| Metric | Passed |", "| --- | --- |"]
    return rows + [f"| {plain(m['name'])} | {m['passed']} of {m['of']} |" for m in metrics]


def what_went_wrong(answer):
    """Why a run ended without a result, such as conversations that the agent broke off."""
    lines = []
    if errors := answer.get("errors"):
        lines.append(f"{count(errors, 'conversation')} ended with an error.")
    # Errors first: a failed metric is not why a run didn't finish.
    failures = sorted(answer.get("failures") or [], key=lambda f: bool(f.get("metric")))
    for failure in failures[:MAX_FAILURES]:
        if failure.get("what"):
            lines.append(f"- {plain(failure['what'])} ({count(failure.get('count') or 1, 'time')})")
    return lines


def report(answer):
    """The verdict and the comment's text for one answer of ``rhesis run --json``."""
    comparison = answer.get("comparison")
    url = (comparison or {}).get("url") or answer.get("url")
    link = [f"[Open on Rhesis]({url})"] if url else []
    if comparison and comparison.get("tests_matched") == 0:
        text = "The two runs have no test in common. An edited test counts as a new one."
        return "too_few_tests", sections("Nothing to compare", counts_table(answer), [text], link)
    if comparison:
        verdict = comparison["verdict"]
        held_out = (comparison.get("held_out") or {}).get("verdict")
        branch = (comparison.get("baseline") or {}).get("branch")
        baseline = plain(branch) if branch else "the run before"
        headline = HEADLINES.get(verdict, verdict).format(baseline=baseline)
        if held_out == "worse" and verdict != "worse":
            verdict, headline = "worse", f"Worse than {baseline} on the held-out tests"
        return verdict, sections(
            headline,
            metrics_table(comparison),
            failing_tests(comparison),
            in_common(comparison),
            details(comparison),
            link,
        )
    why = answer.get("not_compared") or {}
    if why.get("code") == "no_baseline":
        text = "Once the tests have run on the default branch, pull requests are compared with it."
        return "no_baseline", sections(HEADLINES["no_baseline"], counts_table(answer), [text], link)
    text = plain(why.get("message") or "Rhesis gave no reason.")
    if why.get("code") == "comparison_failed":
        headline = "The tests ran, but could not be compared"
        return "not_compared", sections(headline, counts_table(answer), [text], link)
    headline = "The tests did not finish"
    return "failed", sections(headline, what_went_wrong(answer), counts_table(answer), [text], link)


def sections(headline, *parts):
    return "\n\n".join([f"### Rhesis: {headline}", *("\n".join(p) for p in parts if p)]) + "\n"


class GitHub:
    def __init__(self, env):
        self.api = env.get("GITHUB_API_URL", "https://api.github.com")
        self.repo = env["GITHUB_REPOSITORY"]
        self.token = env["INPUT_GITHUB_TOKEN"]

    def call(self, method, path, body=None):
        return self.send(method, f"/repos/{self.repo}{path}", body)

    def own_name(self):
        """Who a personal token belongs to. The job's own token is a bot and may not ask."""
        try:
            return self.send("GET", "/user").get("login")
        except urllib.error.HTTPError:
            return None

    def is_ours(self, item, me):
        """Whether the action wrote this comment or issue, not someone copying its mark."""
        author = item.get("user") or {}
        return author.get("type") == "Bot" or bool(me and author.get("login") == me)

    def send(self, method, path, body=None):
        request = urllib.request.Request(
            f"{self.api}{path}",
            method=method,
            data=json.dumps(body).encode() if body else None,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)

    def keep_comment(self, number, mark, text):
        """Updates the comment of an earlier push, so a pull request has one."""
        body = {"body": f"{mark}\n{text}"}
        me = self.own_name()
        page = 1
        while True:
            comments = self.call("GET", f"/issues/{number}/comments?per_page=100&page={page}")
            for comment in comments:
                if self.is_ours(comment, me) and (comment.get("body") or "").startswith(mark):
                    return self.call("PATCH", f"/issues/comments/{comment['id']}", body)
            if len(comments) < 100:
                return self.call("POST", f"/issues/{number}/comments", body)
            page += 1


def append(env, name, text):
    if target := env.get(name):
        with open(target, "a", encoding="utf-8") as file:
            file.write(text)


def notice(kind, text):
    """An annotation. GitHub reads a raw line break as the end of it."""
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::{kind}::{text}", flush=True)


def finish(env, verdict, text, url=""):
    append(env, "GITHUB_OUTPUT", f"verdict={verdict}\nrun-url={url}\n")
    append(env, "GITHUB_STEP_SUMMARY", text)


def read_event(env):
    try:
        with open(env["GITHUB_EVENT_PATH"], encoding="utf-8") as file:
            return json.load(file)
    except (KeyError, OSError, ValueError):
        return {}


def why_skipped(env, pull_request):
    """GitHub gives pull requests from forks and from Dependabot no secrets."""
    if not pull_request or env.get("RHESIS_API_KEY"):
        return None
    source = ((pull_request.get("head") or {}).get("repo") or {}).get("full_name")
    if source != env.get("GITHUB_REPOSITORY"):
        return "This pull request comes from a fork, which has no access to the Rhesis key."
    if (pull_request.get("user") or {}).get("login") == "dependabot[bot]":
        return "Dependabot's pull requests have no access to the Rhesis key."
    return None


def command(env, pull_request):
    args = [*shlex.split(env.get("INPUT_COMMAND") or "rhesis"), "run", env["INPUT_AGENT"], "--json"]
    args += ["--trials", env.get("INPUT_TRIALS") or "3"]
    if test_set := env.get("INPUT_TEST_SET"):
        args += ["--test-set", test_set]
    if env["INPUT_FAIL_ON"] != NEVER:
        args += ["--fail-on", env["INPUT_FAIL_ON"]]
    if pull_request:
        args += ["--dev", "--baseline", "default-branch"]
    return args


def child_env(env):
    child = {k: v for k, v in env.items() if k != "INPUT_GITHUB_TOKEN"}
    if url := env.get("INPUT_BASE_URL"):
        child["RHESIS_BASE_URL"] = url
    return child


def missing_inputs(env):
    """What to tell the user when a required input is empty."""
    names = {"RHESIS_API_KEY": "api-key", "RHESIS_PROJECT_ID": "project-id", "INPUT_AGENT": "agent"}
    empty = ", ".join(label for name, label in names.items() if not env.get(name))
    hint = "Is the secret or variable set in this repository?"
    return f"Empty input: {empty}. {hint}" if empty else None


def no_command(args):
    return f"There is no {args[0]!r} command. Install rhesis-sdk in an earlier step."


def run_tests(args, env, quiet=False):
    """The answer, None when there is none, and the exit code.

    Progress goes to the log. Not when ``quiet``, since it includes the last lines of an agent
    that crashed.
    """
    try:
        done = subprocess.run(
            args,
            env=child_env(env),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL if quiet else None,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        notice("error", no_command(args))
        return None, 1
    try:
        answer = json.loads(done.stdout)
    except ValueError:
        if not quiet:
            print(done.stdout, flush=True)
        return None, done.returncode or 1
    return answer if isinstance(answer, (dict, list)) else None, done.returncode


def comment(env, pull_request, text):
    if not pull_request or env.get("INPUT_COMMENT", "true").lower() != "true":
        return
    if commit := (pull_request.get("head") or {}).get("sha"):
        text += f"\nFor commit {commit[:7]}.\n"
    try:
        GitHub(env).keep_comment(pull_request["number"], marker(env), text)
    except (urllib.error.URLError, OSError) as error:
        fix = (
            "The job needs `permissions: pull-requests: write`. "
            if (getattr(error, "code", None) in (403, 404))
            else ""
        )
        notice("warning", f"The result could not be written to the pull request. {fix}({error})")


def main(env):
    pull_request = read_event(env).get(PULL_REQUEST)
    if env.get("INPUT_FAIL_ON") not in FAIL_ON:
        notice("error", f"fail-on is one of {', '.join(FAIL_ON)}.")
        return 1
    if reason := why_skipped(env, pull_request):
        notice("notice", f"The agent tests were skipped. {reason}")
        finish(env, "skipped", sections("Skipped", [reason]))
        return 0
    if empty := missing_inputs(env):
        notice("error", empty)
        return 1
    answer, code = run_tests(command(env, pull_request), env)
    if answer is None:
        verdict, url = "failed", ""
        text = sections("The tests did not run", ["The log of this check says why."])
    else:
        verdict, text = report(answer)
        url = answer.get("url") or ""
    finish(env, verdict, text, url)
    comment(env, pull_request, text)
    return code


if __name__ == "__main__":
    sys.exit(main(dict(os.environ)))

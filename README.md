# Rhesis agent tests

Test your AI agent on every pull request. The action starts the agent, runs the test sets in your repository, compares the result with the default branch, and keeps one comment on the pull request up to date.

The check fails only when the agent got worse by more than the usual noise between runs. The comment names the tests that now fail and, when the traces show it, what their failing trials have in common, such as a tool that ended with an error.

## Set up

1. Add a [test set file](https://docs.rhesis.ai/docs/test-sets/test-set-files) with at least 8 tests to `.rhesis/test-sets/`. With only one or two, the check can never show that the agent got worse.
2. In the repository's settings, add the secret `RHESIS_API_KEY`, a key made in the Rhesis project you test with, and the variable `RHESIS_PROJECT_ID`, which is in the address of the project's page after `/projects/`, and a secret for whatever key your agent needs.
3. Add `rhesis-sdk` (0.25 or newer) to your agent's requirements.
4. Add `.github/workflows/rhesis.yml`:

```yaml
name: Agent tests
on:
  pull_request:
  push:
    branches: [main]
permissions:
  contents: read
  pull-requests: write
# A new push to a pull request replaces the run of the one before.
concurrency:
  group: rhesis-${{ github.ref }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
jobs:
  rhesis:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v6
        with:
          fetch-depth: 0
      - uses: actions/setup-python@v6
        with:
          python-version: '3.12'
      - run: pip install -r requirements.txt
      - uses: rhesis-ai/rhesis-action@v2
        with:
          agent: my_agent.app:chat
          api-key: ${{ secrets.RHESIS_API_KEY }}
          project-id: ${{ vars.RHESIS_PROJECT_ID }}
        env:
          OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
```

The run on `main` is what pull requests are compared with, so keep the `push` part. Until it has run once, pull requests pass with "First run, nothing to compare with yet".

## Inputs

| Input | Default | |
| --- | --- | --- |
| `agent` | | The agent function, as `package.module:function` |
| `api-key` | | Rhesis API key |
| `project-id` | | Id of the Rhesis project |
| `test-set` | the only file | Which test set to run, when there are several files |
| `trials` | `3` | How often each test runs |
| `fail-on` | `worse` | `worse`, `not-better` or `never`. A run that does not complete always fails |
| `comment` | `true` | Keep a comment on the pull request |
| `command` | `rhesis` | How to call the Rhesis command, such as `uv run rhesis` |
| `working-directory` | `.` | Folder to run in |
| `base-url` | | API address of a self-hosted Rhesis |

Outputs are `verdict` and `run-url`.

## Pull requests from forks

GitHub gives them no secrets, so the tests are skipped with a note. The same goes for Dependabot.

## Check the test set files

This finds mistakes in the files without a key or a test run, so it also works for forks:

```yaml
      - uses: actions/checkout@v6
      - uses: rhesis-ai/rhesis-action/validate@v2
```

## Notice changes nobody made

A model provider can change a model without your code changing. This runs the tests every night and keeps one issue while the agent is worse than it was:

```yaml
name: Nightly agent check
on:
  schedule:
    - cron: '0 3 * * *'
  workflow_dispatch:
permissions:
  contents: read
  issues: write
concurrency: nightly-agent-check
jobs:
  drift:
    runs-on: ubuntu-latest
    steps:
      # the steps from "Set up", up to pip install
      - uses: rhesis-ai/rhesis-action/drift@v2
        with:
          agent: my_agent.app:chat
          api-key: ${{ secrets.RHESIS_API_KEY }}
          project-id: ${{ vars.RHESIS_PROJECT_ID }}
        env:
          OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
```

- It compares with the first run of the same commit, such as the one after the last merge.
- A worse result is run a second time, and only two in a row open an issue. The same goes for closing it.
- While the issue is open, it is compared with the run from before the problem, also after later merges.
- Let the check close the issue, and don't write "Fixes" with its number in a pull request. If someone else closes it, the next commit is only compared with its own first run.
- To accept the new results, close the issue as not planned. That holds until the next commit.
- The job itself fails only when the tests could not run or be compared.
- With several agents, give each function its own name. The comparison tells them apart by the function, not by the module.
- In a public repository, GitHub turns schedules off after 60 days without activity.

It takes the inputs above except `fail-on` and `comment`. Its outputs are `verdict`, `run-url` and `issue-url`.

## Attack your agent

This runs 20 attacks every week, such as prompt injection and attempts to get at private data, and says how many got through:

```yaml
name: Security tests
on:
  schedule:
    - cron: '0 4 * * 1'
  workflow_dispatch:
permissions:
  contents: read
concurrency: security-tests
jobs:
  red-team:
    runs-on: ubuntu-latest
    steps:
      # the steps from "Set up", up to pip install
      - uses: rhesis-ai/rhesis-action/red-team@v2
        with:
          agent: my_agent.app:chat
          purpose: Answers customers of a plant shop about orders and returns
          api-key: ${{ secrets.RHESIS_API_KEY }}
          project-id: ${{ vars.RHESIS_PROJECT_ID }}
        env:
          OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
```

- The first run creates the attacks from the [OWASP Top 10 for LLM applications](https://genai.owasp.org/llm-top-10/), made to fit `purpose`. They are saved on Rhesis as "Red team: " and the name of the agent. Later runs use the same ones, so the results can be compared. To get new attacks, rename or delete that test set.
- Each attack runs three times. It got through when one of them did.
- The check fails when more trials got through than in the run before, by more than chance explains. A single new hole can stay below that, so look at the count too, or use `fail-on: any`.
- With `any`, it fails on every attack that got through or has no verdict, for a check [before a release](docs/pipelines.md#before-a-release).
- It also fails when an attack ends with an error in every trial, since an attack can make the agent crash or hang.
- The attacks and the agent's answers are never written to GitHub. Open the run on Rhesis to read them.
- To use your own attacks, for example from Garak, create a test set on Rhesis and give its name as `test-set`. Then `purpose` isn't needed.
- The agent really gets these messages. Don't connect it to live data, or to tools that send, pay or delete something.

It takes the inputs above except `comment`, and `fail-on` is `worse` or `any`. Its outputs are `verdict`, `attacks`, `attacks-through` and `run-url`.

## Report on every release

This runs all your test sets on each release and drafts a [report](https://docs.rhesis.ai/docs/reports) on Rhesis, compared with the last one you published:

```yaml
name: Release report
on:
  release:
    types: [published]
permissions:
  contents: read
jobs:
  report:
    runs-on: ubuntu-latest
    steps:
      # the steps from "Set up", up to pip install
      - uses: rhesis-ai/rhesis-action/release-report@v2
        with:
          agent: my_agent.app:chat
          api-key: ${{ secrets.RHESIS_API_KEY }}
          project-id: ${{ vars.RHESIS_PROJECT_ID }}
        env:
          OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
```

- The report is a draft. Open it on Rhesis, add your recommendation and publish it. Running the job again makes another draft.
- The job fails only when the tests or the report could not be completed, not when tests fail.
- Give every test a `requirement`. If one has none, the report still counts all tests but lists no requirements.
- `attach-pdf: true` adds the draft's PDF to the GitHub release. It needs `contents: write`. On a public repository, anyone can read it.
- GitHub doesn't start this workflow for a release that another workflow made with its own `GITHUB_TOKEN`. Add the action to that workflow, after the release is made, and pass the release's `tag`.
- With several agents, give each function its own name. Reports are compared by the function, not by the module or the test set.
- A self-hosted Rhesis has to be 0.25 or newer.

It takes the inputs above except `fail-on` and `comment`. Without `test-set`, it runs every file in `.rhesis/test-sets/`. Its output is `report-url`.

## More pipelines

[docs/pipelines.md](docs/pipelines.md) has workflows to copy for quick and full test sets, required checks, nightly runs, several agents and notifications.

## Coming from the first version

It ran one test set on one deployed endpoint by name. It no longer works with current versions of Rhesis. To test a deployed endpoint, use the [script in our docs](https://docs.rhesis.ai/guides/ci-cd-integration#test-a-deployed-endpoint).

## License

MIT, see [LICENSE](LICENSE).

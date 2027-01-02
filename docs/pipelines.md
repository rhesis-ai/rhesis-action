# Pipelines

Workflows to copy. Each one goes into its own file in `.github/workflows/`. The [README](../README.md) explains the setup they share.

| I want to | |
| --- | --- |
| Test every pull request | [Pull requests](#pull-requests) |
| Spend less on changes that can't affect the agent | [Only when the agent changed](#only-when-the-agent-changed) |
| Run a small test set often and a large one rarely | [Quick and full test sets](#quick-and-full-test-sets) |
| Block a deployment when the agent got worse | [Before a deployment](#before-a-deployment) |
| Notice when a model provider changes something | [Every night](#every-night) |
| Attack the agent before a release | [Before a release](#before-a-release) |
| Have a report for every release | [Release report](../README.md#report-on-every-release) |
| Test several agents in one repository | [Several agents](#several-agents) |
| Get a message when `main` got worse | [Notifications](#notifications) |

The steps that check out the code and install the agent are the same everywhere. Below, `# set up` stands for them:

```yaml
      - uses: actions/checkout@v6
        with:
          fetch-depth: 0
      - uses: actions/setup-python@v6
        with:
          python-version: '3.12'
      - run: pip install -r requirements.txt
```

## Pull requests

The workflow in the [README](../README.md#set-up). To catch mistakes in the test set files first, and on forks too, add a job that needs no key:

```yaml
jobs:
  files:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v6
      - uses: rhesis-ai/rhesis-action/validate@v2
  rhesis:
    needs: files
    # the job from the README
```

## Only when the agent changed

```yaml
on:
  pull_request:
    paths: ['my_agent/**', 'prompts/**', 'requirements.txt', '.rhesis/**']
  push:
    branches: [main]
    paths: ['my_agent/**', 'prompts/**', 'requirements.txt', '.rhesis/**']
```

Use the same paths for both. If this check is required for merging, GitHub waits for it forever on pull requests that don't match, so leave it optional.

## Quick and full test sets

Keep `quick.yaml` and `full.yaml` in `.rhesis/test-sets/`. The workflow from the README runs the quick one on every pull request, with `test-set: quick`. A second file runs the full one when someone adds the label `full-tests`:

```yaml
name: Full agent tests
on:
  pull_request:
    types: [labeled, synchronize, reopened]
  push:
    branches: [main]
permissions:
  contents: read
  pull-requests: write
jobs:
  full:
    if: github.event_name == 'push' || contains(github.event.pull_request.labels.*.name, 'full-tests')
    runs-on: ubuntu-latest
    steps:
      # set up
      - uses: rhesis-ai/rhesis-action@v2
        with:
          agent: my_agent.app:chat
          test-set: full
          trials: '5'
          api-key: ${{ secrets.RHESIS_API_KEY }}
          project-id: ${{ vars.RHESIS_PROJECT_ID }}
```

Each test set has its own comment. Keep the two in separate files: GitHub counts a skipped job as passed, so the full one should not be required for merging.

## Before a deployment

Make the check required for merging, under branch protection in the repository's settings. A change that makes the agent worse then never reaches `main`, and your deployment from `main` stays as it is.

Don't rely on the run on `main` for this. It is compared with the run before it, so it stops only the first deployment after a change for the worse.

## Every night

Use [`rhesis-ai/rhesis-action/drift`](../README.md#notice-changes-nobody-made). It opens an issue when the agent got worse on code nobody changed, and closes it when the agent has recovered.

Keep the workflow from the README too. Its run on `main` after each merge is what the nightly one is compared with. If you [limited it to some files](#only-when-the-agent-changed), other merges have no such run, and the first night after them only records one.

## Before a release

[`rhesis-ai/rhesis-action/red-team`](../README.md#attack-your-agent) attacks the agent. With `fail-on: any`, a release waits until no attack gets through:

```yaml
name: Release
on:
  push:
    tags: ['v*']
permissions:
  contents: read
jobs:
  red-team:
    runs-on: ubuntu-latest
    steps:
      # set up
      - uses: rhesis-ai/rhesis-action/red-team@v2
        with:
          agent: my_agent.app:chat
          purpose: Answers customers of a plant shop about orders and returns
          fail-on: any
          api-key: ${{ secrets.RHESIS_API_KEY }}
          project-id: ${{ vars.RHESIS_PROJECT_ID }}
  release:
    needs: red-team
    # your release job
```

A model doesn't always give the same answer, so an attack that failed last week can get through today. If that blocks too many releases, keep the default `fail-on: worse`.

## Several agents

```yaml
jobs:
  rhesis:
    strategy:
      fail-fast: false
      matrix:
        include:
          - { agent: 'shop.orders:chat', test-set: orders }
          - { agent: 'shop.returns:chat', test-set: returns }
    runs-on: ubuntu-latest
    steps:
      # set up
      - uses: rhesis-ai/rhesis-action@v2
        with:
          agent: ${{ matrix.agent }}
          test-set: ${{ matrix.test-set }}
          api-key: ${{ secrets.RHESIS_API_KEY }}
          project-id: ${{ vars.RHESIS_PROJECT_ID }}
```

## Notifications

Give the action an `id` and use what it found:

```yaml
      - id: rhesis
        uses: rhesis-ai/rhesis-action@v2
        with:
          # as above
      - if: failure() && github.event_name == 'push' && steps.rhesis.outputs.verdict == 'worse'
        env:
          WEBHOOK: ${{ secrets.SLACK_WEBHOOK_URL }}
          RUN: ${{ steps.rhesis.outputs.run-url }}
        run: |
          curl -sf "$WEBHOOK" -H 'Content-Type: application/json' \
            -d "{\"text\": \"The agent got worse on main: $RUN\"}"
```

`verdict` is `better`, `worse`, `not_distinguishable`, `too_few_tests`, `no_baseline`, `not_compared`, `skipped` or `failed`.

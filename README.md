# dev-team

A small software team: an architect plans, backend and frontend builders write in parallel, QA
writes tests that really run (pytest for Python, `node:test` for Node), a fixer gets three tries,
and a person reviews before anything ships as a pull request.

```mermaid
flowchart LR
    B[Brief] --> AR[Architect agent<br/>files and owners]
    AR --> PV{Plan checks<br/>paths, owners, tests}
    PV -- rejected --> X[plan_rejected]
    PV --> BE[Backend builder] & FE[Frontend builder]
    BE & FE --> QA[QA agent<br/>writes tests]
    QA --> RUN[Runner<br/>pytest or node --test<br/>limits or Docker sandbox]
    RUN -- fail --> FX[Fixer agent<br/>code only, 3 tries max]
    FX --> RUN
    RUN -- still failing --> TF[tests_failing]
    RUN -- pass --> REV[(Release approval<br/>sha256 of every file)]
    REV -- reviewed in the<br/>review screen --> DEP[Deploy<br/>GitHub pull request,<br/>git branch or folder]
```

## Guardrails

- **Plans are checked before anything is written:** relative POSIX paths only (no `..`, no
  absolute paths, no hidden files), an allowlist of file types, tests only under `tests/`, and
  a plan with no tests is rejected.
- **Ownership.** Builders can only write the files assigned to them; QA only writes tests. Files
  outside a role's assignment are refused and noted.
- **The fixer cannot touch tests.** It may change code and web files only, so a failing test
  can't be "fixed" by weakening it. The workspace's own pytest settings and any `conftest.py`
  outside `tests/` are ignored, so code can't deselect or skip tests either, and Python starts
  isolated, so a generated `pytest.py` or `sitecustomize.py` can't pose as the test runner and
  print a pass. Code under test can write to the workspace, so before every run (and before the
  release is hashed) `tests/` is reset to exactly what QA wrote: a test edited or a `conftest.py`
  added during one run never counts in the next. It gets three tries;
  then the run stops as `tests_failing` with the last output.
- **Tests run in a controlled process.** `LocalRunner` scrubs the environment (API keys don't
  leak into generated code), sets a timeout and CPU, memory and file-size limits. For
  model-written code in production use `--docker`: no network, read-only root, dropped
  capabilities, pids and memory caps, and the workspace as the only writable mount. Build the
  image from `sandbox.Dockerfile` (Python with pytest, and Node 22); CI builds it and runs real
  Python and Node projects in it, including a check that the network is unreachable.
- **"No tests ran" is a failure.** A run counts as green only if at least one test passed and
  none failed, so a run that collects nothing or skips everything is not a pass. For Node, a test
  file that ran no test (empty, or its code ended the process on import) fails the run too.
- **Review binds to the exact files.** A green build becomes an approval carrying the SHA-256 of
  every file. `deploy` refuses if the approval is missing or used, or if any file changed after
  review. The GitHub deployer pushes a branch based on the current base branch and opens a draft
  pull request; it never merges, so branch protection and your CI still decide. The review
  screen flags any file that changed since the build.

## Run it

```bash
uv run dev-team build "A slugify(text) helper with a tiny demo page"     # or @brief.md
uv run dev-team build "A Node module that parses durations like 1h30m"   # Node project
uv run dev-team review
uv run dev-team show <id>
uv run dev-team approve <id> --by "Your Name"
uv run dev-team deploy <id> --github owner/repo --repo ../my-repo     # opens a draft PR
uv run dev-team deploy <id> --git ../my-repo        # or a local branch, or --to ./out
```

### Review screen

```bash
APPROVERS="ar:a-long-random-token-1" uv run dev-team serve
```

`/approvals` (HTTP Basic: reviewer name and token) lists releases waiting for review; each
release page shows the brief, the test result and every file (each cut at 40,000 characters on
screen; `dev-team show` prints the same), with Approve and Reject.
`/api/approvals` offers the same decisions as JSON with the reviewer's token as a bearer token.
Form posts carry a per-reviewer HMAC token and must come from the same origin. Set
`DATABASE_URL` to Postgres when the review screen and `build` run on different machines.

### Sandbox

```bash
docker build -f sandbox.Dockerfile -t dev-team-sandbox:latest .
uv run dev-team build --docker "..."
```

## Integrations

| Piece | Production | Demo and tests |
| --- | --- | --- |
| Test runs | Docker sandbox (no network, read-only, capped) with pytest and Node 22 | local subprocess with limits; CI also runs the sandbox for real |
| Deploys | GitHub: branch push and a draft pull request through the REST API | a real bare git remote plus a recorded API response; local branch; folder |
| Approvals | Postgres | SQLite |
| Telemetry | OTLP to any OpenTelemetry collector | JSON lines |

For `--github`, set `GITHUB_TOKEN` to a fine-grained token limited to that one repository with
read and write access to contents and pull requests. The token reaches git as an
environment-only header, never the remote URL, `.git/config` or a process argument.

## What still needs your credentials

- `LLM_*`: a model endpoint and key. The offline evals run real tests on scripted builds; how
  well a given model plans and writes code is only measured once it runs on your key.
- `GITHUB_TOKEN` for `deploy --github`. The push is tested against a real git remote and the pull
  request call against GitHub's documented API shape, not your repository.

## Evals

The eval set runs real pytest on tiny generated projects: green first time, fixed on the second
try, the fixer cap holding, the fixer trying to rewrite tests, a builder writing a file it
doesn't own, path traversal in a plan, and a plan without tests.

## Setup

```bash
uv sync
uv run pytest                      # no network or API key needed
uv run dev-team eval                  # offline eval set
cp .env.example .env               # then set LLM_* to use a real model
docker build -t dev-team . && docker run --rm dev-team eval
```

## Under the hood: teamcore

`src/teamcore` is the small core shared by all five agent repos. It is vendored (copied in, the
same in every repo) so this repo's tests, CI and image depend on nothing outside it. A test fails
if this copy drifts from the others; `scripts/sync_core.py` copies a change across.

- **Models propose, code decides.** An `Agent` takes instructions and returns one validated
  pydantic object; a reply that fails validation goes back once with the error. Agents never act.
  Code checks their output against what was really retrieved, fetched or computed, and only code
  performs side effects.
- **Approvals are a gate in code.** `ApprovalStore.consume(request_id, payload)` succeeds only if
  a named person approved that exact payload (bound to its SHA-256) and nobody has used the
  approval. Editing after approval voids it; consuming is one conditional `UPDATE`, so two workers
  can't both act. Reviewers decide in a web screen or over a JSON API (see below).
- **Storage on SQLite or Postgres.** Every store uses SQLAlchemy Core. `DATABASE_URL` takes a
  SQLite path for one host or a `postgresql://` URL for anything shared; CI runs the store tests on
  both.
- **Schema migrations.** Alembic histories for the core's tables, applied on first use under a lock
  or as a release step with `dev-team db upgrade` (`DB_AUTO_MIGRATE=false`). Tests fail if the
  migrations and the table definitions disagree.
- **Budgets and caps.** Every run has a cap on model calls (and optionally tokens); revise loops
  have fixed caps on top. The model client caps in-flight calls per process.
- **Retries where they belong.** Model and third-party HTTP calls retry 429s, 5xx and timeouts
  with backoff, jitter and `Retry-After`; other errors fail at once with the status. A request that
  creates something is never repeated once it may have taken effect.
- **Observability.** Every step is a span and every model call records latency, tokens and outcome.
  Set `OTEL_EXPORTER_OTLP_ENDPOINT` and traces and metrics go to any OpenTelemetry collector.
  Emails, phone numbers and card-like numbers are masked before anything leaves the process.
- **Secrets from files.** Any secret setting also reads `<NAME>_FILE` (Docker and Kubernetes
  secrets), which wins over the variable.
- **HTTP services.** Shared building blocks: bearer auth, rate limits and failed sign-in throttling
  per client address stored in the database (so they hold across replicas), paged lists, routes
  that never block the event loop, `/healthz` and `/readyz`, and strict security headers.
- **Any OpenAI-compatible model.** `LLM_MODEL`, `LLM_BASE_URL` and `LLM_API_KEY` select OpenAI,
  [llm-gateway](https://github.com/thealirazadev/llm-gateway), vLLM or Ollama.
- **Offline tests and evals.** `ScriptedLLM` replays fixed replies per agent, so every test and
  eval runs in CI with no network or API key.

## Development

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy                        # strict
uv run pytest --cov=dev_team --cov=teamcore
```

CI runs lint and strict typing, the tests on Python 3.12 and 3.13 against Postgres with a 95%
coverage floor, the eval set, a Docker build that runs the evals inside the image, and a sandbox
job that builds `sandbox.Dockerfile` and runs Python and Node projects in it.

## Related

Five agent systems built on the same core:

- [support-desk](https://github.com/thealirazadev/support-desk): triage, grounded answers, safe order lookups, human escalation
- [lead-research](https://github.com/thealirazadev/lead-research): public-web prospecting, evidence-checked scoring, approved outreach
- [job-apply](https://github.com/thealirazadev/job-apply): fit scoring, fact-checked CVs and cover letters, approved submission
- [data-analyst](https://github.com/thealirazadev/data-analyst): read-only SQL, typed stats, a critic, charts

## License

MIT

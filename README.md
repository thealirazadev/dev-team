# dev-team

A small software team: an architect plans, backend and frontend builders write in parallel, QA
writes tests that really run, a fixer gets three tries, and a person reviews before deploy.

```mermaid
flowchart LR
    B[Brief] --> AR[Architect agent<br/>files and owners]
    AR --> PV{Plan checks<br/>paths, owners, tests}
    PV -- rejected --> X[plan_rejected]
    PV --> BE[Backend builder] & FE[Frontend builder]
    BE & FE --> QA[QA agent<br/>writes tests]
    QA --> RUN[Runner<br/>pytest, limits or Docker]
    RUN -- fail --> FX[Fixer agent<br/>code only, 3 tries max]
    FX --> RUN
    RUN -- still failing --> TF[tests_failing]
    RUN -- pass --> REV[(Release approval<br/>sha256 of every file)]
    REV -- approved, unchanged --> DEP[Deploy<br/>folder or new git branch]
```

## Guardrails

- **Plans are checked before anything is written:** relative POSIX paths only (no `..`, no
  absolute paths, no hidden files), an allowlist of file types, tests only under `tests/`, and
  a plan with no tests is rejected.
- **Ownership.** Builders can only write the files assigned to them; QA only writes tests. Files
  outside a role's assignment are refused and noted.
- **The fixer cannot touch tests.** It may change code and web files only, so a failing test
  can't be "fixed" by weakening it. It gets three tries; then the run stops as `tests_failing`
  with the last output.
- **Tests run in a controlled process.** `LocalRunner` scrubs the environment (API keys don't
  leak into generated code), sets a timeout and CPU, memory and file-size limits. For
  model-written code in production use `--docker`: no network, read-only root, dropped
  capabilities, pids and memory caps, and the workspace as the only writable mount. Build the
  image from `sandbox.Dockerfile`.
- **Review binds to the exact files.** A green build becomes an approval carrying the SHA-256 of
  every file. `deploy` refuses if the approval is missing or used, or if any file changed after
  review. Deployers copy into a folder or commit to a new local branch; pushing and merging stay
  with your normal process.

## Run it

```bash
uv run dev-team build "A slugify(text) helper with a tiny demo page"     # or @brief.md
uv run dev-team review
uv run dev-team show <id>
uv run dev-team approve <id> --by "Your Name"
uv run dev-team deploy <id> --git ../my-repo        # or --to ./out
```

## Evals

The eval set runs real pytest on tiny generated projects: green first time, fixed on the second
try, the fixer cap holding, the fixer trying to rewrite tests, a builder writing a file it
doesn't own, path traversal in a plan, and a plan without tests.

## Setup

```bash
uv sync
uv run pytest                      # 64 tests, no network or API key needed
uv run dev-team eval                  # offline eval set
cp .env.example .env               # then set LLM_* to use a real model
docker build -t dev-team . && docker run --rm dev-team eval
```

## Under the hood: teamcore

`src/teamcore` is the small core shared by all five agent repos. It is vendored (copied in) so
this repo's tests, CI and image depend on nothing outside it.

- **Models propose, code decides.** An `Agent` takes instructions and returns one validated
  pydantic object; a reply that fails validation goes back once with the error. Agents never act.
  Code checks their output against what was really retrieved, fetched or computed, and only code
  performs side effects.
- **Approvals are a gate in code.** `ApprovalStore.consume(request_id, payload)` succeeds only if
  a named person approved that exact payload (it is bound to a SHA-256 of it) and nobody has used
  the approval. Editing after approval voids it; consuming is one conditional `UPDATE`, so two
  workers can't both act.
- **Budgets.** Every run has a cap on model calls (and optionally tokens); revise loops have
  fixed caps on top.
- **Tracing.** Each run is a tree of spans with OpenTelemetry's fields (agent calls with token
  counts, tool calls, checks, side effects), written as JSON lines after emails, phone numbers
  and card-like numbers are masked.
- **Any OpenAI-compatible model.** `LLM_MODEL`, `LLM_BASE_URL` and `LLM_API_KEY` select OpenAI,
  [llm-gateway](https://github.com/thealirazadev/llm-gateway), vLLM or Ollama. Rate limits and
  server errors are retried with backoff and `Retry-After`.
- **Offline tests and evals.** `ScriptedLLM` replays fixed replies per agent, so every test and
  eval runs in CI with no network or API key.

## Development

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy                        # strict
uv run pytest --cov=dev_team --cov=teamcore
```

CI runs lint and strict typing, the tests on Python 3.12 and 3.13 with a 95% coverage floor, the
eval set, and a Docker build that runs the evals inside the image.

## Related

Five agent systems built on the same core:

- [support-desk](https://github.com/thealirazadev/support-desk): triage, grounded answers, safe order lookups, human escalation
- [lead-research](https://github.com/thealirazadev/lead-research): public-web prospecting, evidence-checked scoring, approved outreach
- [job-apply](https://github.com/thealirazadev/job-apply): fit scoring, fact-checked CVs and cover letters, approved submission
- [data-analyst](https://github.com/thealirazadev/data-analyst): read-only SQL, typed stats, a critic, charts

## License

MIT

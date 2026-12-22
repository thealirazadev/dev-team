# Decisions

## The core is vendored, and checked for drift

Each agent system lives in its own repository so it can be read, run and deployed alone. They
share `teamcore`. It is copied into `src/teamcore` (tests in `tests/core`) rather than installed
from another repository, so CI and Docker builds never depend on a second repo being reachable or
public. A published package was weighed and set aside for now: it would add a release step and a
second repository to every change, for code that changes together with the teams that use it.

Copies are kept identical by a check, not by hope. `tests/core/core.sha256` records a checksum of
every core file and `tests/core/test_vendored.py` fails CI if a copy differs. Change the core in
one repository, run `python scripts/sync_core.py --record`, then `python scripts/sync_core.py
../<other repo>` for each of the others.

## Models propose, code decides

No agent performs a side effect. Agents return pydantic objects; code validates them against
what was really retrieved, fetched or computed, and only code sends, submits, writes or deploys.
Prompts still ask for good behaviour, but no guarantee depends on a prompt being obeyed.

## Approvals bind to a hash and are single use

A boolean "approved" flag invites two bugs: acting on a payload that was edited after approval,
and acting twice when two workers pick up the same job. `ApprovalStore` stores a SHA-256 of the
canonical JSON payload. `consume()` is one conditional `UPDATE ... WHERE status = 'approved' AND
payload_hash = ? AND consumed_at IS NULL`, so it succeeds once, for the exact payload approved.
Side effects consume before they act: a crash can lose an action, which needs a fresh approval,
but can never repeat one.

## Structured output, validated anyway

The client asks for JSON-schema output when the server supports it, but every reply is validated
with pydantic regardless. A reply that fails validation goes back once with the error. One repair
fixes most formatting slips; more would let a confused model burn the budget.

## Retries live in the client, revisions live in the pipeline

Transport problems (429, 5xx, timeouts) are retried with backoff and jitter in the client.
Content problems (an ungrounded answer, a failing test, a critic's objection) are handled by the
pipeline with an explicit cap, because only the pipeline knows what a second attempt should change.

## Tests are the specification

QA writes the tests and the fixer may only change code, so a failing test cannot be "fixed" by
weakening it. Code also can't change how tests are collected: pytest runs with `-c /dev/null`
and `--confcutdir tests`, so a `pyproject.toml`, `pytest.ini` or `conftest.py` the fixer writes
can't add options, deselect tests or skip them, and a run where no test passed is a failure.
Python starts with `-I`, so the workspace is not on the import path until pytest has loaded:
a `pytest.py`, `sitecustomize.py` or `pluggy/` in the workspace can't replace pytest and print
a passing summary. Before every run, and before the release is hashed for review, `tests/` is
reset to exactly the files QA wrote, so a test the code rewrote during one run, or a
`conftest.py` it added there, is gone before the next. Code under test still runs in the same process as the tests, so this stops the easy routes, not
a determined one; the review is the last check. Three tries is enough for a model to fix a real mistake and short enough that a
stuck run stops quickly, with the output kept for a person.

## The local runner is not a sandbox

`LocalRunner` scrubs the environment and sets CPU, memory and file-size limits, which is fine for
tests and trusted briefs. Model-written code in production runs in `DockerRunner`: no network,
read-only root, dropped capabilities, and the workspace as the only writable mount.

## Review binds to the files

The release approval carries a SHA-256 of every file. Deploy checks them again, so nothing that
changed after review is shipped. Deployers stop at a local branch; pushing and merging stay with
the team's normal process.

## Two toolchains, one set of rules

Node projects follow the same rules as Python ones: tests only under `tests/` (as `*.test.js`),
only QA writes them, the fixer can't touch them, and the plan is rejected without them. The
runner picks pytest or `node --test` from the plan. Node gets a heap cap instead of an
address-space limit, because V8 reserves far more address space than it uses.

## A pull request, not a merge

The GitHub deployer stops at a draft pull request. Reviewing generated code in the review screen
is one check; the repository's own CI and branch protection are another, and they should still
run. The branch starts from the remote's current base, so the diff is only this release.

## Tokens stay out of git's files and argv

The GitHub token reaches git through `GIT_CONFIG_*` environment variables as an HTTP header. It
never appears in the remote URL, `.git/config`, a command line (visible in process lists) or an
error message.

## The clone's hooks never see model-written files

Deploying writes model-written files into a real clone and commits there. Hooks such as husky
with lint-staged, or anything else a hook starts, read their settings from the working tree, so a
model-written `package.json` could run commands on the deploying machine, outside the sandbox and with
its tokens. The deployers run git with `core.hooksPath=/dev/null`; the repository's CI still checks
the pull request.

## Sandbox tested for real

A sandbox that has never run anything is a guess. CI builds `sandbox.Dockerfile` and runs a
Python and a Node project in it, including a test that fails if the container can reach the
network.

## Retries only when repeating is harmless

Every outbound call (model, Shopify, HubSpot, job boards, search, GitHub) goes through one retry
policy in `teamcore.http`. Reads and other idempotent calls retry 429s, 5xx, timeouts and dropped
connections with backoff, jitter and `Retry-After`. A `POST` that creates something is retried
only when it provably never took effect (the connection failed, or the server answered 429): after
a timeout or a 5xx it may already exist, and a second copy (a duplicate CRM record, note or pull
request) is worse than a reported error. Calls that are safe to repeat say so with
`idempotent=True`.

## Sign-ins are throttled per client address

Rate limits and failed sign-ins are counted per client address, never per credential: keyed by
the token, every wrong guess would start a fresh bucket. After 10 failed sign-ins in 5 minutes an
address gets 429, even with a correct token, counted in the database so it holds across replicas.
Behind a reverse proxy, start uvicorn with `--forwarded-allow-ips` (or `FORWARDED_ALLOW_IPS`) set
to the proxy's address so the real client address is used.

## Nothing blocks the event loop

SQLAlchemy and the stores are synchronous. Routes that touch them are plain functions, which
FastAPI runs in its thread pool; async code that needs the database (pipelines, the rate-limit
check) calls it through a worker thread. One slow query never stalls every other request.

## Lists are paged, startup is race-free, clients are closed

Every list endpoint takes `limit` (at most 500) and `offset`. Schemas are migrated under a lock
(next section), so several workers starting at once can't race to create the same table. HTTP
clients, pools and engines are closed when the service shuts down.

## Generated code never chooses what gets deployed

The tests run model-written code with write access to the workspace, so that code could swap a
reviewed file for a symbolic link to something else on the machine (a key, a token file). Files
are only ever read as regular files inside the workspace: never through a link, into a prompt, a
review page, a hash or a deploy. `deploy` reads every file once, checks it against the approved
hash, and writes exactly those bytes, so nothing on disk can change between the check and the
deploy.

## A timed-out test run leaves nothing behind

The local runner starts the tests in their own process group with resource limits set by a small
launcher (no `preexec_fn`, which is unsafe in a threaded server), and kills the whole group on a
timeout. The Docker runner names each container and kills it on a timeout, because killing the
`docker` client alone leaves the container running. Containers get no swap on top of their
memory cap and a file-size limit.

## Schemas change through migrations

Tables used to be created with `create_all`, which adds missing tables but never changes one that
exists: a new column would silently be missing on every existing deployment. The core's tables
(approvals, rate limit windows) have an Alembic history in `src/teamcore/migrations` with its own
version table. It is part of the vendored core, identical in every repository. This team has no
tables of its own yet; a team history would sit next to its code with its own version table, as in
the other agent repos.

Stores migrate on first use (`DB_AUTO_MIGRATE`, on by default): on Postgres in one transaction under
an advisory lock, so replicas starting together take turns and the rest find nothing to do; on
SQLite through a lock file next to the database. Where the application's database role should not
change the schema, set `DB_AUTO_MIGRATE=false`, run `dev-team db upgrade` as a release step, and
stores refuse to start against an older schema instead of failing on a missing column later.
`dev-team db check` exits non-zero when a migration is pending.

The first revision of each history creates only missing tables, so databases made by `create_all`
before this change are taken over with no manual step. Tests build each schema from its migrations
on SQLite and Postgres and fail if the result differs from the table definitions in code, so a model
change without its migration can't merge.

# Decisions

## The core is vendored

Each agent system lives in its own repository so it can be read, run and deployed alone. They
share `teamcore` (about 600 lines). It is copied into `src/teamcore` rather than installed from
another repository, so CI and Docker builds never depend on a second repo being reachable or
public. The copies are identical; a change is made once and copied to all five. Publishing it as
a package is the next step once its API settles.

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
weakening it. Three tries is enough for a model to fix a real mistake and short enough that a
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

## Sandbox tested for real

A sandbox that has never run anything is a guess. CI builds `sandbox.Dockerfile` and runs a
Python and a Node project in it, including a test that fails if the container can reach the
network.

# Local walkthrough

This uses newly authored synthetic examples. It is a workflow guide, not a
claim that paid model runs, human scoring, acceptance or adoption occurred.
Actual execution requires the admitted profile and the documented prerequisites.

From a cloned checkout, install with `uv sync --python 3.13 --locked --dev`, inspect `uv run bench --help`, `uv run bench cases list`, `uv run bench cases show patch-parse`, and
`uv run bench adapter doctor codex-dynamic-product-v1`.

Create a fresh explicit workspace:

```sh
uv run bench init examples/synthetic-config.json --workspace ~/.local/share/172x/bench/workspaces/synthetic-example
uv run bench plan --workspace ~/.local/share/172x/bench/workspaces/synthetic-example --json
```

Inspect all 60 slots, disclosure, admission and cost availability. Supply the
actual current version and full digest displayed by the preview:

```sh
uv run bench freeze --workspace ~/.local/share/172x/bench/workspaces/synthetic-example --expect-version VERSION --confirm-plan DIGEST
uv run bench run --workspace ~/.local/share/172x/bench/workspaces/synthetic-example --expect-version VERSION --confirm-plan DIGEST
uv run bench status --workspace ~/.local/share/172x/bench/workspaces/synthetic-example
```

Each mutation advances the state version. After freeze, use its returned
`frozen_state_version` or a fresh `status --json` top-level `state_version` for
run. Refresh that version after grading, human records, export or cleanup.

The admitted profile still refuses unsafe or unsupported prerequisites. Each
run uses a fresh guest/session.
There are no automatic retries. A permitted retry explicitly supplies
`--retry-attempt ATTEMPT_ID` with the current version and frozen plan digest.
Ctrl-C/cancel stops scheduling and requests owned termination; upstream work
and charges can remain unknown. `recover --expect-version VERSION` resolves
the recorded pending inventory and never resumes a model conversation.

Inspect `show ATTEMPT_ID`, then explicitly read selected private evidence with
`show ATTEMPT_ID --artifact ARTIFACT_ID`. Raw bytes are displayed as inert data
with exact hash and byte length. Record a deterministic grade using `grade
ATTEMPT_ID --expect-version VERSION`. A finished process can still have critical
failures, missing evidence or pending human review.

Use the empty `examples/review-template.json`, `baseline-template.json` and
`decision-template.json` to enter actual facts, exact current inspection
targets and evidence. Import with `record review FILE`, `record baseline FILE`
and `record decision FILE`, each selecting the workspace/current version.
The current `compare --json` or `status --json` response provides
`comparison.review_inspection_targets[ATTEMPT_ID]`,
`comparison.baseline_inspection_target_sha256` and
`comparison.decision_inspection_target_sha256`. Copy the appropriate exact
digest into `inspection_target_sha256` after inspecting the current artifacts;
refresh it after a grade, review or acceptance changes the inspection basis.
No entry means Human review pending, Baseline unaccepted and Decision pending.
Disagreement, N/A, unknown and known critical regression remain visible after
an entered decision.

`compare --json` supplies the current `projection_sha256`. Put that exact value
in a copy of `examples/export-selection-template.json`. Empty selections
export structural identities, axes, every attempt, coverage/distributions and
opaque evidence references. Explicit sections select private objective/task/
label/human/handoff content; raw copies require exact artifact IDs, excerpts
require artifact hash/byte ranges. Raw text may contain secrets. No export
implicitly adopts a result.

```sh
uv run bench export /tmp/my-selection.json --workspace ~/.local/share/172x/bench/workspaces/synthetic-example --expect-version VERSION
uv run bench history --workspace ~/.local/share/172x/bench/workspaces/synthetic-example
```

The new `exports/<UUID>` directory contains a matching `report.md`,
`comparison.json`, `manifest.json` and protected `complete` marker. Both formats
come from one positive projection. Original facts remain frozen; later cleanup
does not relabel historical exports as currently available.

For explicit deletion, create the finite cleanup selection described by
`CleanupSelection`, run `cleanup plan SELECTION_FILE --json` and save its exact
JSON outside the workspace. `cleanup apply PLAN_FILE --expect-version VERSION
--confirm-plan DIGEST` validates the current plan and invalidates dependents
before deletion. `cleanup verify RECEIPT_ID` is repeatable and read-only.
Original caller files, authentication, foreign entries and shared Docker
resources remain outside the selection. Receipts make only bounded absence/
preservation claims, not provider deletion or secure erasure.

# Configuration

Workspace and task inputs are explicit bounded JSON and UTF-8 files; Bench
does not discover them from the current directory or home directory. Actual
execution uses the documented normal `~/.codex/auth.json` saved-login target
and the official client loader. Credential contents are never task inputs. Run
the original [synthetic configuration](../examples/synthetic-config.json) from
the product directory, because its instruction paths are relative to that
working directory. Copy and edit the configuration before use. Its disclosure
acknowledgments are illustrative choices the operator must actually understand.

`init CONFIG_FILE --workspace PATH` creates a new empty private directory,
outside observed Git ancestry, and copies the approved inputs into immutable
owned storage. Bench does not modify the caller's original files. Use a path
such as `~/.local/share/172x/bench/workspaces/<new-uuid>` explicitly. A changed
configuration needs a new workspace; frozen plans never silently change.

`plan` is a read-only preview. The full digest binds copied instructions,
reference inputs, cases, context, checker/evaluator, model configuration,
runtime control identities and allowances. `freeze` and `run` require both the
current version and the reviewed digest. Ten cases, both sides, three fresh
repetitions mean 60 scheduled slots. Failed attempts and retries remain visible.

The actual profile is `codex-dynamic-product-v1`, admitted by four source-bound
review receipts shipped with the package. It pins the official Codex 0.160.0 client, nine tools and
the reviewed Docker isolation/control profile. Setup is limited to 10 seconds,
the turn to 45 seconds and phase end to runner start plus 50 seconds; capture,
grading and teardown share the 60-second total ceiling. Cold doctor reads
prerequisites without creating clients, auth references or containers.

Actual startup uses the customer's existing normal authentication loader and
supported ChatGPT account metadata. Authentication contents are never task
inputs. Unknown/unsupported account, binary, image, route or enforcement
refuses; no repair, download, new account/key, funded fallback or provider change
occurs. Instructions and fixture bytes reach the selected model provider.
Provider retention is separate from local Bench export. Unknown price and
provider stopping remain explicit; unsupported hard money/token/request caps
refuse before launch.

Custom manifests are strict `CaseManifest` JSON with `finite-python-v1`
semantics, registered `function_vectors` or `required_paths` checks and finite
protected vectors. They require approved provenance/license/inventory, declared
functions, existing editable files and pinned evaluator/checker/grader hashes.
The finite interpreter treats submitted source as data. It supports the forms
declared in [the product profile](contracts/PRODUCT_PROFILE-v1.md); arbitrary
imports, callbacks, shell checks, third-party dependencies, new/deleted files
and additional exception classes are unsupported. Unsupported solution forms
remain unknown, never automatically failed or passed. Protected expectations
are absent from the model/task/check inputs.

Human templates contain empty fields and no scores or inspection attestation.
They deliberately fail validation until the actual evaluator/owner fills them.
All ten dimensions require 0, 1, 2 or reasoned N/A; every 0/1 and critical
finding cites exact artifact byte ranges. Identity and independence are local
declarations, not authenticated signatures. Build autonomy supplies no review,
baseline acceptance or adoption fact.

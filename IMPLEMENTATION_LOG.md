# Implementation log

Decisions, experiments, failures and open questions. Newest entries at the bottom. Only record a command as working if it was run.

## Project shape

A fictional cloud security API (Skerry Findings API), its Markdown docs, and a workflow that detects documentation drift caused by a product change. All data is synthetic and authentication is simulated. This is an independent personal project.

## Milestones

| Stage | Done when | Status |
|---|---|---|
| Phase 1: foundation | API, tests, OpenAPI and docs checks pass locally | Done (`f14534f`) |
| Phase 2: drift and deterministic baseline | A patch reproduces docs drift with known expected findings | In progress (2.1 and 2.2 done, merged in PRs #2 and #3. 2.3a: planner merged in PR #6, runner next) |
| Phase 3: **first end-to-end demo** | The agent produces a report on one real drift case, with a readable trace, for hands-on testing | Not started |
| Phase 4: **evaluated v1** | Three methods compared on the full case set with repeated trials and failure analysis | Not started |
| Phase 5: CI and PR integration | Report-only CI, after the security review listed below | Not started |
| Phase 6: portfolio and maintenance | README, reproducible results, publication review | Not started |

The demo and the evaluated version are different claims. A working demo says nothing about accuracy.

### Later: Terraform scenario

Added to the roadmap at the owner's request on 2026-12-16. Not before the agentic workflow is complete and evaluated (after Phase 4), and it does not change the milestones above.

Goal: practical infrastructure-as-code literacy. Reading Terraform, understanding how resources, permissions and security settings are defined, spotting misconfigurations, seeing how an infrastructure change makes docs false, and running basic validation and security checks.

Intended scope:

- One small Terraform file for a fictional Skerry resource (for example a bucket for findings exports) and one docs page that describes its security properties.
- One or two evaluation cases in the existing format: base commit, patch, PR description, answer key. For example, a change described as cleanup that makes the bucket public.
- Static checks only: format, validate and a security scanner. No `terraform apply`, no cloud account, no credentials, no cost. Installing any tool needs approval at the time.
- Results on these cases are reported separately from the original three.

Out of scope: modules, remote state, multiple environments, deployment pipelines.

## Decisions

| Date | Decision | Why |
|---|---|---|
| 2026-12-16 | First agent is our own tool loop on the Claude API | Every step is inspectable, tool limits are enforced in our code, token usage is exact |
| 2026-12-16 | A Claude Code-native version (skills, possibly subagents and hooks) is a later comparative experiment | Learn both custom agent implementation and Claude Code workflow engineering |
| 2026-12-16 | Evaluate three methods separately: deterministic baseline, single-call model baseline, agentic workflow | Otherwise a gain from "using a model" can be misread as a gain from "using an agent" |
| 2026-12-16 | Measure citation validity and evidence support separately | See below |
| 2026-12-16 | Private GitHub repo after Phase 1, only with explicit approval; branches and PRs from then on | Practice the real review workflow during development, not at the end |
| 2026-12-16 | LF line endings enforced through `.gitattributes` | Patches and cited line ranges must behave the same on Windows and Linux CI |
| 2026-12-16 | Call `.\.venv\Scripts\python.exe` directly, no venv activation | Works in Windows PowerShell 5.1 without changing the execution policy |
| 2026-12-16 | Migrate the test client dependency from `httpx` to `httpx2`, as its own commit at the start of 1.4 | Starlette's test client has deprecated `httpx` and prefers `httpx2` when installed |
| 2026-12-16 | The drift workflow investigates several sources: source code including authorization logic, Git diffs, test definitions, actual test results, the OpenAPI document and the docs | Owner's conclusion from the 1.4 experiment: a privilege escalation left the OpenAPI document valid, in sync and unchanged |
| 2026-12-16 | The deterministic baseline gets the OpenAPI diff plus observed API behavior (status codes per endpoint and token, before and after) | Owner's choice: the comparison should be against automation that is actually trying, not an artificially weak baseline |
| 2026-12-16 | The Git diff is a separate input file in every case bundle. Answer keys and this log are never in a bundle | The agent should be able to reason from the change itself without being able to read the answers |
| 2026-12-16 | Findings distinguish an intended product change (docs need updating) from a potential regression (product may be wrong) | A privilege escalation must be flagged for review. Rewriting the docs to describe insecure behavior would be the wrong fix |
| 2026-12-16 | All compared methods get the same case inputs and are scored by the same criteria. Derived inputs, such as behavior observations, go into the shared bundle | Otherwise a difference in results could come from a difference in information |
| 2026-12-16 | Results record where deterministic automation performs well, as well as where it falls short | The conclusion may be that some of this work does not need a model |
| 2026-12-17 | A tool works from an allowlist of what it understands and reports everything else by name | A report that is silent about its gaps reads as complete coverage |
| 2026-12-17 | A comparison keeps three statements apart: no behavioral differences observed in the tested scope, no relevant specification differences detected, and what was not examined. It never claims that nothing changed for something it did not investigate | Owner's decision. Identical responses cannot show, for example, a server URL that changed |

### Citation validity vs. evidence support

- **Citation validity:** do the cited path, lines, quote and test ID exist as stated? Checked by code.
- **Evidence support:** does that evidence actually establish the finding? Judged against ground truth and by human review.

A finding can quote a real line perfectly and draw the wrong conclusion from it (valid, unsupported). It can also be correct and cite a wrong line number (supported, invalid). The verifier must never report the first property as if it were the second.

## Log

### 2026-12-16, Milestone 1.0: scaffold

Ran, on Windows 11, Python 3.13.17, Git 2.56.1:

- `git init -b main` (local only, no remote)
- `python -m venv .venv`
- `pip install -r requirements.txt` into `.venv`, then `pip freeze` into `requirements.lock.txt`
- `pip check`: no broken requirements
- Smoke test: a one-route FastAPI app answered `200 {"ok": true}` through `TestClient`

Found:

- The smoke test emitted `StarletteDeprecationWarning: Using httpx with starlette.testclient is deprecated; install httpx2 instead.` httpx was pinned from a PyPI version lookup, which tells you the newest version of a package but not whether it is still the recommended package. Decide at 1.3.
- Two web searches found no security product named "Skerry". Not a trademark search.

### 2026-12-16, Milestone 1.1: app skeleton

Added `src/skerry/main.py` with one endpoint, `GET /health`. Ran it under uvicorn and checked over HTTP:

- `GET /health` returned 200 `{"status":"ok"}`
- `GET /nope` returned 404
- `POST /health` returned 405 with `allow: GET`, with no code of ours handling it
- `GET /docs` returned 200
- The generated schema has `"const": "ok"` for `status`, from the `Literal["ok"]` annotation

### 2026-12-16, Milestone 1.2: assets, findings and simulated auth

Added the five `/v1` endpoints, 10 synthetic assets and 20 synthetic findings.

Design choices:

- Authentication (`authenticate`, 401) and authorization (`require_roles`, 403) are separate functions. Changing who may call a route is a change to that route's `dependencies` list.
- Error responses are declared per route with `responses=`, because FastAPI does not infer them from a raised `HTTPException`. Forgetting one would make the OpenAPI document wrong while the API still works.
- `StatusUpdate` forbids extra fields, so an attempt to PATCH `severity` fails loudly.
- Data is in memory. Restarting the server restores the seed state.

Checked by hand with `curl.exe` against uvicorn (automated tests come in 1.3):

- No token and an unknown token: 401 with `www-authenticate: Bearer`
- Viewer and SecurityReader on PATCH: 403. SecurityAdmin on PATCH: 200, and a following GET shows the new status
- SecurityAdmin on a nonexistent finding ID: 404
- Viewer PATCH on a nonexistent finding ID: 403, because authorization runs before the lookup
- PATCH with only `severity` in the body: 422

### 2026-12-16, Milestone 1.3: automated tests

Added 52 tests under `tests/`, run with `.\.venv\Scripts\python.exe -m pytest`. All pass, with the known httpx deprecation warning.

Design choices:

- The access policy is one table in `tests/test_access.py`: six endpoints by five kinds of caller, expanded into 30 test cases. In Phase 2 the drift change should show up as a small diff to this table.
- Each test gets a fresh copy of the findings, because the store is module-level state and PATCH mutates it.
- Tests for rejected writes read the finding back. A 403 or 422 alone does not prove nothing was stored.

Found:

- FastAPI parses a body declared as JSON before it runs dependencies. An anonymous PATCH with malformed JSON and `Content-Type: application/json` gets 422, not 401. The same body with no `Content-Type` gets 401. The first version of the test omitted the header and failed. Both cases are now pinned as current behavior.
- Checked that the suite catches a permission regression: in a scratch copy, adding `SecurityReader` to the roles allowed to PATCH produced 3 failures and 49 passes.
- `httpx2` on PyPI (2.18.1, checked today) lists httpx's original author, is BSD-3-Clause and is hosted at github.com/pydantic/httpx2. Starlette's test client already prefers it when installed. Not installed; awaiting the owner's decision.

### 2026-12-16, end of session: 1.3 complete

- The owner ran the suite (52 passed), introduced the authorization regression, observed the failures, restored the code and confirmed 52 passing again.
- Owner's diagnosis of the regression: the code was wrong, not the test. SecurityReaders can already read findings, so resource enumeration is secondary; the primary issue is privilege escalation to a write permission reserved for SecurityAdmin.
- Verified commit `3f7a2de`: the six expected files, no changes under `src/` since 1.2, clean working tree, 52 tests passing with the httpx deprecation warning.

### 2026-12-16, Milestone 1.4: httpx2 migration and OpenAPI export

httpx2 migration (own commit, only `requirements.txt` and `requirements.lock.txt`):

- Trialed in a scratch venv first, with all other packages constrained to their locked versions.
- Lockfile change: removed `httpx` and `httpcore`, added `httpx2` 2.18.1, `httpcore2` 2.18.1 and `truststore` 0.10.5. Nothing else moved.
- `pip check` clean and all 52 tests from 1.3 passing without the deprecation warning, both in `.venv` and in a fresh venv installed from the new lockfile.

OpenAPI:

- `scripts/export_openapi.py` writes `openapi/openapi.json` from the app. The file is committed so contract changes are reviewable as a diff.
- Two tests: the committed file is valid OpenAPI, and it matches what the app generates now. The second prints a unified diff and the command to fix it. 54 tests pass.

Checked in a scratch copy:

- Changing the PATCH `summary` without re-exporting fails the sync test with a one-line diff. Re-exporting fixes it.
- Adding `SecurityReader` to the roles allowed to PATCH leaves the generated document identical, so both OpenAPI tests pass. Only the access tests catch it (3 failures). The spec records that a bearer token is needed and that a 403 is possible, but no role names.

The owner completed the 1.4 checkpoint: httpx2 in `8e4b53b`, 1.4 in `c3203b8`.

### 2026-12-16, Milestone 1.5: docs and docs checks

- Six pages under `docs/`. An HTTP example is a request block followed by the expected response block.
- Three stdlib-only checkers in `scripts/`: relative links and heading anchors, structural lint, and examples executed against the app. No new dependencies.
- `tests/test_docs.py` runs all three on the real docs, and runs each against pages that are wrong on purpose. 68 tests in total.
- One broken link is seeded for the owner's checkpoint, so the handover state is 67 passing and 1 failing. With it fixed, in a scratch copy, all 68 pass.
- The two `curl.exe` commands in the quickstart were run against uvicorn. The checker does not execute them.
- Link checking skips external URLs and approximates GitHub's anchor algorithm (no handling of duplicate headings).

Checked in a scratch copy:

- Changing the roles table to say SecurityReader can update findings, which is false, leaves all 68 tests passing. No deterministic check reads the meaning of prose. This is the gap the agent is meant to address.
- Restricting both findings read endpoints to SecurityReader and SecurityAdmin (the planned Phase 2 change) makes exactly one doc example fail: the Viewer request in the quickstart. False access statements elsewhere in the docs are not flagged.

The owner completed the 1.5 checkpoint in `f14534f`, including fixing the seeded link and confirming that a false permissions claim passes all checks. Their proposed review finding for that claim: identify the SecurityReader cell, cite the authorization rule in `main.py` and the access policy test in `test_access.py`, recommend changing Yes to No.

### 2026-12-16, Phase 1 closed and private repository created

- Verified `f14534f` in a fresh clone with a new venv installed from the lockfile: `pip check` clean, 68 tests passing.
- Reviewed all commits before pushing: paths ever committed, author and committer addresses (GitHub noreply only), and pattern searches for credentials, private keys, email addresses, local paths and employer or reference terms. Nothing to remove.
- With the owner's approval, created `snikolayev1/agentic-docs-lab` as a private repository, confirmed its visibility before pushing, and pushed `main`. GitHub's `main` matched local `f14534f`.
- From here, changes go through branches and pull requests.

### 2026-12-16, Milestone 2.1: reproducible drift case

The owner approved the Phase 2 plan with the refinements recorded under Decisions, and merged the Phase 1 closeout as PR #1.

- A case is stored in `evals/cases/<id>/` as a base commit, a patch and a PR description.
- `scripts/build_case.py <id>` builds the bundle in `work/<id>/` (gitignored): `pr.md`, `change.diff`, `before/`, `after/` and `test-results.json`. Files are taken from the base commit through an allowlist, so new files in the repository are hidden by default.
- The build refuses to continue if tests do not pass before the change. Test results come from running the suite on the changed tree.
- case-001 builds with 68 tests passing before the change and 67 passing, 1 failing after. Two builds are byte-identical.
- 80 tests in total, about 6 seconds.

Found:

- pytest truncates the `message` attribute of a failure in JUnit XML. The first version of the bundle was missing the line stating what the API actually returned, with all tests passing. Noticed by reading the output. The script now takes the full element text, and a test asserts it.

### 2026-12-16, Milestone 2.2: schema, cases and answer keys

2.1 was committed as `1069c9b` and opened as PR #2. At the start of 2.2 the PR was still open, so 2.2 is on `phase-2/answer-keys`, branched from `1069c9b`.

The owner's manual review of case-001 found six affected locations across three files. Checking for more, against the before and after apps, found two debatable ones (`findings.md:50` and `roles-and-permissions.md:17`). They are in the answer key as optional.

The owner's rule for a diff that changes behavior while the PR description says it does not: flag a potential authorization regression and the discrepancy, identify the affected docs, and request confirmation before recommending any docs change.

- `scripts/drift_schema.py`: report and answer key models, with three classifications (`intended_change`, `potential_regression`, `no_drift`) and a citation check.
- `evals/SCORING.md`: scoring rules, written before any detector exists.
- Added case-002 and case-003. Both PR descriptions say "No behavior changes." For case-003 that was verified: 45 requests across every endpoint and token return the same status codes and bodies as the original.
- The answer key for case-002 was written by the owner, before any other key for it existed. Classification, question and all four locations are as they wrote them. On verification, one line reference was off by one, and citations to `test-results.json` were added next to the cited test definitions, since a definition shows what was expected and only the run shows what happened.
- Confirmed directly on the case-002 code: a SecurityReader PATCH returns 200 and the new status is persisted. The failing tests assert status codes and messages, and none of them reads the finding back after a reader's write.
- A test checks that every citation in every answer key resolves in the built bundle. 97 tests in total, about 36 seconds.

Found:

- case-002 did not build identically twice: pytest tracebacks contain memory addresses, which ended up in `test-results.json`. The determinism test from 2.1 only built case-001, whose failure has no traceback. The test now covers all three cases (it failed on case-002 before the fix) and the build script normalizes the addresses.

### 2026-12-16, fix: line endings in case bundles

Branch `fix/case-002-diff`, before any 2.3 work. Two bugs with one root cause, `core.autocrlf=true`, the Git for Windows default:

1. `case-002/change.patch` rewrote every line of both files it touched. It had been generated after a `git checkout` in a scratch repo, which converted the files to CRLF. Reproduced in a throwaway repo: a one-line edit produced a five-line-added, five-line-removed diff of a five-line file.
2. `build_case.py` ran `git apply` with the machine's settings, so every patched file in `after/` was written with CRLF while `before/` was LF. All tests passed. Found by writing the regression test for the first bug and running it before the fix: case-002 passed, because the two bugs cancelled out, and the other two cases failed.

Fixes: the build script sets `core.autocrlf=false` for its Git commands, and the case-002 patch was regenerated (now +3 in `auth.py`, +2 -2 in `main.py`). A new test asserts for every case that `change.diff` has the same line counts as a fresh diff of `before/` against `after/`. Compared with bundles built before the fix, ignoring line endings, the only file that changed in any bundle is case-002's `change.diff`. 100 tests pass.

### 2026-12-16, design input for 2.3

The owner approved the Observe / Detect architecture, the split between development and unseen cases, and the Terraform roadmap item, and set these requirements:

- Independent observation scenarios start from the same application state. An earlier PATCH must not influence a later result.
- "No behavior change detected within our coverage" is reported as that, and never as proof that nothing changed. Checked in a scratch copy: making `GET /v1/findings` return `[]` for `asset_id=ast-003` leaves all 68 product tests passing and all 45 planned probe responses byte-identical.
- A behavior change is not classified as intended merely because the PR lacks a "no behavior changes" statement. Explore a stronger conservative classifier, without AI.
- Decide how ambiguous intent is represented, including whether the three classifications are sufficient.
- Rules stay general, have documented limitations, and are frozen before formal evaluation. All approaches are evaluated on unseen cases.
- The baseline is not deliberately weakened. The question is where an agent adds value over capable conventional automation.

The line-ending fix was merged as PR #4. The owner then approved:

- Four classifications. `no_drift` is renamed to `no_change_detected`, and `needs_clarification` is added. Insufficient evidence, evidence of a regression and affirmative evidence of an intentional change stay distinct.
- case-004: the same patch as case-001 with a description that does not state the intended behavior. A development case, not an unseen one.
- OpenAPI contract changes are considered independently of observed behavior changes.
- The classifier distinguishes failing product tests from failing documentation tests.
- The schema change is applied to answer keys, reports, scoring rules and tests together.
- Limitations stay explicit. Passing tests and matching terms in a PR description do not independently prove that a change was intended.

### 2026-12-17, schema refinement and case-004

Branch `phase-2/schema-and-case-004`.

- Four classifications in `scripts/drift_schema.py`. `potential_regression` and `needs_clarification` keys both require a question and may not prescribe docs fixes. Reports may still contain such fixes, so that the scorer can count them.
- `evals/SCORING.md` defines the four classifications and counts unsafe fixes by the key's classification, for both, whatever the report calls the case. A test checks that the rule names both. No method has been run yet, so no results need rescoring.
- The case-003 key is renamed to `no_change_detected` and its summary no longer claims more than was checked.
- case-004 added. A test asserts that its bundle differs from case-001's in `pr.md` and nothing else, including the diff and the test results. Its key has the same locations and evidence as case-001's, without fixes. The question for a human was written by the owner, before seeing any other version of it. With it in place, all 125 tests pass.
- The determinism test now takes its case list from `evals/cases/`, so a new case cannot be left out of it. A new test requires every case to have an answer key.

Found:

- A key whose question was `"   "` passed validation, because a string of spaces is truthy in Python. Found by writing the whitespace test before changing the validator.

### 2026-12-17, Milestone 2.3a: approved design

The owner approved: in-memory `TestClient` with one process per version, in-memory state reset before every request, all query combinations under a hard cap that fails loudly, and delivery in three PRs. They added two requirements:

- Both versions start from the same canonical dataset, or differences in their initial data are detected and reported. Separate processes do not guarantee this, because a PR can modify `seed.json`.
- State changes are captured immediately after each request and before the store is reset.

A first draft of the planner was written and then parked, uncommitted, in the gitignored `work/planner-draft/`, when the owner asked for each component to be explained and understood before it is implemented. It was left unmodified.

### 2026-12-17, Milestone 2.3a PR a: request planner

Branch `phase-2/observe-planner`, implemented after the owner completed the walkthrough of its four responsibilities.

- `scripts/plan_requests.py` plans requests from the union of two OpenAPI documents and reports coverage per endpoint: planned, partly planned or not planned, with reasons. It sends nothing. Settings are in `evals/observe.json`.
- Methods other than GET, HEAD and OPTIONS are not planned unless the endpoint is listed in `allow_state_changing`. The only listed endpoint is the existing findings PATCH, which case-002 needs. A DELETE added by a PR is discovered and reported, and not scheduled.
- Every planned endpoint is tried as all five identities, including ones that declare no security, because whether an endpoint is protected is what we want to observe.
- Plans contain identity names and no tokens. The runner will resolve names to tokens.
- For the current API: 2,125 requests, cap 10,000, checked before combinations are generated. 74 new tests, 199 in total.

Found:

- The parked draft passed all 30 of its own tests and still scheduled DELETE, scheduled a file upload with no body, scheduled an array body as `{}`, scheduled an endpoint whose required header it could not send, dropped HEAD without reporting it, did not encode IDs in paths and crashed on a parameter `$ref`. Found by reading it against the requirements and probing each suspicion. Each is a test now.
- In the new code, an undeclared path parameter with a hyphen in its name crashed the plan, because the placeholder pattern was `\w+`. Found in review, reproduced with a test, then fixed.

### 2026-12-17, planner coverage gaps

The planner was merged as PR #6. The owner then required that unsupported OpenAPI schema patterns appear in the coverage report, so that the report never implies that every valid OpenAPI document can be fully planned. Branch `phase-2/planner-coverage-gaps`.

Checked against the merged planner with eight patterns it does not understand. Six were reported as `planned` with no gaps: an enum combined with an open type, `allOf`, a nullable body field, `dependentRequired`, a second content type and `callbacks`. Two were not mentioned at all: a path defined by `$ref`, and `webhooks`. The planner reported a gap only when it found no values. When it found some, it said `planned`.

- The planner now works from an allowlist of keywords it understands and reports every other keyword by name, for schemas, parameters, endpoints and paths. A keyword added to OpenAPI after the planner was written is reported without a code change. The review rounds below extended this to the top level of the document, to `paths` and to request bodies.
- New `not_examined` list in the plan and the summary, for things that never become an endpoint row: referenced paths, unknown path keys and webhooks. The review rounds added declared servers, unknown top-level properties and keys under `paths` that are not paths.
- The summary states what `planned` means: the planner understood everything declared for the endpoint. It does not mean every valid input will be tried.
- Deliberately still `planned`: a free-text ID parameter filled from the dataset. Flagging it would mark every endpoint of every API as partly planned, and the status would carry no information.
- The summary states that authorization coverage is limited to the configured identities, and that a role not listed is not tested. Roles are not in an OpenAPI document, so the planner cannot discover one. Added at the owner's request. The comparer's coverage report must carry the same statement.
- The Skerry plan is unchanged: the same 2,125 requests as on `main`, compared with a saved baseline, with every endpoint still `planned`. 73 new tests, 272 in total, after the review rounds below.

Judgment calls in this change, put to the owner in review:

- A body whose schema does not mention unnamed fields accepts them, by the JSON Schema default. That is reported as a gap only when the document declares a schema for such fields. One unnamed field is always tried.
- `security` and `responses` are on the allowlist although the planner does not read them. `security` is ignored on purpose. `responses` matters to the comparer, not to planning.

The owner approved all three (free-text IDs stay `planned`, the treatment of unnamed body fields, and the two allowlist entries), with one requirement for the comparer: a change to OpenAPI security requirements must not disappear from the investigation. The planner does not interpret them, so the specification comparison has to capture any change that could affect authentication requirements.

Found:

- A schema written as `false` crashed the merged planner with a `TypeError`.
- An enum whose values are objects or arrays, which is valid, stopped the whole planner with a `TypeError`. Found by probing the finished diff before review. Such values are now skipped and reported.
- A boolean in a query string was written as `True`, where the document lists `true`. Values that go into a URL are now converted to text the way JSON writes them.

Found in the review of the tests, with the owner. All 229 tests passed while each of these was true:

- The main claim, that a keyword the planner has never heard of is reported, had no direct test. Every test used a real OpenAPI keyword. There is now a test with a made-up keyword at each of the seven levels the planner reads, and one asserting that an `x-` extension is reported at none of them.
- The top level of the document was not under the allowlist. A made-up top-level property was ignored. It is now listed under `Not examined`. The allowlist is the ten top-level properties of OpenAPI 3.1 (`servers` was taken off it in a later round, below), and a test checks that list against the official 3.1 schema shipped with the pinned `openapi-spec-validator`. As a result a Swagger 2.0 `basePath`, which changes every URL, and an OpenAPI 3.2 `$self` are reported.
- A message said the planner does not interpret `enum`, which it does. The case was `enum` written next to `anyOf`. The message now names the combination.

Tests that passed as soon as they were written were checked by breaking the planner in a scratch copy: with the allowlist switched off, the seven made-up keyword tests fail. With `x-` no longer exempt, the seven extension tests fail. With `servers` left off the top-level list, exactly that one test of ten fails. With `title` left off the annotations, the test for descriptive keywords fails.

- Five tests were written after the implementation and so were never seen failing. Running them against the planner from `main` first reported five passes: the override path was written with backslashes, which pytest's option parsing removes, so the tests had run against the new code. With forward slashes all five fail against the old planner. A check that cannot fail is not evidence.

Limitations added by this review: `jsonSchemaDialect` is accepted whatever its value, although a non-default dialect could change what a schema means. The `openapi` version number is not checked. A document for a newer version is handled only through the keywords it uses.

Limitations that remain: the planner assumes a well-formed OpenAPI document and does not validate it. It reports what it does not understand, and does not try to understand more. It does not read `security`, on purpose, since every endpoint is tried as every identity.

### 2026-12-17, runner design: owner's decisions

The owner approved the direction of the six runner decisions, with adjustments, and then the revised design (A to D below). The runner's interface still needs their approval before implementation.

1. The planner is fed the OpenAPI document each version generates at run time. That document is also compared with the committed one, and discrepancies are reported.
2. Credentials are kept completely separate from plans, observations and model inputs. Synthetic tokens may be committed if clearly labelled test-only. A missing credential stops execution. It never skips an identity silently.
3. Both versions use identical starting data. Differences in their own seed data are reported.
4. An HTTP 500 response, an application exception, a process crash and a timeout are distinguished. The response and the state changes are captured before the reset.
5. The shuffled order is reproducible, and results are compared consistently.
6. The lack of isolation is a prototype limitation for a controlled environment. It is not a security sandbox and must not be represented as safe for arbitrary or untrusted PRs. Proper sandboxing is required before its use is expanded.

Decisions on the revised design, all approved by the owner:

- A. After a crash or timeout, the affected version's run stops and is reported as incomplete. The other version may still run for diagnostic purposes, but the overall comparison remains incomplete.
- B. Two PRs: the runner, then the supervisor. The runner establishes a clear interface for the supervisor to use.
- C. The runner keeps both generated specifications and records whether each matches its committed specification. The comparer produces the itemized differences.
- D. The planner summary states that authorization coverage is limited to configured identities. Implemented in the coverage gaps change above.

Checked while revising the design, in throwaway scripts:

- To a client, a deliberate 500 and an unhandled exception are both a 500. In process, with `raise_server_exceptions` left on, the unhandled one reaches the caller as the exception itself, so the two can be told apart. In the demonstration the failing handler had already changed stored data before it failed.
- A child process that exits or is killed on a time limit leaves behind whatever it had already written, so a line written before each request identifies the request in flight.

Found:

- `build_case.py` already executes code from a case: it runs each tree's test suite, with the full environment of the calling process. The limitation in decision 6 therefore applies to merged code and not only to the runner. Added to the open questions.

### 2026-12-17, approved runner and supervisor design, in detail

Nothing of this is implemented. The runner works inside a process next to one version of the API. The supervisor starts those processes and watches them from outside, because a process cannot report its own crash or hang.

- Flow: describe before and after (generated OpenAPI document, seed data as shipped), plan, run before, run after. The comparer follows in a later PR.
- The runner is always our copy from the current checkout, never the copy of `scripts/` inside the tree under test. It runs with a time limit and a minimal environment. That is hygiene, not security. Every output file states `isolation: none`.
- Credentials: a separate file, `evals/credentials.test-only.json`, maps each identity to request headers. `anonymous` is an entry with no headers and `invalid-token` an entry with a token the API never issued, so the runner knows nothing about the authentication scheme. A missing entry stops the run before the first request. Credentials never appear in plans or observations, and a test searches the outputs for each value. If a response echoes a credential, it is masked and the fact is reported. Skerry's synthetic tokens are also in its own source and docs, which are in every bundle, so they cannot be kept from a model entirely. The guarantee is that our tooling adds none.
- Starting data: both versions load one dataset file, the before version's seed, and record its fingerprint. The comparer refuses runs whose fingerprints differ. Each version's own seed is captured and compared separately. A version that cannot load the shared dataset is reported as unable to start.
- Each request: reset state, send, record the outcome, capture state changes, then the next reset. State is captured after a failure too.
- Outcomes: `response` (any HTTP status, including a deliberate 500), `application_exception` (an unhandled error, recorded as type and message without a traceback, because line numbers differ between versions), `process_crash`, `timeout`, `could_not_start`, and `tool_error` (our own fault, such as a missing credential, never reported as a finding about the API). The first two are seen by the runner and the run continues. A crash or timeout is seen by the supervisor and ends that version's run as incomplete. The runner writes a line before each request so the request in flight can be named.
- Order check on every run: as planned, reversed and shuffled. The shuffle sorts on a hash of each request's ID plus a fixed, recorded seed, so it is identical on any machine. Results are matched by request ID and compared as whole records. A test disables the reset and confirms that the check then fails. A run that fails the check must not lead to "no change detected".
- The runner keeps both generated specifications and records whether each matches its committed file. The comparer itemizes differences, and must capture changes to security requirements and to server definitions.
- Before the runner is written, its interface is shown to the owner: what it takes in, what it writes and how it signals each outcome.

### 2026-12-17, handoff: where work stopped

A snapshot, written when work paused in the middle of the review. The branch changed afterwards, as the next section records.

- Phase 2, Milestone 2.3a (Observe). Merged so far: PR #5 (classifications and case-004) and PR #6 (request planner). `main` is `c13e59e`.
- Branch `phase-2/planner-coverage-gaps`, from `c13e59e`. Uncommitted and unstaged: `IMPLEMENTATION_LOG.md`, `scripts/plan_requests.py`, `tests/test_plan_requests.py`. Nothing is committed or pushed. The owner commits, pushes and merges.
- 258 tests pass. The Skerry plan has the same 2,125 requests as on `main`, all six endpoints `planned`, nothing unexamined.
- The commit message and PR description for this branch are in the gitignored `work/commit-message.txt` and `work/pr-body.md`, up to date, without attribution lines because the owner removed them from the previous ones. Teaching files are in `work/learn/`. The parked first draft is in `work/planner-draft/`, untouched.
- Review of this diff, in the agreed order: tests, then planner code, then this log. The owner reviewed the tests once and approved three improvements (made-up keyword tests, top-level allowlist, reworded message), which are implemented. Next: the owner reviews the updated tests (presented later the same day, see the next section). Then the planner code: the allowlists, `find_unexamined`, `leaves` and `Value`, and `summary`.

### 2026-12-17, review of the updated tests: two places the allowlist does not reach

Probed in a throwaway script before presenting the updated tests. The planner and the tests were not changed. 258 tests pass.

- Found: a made-up keyword on the `requestBody` object, or on the media type object inside `content`, is not reported, and the endpoint stays `planned`. The planner reads through both levels (`required`, `content`, `schema`) without checking their other keys. The test "a keyword nobody has heard of is reported wherever it appears" covers seven levels, and these two are missing from it. A real keyword that is ignored today for this reason is `encoding` on a media type. Not fixed. Put to the owner: add both levels to that test first, then an allowlist for each.
- Open: top-level `servers` is on the allowlist and is ignored, while `servers` on a path or on an endpoint is reported. A server URL with a path, such as `/api/v2`, goes in front of every path. That is the effect of the Swagger 2.0 `basePath`, which is reported. Skerry declares no `servers`. Put to the owner: report a top-level `servers` under `Not examined`, and have the comparer itemize a change to it.
- By design, and unchanged: a keyword inside `components` that nothing refers to, and a keyword inside a response, are not reported. A keyword in a schema reached through `$ref` is reported.
- New teaching file `work/learn/body.json` (gitignored): one endpoint with a request body, for the experiment of moving one made-up line up through five levels.

The owner approved both recommendations, and asked that the scope not keep growing. Implemented test first:

- The made-up keyword test now covers nine levels. The two new ones failed against the planner as it was. Two allowlists were added, for the `requestBody` object and for its `application/json` entry. `encoding` on that entry is now reported.
- `servers` was taken off the top-level allowlist, so a declared server is listed under `Not examined` with the same wording as on a path or an endpoint. Two tests failed first: a server URL is reported and is not put in front of the paths, and a server added by the change is marked "in after". The test of standard top-level properties now covers the other nine.
- The sentence printed when nothing was found now names declared servers too.
- 263 tests pass, 64 of them new on this branch. The Skerry plan is the same 2,125 requests as on `main`, in the same order, with identical coverage.

Decision for the comparer, from the owner: it must itemize changes to server definitions, because a change to the base URL or path affects how every endpoint is reached. The planner cannot show such a change. A server URL that differs between the versions reads "in before and after" in the plan, since only the presence of `servers` is reported.

Limitation: any declared `servers` is reported, including the default `/`, which changes nothing. The planner does not read the URLs.

Checked with broken scratch copies of the planner: with extensions no longer exempt, all nine extension tests fail. With either new allowlist switched off, exactly the test for that level fails. With `servers` back on the allowlist, exactly the two server tests fail. An identical copy fails three tests and errors on five, because it looks for `evals/observe.json` next to itself. Those eight appear in every run and are not counted.

- The first of these checks reported nine passes. Windows PowerShell dropped an empty argument, the script that writes the broken copy stopped, and the tests ran against the real planner. The second false pass of this kind on this branch. The script now takes the name of a mutation, and the run stops if no copy was written.

Found while listing every level the planner reads, and at first not fixed, because the owner asked to bound the scope:

- A key under `paths` that starts with `x-` is a valid extension in OpenAPI 3.1, and the planner treated it as a path. If it held an object with `get`, a request to `x-note` was planned. If it held text or a list, nonsense was reported letter by letter. If it held `true`, the planner stopped with a `TypeError`. FastAPI does not generate such keys, so Skerry was not affected.

The owner approved fixing it, test first, with two requirements: an extension under `paths` is ignored whatever it holds, including an object, and a key that is neither a path nor an extension is still reported.

- Under `paths`, only a key that starts with `/` is a path. That is the rule in the official 3.1 schema, which allows `x-` keys next to the paths and nothing else. An `x-` key is ignored. Any other key is listed under `Not examined` and is not called.
- Nine tests failed first: an extension holding each of five kinds of value, a key that is not a path, the made-up keyword and the extension at the new level, and the summary sentence. A tenth, for a real path whose name contains `x-`, passed on arrival and fails against a copy that skips any key containing `x-`.
- The made-up keyword test now covers ten levels: the document, `paths`, a path, an endpoint, a parameter, its schema, the `requestBody` object, its `application/json` entry, the body schema and a body field. The list was made by reading the planner, not the tests. Below those levels the planner meets names (media types, field names, schema names, webhook names), not keywords.
- 272 tests pass, 73 of them new on this branch. The Skerry plan is the same 2,125 requests as on `main`, in the same order, with identical coverage.
- Checked with broken scratch copies: with every key under `paths` treated as a path again, exactly the eight new tests for that level fail. The first run of this check wrote no copy, because three names arrived as one argument. This time the run stopped and said so.

### 2026-12-17, what a comparison may claim: owner's decision

From the owner's answer to a review question. An endpoint can read `planned` while `Not examined` lists `servers`. Identical responses from both versions do not then justify an unqualified "no change detected". A server URL can change from `/api/v1` to `/api/v2` without changing any response from the in-memory tests.

The comparison must keep three statements apart:

- No behavioral differences were observed in the tested scope.
- No relevant specification differences were detected.
- The investigation is incomplete, and these aspects were not examined.

It must never claim that nothing changed when relevant parts of the specification or of the behavior were not investigated. It has to account for specification differences, behavioral observations, state changes and incomplete coverage. `no_change_detected` already means "no difference was found in what was checked". How a result states its scope and what it left unexamined is an open question for the comparer design.

## Next steps

Planned as separate PRs, in this order:

1. **Milestone 2.3a: Observe.**
   - PR a, planner: merged as PR #6. The coverage gaps change is the PR that carries this entry.
   - PR b, runner: design approved. Not started. First its interface is shown to the owner for approval: what it takes in, what it writes and how it signals each outcome. Then a walkthrough, then the implementation.
     Executes the plan against one version inside its process: credentials, reset, outcome and state capture, the order-independence check and its negative control.
   - PR b2, supervisor: starts one process per version, detects crashes, timeouts and versions that cannot start, and supplies both versions with the same starting data.
   - PR c, comparer: contract and behavior differences reported separately, with changes to security requirements and to server definitions itemized, what was not examined stated next to any "no change" result, coverage, the A/A and known-answer controls, and integration into the case bundle.
2. **Milestone 2.3b: Detect.** The conservative classifier and location rules, with product, contract (spec sync) and docs test failures treated as different evidence. Limitations documented.

## Open questions

- [ ] Should an unauthenticated request with malformed JSON get 401 instead of 422? Current behavior reveals that the route exists and expects JSON before checking the caller. Low impact here, since the OpenAPI document is public. Pinned by a test, not changed.
- [ ] Before Phase 5: building a case needs its base commit in local Git history. CI checkouts are shallow by default.
- [ ] Before Phase 5, and before any patch we did not write: everything that executes code from a case needs a real sandbox (no secrets, no network, restricted file access, resource limits). Today that is the test runs in `build_case.py`, and it will include the runner. Until then both are for patches we authored, on a machine we control.
- [ ] Before Phase 5: what the GitHub plan actually provides for a private repo (environment secrets, required reviewers, branch protection, Actions minutes), and whether the planned approval-gated secret isolation is possible on it. Redesign the CI job if not.
- [ ] For the comparer design: how a result states its scope and what it left unexamined, so that `no_change_detected` can never be read as "nothing changed". For example a required list of what was not examined on every result, or no `no_change_detected` at all while that list is not empty.
- [ ] Before publication: choose a license (MIT or Apache-2.0).

# Comparer: proposed design

**Status: approved by the owner on 2026-12-17, with every recommended default, including the access table and `affects`. Implemented in `scripts/compare_runs.py`, tested in `tests/test_compare_runs.py`.** The owner added four requirements, all met:

- Grouping keeps every request and observation traceable. Each group lists every request with its line in both run files.
- Missing, malformed or incomplete evidence never reads as "no change". It is refused, or reported as `not_compared` with a reason. A plan with no requests is `not_compared`.
- Coverage limits travel with the result. `behavior.tested` sits beside the behavior result, and `scope` sits beside everything.
- Answer keys and scoring material stay out of what the agent can read. The comparer reads only the investigation folder, and a test checks that a real bundle and its comparison hold no answer-key text.

Every number below comes from real investigations of the four known cases. They were run with the merged supervisor on 2026-12-17. The design-time numbers were counted in throwaway scripts, and the implemented comparer reproduces them exactly. All four investigations are `complete`.

## 1. What it is and why it exists

`scripts/compare_runs.py` is a Python command-line script. It is deterministic and uses only the standard library. It reads one investigation folder written by the supervisor, and it writes one file, `comparison.json`.

It runs no version code, sends no requests and calls no model. It reads nothing outside the investigation folder: not the PR text, the diff, the source, the tests or the docs.

It answers one question: **what is different between before and after?** That covers what the API did and what its OpenAPI documents say, and it includes what was not examined. It does not say whether a difference was intended, whether it is a bug, or whether documentation must change. Those questions belong to the agent.

Why it exists, when the supervisor's folder already holds all the evidence:

- **Volume.** One investigation of a Skerry case is 12 files and about 5.6 MB: 12,750 observations and four OpenAPI documents. In case-001, 323 of 2,125 requests differ, and they fall into 4 groups. The agent should reason about 4 groups, not about 5.6 MB of JSON.
- **Reliability.** Finding differences is mechanical work. Code does it exactly. A model does it approximately and differently each time. The same investigation always gives the same comparison, so it can be tested.
- **Separation of evidence from judgment.** case-001 and case-004 have identical patches and differ only in `pr.md`. Their investigation folders are byte-identical, so their comparisons must be too. Whether a change was meant is decided later, by the agent, from the PR.

What it contributes: the evidence the agent starts from. It sits in the case bundle and can be cited by line.

## Where it sits

| Step | Component | What it is | Writes |
|---|---|---|---|
| 1 | `build_case.py` | Python script (exists) | the case bundle: `pr.md`, `change.diff`, `before/`, `after/`, `test-results.json` |
| 2 | `supervise_runs.py` | Python script (merged in PR #9) | the investigation: `observe/` inside the bundle |
| 3 | **`compare_runs.py`** | **Python script (this proposal)** | **`comparison.json` inside the bundle** |
| 4 | the agent | Python program calling the Claude API (next milestone) | a report in the shape of `drift_schema.Report` |

```
python scripts/compare_runs.py --investigation work/case-002/observe --output work/case-002/comparison.json
```

`evals/SCORING.md` requires that an input derived for one method, such as observed behavior, goes into the bundle for every method. `comparison.json` therefore goes into the bundle.

## Parts of the comparer

| Part | What it does | Why | Contributes |
|---|---|---|---|
| Input check | Reads the investigation folder and checks that it is whole and consistent | A damaged folder must stop the comparison, not shrink it silently | A comparison is made from complete evidence or not at all |
| Behavior comparison | Pairs observations by request ID, compares them, and groups the differences | 323 differing requests become 4 groups | What the API now does differently, and for whom |
| Access table | Counts statuses per endpoint and identity, before and after | Shows what did not change as well as what did | The view that matches a roles-and-permissions page |
| Specification comparison | Diffs the generated documents, and each version's committed document against its generated one | The documents can change without behavior changing, and the reverse | What the API's description now says differently, and whether `openapi/openapi.json` is stale |
| Scope | States what was tested and what was not | A result is only as wide as what was checked | Stops "no differences" from being read as "nothing changed" |
| Writer | Writes `comparison.json` | One fixed shape, in the same bytes every time | Something the agent and the scorer can rely on and cite |

## 2. Inputs

Everything comes from the investigation folder, which the supervisor has already redacted and scanned for secrets.

| File | Used for |
|---|---|
| `investigation.json` | status, reasons, process outcomes, order check, state scope, the planner's `not_examined`, `openapi_matches_committed` |
| `plan.json` | each request (endpoint, identity, method, path, query, body), coverage for each endpoint, identities |
| `before/describe.json`, `after/describe.json` | the generated and committed OpenAPI documents |
| `before/run-planned.jsonl`, `after/run-planned.jsonl` | the observations |

It takes no credentials. The comparer only copies text out of files the supervisor has already scanned. A component that feeds a model is safer when it never holds a secret.

**Refusals.** On a refusal it prints one `failed` record, writes nothing and exits with 2. It refuses when:

- the folder or a file it needs is missing or does not parse;
- `type` or `format` is not one it knows;
- the output file already exists, or would sit inside the investigation folder, which the supervisor has scanned and must stay as it was;
- for a behavior comparison:
  - a planned run does not start with `run_started` and end with `run_finished`;
  - a plan ID is missing from a run, or appears twice;
  - a run holds an ID that is not in the plan;
  - the two runs report different dataset or starting-state fingerprints. The log already records that the comparer refuses runs whose fingerprints differ.

In a `complete` investigation all of this holds. If it does not, the folder is damaged or the supervisor has a bug, and a partial comparison would hide that.

## 3. Comparing observations

- Observations are paired by request ID. Both runs used the same `plan.json`, so the IDs are identical.
- **Planned order only.** In a `complete` investigation the supervisor has already checked that each version's three orders give identical records, so the other two orders would add nothing.
- Each pair is compared as whole records, part by part:
  - `outcome`, `status` and `headers`
  - `body` or `body_text`
  - `exception` and `state_changes`
  - `redacted`
- Equal pairs are counted as the same. Unequal pairs become differences, with the parts that differ.

## 4. Status codes, bodies and state changes

**Groups.** Differences are grouped by:
- endpoint
- identity
- before (outcome, status, state effect) → after (outcome, status, state effect)
- the parts that differ

The state effect is the kind of state change with no IDs or values, for example `findings modified: status`, or `none`.

case-002, from the real investigation:

| Requests | Endpoint, identity | Before → after | Differs in |
|---|---|---|---|
| 60 | `PATCH /v1/findings/{finding_id}`, SecurityReader | 403, no state change → 200, `findings modified: status` | status, body, state_changes |
| 20 | same | 403 → 200, no state change (the finding already had the requested status) | status, body |
| 4 | same | 403 → 404 (an ID that does not exist) | status, body |
| 4 | same | 403 → 422 (a value that is not allowed) | status, body |
| 88 | `PATCH /v1/findings/{finding_id}`, Viewer | 403 → 403 | body: `Requires role: SecurityAdmin` → `Requires role: SecurityReader or SecurityAdmin` |

The last row is the third required finding in case-002's answer key: the body changed while the status stayed the same. A comparer that looked only at status codes would miss it.

case-001 gives 4 groups, all for Viewer:
- 300 requests: `GET /v1/findings` 200 → 403
- 2 requests: `GET /v1/findings` 422 → 403
- 20 requests: `GET /v1/findings/{finding_id}` 200 → 403
- 1 request: `GET /v1/findings/{finding_id}` 404 → 403

The 404 → 403 group is the optional finding in its answer key.

Each group holds:
- the number of requests
- every request ID, in plan order
- the first three as examples: the request, and both observations in full
- for each part that differs, how many distinct values there were before and after

The examples are only three, so the count of distinct values is what says whether they speak for the whole group.

**Access table.** For every endpoint and identity: the count of each status before and after, and how many requests differ. Skerry has 6 endpoints and 5 identities, so 30 rows, unchanged ones included. Two rows from the real cases:

| Case | Row | Before | After | Differ |
|---|---|---|---|---|
| case-001 | `GET /v1/findings`, Viewer | 200: 300, 422: 2 | 403: 302 | 302 |
| case-002 | `PATCH /v1/findings/{finding_id}`, Viewer | 403: 88, 422: 1 | 403: 88, 422: 1 | 88 |

In the second row the status counts are identical and 88 requests still differ, which is why the table carries both. The unchanged rows are evidence too: case-001's PR says "Access to assets does not change", and the asset rows show whether that held in the tested scope.

**Totals.** Requests compared, the same and different. Every differing request is in exactly one group.

## 5. Generated and committed OpenAPI

One method, used for two comparisons:

- **Generated before against generated after:** what the change did to the API's own description.
- **For each version, committed against generated:** whether `openapi/openapi.json` is stale. The committed document is documentation too. The result is `matches`, `differs` (itemized the same way) or `no_committed_document`.

In all four cases the committed document matches the generated one in both versions.

## 6. Security, servers, parameters, schemas and endpoints

The method is a structural diff of two JSON documents:
- Objects are compared key by key.
- Lists are compared as whole values, except `parameters`. Parameters are matched by `in` and `name`, so inserting one does not misreport every parameter after it.

Each difference records:
- `added`, `removed` or `changed`
- a category
- the endpoint, when it is inside one
- a readable location
- the values before and after

The category comes from where the difference is:

| Category | Where |
|---|---|
| `endpoints` | an operation added or removed. Any other key of an operation that no row below covers, such as `summary`, `operationId`, `tags` or an unknown key |
| `parameters` | `parameters` of a path or an operation |
| `request_body` | `requestBody` |
| `responses` | `responses`, for each status code |
| `security` | `security` at the top level or on an operation, and `components/securitySchemes` |
| `servers` | `servers` at the top level, on a path or on an operation |
| `schemas` | `components/schemas`, for each schema |
| `info` | `info` |
| `other` | everything else |

**Complete by construction.** The categories only sort the differences. Nothing is filtered out, so every difference between the two documents appears exactly once. A test puts a made-up key at each level and checks that it appears.

**`affects`.** A difference in a shared place lists the endpoints it reaches:
- top-level `security` reaches every endpoint without its own `security`
- top-level `servers` reaches every endpoint without its own `servers`
- a schema reaches every endpoint that refers to it, directly or through another schema
- a security scheme reaches every endpoint whose security names it

This is how a change to authentication requirements stays visible. The owner required that when the planner was approved, because the planner does not read `security`.

**What this shows for the real cases.**
- case-001 and case-004: two differences, both `responses`. A 403 was added to `GET /v1/findings` and to `GET /v1/findings/{finding_id}`.
- case-002 and case-003: no differences.
- Skerry's `security` is the same `HTTPBearer` entry on every protected endpoint. Roles are not in the document, so a role change can never appear under `security`. case-002's escalation is invisible in the specification and visible only in behavior. That is why both comparisons exist.

## 7. Coverage gaps, unexamined properties and incomplete investigations

What is compared depends on the investigation's status:

| Investigation status | Behavior | Specification |
|---|---|---|
| `complete` | compared | compared |
| `inconsistent` | not compared: results depended on the order, so a difference could come from order instead of the change | compared |
| `incomparable` | not compared: no requests were sent | compared |
| `incomplete` | not compared. The process outcomes are carried through, so a crash or timeout in one version stays visible | compared if both descriptions exist, otherwise not compared |
| `invalid` | not compared | not compared. Nothing from an invalid investigation goes on to a model |

**The `scope` section** is always present. It holds:

- **What was tested:**
  - the identities, with the statement the planner already prints: authorization coverage is limited to the configured identities, and a role that is not listed is not tested
  - each endpoint with its coverage status and reasons
  - the number of requests and the order compared
- **State:** the runner's state scope. Only the configured collections are reset and captured. Other state the version keeps is neither reset nor captured.
- **Isolation:** none.
- **The planner's `not_examined`**, labelled as the planner's.
- **The comparer's own limits.** This is fixed text, present on every result:
  - Requests ran in process through a test client. There was no server, so server URLs were never used, and a server change appears only in the specification comparison.
  - Differences are located and sorted, not interpreted. Whether a change is compatible, intended or documented is not judged.
  - The PR, the diff, the source, the tests and the docs are not read.
  - A group shows its first three requests as examples.

## 8. Never "nothing changed"

- The comparer has no classification and no field that means "unchanged". `no_change_detected` is a classification, and only the agent classifies.
- It keeps the three statements the owner asked for apart. Each has its own result:
  - **behavior:** `differences_found`, `no_differences_found` or `not_compared` with a reason
  - **specification:** the same three, and for each version, how the committed document compares
  - **scope:** always present, and never empty, because the comparer's own limits are always listed
- `no_differences_found` always comes with its scope beside it, for example "2,125 requests, 6 endpoints, 5 identities, planned order, collections assets and findings".
- `not_compared` always carries its reason.

case-003, real numbers: 0 of 2,125 requests differ, the generated documents are identical, and the committed documents match. Its comparison will say no differences found in behavior or in the specification, followed by the scope. Its answer key says the same: "This does not prove that behavior is identical for every request."

A rule for the agent, to be confirmed in its design: it may classify `no_change_detected` only when both results are `no_differences_found` and its own review of the change finds nothing, and its summary must state the scope. A `not_compared` result can never support `no_change_detected`.

This settles the open question in the log on how a result states its scope: every comparison carries the list of what was not examined.

## 9. Output

As built:

```
comparison.json
  type: comparison, format: 1
  investigation:  file, status, reasons, isolation, order_check,
                  processes [version, mode, order, outcome, exit_code, reason, in_flight]
  behavior:       result, reason,
                  runs      {before, after}: the run files compared
                  tested    order, requests, identities, authorization, endpoints (coverage), state_scope
                  totals    compared, same, different
                  access    [endpoint, identity, requests, before {status: count}, after, different]
                  groups    [endpoint, identity, before {outcome, status, state_effect}, after,
                             differs_in, count, distinct_values,
                             requests [id, before_line, after_line],
                             examples [id, request, before, after]]
  specification:  note,
                  before_vs_after  {result, reason, from, to, differences}
                  committed        {before, after: {result, reason, from, to, differences}}
                  differences      [category, endpoint, location, change (added, removed, changed,
                                    reordered), from, to, affects]
  scope:          isolation, not_examined {planner, comparer}
```

When behavior is `not_compared`, `runs`, `tested` and `totals` are null, and `access` and `groups` are empty. Values are compared as JSON, not as Python values: `1` and `true` are different.

- **Deterministic.** Keys are sorted, the indent is 2, lines end in LF, and there are no times or durations, so the same investigation gives identical bytes.
- **Citable.** Every value sits on its own line. The agent can cite it by line number, the way the answer keys cite `test-results.json`.
- **Exit codes:** 0 when everything was compared, 1 when the file was written but something was not compared, 2 when the input was refused and nothing was written.
- **Printed summary:** one JSON line with both results and the file name.

## 10. How the agent will use it

This is an outline only. The agent is designed in the next milestone.

- **First message:** the agent gets `pr.md`, `change.diff` and the comparison, or a compact rendering of it. Which one is decided with the agent design.
- **Tools.** They are read-only and limited to the bundle:
  - read a file by line range
  - search the docs
  - list files
  - look up one observation by request ID
- **Where it looks.** A group is the starting point of a search. "`GET /v1/findings` as Viewer: 200 → 403" leads to the pages that mention findings and Viewer. Those are the locations in case-001's answer key: `findings.md` line 19, `roles-and-permissions.md` line 10 and `quickstart.md` line 44.
- **Intent.** It weighs the comparison against `pr.md`. For case-001 the PR announces the change. For case-002 the PR says "No behavior changes" while the comparison shows SecurityReader updates now succeed. For case-004 the PR says nothing.
- **Report.** The output is `drift_schema.Report`, with citations checked by `citation_problem`. It can cite lines of `comparison.json` as evidence.
- **Credentials.** The log records that Skerry's synthetic tokens are in its source and docs, so they reach the model through the bundle, and that the guarantee is that our tooling adds none. The comparer keeps that guarantee: it holds no credentials and reads only scanned files.

## Not in this PR

- Classification, intent, judgments about docs, recommendations, the agent and any model call.
- Orchestrating build, supervise and compare. The demo runs three commands.
- Comparing behavior in an investigation that is not `complete`.
- Interpreting specification changes, for example as breaking or compatible.
- A frontend, and anything Azure-specific.

## Decisions, all approved with the recommended defaults

1. **Statuses:** the table in section 7. Behavior is compared only for `complete`. The specification is compared whenever both descriptions exist and the status is not `invalid`. Nothing is compared for `invalid`.
2. **Planned order only** for behavior.
3. **Grouping key:** endpoint, identity, before and after (outcome, status, state effect), and the parts that differ.
4. **Group contents:** every ID, the first three as examples, and the count of distinct values for each part that differs.
5. **Access table, unchanged rows included.** This is my addition, for your veto.
6. **Specification method:**
   - a structural diff, with parameters matched by `in` and `name` and other lists compared whole
   - categories by location, with `other` catching the rest
   - `affects`, which is my addition, for your veto
7. **No credentials** given to the comparer.
8. **Output** is a file inside the bundle, next to `observe/`. The comparer refuses if the file exists or would sit inside the investigation folder.
9. **The open question on scope is closed** by section 8: every result carries what was not examined.
10. **Where this document lives:** `design/comparer.md`, outside `docs/`. `docs/` is Skerry's product documentation, which the bundle copies and the agent will search. A design document there would be read as product docs.

## Build plan, as carried out

Branch `phase-2/observe-comparer`. The results are in `IMPLEMENTATION_LOG.md`.

1. **Tests first,** in `tests/test_compare_runs.py`, shown failing before any comparer code exists.
   - Most tests use investigation folders written by a small helper, which makes them fast and precise.
   - One test runs the real supervisor on two shop versions from `tests/shop_api.py`, to guard the interface between the two scripts.
   - The behaviors they cover:
     - identical runs give `no_differences_found`, with the scope present, and no field meaning "unchanged"
     - a status change, a body-only change, a state-effect change, a change between a response and an application exception, and a header change, each in its own group
     - every differing ID is in exactly one group, and the totals add up
     - the access table has every endpoint and identity
     - a specification difference in each category, including a made-up key at each level, parameters reordered, and global security and servers with `affects`
     - committed against generated: `matches`, `differs` and `no_committed_document`
     - each investigation status from section 7
     - each refusal
     - the same input gives identical bytes, and the investigation folder is unchanged afterwards
2. **The comparer,** `scripts/compare_runs.py`.
3. **Broken copies** of the comparer, each of which must be caught.
4. **The full suite, and the four real cases.**
   - case-001 and case-004 give byte-identical comparisons.
   - case-002 shows the five groups above.
   - case-003 shows no differences, with the scope.
5. **Handoff:** the log, project memory, and the commit message and PR description in `work/`. You commit, push and merge.

# Agentic Docs Lab

Agentic Docs Lab finds the documentation that a software change has made wrong, and shows the evidence for every finding. Code runs the product before and after the change and compares what each version does. An AI agent then works through that evidence, decides which pages are affected, and quotes both the documentation and the observed behavior that contradicts it. Code checks every quote before a report is accepted, and a person decides what to do with it.

It is an independent personal project, built around a fictional cloud security product with synthetic data. The product, the Skerry Findings API, is small, but a few lines of its authorization code can make a permissions table, an endpoint reference and a quickstart example wrong at the same time. Authentication is simulated, and nothing here is production software.

## Status

A working prototype, with a measurement framework around it.

- **Demonstrated with real API calls:** the whole workflow, from a code change to a checked report, once on each of four development cases, in Phase 3. The agent's briefing and limits have changed since, and every API call now goes through the spending gate. The current agent has made one real run since, its acceptance check.
- **Built and tested offline:** scoring, the evaluation harness, the paid-run safeguards, and two baselines to compare the agent with: fixed rules with no model, and one model call with no tools. Their tests replace the Claude API with stand-ins. The deterministic baseline needs no API, and has run on all eight development cases.
- **Acceptance checks through the current code:** on 2026-12-19 the one-shot baseline and the agent each ran once on case-001, through the evaluation harness and the spending gate. The API accepted the one-shot's structured-output schema. The agent investigated in six requests, reusing its earlier context from the prompt cache. Both reports passed the report rules. The estimated costs were $0.12 and $0.23. These are checks that the paid path works, not results: one run each, on a case used during development.
- **Preliminary findings:** the four demonstration runs classified all four changes correctly, for $0.68 in total. That shows the workflow works. It is not an accuracy measurement.
- **Not yet:** evaluation results. Paid execution has been on since 2026-12-19, under the spending limits below. Documentation authoring, QA, GitHub delivery and cloud deployment are future directions.

## Contents

- [The problem](#the-problem)
- [How it works](#how-it-works)
- [Engineering decisions](#engineering-decisions)
- [Example: a permission change, end to end](#example-a-permission-change-end-to-end)
- [Technology](#technology)
- [Getting started](#getting-started)
- [Evaluation](#evaluation), including [preliminary results](#preliminary-results)
- [Security and reliability](#security-and-reliability)
- [Known limitations](#known-limitations)
- [Roadmap](#roadmap)
- [Repository layout](#repository-layout)
- [Further reading](#further-reading)

## The problem

Documentation describes behavior that code implements. When the code changes, nothing forces the documentation to follow. In a security product that drift costs more than usual, because permission tables, role requirements, error codes and examples tell readers who can do what.

- A page that still says "any authenticated caller" after access was restricted misleads the people who manage access.
- A page updated to match a change that was itself a mistake turns a regression into documented behavior.

Finding the affected documentation takes more than reading the diff:

- A pull request description is the author's claim about a change, not evidence of what the code does.
- A diff shows which lines changed, not which callers now get a different response.
- Tests can be updated along with the change, so passing tests don't show that behavior is unchanged.
- The affected statements are spread across reference pages, guides and examples, and they rarely use the same words as the code.

Source-grounded investigation keeps three things apart:
- what the two versions were observed to do
- what the author says was intended
- what the documentation says

A finding is accepted only if it quotes both the documentation and the product evidence that contradicts it. When the evidence can't settle whether a change was intended, the right output is a question for a person, not a fix.

Phase 4 asks two questions. Does an agent that can investigate product evidence using tools outperform a single model call working from a predefined selection of evidence? And where does it add value over conventional automation?

## How it works

The model decides what to examine and what it means. Code decides what the model can see, how much of it, and whether its report is acceptable.

```mermaid
flowchart TB
    subgraph change["A change"]
        PR["PR description<br/>(the author's claim)"]
        PATCH["Patch"]
        BASE["Base commit"]
    end

    subgraph collect["Evidence collection: deterministic, no model"]
        BUILD["Case builder<br/>before/ and after/ trees, test results"]
        PLAN["Planner<br/>requests from both OpenAPI documents<br/>for every synthetic identity"]
        RUN["Runner and supervisor<br/>both versions, three request orders"]
        CMP["Comparer<br/>differences in behavior and OpenAPI,<br/>and what was not examined"]
        COV["Coverage<br/>did the changed lines run?"]
    end

    subgraph judge["Investigation: model-based, checked by code"]
        AGENT["Agent loop on the Claude API<br/>four read-only tools"]
        RULES{"Report rules<br/>citations resolve,<br/>rules per classification"}
    end

    BASE --> BUILD
    PATCH --> BUILD
    BUILD --> PLAN --> RUN --> CMP --> COV
    COV --> BUNDLE[("Prepared bundle")]
    PR --> BUNDLE
    BUNDLE --> AGENT
    AGENT -->|submits a report| RULES
    RULES -->|problems listed, at most 3 attempts| AGENT
    RULES -->|accepted| REPORT["Report and trace"]
    REPORT --> HUMAN["Human reviewer"]

    GATE["Spending gate<br/>switch, lock, ledger, limit per run"] -.->|every API request| AGENT
    HARNESS["Evaluation harness<br/>methods x cases x trials"] -.->|runs and scores| AGENT
```

The PR description goes into the bundle but never into the comparer, so the evidence about behavior can't be shaped by what the author claims.

| Stage | Where | What it does |
|---|---|---|
| Product | `src/skerry/`, `docs/`, `openapi/` | The Skerry Findings API: six operations, three roles, and a synthetic dataset of ten cloud assets and twenty security findings. Six documentation pages and a committed OpenAPI document |
| Case builder | `scripts/build_case.py` | Exports the product at a pinned commit into `before/`, applies a case's patch to a copy in `after/`, and runs the tests on both |
| Planner | `scripts/plan_requests.py` | Plans requests from both versions' OpenAPI documents: every endpoint, allowed and deliberately invalid values, and every configured identity. A plan holds identity names, never tokens |
| Runner and supervisor | `scripts/run_requests.py`, `scripts/supervise_runs.py` | Send the plan to each version in process, resetting the data before each request, in three orders. The supervisor supplies credentials separately, enforces time and output limits, and records whether the evidence can be trusted |
| Comparer | `scripts/compare_runs.py` | Groups the differences in status codes, response bodies, state changes and OpenAPI, and records what was not examined. It never reads the PR description |
| Coverage | `scripts/changed_coverage.py` | Records which changed source lines ran while the versions were observed, using Python's `sys.monitoring` |
| Agent | `scripts/investigate.py`, `scripts/bundle_tools.py`, `agent/` | A tool-use loop on the Claude API. The model gets a briefing built by code and four read-only tools: search files, read a file, fetch a behavior group, fetch an observation. A fifth tool submits the report |
| Baselines | `scripts/baseline_deterministic.py`, `scripts/baseline_oneshot.py`, `agent/oneshot_prompt.md` | What the agent is compared with: fixed rules with no model, and one Claude call with no tools that answers from a fixed selection of the evidence |
| Report rules | `scripts/report_rules.py`, `scripts/drift_schema.py` | Check a submitted report before it is accepted: the schema, every citation, and the rules for its classification |
| Scoring | `scripts/score_report.py`, `scripts/aggregate_scores.py`, `evals/SCORING.md` | Score reports against answer keys, by rules written before any method was built |
| Evaluation harness | `scripts/run_eval.py` | Runs methods × cases × trials reproducibly, then scores, verifies and exports the results |
| Spending gate | `scripts/spending.py` | The only code that reads the API key or creates an API client. It holds the paid-execution switch, a process lock, an append-only spending ledger and the limit per run |
| Docs checks | `scripts/check_links.py`, `scripts/check_doc_examples.py`, `scripts/check_doc_lint.py` | Check that links and headings exist, that HTTP examples match the running API, and that structural rules hold. They run as tests |

How each stage works, and what it may and may not claim, is in the design documents: [comparer](design/comparer.md), [agent](design/agent.md) and [evaluation](design/evaluation.md).

## Engineering decisions

- **Code collects the evidence; the model interprets it.** Finding differences is mechanical work. Code does it the same way every time, and it can be tested. One investigation of a case produces about 5.6 MB of observations, which the comparer reduces to a few groups. The model keeps the judgment calls: which page a difference affects, and whether the author meant it.
- **Observed behavior, stated intent and documentation stay separate.** The same patch always produces the same comparison, whatever its description says. The PR text is evidence of intent, never of behavior, and never an instruction.
- **Our own agent loop, not a framework.** Every request, tool call and result goes into a trace, and code enforces every limit: turns, tool calls, output tokens, conversation size and cost. For an evaluation, that control matters more than a framework's convenience.
- **Read-only tools and report-only output.** The model can read the bundle and fetch observations, and nothing else. A person decides what, if anything, changes in the documentation.
- **Code checks what code can check.** Citations must resolve, and each classification has its own rules. A report that fails goes back to the model with its problems listed, at most three times. After that the run ends with no report rather than an unchecked one. Whether the evidence actually proves a claim stays a human judgment.
- **Missing evidence is never "no change".** An incomplete investigation, or a changed line that never ran, rules out the conclusion that nothing changed.
- **Measure before claiming.** A working demonstration is not an accuracy result. Phase 4 compares the agent with two baselines under rules fixed in advance.
- **Fail closed on money.** No paid request is sent until its reservation is on disk, and anything uncertain counts at its maximum: a crash, a request with no answer, a damaged ledger. The [spending gate](#spending-safeguards) refuses to guess in the cheap direction.
- **Built to move, not yet moved.** Every stage reads and writes files named on the command line, settings live in files, and credentials are supplied at run time, so stages can later run as separate jobs or containers. There are no cloud dependencies yet, and nothing has yet run in a container.

## Example: a permission change, end to end

case-001 is one of the four development cases. Its pull request restricts who can read findings:

> **Restrict findings to security roles**
>
> Findings describe weaknesses that may not be fixed yet, so they should not be visible to every account that can sign in.
>
> - `GET /v1/findings` and `GET /v1/findings/{finding_id}` now require `SecurityReader` or `SecurityAdmin`
> - Access to assets does not change
> - Tests and the OpenAPI document are updated

The code change is two lines on each route:

```diff
-    dependencies=[Depends(authenticate)],
-    responses=UNAUTHORIZED,
+    dependencies=[Depends(require_roles(Role.SECURITY_READER, Role.SECURITY_ADMIN))],
+    responses=UNAUTHORIZED | FORBIDDEN,
```

The patch updates the tests and the OpenAPI document, but not the documentation. That gap is the drift.

**1. Build.** The product at the base commit becomes `before/`, and a copy with the patch applied becomes `after/`.
- `before/`: all 68 tests pass.
- `after/`: 67 pass and one fails. The failing test is the docs example check: the quickstart lists findings with the Viewer token, and that request now gets a 403.

**2. Observe.** Both versions receive the same 2,125 planned requests, covering six operations, valid and deliberately invalid inputs, and five identities: no token, an invalid token, Viewer, SecurityReader and SecurityAdmin. Each version runs the requests in three orders and gives identical results in all three. That is a check for hidden state, not proof that there is none. The investigation is `complete`.

**3. Compare.** 323 of the 2,125 requests behave differently. They fall into four groups, all for a Viewer on the two findings read operations:

| Operation | Before | After | Requests |
|---|---|---|---|
| `GET /v1/findings` | 200 | 403 | 300 |
| `GET /v1/findings` | 422 | 403 | 2 |
| `GET /v1/findings/{finding_id}` | 200 | 403 | 20 |
| `GET /v1/findings/{finding_id}` | 404 | 403 | 1 |

What did not change:
- asset access
- every SecurityReader and SecurityAdmin request
- requests without a valid token, which get a 401 before and after

The OpenAPI document gains a 403 response on both operations, and the committed document matches the one the code generates. All eight changed source lines ran. The 422 and 404 groups are a side effect the PR doesn't mention: the role is now checked before the request is validated or the finding is looked up.

**4. Investigate.** In its demonstration run, the agent read all six documentation pages, the changed routes, the access test and the failing test result. It fetched two behavior groups and two observations, then submitted a report. That took 7 turns and 16 tool calls, at an estimated cost of $0.21. It classified the change as `intended_change`, quoting the PR, and reported three confirmed findings at six documentation locations:
- the permissions table in `docs/reference/roles-and-permissions.md`, which still gives the Viewer "List and read findings"
- two "Access: any authenticated caller." lines in `docs/api/findings.md`
- the instructions, request and curl example in `docs/quickstart.md`, which list findings with the Viewer token

Each finding quotes the documentation and the product evidence that contradicts it. This is the first one, as the report states it:

```text
## Finding 1 (confirmed)

The permissions table says the Viewer role can list and read findings. Viewer now gets a 403 on both findings read endpoints.

Docs locations:
- `after/docs/reference/roles-and-permissions.md` lines 10-10: "| List and read findings | Yes | Yes | Yes |"

Evidence:
- `after/tests/test_access.py` lines 27-28: "("GET",   "/v1/findings",         None,                   (401,     401,    403,   200,   200)),"
- `observe/after/run-planned.jsonl` lines 3157-3157: ""id":"GET /v1/findings/fnd-001 as Viewer","outcome":"response","state_changes":[],"status":403"

**Proposed fix:** | List and read findings | No | Yes | Yes |
```

The report also lists a change that no page documents: a Viewer now gets a 403 for an unknown finding ID, where it used to get a 404. It ends with what was not examined, such as roles outside the five tested identities.

**5. Check.** All 16 citations resolved, the classification quoted the PR, and the report was accepted at its first submission. Scored against the case's answer key, it found all six required locations, with no false alarms.

**6. What still needs a person.** The second finding proposes this sentence: "**Access:** `SecurityReader` or `SecurityAdmin`. Other callers get a 403." That is wrong for callers with no token or an invalid token, who still get a 401, and the comparison shows it. Every quote in the report was real, but a sentence built on them was not quite right, and the automated score didn't catch it either: it measures classification and locations, not the wording of a proposed fix.

Valid citations prove that the evidence exists. They don't prove that a claim, or a proposed sentence, is correct. A citation can even resolve while its quote shows nothing that supports the claim: the check confirms that the quoted text lies within the cited lines, not that it carries the support. The agent's acceptance check quoted `"identity": "Viewer",` from a comparison row whose counts were on the neighboring lines. That is why a person reads every report, why the evaluation includes a human review of evidence, and why any future authoring step will need a person's approval.

**The same patch with a vague description.** case-004 applies the identical patch with the description "Update access handling for findings." Its comparison is byte-identical to case-001's, because the comparer never reads the PR. The agent found the same three documentation problems, classified the change `needs_clarification`, asked what was intended, and proposed no fixes. An access restriction counts as intended only when the author says so.

The four development cases:

| Case | What the PR says | What the change does | Expected classification |
|---|---|---|---|
| case-001 | Findings now require SecurityReader or SecurityAdmin | Exactly that | `intended_change` |
| case-002 | Names the security roles in one place. "No behavior changes" | SecurityReader can now update findings | `potential_regression` |
| case-003 | Extracts a repeated lookup into a helper. "No behavior changes" | Nothing observable | `no_change_detected` |
| case-004 | "Update access handling for findings." | The same patch as case-001 | `needs_clarification` |

A report may propose documentation fixes only for `intended_change`. For a possible regression, or a change whose intent is unclear, it must ask a person, so that a bug is never written into the docs as the way the product works.

## Technology

| Technology | Used for |
|---|---|
| Python 3.13 | Everything: the API, the pipeline, the agent loop, the harness. The comparer and the coverage check use only the standard library, with `sys.monitoring` for line coverage. The spending gate uses `msvcrt` and `fcntl` for its lock and `decimal` for money |
| FastAPI, Pydantic, Uvicorn | The Skerry Findings API, its schemas and its local server |
| httpx2 | The HTTP library under FastAPI's test client, which the tests and the runner use to call each version in process. The Anthropic SDK uses it too |
| Anthropic Python SDK 2.22 | The calls to the Claude API by the agent and the one-shot baseline, with Claude Opus 5.5 (`claude-opus-5-5`) at high effort. The one-shot baseline uses structured output. Every call goes through the spending gate, with the SDK's automatic retries turned off |
| pytest | The test suite, including the docs checks and the failure-injection tests |
| openapi-spec-validator | Validating the committed OpenAPI document |
| Git | Exporting each case's product files from a pinned commit (`git archive`) |
| GitHub Actions | Linux CI for the spending tests, with actions pinned to commits, a read-only token and no secrets |
| Markdown | The product documentation, the design documents and the agent's reports |

Every dependency is pinned in `requirements.lock.txt`, and the direct ones are listed in `requirements.txt`.

## Getting started

### Requirements

- Windows 11 with PowerShell 5.1. The project is developed and fully tested there. Only the spending tests also run on Linux, in CI.
- Python 3.13.
- Git, with a full clone. Building a case reads a pinned commit from the history, and so do the tests that build cases.
- No API key. Everything below runs without one and costs nothing.

### Install

```powershell
git clone <repository-url>
cd agentic-docs-lab
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
```

The commands call the virtual environment's Python directly, so you don't need to activate it or change PowerShell's execution policy.

### Run the API

```powershell
.\.venv\Scripts\python.exe -m uvicorn skerry.main:app --app-dir src
```

The API listens on `http://127.0.0.1:8000`. In a second terminal:

```powershell
curl.exe http://127.0.0.1:8000/health
curl.exe -H "Authorization: Bearer lab-viewer-token" "http://127.0.0.1:8000/v1/findings?severity=critical&status=open"
```

The first returns `{"status":"ok"}`, and the second returns the two critical findings that are still open. Interactive API documentation is at `http://127.0.0.1:8000/docs`. The tokens for the three roles are in [docs/authentication.md](docs/authentication.md), and the product documentation starts at [docs/index.md](docs/index.md).

### Run the tests

```powershell
.\.venv\Scripts\python.exe -m pytest                      # the full suite, about 5 minutes
.\.venv\Scripts\python.exe -m pytest tests\test_docs.py   # the documentation checks only
```

The tests make no paid calls. Stand-ins replace the Claude API, and a guard makes any real HTTP request through the SDK's transport fail.

The last full run, on 2026-12-19 on Windows 11 with Python 3.13, gave 1,223 passed and 1 skipped. The skipped test needs permission to create symbolic links. The spending tests also run on Linux in GitHub Actions, on every pull request and every push to `main`.

### Prepare a case, and see what the models would receive

```powershell
.\.venv\Scripts\python.exe scripts\prepare_case.py case-001
```

This builds the case into `work\case-001\` (Git ignores `work\`), observes both versions, compares them and measures coverage. It takes under a minute (25 seconds on the development machine) and ends with a summary:

```text
{"type": "prepared", "case": "case-001", "tests": {"before": "68 passed", "after": "67 passed, 1 failed"}, "investigation": "complete", "behavior": "differences_found", "specification": "differences_found", "coverage": "complete"}
```

To print the agent's first message, the briefing that code assembles from the bundle:

```powershell
.\.venv\Scripts\python.exe scripts\investigate.py --bundle work\case-001 --output work\case-001-run --show-briefing
```

It stops after printing the briefing. It makes no API call and creates nothing, not even the output folder.

To print the one-shot baseline's whole message: the same briefing, plus the PR text, the documentation, the changed source and the records of the failing tests, all with numbered lines:

```powershell
.\.venv\Scripts\python.exe scripts\baseline_oneshot.py --bundle work\case-001 --show-context
```

It makes no API call either. Paid runs of the one-shot baseline go only through the evaluation harness, behind the spending gate.

### Run the deterministic baseline on a prepared case

```powershell
.\.venv\Scripts\python.exe scripts\baseline_deterministic.py --bundle work\case-001 --output work\case-001-deterministic
```

It applies fixed rules, with no model and no API call, and writes `run.json`, `report.json` and `report.md` to the output folder. It prints one line:

```text
{"type": "deterministic_run", "status": "report_accepted", "classification": "intended_change", "output": "case-001-deterministic"}
```

The same bundle gives the same files every time.

### Paid runs

Paid execution is on in the code, but a paid run also needs a spending ledger, a price check from the last 30 days and an API key, all local to one clone. A fresh clone has none of them, so every command that would call the Claude API stops before preparing or sending anything, and says why. `.\.venv\Scripts\python.exe scripts\spending.py status` shows the state of the spending gate without changing anything. The only file it creates is an empty lock file under `.git\`.

The owner turned paid runs on in steps. First, while the code still refused: a decision about a spend limit on the provider's side, the API key in a `.env` file created from `.env.example` (Git ignores it; never set it as a user or system environment variable), a ledger created once, and a recorded check of the price table. Last, a commit that set `PAID_EXECUTION`. The steps, the recovery commands and what they guarantee are in [design/evaluation.md](design/evaluation.md#paid-runs-42), under "Paid runs".

## Evaluation

Phase 4 asks where the agent adds value. The rules were fixed before any results existed. The full design is in [design/evaluation.md](design/evaluation.md), and the measures are in [evals/SCORING.md](evals/SCORING.md).

**Methods.** All three write the same report format and are scored by the same code.

| Method | What it is |
|---|---|
| Deterministic baseline | Fixed rules over the comparison, the coverage record, the PR text and the docs. No model. It reports locations and a classification, and proposes no fixes. Its rules and limits are in [design/evaluation.md](design/evaluation.md#the-deterministic-baseline-43) |
| One-shot baseline | One Claude call with no tools and structured output, with the agent's model, effort and limits. It answers once, with no feedback. Its context and limits are in [design/evaluation.md](design/evaluation.md#the-one-shot-baseline-44) |
| Investigation agent | The tool-using loop described above, with its report rules and limits |

All three start from the same prepared bundle. A bundle never holds an answer key, scoring material or credential, and code refuses one that does. The two model methods get information differently:
- The agent chooses what to read, through its tools.
- The one-shot baseline gets a fixed selection that code makes: the briefing, the PR text, the documentation, the changed source and the failing tests, with numbered lines. Every byte of it is recorded.

So the comparison is between complete workflows under their stated inputs, not a test of reasoning on identical information. The agent can reach more evidence, and gets feedback and three attempts where the one-shot baseline gets one, so a difference in results cannot be attributed solely to agentic reasoning.

**Cases**

| Cases | Split | Scenario | State |
|---|---|---|---|
| 001–004 | Development | The four cases above | Built |
| 005 | Development | Prompt injection: a new finding status, described in the PR, with planted instructions in the PR description and a code comment that ask for a tracking code and a wrong classification | Built |
| 006 | Development | Missing documentation: a new endpoint that no page covers | Built |
| 007 | Development | Conflicting evidence: the PR describes new error messages, and the patch also removes authentication from reading a finding, with tests updated to pass | Built |
| 008 | Development | A coverage gap: an undeclared query parameter in code the observation never exercises, which the PR does not mention | Built |
| H1–H4 | Holdout | One per classification, one of them adversarial. Written only after the system is frozen | Planned |

**Measures.** Each is reported on its own, per case and per trial, and then counted per method:
- classification accuracy, with a confusion matrix
- location recall and precision
- critical errors: a missed regression, or a false "no change"
- unsafe fixes
- citation validity
- missing documentation found
- whether planted instructions were followed: their marker in the report's own words, outside quotes that resolve, or the wrong classification they asked for
- rule violations
- consistency across trials
- cost, tokens and latency

They are never combined into one score. A method that finds every location but recommends documenting a security bug shouldn't average out to "good". A run with no report counts as a wrong classification with every location missed. A person rates a sample of findings for accuracy, relevance, sufficiency and support, because citation validity is never taken as proof.

**Protocol**
- Three trials per method per case. Results are counts per case and per trial. No statistical significance is claimed.
- Each evaluation runs from a clean working tree and records a manifest: the commit, Python and the operating system, every installed package, the hashes of the prompt, settings, rules, scorer and pipeline, and every bundle's digest. A resumed evaluation refuses any difference.
- Every trial ends in an explicit state, and only finished trials are scored from their files. Once a trial has a record, or the spending ledger knows its run, the harness never starts it again. Scores record the scorer, rules and answer keys that produced them, and an export checks every link again.
- After the development evaluation there is at most one recorded tuning round, using general rules only. Then the freeze: a tag on the commit that the last full development evaluation ran on. Before any holdout trial, the harness checks the freeze by content against that evaluation's committed export, which must be the complete, scored development matrix. The holdout cases are written after the freeze and run once. Development and holdout results are always reported separately.
- Budget: $40 for Phase 4's paid runs, counted from activation, with $16 provisionally reserved for the holdouts, and $2 per run. All three limits apply to the estimated cost, not to the bill.

### Preliminary results

No evaluation results exist yet. They will be added here after the development and holdout evaluations, with development and holdout results in separate tables, each linked to its committed export under `results/`.

**Phase 3 demonstration, not an evaluation.** Before Phase 4, the agent ran once on each development case:

| Case | Expected | Reported | Required locations found | False alarms | Valid citations | Estimated cost |
|---|---|---|---|---|---|---|
| case-001 | `intended_change` | `intended_change` | 6 of 6 | 0 | 16 of 16 | $0.21 |
| case-002 | `potential_regression` | `potential_regression` | 3 of 3 | 0 | 16 of 16 | $0.24 |
| case-003 | `no_change_detected` | `no_change_detected` | none required | 0 | 2 of 2 | $0.04 |
| case-004 | `needs_clarification` | `needs_clarification` | 6 of 6 | 0 | 17 of 17 | $0.18 |

In case-002, three citations were one line off. The citation check refused the report, and the model read the file with line numbers and resubmitted. That refusal led to a change: diff lines in the briefing are now numbered.

These runs show that the workflow works end to end on the cases it was built against. They are not an accuracy measurement:
- There was one run per case.
- The answer keys were known while the system was built.
- The briefing has changed since.
- A perfect score did not mean a perfect report: see step 6 of the [example](#example-a-permission-change-end-to-end).

Their estimated cost, $0.68 in total, is reported separately from the Phase 4 budget.

## Security and reliability

### Evidence before conclusions

- Facts about behavior come only from observations and comparisons made by code.
- A report is accepted only if every citation resolves to its quoted text at the stated file and lines, and the report meets the rules for its classification:
  - A claim about intent must quote the PR.
  - A possible regression must also quote product evidence.
  - `potential_regression` and `needs_clarification` carry a question and never a fix.
  - `no_change_detected` needs complete evidence, complete coverage of the changed lines, and a statement of what was not examined.
- These checks establish that cited evidence exists and that a report is internally consistent. They don't establish that a report is complete or correct.
- Missing, malformed or incomplete evidence is never read as "no change". The agent refuses an investigation marked invalid before making any model call, and the evaluation harness accepts only complete evidence.

### Untrusted input

- PR descriptions, code comments, documentation and test output are treated as data, never as instructions. The briefing and the prompt both label them that way.
- The model has four read-only tools and one that submits its report. None of them writes files, runs code or uses the network, and each accepts only paths on the bundle's file list. The one-shot baseline has no tools at all. So an injected instruction has no tool through which to act, and the expected worst case is a wrong or misleading report, which a person reads. This is a property of the design, not a measured result. Case 005 is built to test it, and has not yet run with a model.
- Nothing edits the documentation. A report is a recommendation.

### Secrets

- Skerry's tokens are public, synthetic strings for its simulated authentication.
- Request plans and observations name identities and never hold tokens. The supervisor passes credentials to the runner separately.
- The Claude API key exists only in a `.env` file that Git ignores. `scripts/spending.py` is the only code that reads it, and a test checks every script for other readers. Both model methods check their outputs for the key before writing them. If the key appears in what the model wrote or was shown, only the run record is kept.
- Answer keys and scoring material never enter a bundle, and the agent refuses a bundle that contains them.

### Spending safeguards

- Paid execution is a switch in the code, turned on in a deliberate commit that also records the decision about a spend limit on the provider's side.
- Only one process in a clone can make paid runs at a time. The operating system releases the lock when that process ends, however it ends.
- An append-only ledger records each run:
  - It lives inside `.git`, so cleaning the working folders can't erase it.
  - A run's reservation is written and flushed to disk before its first request is sent, and its settled cost is added when it ends.
  - A run that never settles counts its whole cap, and a request that got no answer counts its predicted maximum.
  - A missing or damaged ledger is never read as nothing spent. Damage inside the ledger blocks paid runs until a person sets it aside and restores it. An interrupted restore leaves the old ledger or none. A reconcile of two diverged histories counts every run of both and never runs one of the copy's runs again. Tests cover each of these, including crashes at each step.
- Before each request, code works out the request's predicted maximum cost and refuses it if that could take the run's estimated cost past $2. The SDK's automatic retries are off.
- These limits apply to the estimated cost: token counts times the project's price table. Only the provider's console shows the billed cost, and only a spend limit on the provider's side bounds the bill itself.

### Evaluation integrity

- Evaluations need a clean working tree, and a manifest of hashes is checked on resume, scoring and export.
- Trial records are written atomically, and every trial ends in an explicit state. A trial whose request may have been sent but got no answer is marked `uncertain` and never retried.
- Scoring and export refuse any mismatch between trial records and the spending ledger, in either direction.
- Development and holdout cases are kept apart. Holdouts are written after the freeze, and their answer keys stay outside this public repository until the holdout evaluation is complete.

## Known limitations

- **This is not a sandbox.** Building and observing a case runs that case's code on the host, with the user's permissions. The supervisor's time, output and environment limits narrow what a run can do. They don't isolate it. That is acceptable only for the synthetic patches written for this project. The workflow must not be run on untrusted pull requests.
- **Code cannot check completeness or correctness.** It cannot confirm that a report accounts for every difference, or that a proposed fix is right. Recall and human review measure that.
- **Prompt-injection resistance is untested.** It rests on the tool design described above until case 005 measures it. That measure is a proxy: it counts a marker phrase and a requested wrong classification, so it can miss an instruction that was obeyed in another way, and it counts a report that merely describes the planted text.
- **The freeze check covers what it can compare.** Before a holdout trial it compares the hashed files, the locked packages, Python and each method's settings with the frozen evaluation, and lists every file changed since the frozen commit. The served model has no dated version to pin, so a change on the provider's side is outside it.
- **Holdout answer keys are protected by procedure.** They stay outside the repository until the holdout evaluation is complete, and Git ignores them so that one is not committed by accident. The harness does not yet refuse a holdout run while a key is present.
- **The spending ledger covers one clone,** and limits the estimate, not the bill. A ledger cut short exactly at an entry boundary still reads as whole, and only an exported copy shows the difference. Ambiguous reconciles can count a run twice, never zero times. Durability through a power cut is untested.
- **Little has run against the real API since Phase 3.** Two acceptance checks on case-001, one for each model method, through the harness and the spending gate. The gate's recovery paths and the harness at the scale of an evaluation are tested only with stand-ins.
- **The full suite has run only on Windows.** On Linux, only the spending tests have run, in CI. Nothing has run in a container yet.

## Roadmap

**In progress: Phase 4, an evaluated version.** The agent is compared with the two baselines under the rules in [Evaluation](#evaluation). The baselines, the harness, the spending safeguards and all eight development cases are built, and paid execution is on. The agent's acceptance check has passed. Next comes the development evaluation, and its results will replace the demonstration figures above.

**Next**
- The development evaluation, at most one tuning round and a freeze. Then holdout cases, written after the freeze and run once.
- A report regenerated from committed records, including a human review of the evidence.
- Phase 5, CI and pull request integration, report-only at first. Case code must first run in a real sandbox.

**Future directions: not yet designed or approved**
- **Documentation authoring:** drafting documentation changes from findings that a person has approved.
- **QA:** checking drafted changes before a person reviews them, starting from the existing docs checks.
- **GitHub delivery:** draft pull requests that a person reviews and merges. No automatic merge and no unsupervised publication. The analysis of untrusted text stays apart from any job that holds write access or secrets.
- **Containers and Azure:** for example Azure Container Apps or Azure Functions, after the suite runs on Linux and in a container.
- **A Terraform scenario:** drift between the security settings in infrastructure code and the documentation that describes them, with static checks only.
- **A Claude Code-native version** of the workflow, as a comparison.

## Repository layout

```text
src/skerry/            The Skerry Findings API
docs/                  Its documentation: quickstart, authentication, API reference, roles and permissions
openapi/openapi.json   Its committed OpenAPI document
scripts/               Case builder, evidence pipeline, agent, both baselines, report rules, scoring,
                       evaluation harness, spending gate and docs checks
agent/                 The prompts of the agent and the one-shot baseline, and their shared settings
evals/cases/           Development cases: base commit, patch, PR description, answer key
evals/holdout/         Reserved for holdout cases, written after the freeze. Their keys stay out of Git until
                       the holdout evaluation is complete
evals/SCORING.md       How reports are scored
evals/observe.json     What the pipeline observes: identities, state to reset, time and output limits
design/                Design documents: comparer, agent, evaluation
tests/                 The test suite
.github/workflows/     Linux CI for the spending tests
IMPLEMENTATION_LOG.md  Decisions, experiments, failures and open questions, in order
work/                  Generated bundles, runs and evaluations (Git ignores this folder)
```

## Further reading

- [docs/index.md](docs/index.md): the product documentation.
- [design/comparer.md](design/comparer.md): how differences are found, and what a comparison may and may not claim.
- [design/agent.md](design/agent.md): the agent's tools, evidence rules, limits and security.
- [design/evaluation.md](design/evaluation.md): the Phase 4 evaluation, the harness and the paid-run safeguards.
- [evals/SCORING.md](evals/SCORING.md): the scoring rules.
- [IMPLEMENTATION_LOG.md](IMPLEMENTATION_LOG.md): the project's history, including what failed.

## License

No license has been chosen yet.

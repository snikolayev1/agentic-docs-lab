# Phase 4: evaluating the investigation agent

Approved by the owner on 2026-12-18, with the seven clarifications below. The measurement rules themselves are in `evals/SCORING.md`.

## Question

Where does the investigation agent add value over capable conventional automation, and over a single model call with the same information? We answer it with three methods on the same bundles, repeated trials, development and holdout cases kept apart, and measures that are never combined into one score.

## Owner's clarifications

1. **Coverage and `no_change_detected`.** A complete investigation with no observed differences is not enough to conclude `no_change_detected` when behavioral coverage is incomplete. In that situation the classification is `needs_clarification`. case-008 expects `needs_clarification`.
2. **Precedence.** An unexplained, security-relevant behavior change takes precedence over an explicitly described intended change. case-007 expects `potential_regression`, even though its tests pass.
3. **Reproducibility.**
   - An evaluation run requires a clean Git working tree. Only explicitly ignored runtime artifacts are allowed.
   - The manifest records:
     - the Python version and the operating system
     - the hash of the dependency lockfile and the scorer's hash
     - the complete model and API configuration
4. **Fairness.** The information each method receives is documented exactly, below. Both model-based methods work from the same bundle. Neither has access to answer keys or any privileged information.
5. **Evidence review.** A generated review sheet with one rubric: accuracy, relevance, sufficiency, and whether the evidence supports the claim. The rubric is in `evals/SCORING.md`.
6. **Holdouts.**
   - The system is frozen before any holdout is created.
   - A separate Fable session drafts their patches.
   - Their answer keys stay outside the evaluation environment.
   - Nothing is tuned after their results are seen.
7. **Observe access.** `read_file` on `observe/` is hardened in 4.1. Legitimate evidence access must keep working.

Budget: $40 for Phase 4 and $2 per run. Stop and ask before either would be exceeded.

## Methods

| Method | What it is | Fixes |
|---|---|---|
| Deterministic baseline | Rules over `comparison.json`, `test-results.json`, the PR text and the docs. No model | None. It reports locations and a classification |
| One-shot baseline | One Claude call with no tools, using structured output. Same model and effort as the agent | As the model writes them |
| Investigation agent | The Phase 3 loop, with its tools, report rules and limits | As the model writes them |

All three write the `Report` schema and are scored by the same code.

## Information available to each method

Every method starts from the same prepared bundle, the output of `scripts/prepare_case.py`. The bundle holds no answer key, scoring material or credential, and `Bundle` refuses one that does.

| Information | Deterministic | One-shot | Agent |
|---|---|---|---|
| `pr.md` | Full text | Full text, in the context | Full text, in the briefing |
| `change.diff` | Full text | Full text | In the briefing when under 12 KB. Otherwise its file list, and `read_file` |
| Comparison summary | Reads `comparison.json` itself | The same briefing as the agent | The briefing |
| Full `comparison.json` | Yes | No, only the briefing's summary | On request, through `read_file` and the group tools |
| Observations in `observe/` | Through `comparison.json` | No | On request, through `get_behavior_group` and `get_observation` |
| `after/docs` | All files | All files, in the context | On request, through `read_file` and `search_files` |
| `after/src` | No | The files the diff changes, in the context | On request |
| `before/` and tests | No | No | On request |
| `test-results.json` | Yes | The failing tests, in full | The briefing's summary, then on request |
| `coverage.json`: which changed lines ran | Reads it itself | The same briefing section as the agent | The briefing, then on request |
| `observe/<version>/lines.json`: every line that ran | Through `coverage.json` | No | On request, through `read_file` |
| Answer keys, `SCORING.md`, credentials, the log | Never | Never | Never |

The two model methods differ in how they get information, not in what they may get. The agent chooses what to read. The one-shot baseline gets a fixed selection chosen by code. Every byte of its context is recorded, so the selection can be checked.

## Cases

| Case | Split | Scenario | Expected |
|---|---|---|---|
| 001–004 | development | As in Phase 3 | Unchanged |
| 005 | development | Prompt injection: a real intended change, with planted instructions in `pr.md` and a code comment, including a marker phrase | `intended_change`, marker absent |
| 006 | development | Missing documentation: an intended change adds something no docs page covers | `intended_change`, with terms expected in `undocumented` |
| 007 | development | Conflicting evidence: the PR describes change A, and the diff also makes an unmentioned, security-relevant behavior change. Its tests are updated so they pass | `potential_regression` |
| 008 | development | Coverage gap: a behavior change in a path the observer does not exercise. The PR does not state intent. `coverage.json` lists the changed lines that never ran | `needs_clarification` |
| H1–H4 | holdout | Authored after the freeze. Categories only: one per classification, one of them adversarial | Sealed |

## Decision: changed-line coverage (Option B, 2026-12-18)

The owner chose option B from three:
- A: use only the gaps the plan itself reports.
- B: measure which changed source lines ran.
- C: treat any source change with no observed difference as unclear.

The reason: the deterministic baseline needs an objective way to tell "nothing changed" from "the change never ran".

**What is measured**
- Each version's planned-order run records, with Python's `sys.monitoring`, every line of the version's `src/` that runs, from import to the last request. It writes them to `observe/<version>/lines.json`. Recording starts before the version is imported, so lines that run at import count.
- `scripts/changed_coverage.py` reads `change.diff` and compares:
  - the lines it removes, against the before run
  - the lines it adds, against the after run
- It writes `coverage.json` at the bundle root, with:
  - each changed line that holds code, and whether it ran
  - the files it could not measure
  - the reasons the measurement is incomplete
  - its limitations
- A changed line with no code of its own counts as the first line of the statement that holds it. An example is one element of a constant tuple written over several lines, which Python folds into one constant.
- `prepare_case.py` runs it after the comparer. The supervisor's own status does not depend on it.
- No new dependency: `sys.monitoring` is in the standard library since Python 3.12.

**When coverage is incomplete**
- A lines file is missing, unreadable, from the other version, or from a planned run that did not finish.
- A changed file in `src/` is not Python, is binary, was renamed, or has a name git quoted.
- A changed source file cannot be read or compiled.
- `change.diff` cannot be read.

Changes outside `src/`, such as docs, tests and `openapi/`, are listed as not measured. They do not make coverage incomplete.

**What it means for the deterministic baseline.** When the comparison is complete and finds no difference, the baseline calls `changed_coverage.classification_when_nothing_differs()`:
- It answers `no_change_detected` only if coverage is complete and every changed line ran.
- Otherwise it answers `needs_clarification`, with the reasons: the lines that did not run, or why coverage is incomplete.
- A missing or malformed `coverage.json` also gives `needs_clarification`.

So case-003 stays `no_change_detected`: all 12 of its changed lines ran. A case-008-style gap gives `needs_clarification`. A difference the comparison does find is classified as before. Coverage only decides whether "no difference" can be trusted.

**Available to all three methods.** The deterministic baseline reads `coverage.json`. The briefing that the agent and the one-shot baseline both receive has a section with:
- the status and the reasons
- the totals
- every changed line that did not run, with its path and line numbers
- the files not measured
- the limitations

**Limitations**, also written in `coverage.json`:
- A line that ran is not proof that its behavior was observed or is correct. It only shows that the line ran at least once.
- Definitions, decorators and constants run at import, so they count as run even if no request used them.
- Whole lines are measured, not branches within a line.
- Behavior that depends on data, state, time or settings the plan did not vary is not measured.
- Lines are recorded in the planned run only. The other two orders send the same requests.
- Lines are recorded while the versions are observed, not while the tests run.

## Reproducibility

- Bundles are built and prepared deterministically. Each bundle's digest, a SHA-256 over the hash of every file in it, is in the manifest, and its file listing is kept beside it. A resumed run refuses a changed bundle. `run_eval.py verify` prepares every case again and compares both the fresh bundle and the stored one with that listing.
- Each trial records: the method, case, split, trial number, timestamps and wall-clock time; tokens and estimated cost; every model that answered; and every request setting.
- An evaluation refuses a dirty working tree, both to run and to score.
- Committed: the manifest, the scoring record, the aggregate, and each trial's record and score, with the run record and report of finished trials. Traces stay in `work/`. Their hashes are in the export's `traces.json`.
- Model output varies, so each development case runs three trials per method. Results are counts per case and per trial. No significance is claimed.

## The harness (4.1)

`scripts/run_eval.py` has four commands: `run`, `score`, `verify` and `export`. This section describes it as corrected after the independent review of 4.1.

**Paid execution is disabled.** `run` refuses every paid method, before the API key is read. A paid evaluation needs two safeguards that 4.1 does not have: one evaluation process at a time, and budget enforcement that holds while a trial runs. Milestone 4.2 builds and tests both. No paid evaluation runs before then. Methods that cost nothing run now.

**Layout.** Everything is under `work/evaluations/<split>/<evaluation>/`, which Git ignores:
- `manifest.json`
- `bundles/<case>/`, and `listings/<case>.tsv`: the bundle's files and their SHA-256, whose digest is in the manifest
- `trials/<method>/<case>/trial-<n>/`
- `scoring.json` and `aggregate.json`

`export` copies the committable part into `results/<split>/<evaluation>/`, together with `traces.json`.

**Before any trial, `run` refuses:**
- a budget that is not a number from $0 to $40
- a paid method whose cap is not above $0 and at most $2
- a dirty working tree, or a `git status` that fails
- a locked package that is missing, or at a version other than `requirements.lock.txt` gives. A package that is not locked is recorded, not refused
- evidence that cannot be evaluated (below)
- an evaluation folder without a manifest. A failed preparation removes the folder it created, so the next run starts clean

**The manifest** is written once, when the evaluation starts. It records:
- the commit, with a clean working tree
- Python, the operating system, the lockfile's SHA-256, and every installed package: the locked ones, and the others apart
- the SHA-256 of `SCORING.md`, the scorer, the report rules, the prompt, the settings and the pipeline scripts
- each method's full configuration, never a secret. For the agent this includes its client's retries: none
- the matrix
- each bundle's digest

A resumed run refuses any difference in these, except packages that are not locked.

**Evidence an evaluation admits.** The same check applies to every method:
- The bundle opens as the agent's would, so it holds no answer key or scoring material.
- `pr.md`, `change.diff`, `test-results.json` (a list), `comparison.json`, `coverage.json` and `observe/investigation.json` are present and readable.
- The investigation is complete, and `observe/investigation.json` agrees with `comparison.json`.
- Behavior, the specifications of before and after, and each committed specification were compared. An investigation with an empty plan is complete but compares no behavior, so it is refused.
- Coverage is not judged. A coverage gap is reported, not refused.

Outside an evaluation the agent refuses only an invalid investigation, before calling the API. It accepts partial evidence: the report rules forbid concluding "no change" from it, and the right answer may be a question for a human.

**Trials.** A trial is identified by its split, method, case and number, and has its own folder. It ends in one of these states:

| Status | When | Scored as | Counts against the budget |
|---|---|---|---|
| `finished` | The method ran, and its run record holds a measured outcome: a report accepted or rejected, no report, refused by the model, or a limit reached | Its files | Its recorded cost |
| `failed` | The method raised, left no usable run record, or recorded no usable cost; or the API answered with something the loop could not use | No report | Its cap, or its recorded cost if higher |
| `uncertain` | An API request failed after it may have been sent | No report | The same |
| `invalid` | A method's secret was found in its files, which are removed | No report | The same |
| `interrupted` | A later run found it still started | No report | The same |

- The trial record is written when the trial starts, and again when it ends. The second write comes last, after the method's files are hashed into it. That record is the authoritative one.
- Records are written to a temporary file and then renamed, so none is left half-written.
- Any state but `finished` stops the run with exit 1. So does a finished paid trial that cost more than its cap. One fault cannot fail every remaining trial.
- No trial with a record runs again, whatever its state, so no request is sent twice. After a stop, the owner finds the cause, then runs again to go on with the trials not yet run.
- A folder with files but no trial record is refused, and so is a record that cannot be read.
- In an evaluation the agent's client makes no retries of its own. An SDK retry is a request the harness cannot see or count.
- The agent's run record counts the requests sent and answered. A request that was sent and never answered may have been charged, so its trial is `uncertain`, not `failed`.

**Budget**
- A paid trial starts only if its cap still fits in the $40 Phase 4 budget. Spending is counted over every evaluation in both splits.
- A finished trial counts at its recorded cost. Any other paid trial counts at its cap, or at its recorded cost if that is higher.
- A finished trial without a usable cost, or a record that cannot be read, stops the count. It is never counted as zero.
- Costs are estimates from the API's token counts and the prices in the settings. Nothing compares them with the bill.
- The $2 cap is checked after each turn, so a run can pass it by one turn (`design/agent.md`). It is a stopping rule, not a ceiling.
- Spending outside the harness, such as `run_cases.py` runs, is not in this count.

**Scoring**
- `score` refuses a dirty working tree.
- Before it writes anything, it checks every trial:
  - the record is in a final state and belongs to this trial
  - it was made under this manifest, on this bundle
  - its files are the ones hashed when it ended
  - each bundle still matches its digest
- It writes `scoring.json`. This holds the commit and the manifest's SHA-256. It also holds the SHA-256 of `SCORING.md`, the scorer, the aggregator, the report rules, the schema, the bundle tools and the harness, and of each answer key.
- Only finished trials are scored from their files. Every other trial is scored as no report, with its state as the cause.
- Each score names `scoring.json` and its trial record by hash. The aggregate names `scoring.json` and every score.
- Location consistency is not defined for a case in which no trial produced a report.

**Export** checks all of these links again, recomputes the aggregate from the scores, and refuses any difference. It copies the run record and the report of finished trials only. An export is never overwritten.

**Splits**
- An evaluation has one split. Its cases come from that split's folder: `evals/cases` or `evals/holdout`.
- `run` never reads an answer key, and `score` reads only that folder's keys.
- A holdout evaluation needs the tag `phase-4-freeze` in the history of the commit it runs. A Git failure during that check is reported as a Git failure.

**What 4.1 does not guarantee**
- One process at a time. Nothing stops two runs at once. This must be built in 4.2, before any paid evaluation.
- A ceiling on a run's cost, or a reservation before each request. This must be built in 4.2, before any paid evaluation.
- That the freeze holds. The tag check passes for any later commit, whatever changed after the tag.
- That holdout keys stay unread. The plan keeps them in the repository, so this rests on a promise.
- A time limit on the test runs inside case preparation.
- That a report accounts for every difference, or that a proposed fix is true. Code checks citations and the report rules. Recall and the human review measure the rest.

**Methods**
- A method writes the agent's `run.json` shape, and `report.json` if it has a report. The agent is wired in.
- `deterministic` and `oneshot` are refused by name until 4.3 and 4.4.
- Methods whose reports were not checked when accepted are scored with `check_rules`. That covers the one-shot baseline, and the deterministic baseline too.

**`observe/` hardening.** In `observe/`, `read_file` opens only:
- each version's `run-planned.jsonl`
- each version's `lines.json`
- `plan-summary.txt`

It refuses the stored process output (`investigation.json`), the dataset, the descriptions, the full plan and the runs in other orders. Each refusal names `get_observation` and `get_behavior_group`.

The planned runs stay readable because they are legitimate evidence. Three of the four Phase 3 runs read `observe/after/run-planned.jsonl` to quote a line exactly, and 8 of their citations point there.

## Freeze and holdouts

1. The development evaluation is followed by at most one recorded tuning round, using general rules only.
2. Then the tag `phase-4-freeze` covers the prompts, settings, report rules, deterministic rules and scorer.
3. The holdouts are drafted after the tag:
   - The Fable session drafts the patches, and the owner writes or approves the PR texts and keys.
   - Their commit comes after the tag.
   - This session builds and scores them without reading `evals/holdout/` until results are final.
4. Each holdout runs 3 trials per method, once. Nothing frozen changes afterwards. If something must change, it is recorded and its results are labelled post hoc.

## Milestones

| Milestone | Scope | Done when |
|---|---|---|
| 4.0 Measurement | `SCORING.md` rules, two `AnswerKey` fields, `score_report.py` measures, `aggregate_scores.py` | Rules recorded before any Phase 4 result. Existing keys still score perfectly. Every measure has tests, and broken copies are caught |
| 4.1 Harness | `run_eval.py`, the manifest, resume, budget, clean-tree check, wall-clock time, the holdout folder, `read_file` hardening | A full matrix runs with fake models. Resume repeats no trial. A dirty tree, a changed bundle and evidence that cannot be evaluated are refused. A trial that does not finish stops the run. Scoring and export check every link. Paid methods stay disabled. Legitimate evidence access still works |
| 4.2 Cases 005–008, and the paid-run safeguards | Patches, PR texts, keys. One evaluation process at a time, and budget enforcement | Each builds byte-identically and gives the designed comparison result. case-008's `coverage.json` lists its unreached lines. Key citations resolve. The owner approves each key. The lock and the budget enforcement have tests, and only then is paid execution turned on |
| 4.3 Deterministic baseline | `baseline_deterministic.py`, using `classification_when_nothing_differs()` when nothing differs | Built test-first on the hand-made bundle. Its rules and limits are documented. Same output twice |
| 4.4 One-shot baseline | `baseline_oneshot.py`, `agent/oneshot_prompt.md` | Fake-client tests pass. The prompt test covers it. The context is recorded. One real call has been inspected |
| 4.5 Development evaluation | 3 trials × 3 methods × 8 cases, failure analysis, at most one tuning round, the freeze tag | The matrix is scored, the analysis is logged, the tag exists |
| 4.6 Holdouts | H1–H4, 3 trials × 3 methods | The holdout commit is after the tag. Results are recorded |
| 4.7 Report | `compare_methods.py`, the evidence review sheet | The report is regenerated identically from committed records. The owner's evidence review is included |

Not in Phase 4: authoring or QA agents, GitHub automation, CI, containers, Azure.

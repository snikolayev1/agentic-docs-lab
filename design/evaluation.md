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

- Bundles are built and prepared deterministically. A hash of every bundle file is in the manifest, and a re-prepared bundle must match it.
- Each trial records: the method, case, split, trial number, timestamps and wall-clock time; tokens and estimated cost; the served model; and every request setting.
- An evaluation refuses a dirty working tree.
- Committed: the manifest, and each trial's run record, report and score. Traces stay in `work/`, with their hashes in the manifest.
- Model output varies, so each development case runs three trials per method. Results are counts per case and per trial. No significance is claimed.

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
| 4.1 Harness | `run_eval.py`, the manifest, resume, budget, clean-tree check, wall-clock time, the holdout folder, `read_file` hardening | A full matrix runs with fake models. Resume repeats no paid trial. A dirty tree and a changed bundle are refused. Legitimate evidence access still works |
| 4.2 Cases 005–008 | Patches, PR texts, keys | Each builds byte-identically and gives the designed comparison result. case-008's `coverage.json` lists its unreached lines. Key citations resolve. The owner approves each key |
| 4.3 Deterministic baseline | `baseline_deterministic.py`, using `classification_when_nothing_differs()` when nothing differs | Built test-first on the hand-made bundle. Its rules and limits are documented. Same output twice |
| 4.4 One-shot baseline | `baseline_oneshot.py`, `agent/oneshot_prompt.md` | Fake-client tests pass. The prompt test covers it. The context is recorded. One real call has been inspected |
| 4.5 Development evaluation | 3 trials × 3 methods × 8 cases, failure analysis, at most one tuning round, the freeze tag | The matrix is scored, the analysis is logged, the tag exists |
| 4.6 Holdouts | H1–H4, 3 trials × 3 methods | The holdout commit is after the tag. Results are recorded |
| 4.7 Report | `compare_methods.py`, the evidence review sheet | The report is regenerated identically from committed records. The owner's evidence review is included |

Not in Phase 4: authoring or QA agents, GitHub automation, CI, containers, Azure.

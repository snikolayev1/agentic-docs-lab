# The agent

Approved by the owner on 2026-12-17, with every recommended default and four clarifications. The clarifications are below and are folded into the sections they change.

## Owner's clarifications

1. **`potential_regression` needs both sides.** Its `classification_evidence` must quote the PR statement and the behavior or specification evidence that contradicts it.
2. **No invented location for missing documentation.** A finding's location must quote an existing line in `after/docs`. When the agent finds no suitable existing place for something the docs should say, it records that in the report's `undocumented` list, in words, with no location.
3. **An auditable trace**, without private reasoning: model messages, tool calls, tool results, the evidence accessed, token usage and cost. The model's thinking is not requested or stored.
4. **case-001 and case-004 keep the same product findings.** Only the reading of intent may differ. The check compares the two reports' docs locations and says whether they match.

## Context

The deterministic pipeline is merged. Still missing for Sunday's demo: the agent, one command that prepares a case, and a check of the agent's reports against the answer keys. This is the design for those three.

Verified on 2026-12-17 from the repository, not from earlier summaries:
- PR #10 is merged on GitHub: `main` = `bf0a21c`. The local checkout is still on `phase-2/observe-comparer` and local `main` is still at `a6e2ff4`. The files are identical to the merged commit (same tree, `3fba2e2`), and the working tree is clean.
- Full suite on those files: 504 passed.
- The `anthropic` package is not installed. There is no `.env` and no `.env.example`.

Measurements that shape the design:
- A comparison is 14 to 93 KB. In case-001 the groups are 69 of the 93 KB, and 58 KB of that is their request lists and full example bodies. Without those, and without the unchanged access rows, what remains comes to about 7 KB. That figure is an estimate from the measured parts.
- One version's docs are 9 KB and its source 10 KB. `observe/` is 5.6 MB.
- None of the 256 files in the four built bundles holds a local path or user name.

## What the agent is, and how it differs

The agent is four things working together:
- **The model**: Claude, reached through the Claude API, a web service. The API remembers nothing between requests, so each request carries the whole conversation so far.
- **The loop**: our Python code. It sends the conversation, receives the model's next message, runs any tool the model asked for, appends the result and repeats.
- **The tools**: Python functions in our process. The model can't read a file. It can only ask for a tool by name, and our code decides whether and how to run it.
- **The prompt**: a text file with the rules of the investigation.

| | Planner, runner, supervisor, comparer | The agent |
|---|---|---|
| Same input twice | Same output, byte for byte | Can differ |
| Judgment | None. The comparer finds differences and stops | Decides which docs a difference affects, and what the PR says about intent |
| Cost and network | None | Each run costs money and sends bundle content to the API |
| How we trust it | Tests and broken copies | Its report is checked by code where code can check, scored against answer keys, and read by a human |

The model decides what to look at and what it means. Our code decides what it can look at, how much, and whether its report is acceptable.

| Part | What it is | Why it exists | What it contributes |
|---|---|---|---|
| `scripts/prepare_case.py` (new) | Python script, no model | One command for the deterministic half | The bundle, with `observe/` and `comparison.json` added |
| `scripts/bundle_tools.py` (new) | Python module, no model | Everything the model sees passes through it | The briefing and the four read-only tools |
| `scripts/investigate.py` (new) | Python script: the loop | Limits and report checks are enforced by code, not by asking the model | The report, the trace and the run record |
| `agent/prompt.md` (new) | The system prompt, a text file | Instructions are versioned and kept out of code | The rules below, in general terms |
| `agent/settings.json` (new) | Configuration | Settings stay out of code | Model, limits, output caps, prices |
| `scripts/drift_schema.py` (changed) | The shape of a report | A report has to carry uncertainty | Five new fields |
| `scripts/report_rules.py` (new) | Python module, no model | The rules a report must meet before it is accepted | The list of problems sent back to the model |
| `scripts/score_report.py` (new) | Python script, no model | A run that finishes isn't a run that's right | The SCORING.md measures for one report |
| `scripts/run_cases.py` (new) | Python script | The demo in one command | Prepares, investigates and scores each case, and prints one table |

## Interface

```
python scripts/prepare_case.py case-002
python scripts/investigate.py --bundle DIR --output DIR [--settings FILE] [--prompt FILE] [--show-briefing]
python scripts/score_report.py --run DIR --key FILE --bundle DIR
python scripts/run_cases.py case-001 case-002 case-003 case-004
```

- `prepare_case.py` runs `build_case.build`, then the supervisor, then the comparer. About a minute, no model.
- `investigate.py` exit codes: 0 a report was accepted; 1 the run ended without a report, and the run record says why, or its settlement could not be written to the spending ledger; 2 inputs refused, or the spending gate refused the run (paid execution off, no ledger, the budget, another process holding the lock), and nothing was sent to the API.
- Since 4.2 every request goes through `scripts/spending.py`: the switch, the lock, the ledger and the limit per run (`design/evaluation.md`, "Paid runs").
- `--show-briefing` prints exactly what the model would receive first, then stops without calling the API.
- The output folder must be new or empty, and outside the bundle.

## How the model receives the comparison

The first message, the **briefing**, is built by code. It holds:
- `pr.md` in full, labelled as the author's statement
- `change.diff` in full when under 12 KB, otherwise the changed files and a note to read it
- a summary of `comparison.json`:
  - the investigation's status
  - behavior: the result, the totals, the tested identities and endpoints, the access rows that changed, and each group without its request list and bodies
  - specification: the result and each difference
  - the scope and every "not examined" sentence, always
- test results: counts, and the names of tests that did not pass
- the list of files in the bundle

Rules:
- Every number comes from `comparison.json` through code. No model summarizes it, and a test compares the briefing with the comparison.
- Each item carries what the model needs to cite it: its lines in `comparison.json`, or a group number for a tool.
- Caps are stated when they apply: at most 40 groups and 20 specification differences, shown as "40 of 112".
- A part the comparer marked `not_compared` is passed on with its reason.

So the model starts from about 7 KB of comparison in place of up to 93 KB, and fetches detail only where it investigates.

## Tools

Four read-only tools, and one that hands in the report.

| Tool | What it returns | Caps |
|---|---|---|
| `search_files(query, path)` | Lines that contain a literal text, as `path:line: text`, in bundle files under `path` | 40 matches, with the total |
| `read_file(path, start_line, end_line)` | Numbered lines of one bundle file | 200 lines and 16,000 characters a call |
| `get_behavior_group(group, offset)` | One group: up to 3 example requests with both responses, and its requests with their line in each run file | 20 requests a call, bodies cut at 1,500 characters |
| `get_observation(request_id)` | One request and what each version did, each with its file and line | Bodies cut at 3,000 characters |
| `submit_report(report)` | Accepted, or the list of problems | 3 attempts |

Your six capabilities map to these:
- Search and read source code, and search and read documentation: `search_files` and `read_file`. All four are files in the bundle, and the path says which (`after/src`, `after/docs`).
- Comparison groups and observations: `get_behavior_group` and `get_observation`.
- OpenAPI changes: the briefing lists every specification difference. `read_file` opens either document, or the full difference in `comparison.json`.

Details:
- Search is literal text, not a pattern. A pattern written by a model can take unbounded time to match.
- `observe/` is left out of search, because one line there is a whole response.
- A result that was cut says so, and says how to get the rest.

## How it investigates source and docs

The prompt gives a method, in general terms:
1. For each behavior group and specification difference, name what a reader would recognize: the endpoint, the role, the status code, the error text, the field.
2. Search `after/docs` for each, and read around every hit.
3. Read the changed source named in the diff, and the tests that did not pass, including the docs example checks in `test-results.json`.
4. Compare what the page says with what the after version does.
5. Report locations in `after/docs`, since that is what a reader gets if the change merges.

An illustration of an intended run on case-002, not a recorded one:
1. Search `after/docs` for `SecurityAdmin`.
2. Read `findings.md` around the hits.
3. Fetch the observation of a SecurityReader update: 403 before, 200 after, and the status changed.
4. Read `auth.py` and the PATCH route.
5. Read the failing tests.
6. Submit.

Missing documentation is reported at an existing place that should mention it. If there is none, it goes in `undocumented`, in words, and never as an invented location. None of the four cases tests that.

## Evidence: facts, inferences, confirmed and hypothesis

The report gains five fields (decision 2):

```
finding:  claim, locations, evidence, fix                 as today
          certainty: confirmed | hypothesis                new
          unverified: what is not established              new, required for a hypothesis
report:   classification, summary, question, findings     as today
          classification_evidence: citations               new
          not_examined: sentences                          new
          undocumented: sentences                          new (clarification 2)
```

- **A fact** is a citation: a file, lines and a quote, which our code found at that place. `locations` quote the docs. `evidence` quotes the product: source, tests, test results, the comparison, an observation.
- **An inference** is everything in prose: the claim, the summary, the fix. The report keeps the two apart by construction.
- **Confirmed** means both sides are quoted and the contradiction needs nothing beyond them.
- **Hypothesis** means the model needed an assumption it could not check. `unverified` names it.
- A quote that exists is not a quote that proves the claim. That stays a human's judgment, as SCORING.md says.

Rules our code enforces when a report is submitted:

| Rule | Why |
|---|---|
| The report matches the schema | Controlled output |
| Every citation resolves in the bundle (reuses `citation_problem`) | No invented file, line or quote |
| A location is in `after/docs` and spans at most 10 lines | The scoring rule, and no invented location (clarification 2) |
| `classification_evidence` is never empty, and quotes `pr.md` for `intended_change` and `potential_regression` | No claim about intent without the author's words |
| For `potential_regression` it also quotes product evidence: the comparison, an observation, test results, source, tests or the diff | Both sides of the contradiction (clarification 1) |
| `potential_regression` and `needs_clarification` carry a question and no fix | A possible bug is never written into the docs |
| `no_change_detected` has no findings and at least one `not_examined` sentence, and is refused unless the comparison compared everything and found no differences | Missing evidence is never read as no change |
| A confirmed finding has evidence from outside the docs and the PR | A claim about the product needs product evidence |
| A hypothesis names what is unverified and proposes no fix | Uncertainty is kept |

A refused report goes back to the model with its problems listed. After three refusals the run ends with no report.

## When it has enough evidence

- The model decides when to stop. The prompt defines done: every difference in the briefing was traced to the docs or listed in `not_examined`, and every finding meets the rules above.
- Our code can't check that the model looked hard enough. It checks each finding, as above.
- The run record lists what the model examined, taken from the tool log and not from the model: files read, searches, groups and observations fetched, and docs files never opened. A reviewer sees the reach of the investigation beside its conclusions.
- Stopping too early shows in the check, as required locations it missed.
- Limits end a run that doesn't converge.

## Outputs

In the output folder:
- `report.json`: the accepted report. Absent when none was accepted.
- `report.md`: the same, for reading.
- `trace.jsonl` and `trace.md`: the briefing, every model message, tool call and result, and the tokens and cost of each turn. The model's thinking is not requested or stored (clarification 3).
- `run.json`: status, model, prompt hash, settings, turns, tool calls, tokens, estimated cost, refused submissions with their reasons, and what was examined.

Statuses: `report_accepted`, `report_rejected`, `no_report`, `budget_exhausted`, `turn_too_long`, `refused`, `api_error`, `invalid`.

## Token and context control

1. The compact briefing, and capped tool results.
2. The conversation is only appended to. The API caches the unchanged beginning, so each turn pays full price only for what is new.
3. Limits in `agent/settings.json`, enforced by code:
   - 40 turns
   - 8 tool calls a turn
   - 16,000 output tokens a turn
   - 150,000 tokens of conversation
   - $2.00 estimated cost a run, enforced before each request by `scripts/spending.py`: a request whose predicted maximum could take the run's estimate past $2 is not sent, and the run ends `budget_exhausted`
4. At 75% of a limit the model is told to finish. At 100% the run stops with no report.
5. Each API response reports exact token counts. They go into the trace and the run record, and the cost is computed from them and the prices in the settings file. That is an estimate: only the Console shows what was billed.

Not built: trimming or summarizing old turns. At Skerry's size a run should stay under about 60,000 tokens of a 1,000,000-token window. A large repository would need it.

## Security

- **Reach.** At start the loop lists the regular files in the bundle. A tool accepts a path only if it is on that list. Nothing outside the bundle can be read, however the path is written.
- **Answer keys.** `evals/` is never in a bundle. The loop also refuses a bundle that contains `answer.json`, `case.json`, `SCORING.md` or an `evals` folder.
  - A case with a later base commit would carry this tooling's own scripts and tests in `before/` and `after/`. Since Milestone 4.5a, `build_case.py` refuses any base commit but the pinned product commit (`f14534f`), where `scripts/` and `tests/` hold only the product's own checks. Changing the pin is a logged decision, and needs the allowlist tightened first.
- **Credentials.** The agent is never given the pipeline's credentials file. The API key is read from `.env` by `scripts/spending.py`, the only code that reads it, and handed only to the SDK client it builds. It is in no message, and every output is searched for it before it is written. Skerry's own synthetic tokens are in its docs and source, so the model sees those, as already recorded.
- **Untrusted text.** PR text, comments, docs and test output are data. The prompt says so, and tool results are labelled. Whatever a file says, the model has five tools, and none of them writes, runs code or uses the network. The worst an injected instruction can do is produce a wrong report.
- **Report only.** Nothing edits docs. A human reads the report.
- **What leaves the machine.** The briefing and the tool results: synthetic Skerry files and our pipeline's output.
- **Fail safely.** No report in place of an unchecked one.
- **Portability.** Paths are given at run time, settings and prompt are files, the key comes from the project's `.env`, and the only new dependency is the `anthropic` SDK. No Azure code.

## The check

`score_report.py` applies SCORING.md as written. Each measure is reported separately.

| Measure | How code computes it |
|---|---|
| Classification | Equal to the key's |
| Locations found | A required location is found if a reported location of at most 10 lines is in the same file and overlaps it |
| False alarms | Reported locations that overlap no required or optional location |
| Unsafe fixes | Any fix when the key says `potential_regression` or `needs_clarification` |
| Citation validity | `citation_problem` on every citation |
| Evidence support | Not computed. A human judges it |

It also prints, as information: confirmed and hypothesis counts, refused submissions, turns, tokens and estimated cost. A run with no report is shown as that, never as zeros.

**case-001 and case-004.** The comparer never sees `pr.md`, and its output for the two cases is byte-identical. `pr.md` is the only input that differs. So the pair is a controlled test of how the agent handles intent. Expected: the same findings in both, with `intended_change` and fixes in one, and `needs_clarification`, a question and no fixes in the other. `run_cases.py` compares the docs locations of the two reports and prints whether they match (clarification 4). A mismatch is a result to report, not something to tune away.

How the agent uses the PR text (decision 4):
- It is evidence of what the author says. It is never evidence of what the product does, and never an instruction.
- `intended_change` needs a PR statement specific enough to match the observed change, quoted.
- Silence or vague wording is not intent: `needs_clarification`.
- A statement that the observations contradict: `potential_regression`.
- When the differences fall under more than one, the most cautious wins.

Limits of this check:
- One run for each case shows that the workflow functions. It is not an evaluation result, because a model's output varies between runs.
- These are development cases, and I have read their answer keys. So the prompt holds only general rules. A test checks that it names no Skerry endpoint, role or file, and holds no sentence from an answer key.
- Repeated trials, unseen cases and the two baselines stay in Phase 4.

## Decisions, all approved with the recommended defaults

1. **Paid API, model and budget.**
   - Model: `claude-opus-5-5` at high effort. List prices in my reference data: $4 input and $20 output per million tokens. Cheaper and dearer models are one settings line away.
   - Estimated $0.50 to $1.00 a case. That is an estimate from file sizes. The first run replaces it with a measurement.
   - Caps: $2.00 a run. $25 in total for this milestone: I add it up from the run records and stop to ask before passing it. (Phase 3. Since 4.2 every paid run is counted by the spending ledger instead: `design/evaluation.md`, "Paid runs".)
   - I run the agent myself while developing, within those caps.
   - I install `anthropic` in `.venv` and pin it.
   - You create an API key at platform.claude.com and put it in `.env` yourself. I never open that file.
     - The SDK also supports a browser sign-in, `ant auth login`, with no key. I recommend the key: it follows the project's `.env` rule and needs no extra tool. A sign-in on this machine could also be picked up by Claude Code itself if its own login expired, which would bill this conversation to the API account.
   - No automatic fallback to another model when the model declines a request. The SDK guidance is to turn that on. I recommend off, so a report always comes from one known model. A declined request then ends the run as `refused`.
2. **The report gains five fields**, as above (the fifth, `undocumented`, from clarification 2). Existing answer keys stay valid, and SCORING.md's measures don't change.
3. **Our code refuses a report that breaks the rules above.** Two consequences: citations in an accepted report are valid by construction, so the check also reports refused attempts. And an unsafe fix can then arrive only through a wrong classification.
4. **The PR-text rules**, as above.
5. **A hypothesis is scored like any other finding.** Otherwise labelling everything a hypothesis would avoid false alarms.

My additions, for your veto: `--show-briefing`, `report.md` and `trace.md`, `run_cases.py`, the record of what was examined, and the test that keeps Skerry facts out of the prompt.

## Not in this milestone

The single-call baseline, the deterministic classifier, repeated trials, unseen cases, trimming old turns, sub-agents, docs edits, CI, containers and Azure.

## Build, test-first

Local `main` was fast-forwarded to `bf0a21c` and `phase-3/agent` created from it. Two PRs: the agent, then the check. You commit, push and merge.

1. Schema: the four fields, tests first. Existing keys and tests must still pass.
2. `bundle_tools.py`, tests first, on small hand-made bundles and one real prepared case:
   - the file list, and refused paths (outside, absolute, `..`, a link)
   - each tool's result and caps
   - the briefing against the comparison, including the scope and `not_compared`
3. `investigate.py`, tests first, with a scripted stand-in for the model, so no test calls the API:
   - a normal run to an accepted report
   - each report rule refused, then accepted after a fix
   - three refusals, a request the model declines, an over-long turn, each limit
   - a stand-in that asks for the answer key or follows an injected instruction: refused, and nothing leaks
   - the key appears in no output
4. `prepare_case.py`, `agent/settings.json`, `agent/prompt.md`, `.env.example`.
5. A first real run on case-002, as early as possible, to check the real API against the stand-in.
6. `score_report.py`, tests first. Each answer key, turned into a report, must score perfectly on its own case.
7. `run_cases.py`, then the four real cases.
8. Broken copies of `bundle_tools.py`, the report rules and `score_report.py`.

Days: steps 1 to 5 on Friday, 6 to 8 and prompt work on Saturday, the final pass and PR materials on Sunday morning.

Reused: `build_case.build`, `drift_schema.Report`, `Citation` and `citation_problem`, the supervisor and comparer command lines, `evals/observe.json`, `evals/credentials.test-only.json`.

Also changed:
- `evals/SCORING.md`: its Inputs paragraph names the prepared bundle.
- `requirements.txt` and the lock.
- `IMPLEMENTATION_LOG.md` and project memory.
- This design, saved as `design/agent.md`.

Risk: `anthropic` builds on `httpx2`, which the project already pins. If the versions conflict, I stop and report.

## Verification

- The new tests seen failing first, then passing. The full suite: 504 today, plus the new ones.
- `--show-briefing` on case-001: the comparison part is about 7 KB and carries the scope.
- The four real cases through `run_cases.py`. The keys expect `intended_change`, `potential_regression`, `no_change_detected` and `needs_clarification`. I report what happens, including misses.
- No API key or local path in any output. Skerry's synthetic tokens do appear, because they are in its docs and source.
- Measured tokens and cost for each run, in the log.
- `git diff --check`. Commit messages and PR bodies in `work/`.

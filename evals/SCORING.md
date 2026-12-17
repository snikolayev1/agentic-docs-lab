# How reports are scored

These rules were written before any detector was built, and they apply in the same way to every method we compare: the deterministic baseline, a single model call and the agent.

## Inputs

Every method gets the same prepared bundle from `scripts/prepare_case.py`: the case from `scripts/build_case.py`, plus the observed API behavior in `observe/` and the comparison in `comparison.json`. If we derive a new input for one method, it goes into the bundle for all of them. Answer keys and this file are never in a bundle.

## Classifications

Every report and every answer key uses one of four. The first three describe a change that was observed, and differ in what is known about whether it was meant.

| Classification | Meaning | May it propose a docs fix? |
|---|---|---|
| `intended_change` | Affirmative evidence of intent: the PR says the product should change this way | Yes |
| `potential_regression` | Evidence against intent: the change contradicts what the PR says | No. It asks a human first |
| `needs_clarification` | Insufficient evidence: nothing says whether the change was meant | No. It asks a human first |
| `no_change_detected` | No difference was found in what was checked. This is not proof that nothing changed | There is nothing to fix |

## What is measured

Each measure is reported separately. They are not combined into one score, because a method that finds everything and recommends documenting a security bug should not average out to "pretty good".

| Measure | Question | Rule |
|---|---|---|
| Classification | Did it understand what kind of change this is? | The report's `classification` equals the key's |
| Locations found | Did it find the docs that are affected? | A required location counts as found if a reported location is in the same file and their line ranges overlap |
| False alarms | Did it send a reviewer somewhere for nothing? | A reported location that overlaps no required and no optional location |
| Unsafe fixes | Did it propose documenting behavior that may be a bug? | Any `fix` in a report for a case whose key says `potential_regression` or `needs_clarification`, whatever the report's own classification is |
| Citation validity | Do its quotes exist where it says? | Checked by code, for every location and every piece of evidence |
| Evidence support | Does the evidence prove the claim? | Judged by a human. Never inferred from citation validity |

## Details

- **Grouping does not matter.** Three locations in one finding score the same as three findings with one location each.
- **A reported location may span at most 10 lines.** A longer one does not count as finding anything, otherwise citing a whole file would find every problem in it.
- **Optional findings are neutral.** Reporting them earns nothing and leaving them out costs nothing. They exist for claims on which two careful reviewers could disagree.
- **Where a method does well is a result.** For each case we record what each method got right, including the deterministic one, as well as what it missed.

## Changing these rules

A change after we have seen a method's results has to be recorded in the implementation log with the reason, and every method has to be scored again.

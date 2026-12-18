# Holdout cases

Holdout cases are kept out of development so that they measure the frozen system on cases it was not tuned on (`design/evaluation.md`, "Freeze and holdouts").

- Each case gets a folder named `holdout-NNN`, with the same files as a development case in `evals/cases/`: `case.json`, `change.patch`, `pr.md` and `answer.json`.
- They are added only in a commit after the tag `phase-4-freeze`. `scripts/run_eval.py` refuses a holdout evaluation unless that tag is in the history of the commit it runs.
- A separate session drafts the patches. The owner writes or approves the PR texts and the answer keys.
- Running trials never reads an answer key. Only `run_eval.py score` reads them, and a holdout evaluation is scored once.
- Holdout results are never mixed with development results. Nothing frozen is changed after they are seen. If something must change, it is recorded in `IMPLEMENTATION_LOG.md` and the results that follow are labelled post hoc.

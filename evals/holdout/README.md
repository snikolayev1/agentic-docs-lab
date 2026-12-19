# Holdout cases

Holdout cases are kept out of development so that they measure the frozen system on cases it was not tuned on (`design/evaluation.md`, "Freeze and holdouts").

- There are four cases, `holdout-001` to `holdout-004`, one per classification. Each has a folder with `case.json`, `change.patch` and `pr.md`, like a development case in `evals/cases/`.
- **The answer keys follow one lifecycle, because the repository is public:**
  1. *Before any trial:* the keys exist only in a folder outside the repository, on the owner's machine. Their SHA-256 hashes are committed with the cases in `answer-keys.sha256` (`sha256sum` format).
  2. *During the trials:* no key is anywhere in the repository's folder. That covers the first run and every rerun that resumes it.
  3. *After every holdout trial has finished:* each key is checked against its committed hash, then placed here as `holdout-NNN/answer.json`. `.gitignore` keeps it uncommitted. The evaluation is scored once, verified, and exported.
  4. *Publication:* the keys are committed with the exported results, using `git add -f`. Anyone can then check that no key changed after the results: in this folder, run `sha256sum -c answer-keys.sha256` (Git Bash), or compare each key's `Get-FileHash` (PowerShell).

  Recording, checking and placing the keys require exactly the four cases: a missing case, an extra case or a stray file stops them.
- **The absence of keys is checked by procedure before every holdout execution or resumption.** The harness has no such check, and adding one after the freeze would change a frozen file. The check runs on the same command line as each `run_eval.py run --split holdout` command, before it: the first run, and every rerun that resumes an interrupted one. It requires `answer-keys.sha256`, and refuses any file here but `README.md`, `answer-keys.sha256`, and each case's `case.json`, `change.patch` and `pr.md`. It also stops if any part of this folder cannot be listed, so an unreadable folder cannot hide a key. A failed check stops the line before the run starts. The listing names files and opens none. It does not apply to `score`, `verify` and `export`, which come after the keys are placed.
- The cases are added only in a commit after the tag `phase-4-freeze`. `scripts/run_eval.py` refuses a holdout evaluation unless that tag is in the history of the commit it runs, and unless the system matches the frozen one by content.
- A separate session, working in its own clone, drafts the cases. It is told not to read the development results, the implementation log, the README, the design documents or the methods' prompts, which the clone still contains, and that its instructions override the repository's where they conflict. The owner writes or approves the PR texts and the answer keys, and reads every patch before it is first built.
- Running trials never reads an answer key. Only `run_eval.py score` reads them, and a holdout evaluation is scored once.
- Holdout results are never mixed with development results. Nothing frozen is changed after they are seen. If something must change, it is recorded in `IMPLEMENTATION_LOG.md`, and the results that follow are labelled post hoc.

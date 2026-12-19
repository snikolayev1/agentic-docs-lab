# Agentic Docs Lab

A fictional cloud security API with a documentation-drift detection workflow. This is a learning and portfolio project: the owner needs to understand, run and explain every part.

## How we work

- Work one milestone at a time and stop at its checkpoint. Current status is in `IMPLEMENTATION_LOG.md`.
- At each checkpoint give exact PowerShell 5.1 commands, the expected output and troubleshooting steps. Leave the checkpoint actions for the owner to perform.
- Record decisions, failures and open questions in `IMPLEMENTATION_LOG.md`.
- Keep `README.md` accurate: when a milestone materially changes the project's capabilities, architecture, evaluation results, limitations, setup or roadmap status, update it in the same PR. Minor changes and single commits don't need it. Keep its technical depth, and keep demonstrated capabilities apart from planned ones.

## Commands

- Python: `.\.venv\Scripts\python.exe` (do not rely on venv activation)
- Install the locked environment: `.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt`
- Run the API: `.\.venv\Scripts\python.exe -m uvicorn skerry.main:app --app-dir src`
- Run the tests: `.\.venv\Scripts\python.exe -m pytest`
- Run only the docs checks: `.\.venv\Scripts\python.exe -m pytest tests\test_docs.py`
- Build an evaluation case into `work/`: `.\.venv\Scripts\python.exe scripts\build_case.py case-001`
- Regenerate `openapi/openapi.json` after an API change: `.\.venv\Scripts\python.exe scripts\export_openapi.py`

## Boundaries

- Synthetic data and original content only. No employer material, and nothing copied from the private reference folder.
- Secrets go only in the gitignored `.env`. Never set `ANTHROPIC_API_KEY` as a user or system environment variable.
- Ask before creating remote resources, pushing, spending money or installing anything globally.
- The repository is public. Holdout answer keys stay outside it until the holdout evaluation is complete; `.gitignore` keeps them out of commits.
- Never report a command or test as passing unless it was run.

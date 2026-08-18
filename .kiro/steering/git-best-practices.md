# Git Best Practices

Conventions for version control in this project. Apply these whenever staging, committing, branching, or pushing.

## Repository Hygiene

- Keep a `.gitignore` at the repo root. This project must never commit:
  - Secrets and credentials: `.env`, `.env.*`, `*.pem`, `credentials.json`, AWS config files
  - Python artifacts: `__pycache__/`, `*.pyc`, `.venv/`, `venv/`, `.pytest_cache/`, `*.egg-info/`
  - Generated pipeline data: `data/cache/`, `data/corpus.jsonl`, `data/*.parquet`, embedding vectors, `data/ingest_report.md`, `data/broken_links.csv`
  - OS/editor noise: `.DS_Store`, `.idea/`, `.vscode/` (except shared settings that are intentionally tracked)
- Do commit inputs and configuration that define reproducible behavior: `data/assigned_urls.txt`, `requirements.txt` / `pyproject.toml`, `.kiro/specs/**`, `.kiro/steering/**`.
- If a secret is ever committed, treat it as compromised: rotate the credential first, then scrub history. Removing the file in a later commit is not enough.

## Committing

- Stage specific paths (`git add src/fetcher.py`) instead of `git add .` or `git add -A`, so unrelated work does not slip in.
- Review before committing: `git diff --staged`.
- One logical change per commit. If a commit needs "and" to describe it, split it.
- Never commit large binaries or generated datasets. Regenerate them from the pipeline instead.
- Do not use `--no-verify`. If a pre-commit hook fails, fix the cause, re-stage, and create a new commit rather than amending.

## Commit Messages

Use Conventional Commits:

```
<type>(<scope>): <subject>

<optional body explaining why, not what>
```

- Types: `feat`, `fix`, `docs`, `refactor`, `test`, `chore`, `perf`, `build`
- Scope is the affected component: `fetcher`, `extractor`, `chunker`, `embedder`, `store`, `spec`, `ci`
- Subject: imperative mood, lowercase, no trailing period, under ~70 characters
- Body: explain the reasoning, tradeoffs, or context that the diff cannot convey

Examples:

```
feat(fetcher): enforce 1s per-host rate limit
fix(extractor): treat empty main content as soft-404
docs(spec): clarify chunk overlap acceptance criteria
```

## Branching

- `main` is always in a working state. Never commit directly to `main` unless the user explicitly asks.
- Branch names: `<type>/<short-description>`, e.g. `feat/robots-compliance`, `fix/soft-404-detection`.
- One branch per spec task or logical unit of work. Keep branches short-lived.
- Rebase on `main` to stay current (`git pull --rebase origin main`) before opening a PR; avoid merge commits on feature branches.

## Pushing and Pull Requests

- Push feature branches with upstream tracking: `git push -u origin <branch>`.
- PR titles follow the same Conventional Commit format and stay under 70 characters.
- PR description covers: what changed, why, how it was verified, and anything intentionally left out.
- Link the relevant spec (`.kiro/specs/<name>/`) and task when the work implements one.

## Prohibited Without Explicit Approval

These are destructive or hard to reverse. Ask the user first:

- `git push --force` (prefer `--force-with-lease` when force pushing is actually needed)
- `git reset --hard`, `git clean -fd`
- `git branch -D`, deleting remote branches
- Rewriting published history (`rebase -i`, `filter-branch`, `filter-repo`) on shared branches
- Any change to `git config`

## Verification Before Commit

- Run the project's tests and linters, and confirm they pass.
- Confirm no debug prints, hardcoded credentials, or commented-out experiments remain in the diff.
- Confirm `git status` shows no unexpected untracked files that should have been ignored.

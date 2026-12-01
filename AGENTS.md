# IRIS development

Run project Git commands from `IRIS/` or a task worktree. The surrounding workspace folder contains the archive and local task directories.

## Worktrees and branches

- Use one Git worktree and one unique `codex/<task>` branch per task. The `IRIS/` checkout is for verified upstream `main` and repository administration.
- Put new task checkouts in the sibling `worktrees/` directory. Start parallel tasks from the same reviewed base. Use `codex/worktree-base` for this local setup. It adds these rules to the pinned stable GitHub commit. When updating that base, review the new upstream commit and advance it explicitly before starting a new batch.
- From the workspace folder that contains `IRIS/` and `worktrees/`, run `git -C IRIS worktree add -b codex/<task> "../worktrees/<task>" codex/worktree-base`. Open the resulting directory as the working directory for the task. Before editing, verify it with `git rev-parse --show-toplevel` and `git branch --show-current`.
- Before moving or archiving a checkout, verify that no task uses it. Preserve staged, unstaged, untracked and ignored project data and any unique commits.

## Local test isolation

- Use each worktree's own Python environment, frontend dependencies and ignored test-data directory. Set `DATABASE_PATH` to a separate SQLite file in that worktree. Keep any Voice SQLite data separate as well. Use synthetic data and local credentials or test doubles.
- Assign each worktree distinct loopback ports for the API, frontend and any Voice or browser-audio service. Set `IRIS_API_TARGET` and `IRIS_E2E_URL` to that worktree's URLs. Set `IRIS_CORE_URL` and `IRIS_BROWSER_AUDIO_PORT` when those services are part of the task. Use Vite's `--strictPort` and verify ports are free before starting services.
- Run the affected tests and report the base commit, branch, worktree path and verification results before handoff.

## Integration, deployment and private data

- Agents must not independently merge task branches, update `main`, rewrite shared history, delete remote branches, or deploy to production. Integration and deployment require explicit user authorization.
- Keep secrets, live configuration, private databases and media out of Git and PRs. Use sanitized examples for shared configuration. Treat `archive/` as private local storage, outside the tracked project.

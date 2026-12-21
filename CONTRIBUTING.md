# Contributing

Thanks for helping with Pioneer Autopilot Beta. Small, focused changes are easiest to review.

## Commit messages

Write every commit message in plain English so anyone can understand it:

- Say **what changed** and **why**.
- Mention whether the tests passed.

Example:

```
Keep eating berries until health is full

The agent stopped after one berry even when health was still low.
Now it keeps eating until health is full or no berries are left.
Tests: 600 passed.
```

## One change at a time

- Make one atomic change per commit and per pull request, so it can be reviewed and reverted cleanly.
- Keep unrelated fixes in separate pull requests.
- Run the offline tests before opening a pull request:
  ```powershell
  .\.venv\Scripts\python -m pytest
  ```

## Never commit

- Save files (`*.sav`)
- Logs (`logs/`, `*.log`)
- Agent state (`agent_state/`)
- Credentials, API keys, tokens, or `.env` files
- Build output (`Binaries/`, `Intermediate/`, `Saved/`)
- Personal machine paths in docs or code; use relative paths or environment variables such as `%LOCALAPPDATA%`

## Pull requests

1. Open an issue first if the change is large or you are unsure about the approach.
2. Describe what changed, why, and how you tested it.
3. Link the issue the pull request addresses.

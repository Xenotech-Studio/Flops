# Agent Notes

This repo is a multi-part Flops workspace, glued together with git submodules — run `git submodule update --init` after clone/checkout if things look broken.

- `FlopsWeb/`: Vite + React web app. Uses npm (`package-lock.json`). Use `npm run dev`, `npm run build`, `npm run lint`.
- `FlopsMobile/`: React Native app with `android/` and `ios/`. Uses Yarn 1. Use `yarn android`, `yarn ios`, `yarn test`, `yarn lint`.
- `FlopsDesktop/`: Electron desktop app (macOS and Windows NSIS builds). Uses Yarn 1. Use `yarn dev`, `yarn build`.
- `backend/`: Python backend, layered — `flops_agent/` (kernel) → `infra/` → `subsystems/*` → `agent/*` → `server.py` (+ packages declaring `LAYER = 4`, e.g. `subsystems/admin_system`); imports only point downward, each package follows the same skeleton (`__init__` public face, `api.py`, `data.py`, `README.md`). Rules and map in `docs/BACKEND-LAYOUT.md`.
- `FlopsResourceNode/`: resource node app/package (submodule).

## Durable rules

- Use each subproject's existing package manager and scripts; do not introduce a different one.
- Shared modules (`flowdoc-editor-core`, `flops-chat-ui`, `flowtask-core`, `cocoder-ui-core`) are submodule-pinned into both `FlopsWeb/src/` and `FlopsDesktop/src/` — keep both pointers on the same commit.
- Do not read, move, or commit anything under `backend/secrets/` unless explicitly asked.
- Before committing: enable the repo hooks once per clone with `git config core.hooksPath scripts/git-hooks` (pre-commit runs pyright strict over the `pyrightconfig.strict.json` scope plus the doc-reference, `@override` and backend-layer checks — the same scripts CI runs; all four run against the staged index, not the working tree, so a check that passes on disk but fails in the hook means you forgot to `git add` something — the hook lists those files), and make sure `python -m pytest backend/tests`, `python backend/tests/server_golden_harness.py --check` and `python backend/tests/steward_golden_harness.py --check` show no new failures. Never bypass with `--no-verify`.

## Scope of this file

This file records only long-lived structure, commands, and rules. Do not add session-specific findings, refactoring progress, or fast-changing details — they go stale here. Update an entry when the code it describes changes, not when a conversation produces a new observation.

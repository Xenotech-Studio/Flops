# Agent Notes

This repo is a multi-part Flops workspace, glued together with git submodules — run `git submodule update --init` after clone/checkout if things look broken.

- `FlopsWeb/`: Vite + React web app. Uses npm (`package-lock.json`). Use `npm run dev`, `npm run build`, `npm run lint`.
- `FlopsMobile/`: React Native app with `android/` and `ios/`. Uses Yarn 1. Use `yarn android`, `yarn ios`, `yarn test`, `yarn lint`.
- `FlopsDesktop/`: Electron desktop app (macOS and Windows NSIS builds). Uses Yarn 1. Use `yarn dev`, `yarn build`.
- `backend/`: Python backend, layered — `flops_agent/` (the framework) → `infra/` → `subsystems/*` → `agent/*` → `server.py` (+ packages declaring `LAYER = 4`, e.g. `subsystems/admin_system`); imports only point downward, each package follows the same skeleton (`__init__` public face, `api.py`, `data.py`, `README.md`). Rules and map in `docs/devdoc/BACKEND-LAYOUT.md`.
- `FlopsResourceNode/`: resource node app/package (submodule).

## Durable rules

- **Do not create branches.** Unless the user explicitly requests a branch in the current task, commit directly on the main branch (`master`). If local and remote history diverge, rebase the local work onto the remote main branch and push normally; do not create feature, fix, or temporary branches. Delete branches once their work has been merged.
- Use each subproject's existing package manager and scripts; do not introduce a different one.
- Shared modules (`flowdoc-editor-core`, `flops-chat-ui`, `flowtask-core`, `cocoder-ui-core`) are submodule-pinned into both `FlopsWeb/src/` and `FlopsDesktop/src/` — keep both pointers on the same commit.
- Do not read, move, or commit anything under `backend/secrets/` unless explicitly asked.
- Naming, in prose and comments (Chinese docs): the two sides of the `flops_agent` boundary are **框架** (the framework, i.e. `flops_agent`) and **产品层** (the product layer, i.e. everything else in this repo). English prose says *framework* / *product layer*. Do not reintroduce 内核, 宿主, 产品侧 or 框架侧 for these two things — 内核 still means an OS / browser / personality core, and 宿主 still means a host document, host page or host machine.
- Before committing: enable the repo hooks once per clone with `git config core.hooksPath scripts/git-hooks` (pre-commit runs the database-isolation gate, pyright strict over the `pyrightconfig.strict.json` scope, and the doc-reference, `@override` and backend-layer checks — the same scripts CI runs; all five check the staged index, not the working tree, so a check that passes on disk but fails in the hook means you forgot to `git add` something — the hook lists those files), and make sure `python -m pytest backend/tests`, `python backend/tests/server_golden_harness.py --check` and `python backend/tests/steward_golden_harness.py --check` show no new failures. Never bypass with `--no-verify`.
- When multiple conversations or agents work concurrently in the same checkout, stage and commit only your own changes, and review `git diff --cached` before committing. To stage only part of a shared file, use `git add -p` (select hunks), `git add -e` (edit the patch), or `git apply --cached` (scripted staging). Do not include someone else's uncommitted changes: doing so can cause them to lose work and trigger misleading hook failures on their machines. Do not use `git stash`: it sweeps up changes across the entire working tree, including others' uncommitted work, and conflicts on `git stash pop` can block the whole repository; this has already blocked everyone's commits for hours here. To temporarily set aside your work, commit only your own changes first, even as a small commit. Run `git pull` or `git rebase` only with a clean working tree; otherwise, wait. The sole exception to the stash ban is when all active editing of the affected code has stopped: keep the window as short as possible by stashing, performing the operation, and immediately restoring the stash. Never use this exception as a routine workflow.
- Tests must use the temporary SQLite/Redis environment installed by root `conftest.py`; standalone golden harnesses use the same environment. Never use real user IDs or bypass database isolation. Details: `docs/devdoc/TEST-DATABASE-ISOLATION.md`.

## Scope of this file

This file records only long-lived structure, commands, and rules. Do not add session-specific findings, refactoring progress, or fast-changing details — they go stale here. Update an entry when the code it describes changes, not when a conversation produces a new observation.

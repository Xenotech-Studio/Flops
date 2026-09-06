# Agent Notes

This repo is a multi-part Flops workspace, glued together with git submodules — run `git submodule update --init` after clone/checkout if things look broken.

- `FlopsWeb/`: Vite + React web app. Uses npm (`package-lock.json`). Use `npm run dev`, `npm run build`, `npm run lint`.
- `FlopsMobile/`: React Native app with `android/` and `ios/`. Uses Yarn 1. Use `yarn android`, `yarn ios`, `yarn test`, `yarn lint`.
- `FlopsDesktop/`: Electron desktop app (macOS and Windows NSIS builds). Uses Yarn 1. Use `yarn dev`, `yarn build`.
- `backend/`: Python backend/services (contains its own submodules).
- `FlopsResourceNode/`: resource node app/package (submodule).

## Durable rules

- Use each subproject's existing package manager and scripts; do not introduce a different one.
- Shared modules (`flowdoc-editor-core`, `flops-chat-ui`, `flowtask-core`, `cocoder-ui-core`) are submodule-pinned into both `FlopsWeb/src/` and `FlopsDesktop/src/` — keep both pointers on the same commit.
- Do not read, move, or commit anything under `backend/secrets/` unless explicitly asked.

## Scope of this file

This file records only long-lived structure, commands, and rules. Do not add session-specific findings, refactoring progress, or fast-changing details — they go stale here. Update an entry when the code it describes changes, not when a conversation produces a new observation.

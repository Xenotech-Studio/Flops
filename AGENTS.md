# Agent Notes

This repo is a multi-part Flops workspace:

- `FlopsWeb/`: Vite + React web app. Uses npm (`package-lock.json`). Use `npm run dev`, `npm run build`, `npm run lint`.
- `FlopsMobile/`: React Native app with `android/` and `ios/`. Use `yarn android`, `yarn ios`, `yarn test`, `yarn lint`.
- `FlopsDesktop/`: Electron desktop app. Supports macOS builds and Windows NSIS builds. Use `yarn dev`, `yarn build`.
- `backend/`: Python backend/services.
- `FlopsResourceNode/`: resource node app/package.

Prefer existing package managers and scripts: FlopsMobile and FlopsDesktop use Yarn 1, FlopsWeb uses npm. Do not touch secrets under `backend/secrets/` unless explicitly asked.

## FlopsDesktop findings

- The current Mac/Desktop app is organized around `session -> project -> conversation -> messages/tools/docs/executor`: `ConversationSidebar` groups conversations under project/folder rows (`GET /api/flowtask/projects`), and opening a project enters a workspace with Chats/Tasks/Info subtabs. Remaining project-first work is moving ownership of workspace root, executor background tasks, FlowDocs/artifacts, run history, and project memory fully under the Project model.
- Desktop-specific code lives mainly in `FlopsDesktop/main.js`, `FlopsDesktop/main/`, `FlopsDesktop/bridge/`, and `FlopsDesktop/python_core/`. This includes Electron window/tray/global shortcut/update behavior, macOS filesystem permission handling, desk pet windows, local Core startup, and local executor/runtime APIs.
- The React app entry is `FlopsDesktop/src/index.js`. Top-level UI is `Chat` plus `Settings`, with a first-class Project workspace inside Chat (`ProjectWorkspace.jsx`, `ProjectGraphPanel.jsx`, `ProjectChatDock.jsx`; `PROJECT_SUBTABS` = chats/graph/info).
- Chat features are mainly in `FlopsDesktop/src/components/ChatTab.jsx`, `ChatConversationPanel.jsx`, and `FlopsDesktop/src/flops-chat-ui/`: multi-conversation tabs, history, streaming messages, tool cards, safety prompts, ask-user-question, model/agent selection, attachments, CoWriter/FlowDoc panes, and fork/continue conversation.
- Settings features are mainly in `FlopsDesktop/src/components/SettingsTab.jsx` and `ExecuterTab.jsx`: model allowlist, app appearance, global shortcuts, Core service control, desk pet settings, agent identity/memory, Skills Hub, usage stats, updates, account/security, and executor workspace/device config.
- Shared modules: `flowdoc-editor-core`, `flops-chat-ui`, `flowtask-core`, and `cocoder-ui-core` are submodule-pinned into both `FlopsWeb/src/` and `FlopsDesktop/src/`; keep both pointers on the same commit (flowtask-core drift has happened before: Web once lagged Desktop by 10 commits). Known seam leak: `flops-chat-ui/UserMessageBubbleRow.jsx` imports the host's `components/MiniSlateComposer.jsx`, whose two host copies have diverged. `userSystem` exists in Web; Desktop moved auth/profile flows through IPC to `python_core` (`client/srp_client.py`).

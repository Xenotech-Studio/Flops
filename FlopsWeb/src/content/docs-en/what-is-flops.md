# What is Flops

A unified entry point to all your agents' work.

Flops is an AI agent that uses computers and tools to get work done. Chat from your phone, the web, or the desktop app to work with files, terminals, and browsers on a connected computer, or call specialist agents such as Codex and Claude Code that you have configured there. You can also take part directly through built-in task, document, and code interfaces.

## Why use it

You are away from your computer with only your phone, but need to check a project on your computer at home. Send a request like this:

> Check the project in the default workspace on my home computer and identify any problems that need fixing. Use Codex configured on that computer if needed, run the project tests, and report your findings and test results. Ask me before changing code, and do not commit anything yet.

Flops can work with the actual project and its existing development environment. You do not have to control every step remotely or copy the project into another environment. It also handles work beyond development: organizing material, finding information in a browser, and turning it into documents and tasks you can keep editing.

You set the goal and make the decisions. Flops gets the work done with the tools and computing resources you already have.

<!-- 待补截图：Figure 1 — a phone request, work on a computer. Show the Flops conversation on a phone on the left and execution records or CoCoder on the computer on the right, preferably from the same real task. Include the project-check request, actual tool activity, and test results; do not fabricate a conversation. -->

## How to approach working with Flops

### One agent, multiple work environments

**Where you chat and where the work runs are separate things.**

- **Your interface**: a phone, the web, the desktop app, or the CLI, where you tell Flops what you need.
- **Flops Agent**: runs on the server, interprets your request, calls models, organizes tasks, and coordinates tools.
- **The execution environment**: a connected computer with its files, terminal, browser, and configured specialist agents.

For example, you can send a message from your phone while Python runs on your connected workstation. The same Flops agent can use capabilities from different devices.

<!-- 待补截图：Figure 2 — a user-facing overview. You (phone / Web / desktop) → Flops Agent (understand goals · call tools · coordinate work), branching to Connected computers (files · terminal · browser; Codex · Claude Code) and Flops built-in apps (Planning · CoWriter · CoCoder · FlowBase). Show that you can also work directly in the apps. Explain where you chat, who coordinates, where work runs, and where you participate; omit architecture details. -->

### Give Flops the tools and tell it the goal

You usually do not need to specify every tool call. When it matters, clarify three things:

- **Where to work**: which computer, project, or directory.
- **What to use**: any particular tool, model, or specialist agent.
- **How far to go**: which changes are allowed and which actions need your approval first.

For a simple task, state the goal. For more involved work, use Planning to break it down and adjust the plan together.

The target device must be online with the necessary tools and permissions configured. Requests such as “do not commit yet” are instructions to the agent, not a separate permission setting. A task marked complete in a plan is not proof that execution succeeded; check the tool results and the resulting work.

### You do not have to do everything in chat

- **Planning / FlowTask**: plan tasks together, adjust them, and track progress.
- **CoWriter / FlowDoc**: write and edit documents alongside the agent.
- **CoCoder**: inspect and edit project files.
- **CoBrowser**: let the agent use the desktop app's built-in browser, and take part yourself.
- **FlowBase**: organize and manage structured data.

None of these is a required step. You can work entirely through chat or open an interface and take part directly. A unified entry point still leaves room for hands-on work.

## Get started

Have a computer and another device ready for a roughly three-minute cross-device exercise, excluding initial installation and configuration:

1. **Create an account.** Register or sign in on the [website](https://flops.xenotech.studio/) and make sure an available model service is configured.
2. **Connect your computer.** Install FlopsDesktop or the CLI executor from the [download page](/download), sign in to the same account, and set the default workspace.
3. **Check that it is online.** Under 设置 → 可用设备 (Settings → Available devices), confirm that the computer shows `online`. Note its name and keep both the computer and executor running.
4. **Send a request from another device.** Sign in to the same account in your phone's browser and send the request below, replacing “My computer” with the actual device name. If the returned list matches the computer's directory, the exercise worked.

> On “My computer,” list the names of the files and folders at the top level of the default workspace. Do not modify any files.

Next, try finding information, running a program, using the browser, or calling a specialist agent you have configured.

[Download, sign up, and get started →](/en/docs/install-and-onboard)

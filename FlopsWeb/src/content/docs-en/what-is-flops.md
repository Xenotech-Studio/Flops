# What is Flops

*A unified entry point to all your agents' work.*

Flops is an AI agent (an intelligent assistant) that uses computers and tools to get real work done.

You can chat with Flops from your phone, the web, or the desktop app. Ask it to work with files, terminals, and browsers on connected computers, or call specialist agents such as Codex and Claude Code to complete tasks.

You can also take part directly through Flops's built-in task, document, and code interfaces.

## Why use Flops?

Imagine you are out with only your phone, but a project needs your attention on your computer at home.

You can simply tell Flops:

> Check `~/Projects/my-app` on “My home computer” for problems in the recent code. If changes are needed, you can use Codex on that computer. Run the tests when you are done and tell me the results. Do not commit anything yet.

Flops can access the actual project through your connected computer, use its existing development environment and coding agents to do the work, and send the results back to your phone.

You do not need to control every step remotely or copy the whole project into another environment.

This goes beyond development. You can also ask Flops to organize material using files on your computer, find information in a browser, or organize work into documents and tasks you can keep editing.

**You set the goals and make the decisions. Flops helps you get things done with the tools and computing resources you already have.**

![Illustration based on the product UI: a phone requests a check of ~/Projects/my-app, the computer runs tests, and results return to the phone.](/docs-img/usage-cross-device-en-light.svg)

*Figure 1: Ask on your phone. Work on your computer. Illustration based on the product UI; terminal output is excerpted from local tests, not a record of a real remote task.*

## How to understand and use Flops?

### One agent, multiple work environments

The key thing about Flops is this: **where you chat with it and where it does the work are two separate things.**

You can think of the system as three parts:

- **Your interface**: your phone, the web, the desktop app, or the CLI. Use these to tell Flops what you need and review the results.
- **Flops Agent**: runs on the server. It interprets your requests, calls models, organizes tasks, and coordinates tools.
- **The execution environment**: your connected computers and their files, terminals, browsers, and specialist agents. Local operations run on the corresponding device.

For example, you might send a message from your phone while your connected workstation runs the Python program.

The same Flops agent can use capabilities from different devices without being tied to a single computer.

![System structure: you chat and receive results on phone, Web or desktop; Flops Agent organizes work on connected computers and built-in apps, where you can also collaborate directly.](/docs-img/system-structure-en-light.svg)
*Conceptual overview; model services, specific permissions, and the execution boundaries of individual tools are omitted.*

### Give Flops the tools, and tell it the goal

You usually do not need to arrange every tool call yourself.

Describe what you want to accomplish. When needed, specify:

- **Where to work**: which computer, project, or working directory to use.
- **What to use**: whether you need a particular tool, model, or specialist agent.
- **How far to go**: which changes are allowed and which actions need your approval first.

For simple tasks, just state the goal. For complex tasks, you can also use **Planning** to break down, adjust, and manage the plan with Flops.

The target device must be online with the necessary tools and permissions configured. Flops does not treat a completed plan as proof that execution succeeded. You can still check the tool results and the actual work produced.

### Not everything has to happen in the chat box

Alongside delegating tasks through chat, Flops provides interfaces where you can take part directly:

- **Planning / FlowTask**: plan goals, organize tasks, and check progress.
- **CoWriter / FlowDoc**: write and edit documents with the agent.
- **CoCoder**: view and edit project files, and use development tools.
- **CoBrowser**: let the agent operate the browser, or take part yourself.
- **FlowBase**: organize and use structured data.

These are not steps you have to go through every time.

You can complete a task entirely through chat, or open the relevant interface when you need to review, edit, or continue the work directly.

**Flops is your unified entry point, and you can still do things yourself.**

## How to get started?

Connect just one computer to try the core Flops workflow.

1. **Create an account**: open the Flops web app, register or sign in, and make sure a model service is available.
2. **Connect your computer**: install FlopsDesktop or the CLI executor on your computer, sign in to the same account, and set the default workspace.
3. **Confirm the device is online**: in Flops, go to 设置 → 可用设备 (Settings → Available devices) and confirm that your computer shows `online`.
4. **Send a request from another device**: for example, open your phone's browser and tell Flops:

   > On “My computer,” list the names of the files and folders at the top level of the default workspace. Do not modify any files.

If the list matches what is on your computer, Flops can now use your computer across devices.

Next, try asking it to find information, run programs, operate a browser, or call specialist agents you have already configured.

**[Download, sign up, and get started →](/en/docs/install-and-onboard)**

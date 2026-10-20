# Developer Workflows

## How this usually works

Your code and dependencies are on the development machine, but you are at another computer. To check whether the project builds, you usually return to the development machine or pull the code, install dependencies, and switch runtime environments on the computer at hand. If the development machine has uncommitted changes, pulling the repository may not test the same code.

The time includes connecting to the device, checking the version, preparing the environment, and waiting for the build. No timings have been measured. This task only checks the current state, and its conclusions rely on command output.

## What changes with Flops

Send a request from the web app. The cloud agent runs checks in the project directory on the online development machine and returns the results to the conversation.

The intended result includes the current directory, Git change status, build command, exit code, and either a success summary or the first error. Execution uses the code and dependencies already on the development machine.

## Step by step

1. **Confirm the target device.** Run FlopsDesktop on the development machine and sign in to the same account as the web app on the other computer. Confirm that it shows `online` in “可用设备” (available devices). Keep the development machine connected and awake, with Git, Node.js, and the project dependencies installed.

<!-- 待补截图：The online device list in the web app on another computer, with the target development machine identifiable. -->

2. **Confirm the project and script.** This example is limited to an existing npm project on macOS/Linux with `build` defined in `package.json`. Replace the device name and `/Users/你的用户名/Projects/demo-web` with actual values, then send:

> Check the project at `/Users/你的用户名/Projects/demo-web` on the device “Development machine.” First report the actual directory and Git change status, then read package.json and confirm whether a build script exists. Do not change code, install dependencies, or commit yet.

Commands for this stage are:

```sh
pwd
git status --short
```

Ask the agent to use the project directory above for every call. Command calls do not retain the previous call's `cd` state. If the directory is wrong, correct the path first. If there is no `build`, adjust to the project's actual scripts instead of copying the next step unchanged.

3. **Run the build and read the results.** After checking what the build script does, send:

> Run `npm run build` on the development machine and in the project directory we just confirmed. Return the command, exit code, and a summary. If it fails, extract the first clear error and distinguish observed facts from troubleshooting suggestions. Do not fix it automatically yet.

```sh
npm run build
```

The build may write to the output directory configured by the project. Report missing dependencies, environment mismatches, or code errors accurately. Interactive flows that need input do not suit this one-off command; use an interactive terminal separately.

<!-- 待补截图：The expanded card for the actual build command, its output, and the exit code and result explanation in the conversation. -->

4. **Check the final state.** Ask it to run `git status --short` again in the same directory and compare it with the state before execution. An exit code of zero means only that this build succeeded; it does not show that tests or deployment also completed.

## Where to go from here

Continue by reading files named in an error and asking for a minimal change proposal first. You can also run the project's existing lint or non-interactive test scripts. When switching to another connected device, explicitly specify the device and project path and check the environment again. Keep the commands and results each time to help tell whether differences come from the code or the execution environment.

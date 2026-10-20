# What is Flops

By the end of this guide, you will understand how Flops connects your devices and have used its web assistant to list the files on your computer's desktop.

## An AI assistant built around you

Flops is a personal AI assistant. Tell it what you want to do, and it understands your request, uses tools, and brings back the result. It is more than a dedicated coding tool or a chatbot that answers questions: organizing files, managing tasks, and writing documents can all start with a single request.

Here, an agent means an AI assistant that can receive requests and use tools to carry them out. Flops agents run in the cloud; your computers provide local capabilities such as files, commands, and browsers. **Your devices are its hands, not its only home.**

## Different devices, the same assistant

The desktop app, mobile app, and website are all ways to reach your assistant. Sign in with the same account and select the same agent to work with it from any of them. To continue existing work, open the corresponding conversation.

A cloud agent can coordinate all your connected devices that are online and have the required capabilities. Make a request on your phone, and an online computer can get to work. You do not need to sit at that computer or explain the request again on every device.

There is one requirement: the executor on the computer you want to use must stay online. The executor is the program that reads local files and runs tools; the cloud cannot read files from a computer that is turned off. If several devices are online, specify the target device by name.

## Try a cross-device task in about three minutes

Have a computer and a phone browser ready. Create an account first and make sure it has an available model service. Download speed and your first sign-in may affect the time needed. This exercise lists file names only; it does not read their contents.

**Step 1: Give your assistant a hand on your computer.** Open the [download page](https://flops.xenotech.studio/download) and find the CLI, the version you use by typing in a terminal. Choose your operating system, copy the installation command provided on the page, and run it in your computer's terminal. Once installed, enter:

```sh
flops
```

Enter your user ID and password when prompted. Then enter these commands in the Flops interactive interface:

```text
/executer config.workspace_root set "~/Desktop"
/executer config.allow_paths_outside_workspace set false
```

This sets your desktop as the default workspace: the starting folder for this task. If your desktop has moved to OneDrive or its actual location is not `~/Desktop`, replace the quoted value with the desktop's full path from your file manager.

**Step 2: Check that your computer is connected.** On the website, find your computer under 设置 → 可用设备 (Settings → Available devices). The `online` status means it is connected. Remember its name, or use the edit button to rename it “My computer.” Keep the computer running.

**Step 3: Make a request from another screen.** Open the [Flops website](https://flops.xenotech.studio/) in your phone's browser, sign in to the same account, and send:

> On “My computer,” list the names of the files and folders at the top level of the default workspace, which is my desktop. List names only. Do not read their contents, move them, or delete them.

Compare the returned names with your computer's desktop. Your phone sent the request, the cloud arranged the tools, and your computer carried out the task and sent the result back to your phone. You have just completed a cross-device workflow.

Next, read [What You Can Do](/en/docs/scenarios) and choose something you would like Flops to do today.

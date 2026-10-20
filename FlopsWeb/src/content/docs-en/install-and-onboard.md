# Download, Sign Up, and Get Started

By the end of this guide, you will be able to choose a client, connect a computer, and confirm that it is online. You will also know where to check when connections or paths cause problems.

## Start on the download page

Open the [Flops download page](https://flops.xenotech.studio/download) and choose the desktop package, mobile package, or CLI installation method for your operating system. The page lists released packages. If none is available for your system, do not substitute a package for another system. Packages are not repeated here; use the download page for versions and installation commands.

To try chatting first, open the [web app](https://flops.xenotech.studio/). To let Flops access files on your computer, you also need to run an executor on that computer.

<!-- 待补截图：The currently released platform cards and CLI operating-system selector on the download page. -->

## Sign up and use the same account on every client

Open the [registration page](https://flops.xenotech.studio/register), enter your user ID, email address, email verification code, and password, and follow the verification prompts. Remember your user ID: it is the account identifier used for CLI sign-in.

If the code does not arrive, check your spam folder, then retry after the page's countdown. After registering, sign in to the same account on the web and your computer's executor. If you use a self-hosted service, all clients must also use the same service address.

<!-- 待补截图：The registration form fields and email verification prompt, using a test email address with the verification code hidden. -->

## Start with either CLI or GUI

CLI means command-line interface. It suits people who prefer a terminal and fewer windows. Copy and run the installation command for your operating system from the download page. Once installation finishes, enter this in the terminal:

```sh
flops
```

On the first run, you will be prompted for your user ID and password, and the required local runtime components will start. The package includes the components needed to run it; ordinary users do not need to install Python first.

GUI means graphical user interface: the desktop app, with windows and buttons. It suits people who want to view documents, file trees, and the browser directly, and it can also provide local execution capabilities. Resource nodes connect local models. To list desktop files for the first time, installing one of the executors above is enough.

## Check three settings after installation

**Default working path.** The interface calls this “默认工作区” (default workspace). It determines the folder where relative paths start. For your first try, set it to your desktop; for everyday use, choose a dedicated work folder. In the CLI interactive interface, enter:

```text
/executer config.workspace_root get
/executer config.workspace_root set "~/Desktop"
```

`~/Desktop` means the Desktop folder under your user directory. If your desktop is elsewhere, replace it with the actual full path. Keep the quotes when a path contains spaces. Windows paths can use forward slashes.

**Access outside the workspace.** The desktop executor configuration has a setting called “允许访问工作区外路径” (allow access to paths outside the workspace). Leave it off for your first try and set the folder you need as the workspace. The corresponding CLI command is:

```text
/executer config.allow_paths_outside_workspace set false
```

Enable the setting when file tools actually need to access folders outside the workspace. It is not a complete isolation boundary shared by all tools; assess the scope of operations for each tool.

**Sign-in and device name.** Give the computer a recognizable name, such as “Home computer,” so you can specify it clearly in future requests.

<!-- 待补截图：The desktop executor configuration showing “默认工作区” (default workspace) and “允许访问工作区外路径” (allow access to paths outside the workspace). -->

## Confirm that the device is online in the frontend

On the web, open [设置 → 可用设备 (Settings → Available devices)](https://flops.xenotech.studio/settings/devices). A device is online only when its card shows `online`; `offline` means it is currently disconnected. Use the edit button to rename an online device.

Then ask “On Home computer, list the file names at the top level of the default workspace.” Seeing an actual list completes this file-operation check.

<!-- 待补截图：The same device's `online` status, rename control, and returned file list. -->

## Troubleshoot by symptom

- **No device, or the device is offline:** Check that the account and service address match and the computer is awake. Check whether the network or firewall blocks Flops connections; you do not need to disable the entire firewall.
- **Access denied:** Check the application's file permissions in the operating system and the setting for access outside the workspace.
- **Path not found:** Copy the full path of the actual folder on the target computer. In particular, check whether the desktop is in OneDrive.
- **The terminal cannot find `flops`:** Follow the installer's instructions to configure the command search path, then reopen the terminal.

## Planned for later

Importing data from a browser and importing usage preferences from other agents are directions reserved for future work. Do not treat them as available migration options today.

Next, read [Privacy and Data Security](/en/docs/privacy-security) to understand where files, conversations, and keys are held.

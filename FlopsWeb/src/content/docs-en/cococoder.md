# CoCoder

By the end of this guide, you will be able to view a local workspace in CoCoder and have the assistant work with actual code. A workspace is the project directory you choose. The assistant reads and operates on files on the target machine through an online executor.

## Start with the device and directory

In the code workspace, select the target executor, add the project folder, and open a file from the file tree. The web app also integrates CoCoder workspace components, but local file operations still go through the target executor. Opening the website alone does not automatically give the server your computer's files.

A complete location includes both a device and a path. A project with the same name may exist on two computers, or several copies may exist on one machine. Specify the device and directory in your request, and ask the assistant to confirm the target before reading relevant files.

<!-- 待补截图：Device selection and path input when adding a folder in CoCoder, followed by the file tree and code content; use a demonstration project. -->

## Ask questions about the actual code

A good first task is a read-only check: “In the project directory on this computer, find the request triggered by the sign-in button and explain which files it passes through. Do not make changes yet.” The assistant can list directories and read files to answer from their actual contents, instead of guessing the project structure from one function snippet.

When requesting changes, include scope and acceptance criteria: “Fix only this null-value error and preserve the existing interface. Afterward, run the project's relevant existing checks and tell me which files changed.” Return to the files or diff view to inspect the changes, and ask for an explanation of anything that remains unverified.

CoCoder also provides work areas for search, Git, and a terminal. They help with reading code, reviewing changes, and checking execution results. Whether a particular operation is available still depends on the device's online status and capabilities.

## How this differs from uploading files

Uploading files adds selected material to the conversation as attachments, which suits a one-off discussion. Reading a workspace through CoCoder and an executor retrieves the files' current contents from the target machine. Authorized writes also go to that directory.

After changing local files, you can ask the assistant to reread them without uploading the whole project again. However, reading and writing locally does not mean content stays exclusively on the machine. Content and tool results returned to the assistant pass through the server and are processed by the selected model. Keep sensitive directories outside the task when they are not needed.

## The switch for access outside the workspace

The desktop executor settings include “允许访问工作区外路径” (allow access to paths outside the workspace). When off, the relevant file operations are limited to the default workspace directory tree. When on, external paths are allowed, but safety checks still apply; it does not permit every possible operation.

Directories added for browsing in CoCoder are distinct from the executor's default workspace and permission configuration. Being able to select a directory in the interface does not mean all assistant tools automatically receive the same permissions. If access fails, check the device, default workspace, and switch before widening the scope.

<!-- 待补截图：The default workspace and “允许访问工作区外路径” (allow access to paths outside the workspace) switch in desktop executor settings, with the switch off. -->

## Keep your development environment

CoCoder helps you review code together, locate problems, and check changes. It does not replace your familiar IDE. Complex debugging, project-specific plugins, and everyday development can stay in your existing environment. After the assistant acts, use file diffs and actual check results to verify its work.

Next, read [Connect Local Capabilities](/en/docs/build/resource-node) to learn about other capabilities resource nodes can connect.

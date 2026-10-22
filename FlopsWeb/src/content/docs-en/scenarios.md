# What You Can Do

By the end of this guide, you will be able to choose where to start based on the work at hand and know what each workflow produces. Try one scenario first; you do not need to learn every feature at once.

## Choose the most convenient way in

| Channel | When to use it |
| --- | --- |
| Desktop app | Work with documents, files, and the browser at your computer, and let that computer handle local execution. |
| Mobile app | Send requests and read replies while away, continuing the conversation with the same cloud agent. |
| Web | Open a browser to start a conversation and view tasks, documents, and connected devices. |
| CLI executor | Use the command line, or let a computer provide execution capabilities without opening the full desktop interface. You can also chat directly. |

An agent is an AI assistant that can use tools to do work. An executor carries out operations on the specified computer. Where you open the interface and where your files live are separate questions. For local tools, the target device must be online and support the capabilities needed.

<!-- 待补截图：The actual entry points for desktop, mobile, web, and CLI, captured separately with the same test account. -->

## I have lots of loose ends and need a next step

**What you say:** “Break my move into packing, booking a vehicle, and the handover. Create the tasks in FlowTask, and first list the information you need from me.”

**What it does:** Clarifies your needs in the conversation, then uses task tools to create tasks in a project. Later, it can look up tasks, adjust their content, and update completion status.

**What you get:** Tasks you can keep managing, rather than just advice.

FlowTask is the built-in task management system. It organizes work through projects and relationships between tasks. Ask “What is still unfinished?” or open the project to check. Creating a plan does not complete the real-world work in it; booking a vehicle still requires an actual action and result.

<!-- 待补截图：Moving tasks on the FlowTask project canvas, and the conversation result from querying unfinished tasks. -->

## I want to write without copying and pasting repeatedly

**What you say:** “Turn these event ideas into a FlowDoc document with sections for goals, the schedule, and items to confirm.”

**What it does:** Organizes the material you provide, creates a document, and writes the content. It can then read the existing text and revise specific paragraphs.

**What you get:** A document you can open, check, and continue editing.

FlowDoc is the built-in document system. Documents can be organized in folders and saved separately from conversations. After the first draft, try saying “Shorten only the second paragraph of the schedule” to keep revising the same output.

<!-- 待补截图：The FlowDoc document directory, event plan text, and actual page after a targeted edit. -->

## I want to find material on my computer

**What you say:** “On my office computer, list the files in the workspace. First find files with ‘周报’ in their names, without changing anything.”

**What it does:** Selects the target executor, uses local file tools, and returns the search results. If further reading is needed, it can read the relevant content next.

**What you get:** File names and locations, so you can decide which files to read and how to organize them.

Paths refer to folders on the executor. Once file content or tool results are used in a response, they may pass through the server. Keeping a file locally does not mean its content never leaves the computer.

## I want to view webpages and organize what they say

**What you say:** “Open the event's official website in this computer's browser. Read the registration instructions and list the deadline and required materials.”

**What it does:** Uses an executor with browser capabilities to open the page, read it, and organize a response.

**What you get:** An explanation you can check against the original webpage. CoBrowser is the desktop app's collaborative browser. For websites that require sign-in, sign in to that website first. Specify the target device for browser operations.

<!-- 待补截图：An actual webpage open in desktop CoBrowser, and registration instructions generated from that page. -->

## I want to work with code or project files

**What you say:** “Open the project on this computer and find where the homepage title comes from. First explain which file would need to change.”

**What it does:** Reads project files and locates the code. Once you explicitly request changes, it can use write or command tools to continue.

**What you get:** File locations, explanations, or actual changes. CoCoder is the workspace for viewing code and project files, with access to a file tree, editing, and a terminal. It is for work that involves code; everyday tasks and writing can use the features above directly.

Next, read [Download, Sign Up, and Get Started](/en/docs/install-and-onboard) to connect your chosen interface and executor.

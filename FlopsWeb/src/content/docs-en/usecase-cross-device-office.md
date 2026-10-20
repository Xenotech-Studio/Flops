# Cross-Device Office Work

## How this usually works

You are preparing for a meeting on another computer, while the project description, previous meeting notes, and to-dos are on your office computer. Usually, you find the files, send them to yourself, open them one by one, copy the key points, and assemble an outline. If another document arrives late, you must also check whether your local copy is out of date.

The time goes into finding files, transferring them, and reading them again. Even three short texts require these steps. The actual time depends on their length and how familiar you are with them; no timings have been measured. This example uses three small text files and does not include format conversion in the task.

## What changes with Flops

Make a request from the web app on the computer at hand. The cloud agent reads the original files on your online office computer, organizes them, and saves a meeting outline.

The intended result is a Markdown document covering three things to discuss, unfinished items from the previous meeting, and questions to confirm. Each item names its source file. You can read the text in the conversation, and a new file remains on the office computer for further editing when you return.

## Step by step

1. **Bring the computer holding the material online.** Install and run FlopsDesktop on the office computer and sign in to the same account. Keep it connected and awake. On the other computer, open the Flops web app, go to “可用设备” (available devices) in the account menu, and confirm that the office computer shows `online`. Note its device name; if names are duplicated, use the device ID.

<!-- 待补截图：The office computer's name and online status in “可用设备” (available devices) on the web. -->

2. **Limit the source material.** On the office computer, prepare a small directory containing UTF-8 files named `项目说明.md`, `上次纪要.md`, and `待办.txt`. This example uses the macOS path `/Users/你的用户名/Documents/会前资料`. Replace the path and device name with actual values, then send:

> On the device “Office computer,” list the files in `/Users/你的用户名/Documents/会前资料`. First check that these three files exist: 项目说明.md, 上次纪要.md, and 待办.txt. Work only in this directory, and first tell me the file names you found.

3. **Read before organizing.** Confirm that the file list is correct, then send:

> Read these three files and create a one-page meeting outline with sections for “Three things to discuss,” “Unfinished items from the previous meeting,” and “Questions to confirm.” Include the source file name for every item. List any conflicts in the materials, and mark unspecified owners and dates as “to be confirmed.” Show the full text in the conversation first.

<!-- 待补截图：Actual file-reading records and an outline with source file names and items to confirm. -->

4. **Check and save.** Check that the outline covers the important points, then send:

> Save this outline as `会前提纲.md` in the same directory on the same device. If the file already exists, choose an unused name. Read it again after saving, and report the final path and text.

This saves a file on the office computer. You can view its content from the conversation on the other computer; this does not automatically synchronize two directories. If the device goes offline, restore the connection before continuing.

## Where to go from here

After the meeting, place the new notes in the same directory and ask Flops to compare them with the outline to summarize decisions and unfinished items. The same steps work for handover notes or source material for weekly project reports. Limit the files first, check the sources, then save the result separately to keep inputs and outputs clear.

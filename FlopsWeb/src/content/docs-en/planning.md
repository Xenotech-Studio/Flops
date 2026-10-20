# Planning

By the end of this guide, you will be able to break goals into tasks with FlowTask, check prerequisites on the canvas, and keep adjusting the plan through conversation. Planning is the planning capability; FlowTask is the system that saves and displays these tasks. The planning panel beside chat is also called Coplanner.

## Understand four concepts first

**A task** is a piece of work you can advance and give completion criteria. “Organize interview notes from five users,” for example, is more directly actionable than “Do good user research.” Put small steps in the description and break oversized work down further.

**Parent-child relationships represent prerequisites.** Work on child tasks first, then bring their results together toward the goal represented by the parent. If the parent is “Publish the new help center,” its children might be “Finish reviewing the text” and “Check links.” Do not read the tree as parent first, children later, or infer execution order only from vertical positions on screen.

**A milestone** represents a stage goal and groups related work. For example, “Beta materials ready” could have prerequisite tasks for the text, screenshots, and demo checks.

**The canvas** draws tasks and their relationships. It helps you see the whole plan, find gaps, and adjust the layout. Neatly arranged nodes do not prove that dependencies are correct.

## Generate a plan from a request

First specify the project to use, then say in the conversation:

> In the help center project, use “Complete beta documentation” as a milestone and create prerequisite tasks for reviewing the text, capturing screenshots, and checking links. Check existing tasks first to avoid duplicates. Ask me if you are unsure where a task belongs.

The assistant can use Planning tools to inspect the task tree and create or adjust tasks. After generation, open “任务规划” (task planning) in the project or the planning panel beside chat. Check titles, parent assignments, and prerequisite direction. A list in chat does not mean tasks have been saved; check tool results and the canvas too.

<!-- 待补截图：The task canvas for one project, showing a milestone, two prerequisite tasks, and the selected task's details. -->

## Add tasks manually and rearrange them

Open an existing node's context menu and choose “向下添加一个任务” (add a task below). Edit the title, then add a description in the details. This creates a child of that node. Place it according to the goal it supports, not just an empty spot on the canvas.

Drag nodes to organize the canvas, double-click a node to edit its title, or use the task status menu to mark work as in progress or complete. After changing the layout, check connections and task assignments again. To change a parent, explicitly ask the assistant to move the task under the intended goal, then inspect the task tree again.

If the project is empty and the current page has no suitable creation control, ask the assistant to create a milestone first, then add child tasks manually.

## Keep the plan aligned with what actually happens

Conversation explains intent and discusses tradeoffs; FlowTask saves concrete tasks. Reference a task to ask follow-up questions, or ask the assistant which prerequisites for a goal are unfinished. A plan is not a promise set in stone: when materials are missing or scope changes, update descriptions and statuses too.

Typical uses include release preparation, study plans, and staged research. After each small step, check the actual output before updating its task. A completed status does not replace acceptance checks or prove that a program has run automatically.

Next: [Docs and CoWriter](/en/docs/docs-cowriter), to turn task outputs into text you can keep revising.

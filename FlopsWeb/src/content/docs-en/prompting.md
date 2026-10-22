# How to Ask Flops

By the end of this guide, you will be able to turn a vague idea into a request that can be carried out and checked, and give precise corrections when results drift off course. You do not need to memorize prompts. Explain what to do, which material to use, and how far to take the work.

## Two ways to ask for the same thing

Suppose you want to summarize this week's project progress. If you only say “Write my weekly report,” the assistant does not know the project, readers, or source material. It may produce a generic template that you then have to fill in item by item. A clearer request is:

> Using the three meeting notes I have referenced, write this week's report for the project lead. Organize it into completed work, blockers, and next week's plan, within 600 Chinese characters. For each blocker, explain the impact and whose help is needed. Mark information missing from the materials as “to be confirmed.” Give me a draft in the conversation first.

The second version specifies both the source material and acceptance criteria. You can check for missing meeting conclusions, excessive length, or invented owners. The first does not even establish what a correct result means. These are examples of how to write a request, not two measured trials, and they do not guarantee a satisfactory answer on the first attempt.

## Include four kinds of information

**Context** explains the current situation and where the materials are. Reference a specific document, or specify the device, directory, and file name. This is easier to locate than “that thing from before.”

**The goal** describes the final output. “Create a FlowDoc I can keep editing” and “List the issues and supporting evidence in the conversation only” require different operations.

**Constraints** define scope and boundaries. Examples include reading only a specified directory, keeping existing drafts intact, changing only section two, or having you review before submission. Put important limits in the request itself.

**Examples** show the format you want. One sample in the form “issue—impact—suggestion” is usually clearer than repeating “make it more professional.” If names or numbers in the example are placeholders, say so.

<!-- 待补截图：A document referenced in the chat input alongside the goal, constraints, and output format; use demonstration materials. -->

## Break long tasks down by deliverable

Split “Research this and finish the proposal” into gathering sources, comparing options, and writing the proposal. Specify the input and output of each stage: first list sources and gaps, for example, then write a draft after the scope is confirmed. For ongoing tracking, ask the assistant to record stages as Planning tasks. For a single response, listing steps in the conversation is enough.

Between stages, say “Use the scope we just confirmed” and repeat critical limits. A written plan does not mean the actual work is complete.

## Specify local tools explicitly

Try: “On my office computer's executor, use the script in the project directory to process this file. Confirm that the device is online and locate the script before running it.” If multiple devices are online, name the target device and give the workspace path. An executor is the program that connects to Flops and performs local operations. Tool availability depends on the capabilities it reports; naming software does not automatically connect it.

## Point out the gap when a result misses the mark

Instead of “Make it better,” say “Keep section one, turn section two into three actionable suggestions, and remove numbers without sources.” If the direction is wrong, first ask the assistant to stop its current work, then explain what to keep and what to redo. Check any files or changes already produced.

Next: [Model Providers](/en/docs/models), to have your chosen model handle these requests.

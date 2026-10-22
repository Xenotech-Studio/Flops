# Sessions and Status

By the end of this guide, you will be able to find past work, tell whether the assistant is still running, and organize your session list. Here, a session means a conversation in the interface that holds message history and related information. One conversation can contain multiple runs.

## Distinguish a conversation from the current run

You can keep adding material and changing requirements in the same conversation. Start a new conversation for independent work, or reopen an old one to continue from its records. Keeping a clear entry point for each project makes work easier to find than mixing unrelated requests together.

The following four descriptions explain run states. They do not guarantee that the interface displays four labels with these exact names:

| State | Meaning and next step |
| --- | --- |
| In progress | The assistant is still generating output or running tools. Watch for new messages and tool results. |
| Awaiting confirmation | The run is suspended while waiting for your answer or confirmation. Find the question or confirmation card and respond. |
| Stopped | The run was cancelled or interrupted. Check what has already finished before deciding how to continue. |
| Complete | The run ended normally. You still need to check whether the output meets your requirements. |

Stopping does not automatically undo changes already made. An error does not necessarily mean completion either; read the specific error and the last tool result.

## Check progress in three places

The session list shows activity indicators so you can find the conversation that is still working. Inside the conversation, check the current status, streaming output, and cards awaiting answers. If confirmation is pending, text that stops growing does not necessarily mean the process is stuck.

To review a run, follow the tool calls and results in the messages: what ran, what it returned, and where it stopped. “Run records” here means records visible within the conversation, not a separate run-history page whose existence has been verified. For long tasks, ask the assistant to list completed and unfinished items and output locations so you can check the result.

<!-- 待补截图：An activity indicator in the session list, a card awaiting an answer inside the conversation, and an expanded tool result. -->

## Organize and reopen conversations

After opening a conversation, edit the title at the top and move focus away to save it. Use a project name plus a specific goal, such as “Website redesign: gather requirements.” This is easier to find than a broad automatically generated title.

Archiving in the list hides conversations you are not currently using. To bring one back, open “已归档的对话” (archived conversations) from the account menu, then open its history or unarchive it. Archiving does not delete messages and is not a stop-task button.

Deleting a session asks for confirmation first. A trash folder or undo-delete option has not been verified in the current implementation. Archive records you want to keep; do not use deletion just to tidy the list. Restoring work from history means reopening a retained conversation to continue, not recovering deleted data.

## What happens when you switch devices

Connect to the same server and sign in to the same account to keep viewing saved conversations. When the web page reopens, it attempts to restore runs that are still active on the server, replay their output, and reconnect to the stream. This does not automatically rerun work that was previously stopped.

Message history and interface preferences are separate. The current web archive list is stored in this browser, so do not expect archive state to sync to other devices. Clearing browser storage may also erase that organizational state.

Next: [Planning](/en/docs/planning), to organize work across runs into tasks you can inspect.

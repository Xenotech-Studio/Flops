# Privacy and Data Security

By the end of this guide, you will be able to judge which data passes through the cloud, who can decrypt it and when, and which permissions to check before connecting a computer.

## Distinguish three places where data is handled

**The server stores conversations.** The Flops service you connect to stores conversations and related records and also uses a cache. With the official service, the official service stores this data. With a self-hosted service, your deployed instance stores it. These server records let you continue a conversation from another client.

**The executor keeps local files.** Files in a computer's workspace remain on that computer. Opening a workspace does not upload the whole folder. However, content returned to the AI after reading files, command output, and tool results enter the server's processing pipeline. Listing file names also sends those names back, so use test material for your first try.

**The model service processes requests.** A model is the computing service that understands content and generates responses. When you use a remote model, the relevant context is sent to that model service. Even when you connect a local model through a resource node, requests and results still pass through the Flops server.

<!-- 待补截图：A tool result that lists file names only, indicating the actual scope of names returned; use test files without private paths. -->

## What encryption protects

Encryption turns content into data that requires a key to recover. The current implementation provides field encryption for message bodies, tool calls and arguments, thinking content, and elapsed time in encrypted conversations. Conversation references also receive encryption handling. Agents with encryption enabled have a separate encrypted storage path for personality and memory fields.

The implementation uses AES-256-GCM, an algorithm that both encrypts content and checks whether the ciphertext has been altered. The client generates a key for the conversation, then protects it with the user's key. This adds a layer of protection between the protected content in storage and the key needed to decrypt it.

This does not cover all data. Metadata such as message roles and identifiers still includes plaintext fields, and the system retains handling compatible with older plaintext records. Do not infer that all historical conversations, documents, tasks, attachments, or account settings are encrypted.

## Who can decrypt it

When viewing an encrypted conversation, the client uses the user's local key to decrypt the conversation key, then recover the messages. Web sign-in stores the user's key in the browser's local storage, so signed-in browsers and devices also need protection.

During task execution, the client also sends the relevant keys to the server in encrypted wrappers. The server process can unwrap the keys, read the content, and call models or tools. Therefore, **the server can access plaintext while a task is running**. Someone with access to the server runtime may also be able to access that content.

Some run recovery flows also temporarily store task keys in the server operating system's in-memory keyring for recovery. It would be inaccurate to say that all keys disappear as soon as a request ends.

## How cloud convenience and personal data protection fit together

The cloud connects clients, stores records, and schedules tasks. Field encryption reduces direct plaintext storage of protected content, while account ownership checks restrict API access. Each addresses part of the problem; they do not replace one another.

This design supports work across devices and provides specific storage protections for personal content. It still depends on the server runtime, signed-in devices, and your chosen model service. Consider all three when deciding whether to use it with particular material.

## Make three checks before connecting a device

First, check the device name so the request does not go to the wrong computer. Next, check the workspace, preferably starting with a dedicated folder. Finally, confirm what the tools will read and change: listing names and reading full text return different amounts of data.

The switch for access outside the workspace constrains the corresponding path handling. It is not a file isolation mechanism shared by all commands and subagents. A subagent is another AI execution program to which work is delegated; it may use different directory handling rules.

<!-- 待补截图：The actual desktop workspace settings, showing a dedicated test directory with access outside the workspace turned off. -->

If you selected a key recovery option during registration, keep the recovery materials you received safe. For a self-hosted service, plan backups for both data and keys. A copy of the ciphertext alone does not guarantee that the content can be recovered.

Next, read [What's Next](/en/docs/whats-next) to choose a learning path that fits your goals.

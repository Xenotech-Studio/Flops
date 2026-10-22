# Docs and CoWriter

By the end of this guide, you will be able to turn ideas from a conversation into a document and keep revising the same text with the assistant. FlowDoc is Flops's structured document system. CoWriter is the interface mode that brings documents and conversations together for collaboration.

## What FlowDoc stores

A FlowDoc is more than long text in a message. It has a document tree, a title, and a body. The body can contain paragraphs, lists, tables, and other structures, including embedded subdocuments. You can open it to keep editing, while the assistant uses document tools to find, read, and modify it.

“Readable and writable by an agent” means the assistant can work on the actual document, rather than merely suggest text for you to copy. Check tool results and document content to see whether a reply has been saved. “Here is the proposal” does not automatically mean a FlowDoc was created.

## Collaborate in CoWriter

Open the document you want to work on. In CoWriter mode, view the text alongside the conversation. Specify the target document and the scope of changes first, for example:

> Read the current “Beta instructions” document. Keep section one and change only section two into steps for new users. Mark missing interface names as “to be confirmed.” Do not rewrite the whole document.

The assistant can read the text first, then make targeted replacements. Existing document tools emphasize reading before editing and favor local edits to existing content. Replacing the entire document suits an explicit request for a rewrite. You can also edit a paragraph yourself, then ask the assistant to reread it before continuing so it does not rely on old content.

<!-- 待补截图：CoWriter displaying document text and the conversation together, using a demonstration document with headings, lists, and a table. -->

## Start from a blank draft

Specify the document name, location, and content requirements: “Create ‘Release checklist’ in the specified folder. Start with three sections: preparation, verification, and after release. List checks in each section.” Document tools can create a first draft from Markdown or read existing text for further editing.

Once the draft is ready, check its structure before adding facts section by section. Confirm the checklist items before assigning owners, for example, or confirm the article's scope before aligning its tone. Stating which document and section to change, and which content to preserve, helps avoid unintended edits.

## How it relates to Markdown

Markdown expresses headings, lists, and other formatting in plain text. It is also one interface the assistant uses to read and write FlowDoc. FlowDoc still contains structured information internally: tables have stable identifiers, for example, and embedded documents are more than ordinary links.

Do not treat the returned text as a draft you can freely strip down. In particular, do not ask the assistant to delete all comments or special markers. They may preserve table identity and layout. Nor should you assume that copying Markdown fully copies every document structure and relationship.

## When to use a document

For a single explanation or a short question, a reply in the conversation is more convenient. Proposals, manuals, weekly reports, and maintained checklists that need repeated edits fit FlowDoc better. You can keep working on the same text instead of searching through replies for the latest version.

To check the result, return to the document. Confirm that edits landed in the right places, old content was preserved, and outstanding items were resolved. CoWriter provides the collaboration space; you still need to check the facts and wording.

Next: [CoBrowser](/en/docs/cobrowser), to bring websites that need sign-in or interaction into your work.

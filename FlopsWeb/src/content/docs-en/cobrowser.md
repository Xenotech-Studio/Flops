# CoBrowser

By the end of this guide, you will be able to decide when to use CoBrowser and understand the scope of sign-in sessions and website permissions. CoBrowser is the built-in browser in FlopsDesktop. The assistant operates the browser you open there, using its sign-in state.

## Why use the built-in browser

Public information usually needs no sign-in, but admin reports, personal consoles, and form workflows often do. Once you sign in to a website in CoBrowser, the assistant can read pages, click, type, scroll, and take screenshots in that same browser, reducing repeated copying of page content.

“Shared sign-in state” means you and the assistant share the sign-in session in CoBrowser. It does not automatically inherit your accounts from Chrome or other browsers. Open the website in CoBrowser on the target device and confirm that you are signed in before describing the task.

## Distinguish two ways to access the web

**Desktop CoBrowser** handles actual webpage interaction. It requires an online executor with browser capabilities. It can use an existing sign-in session and manage tabs. The regular web frontend does not itself have the desktop app's native built-in browser view. Opening the Flops website does not mean CoBrowser is connected.

**Public web search and reading** finds information and reads public pages. The backend can render pages in a browser to extract their text, but this is not the CoBrowser you are using. Do not assume it carries your sign-in state. For sign-in pages or click-based operations, explicitly specify CoBrowser on the desktop executor.

<!-- 待补截图：Desktop CoBrowser tabs and the conversation area, using a signed-in demonstration site with account information hidden. -->

## How to use it

For admin data, try: “In CoBrowser on my office computer, check the current report and summarize only this week's data. Do not change anything other than filter settings.” For a local development page, give the device and address, then ask it to read the page, check a specific flow, or capture a screenshot.

For forms, state where to stop: “Fill in the draft, then wait for me to check it before submitting.” Do not assume every click requires a second confirmation. The assistant uses the current account's existing permissions when operating the page. Check the account and target website before starting, and verify the actual page result afterward.

## Boundaries between webpages and local resources

CoBrowser also provides web APIs through which a website can request that a local path be opened in CoCoder or a resource reference be inserted into the current input box. This is a separate authorization path from the assistant clicking a webpage.

An unauthorized site triggers a confirmation card. You can allow the request once or save the corresponding permission for that site. Inserting a reference into the input box does not automatically send a message. If a path is outside existing workspaces, you must choose and add the directory; a website cannot turn any directory into a workspace on its own.

<!-- 待补截图：A confirmation card for a webpage request to open a local path, showing the source site, target path, executor, and authorization options. -->

Permanent permissions are recorded by source site on the current machine. Revoke them in the built-in browser settings under “安全 → 网页 API 授权” (security → web API permissions). Authorizing the current operation does not cover capabilities added in the future. For paths across devices, check the selected target device as well as the file name.

Next: [CoCoder](/en/docs/cococoder), to learn more about workspace files and permissions.

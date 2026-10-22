# Model Providers

By the end of this guide, you will be able to check your official subscription status, configure your own model API, and test the connection. A model provider is the service that processes model requests. BYOK means using your own API Key: the credential used to make calls.

## Check the official subscription first

Open “模型与供应商” (models and providers) in settings. In the current implementation, the platform backend provides official subscriptions, which an administrator must enable. If you already have a subscription, you do not need to enter an official Key yourself. A subscription group appearing in the interface does not mean your account has access; check its actual status.

The current page has no self-service purchase flow. This guide does not list plan prices, quotas, or expiry rules. Do not interpret a free-subscription message for early users as a promise of free access forever for every account. If access is not enabled, contact an administrator or add your own provider.

## Add your own API

1. In “模型与供应商” (models and providers), click “添加订阅” (add subscription). This button also adds a self-configured API; it does not necessarily purchase an official subscription.
2. Search for and select a provider from the list. Choose the provider that issued the Key. Do not give one service's credentials to another.
3. Enter the credential in the API Key field, click “测试” (test), and check the success message or error reason.
4. Finish creating and saving the configuration. Check that the provider is enabled and the models are selected, then return to chat to select a model.

The current dialog only asks you to select a provider and enter a Key. It has no fields for a freely entered Base URL (API address) or arbitrary model ID. If you cannot find your provider, do not follow configuration instructions for a different product. First confirm whether the current instance supports it.

<!-- 待补截图：The provider list in settings and a successful test in the add-provider dialog; hide all real credentials. -->

## Try it in practice after the test succeeds

“测试” (test) sends a minimal request using one of the provider's preset models. The test itself does not save a new Key. Success means this probe worked, not that every model and tool call has been validated.

After saving, choose the model you intend to use on the chat page and ask a simple question. If you need file or web tools, test those with a small, clearly scoped task next. If a model is missing from the list, first check that its provider is enabled and the model is selected. If a request fails, use the error to check credentials, permissions, or connectivity.

For an existing provider, open its configuration dialog to replace the Key. Leaving the field blank keeps the current value. You can also use “测试当前 Key” (test current Key). Deleting the subscription removes that provider's Key stored in Flops; it does not revoke the key in your provider account.

## Protect your credentials

Enter Keys only in the dedicated settings field. Do not paste them into chats, code, documents, or screenshots. The current backend stores Keys per user and returns only configuration status and a mask showing the last four characters to the interface. Server storage is still plaintext; masking does not mean encrypted storage. Choose a Flops service instance you trust.

If you suspect a leak, revoke the old Key at the provider first, then update Flops. Deleting only the local record cannot invalidate credentials that have already leaked.

For local models, see the [resource node documentation](/en/docs/build/resource-node). For the runtime environment, see the [official Ollama documentation](https://docs.ollama.com/).

Next: [Sessions and Status](/en/docs/sessions), to learn how to follow work once the model starts.

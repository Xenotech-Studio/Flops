# Flops 开发文档


## 核心工作原理

```
messages = [system_prompt, user_message]

for step in range(MAX_STEPS):
    resp = llm(messages, tools=tools)

    if resp.tool_calls:
        for tool_call in resp.tool_calls:
            result = execute_tool(tool_call)
            messages.append({
                "role": "tool",
                "tool_call_id": tool_call.id,
                "content": json.dumps(result)
            })
        continue

    else:
        # 模型已经给出最终回答
        return resp.text
```

## LLM

把 OpenRouter 当成一个 provider：
`.env`
```
LITELLM_OPENROUTER_API_KEY=sk-xxx
```

代码：
```
resp = litellm.completion(
    model="openrouter/openai/gpt-4.1",
    messages=messages,
    tools=tools,
    stream=True
)
```


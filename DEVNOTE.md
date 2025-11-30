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

## UI反馈（工具调用）

**后端：**
- 发送事件：`thinking`（每步开始）、`checking_tools`（非流式调用前）、`tool_start`、`tool_result`、`step_complete`
- 阻塞调用（如非流式`litellm.completion`）必须用`asyncio.to_thread`，否则会阻塞事件循环导致SSE事件被缓冲
- 发送事件后`await asyncio.sleep(0.1)`确保事件发送到客户端

**前端：**
- 使用`flushSync`确保状态立即更新（`thinkingStatus`、`toolCalls`）
- `step_complete`时先设置默认`thinking`状态，再重新加载消息，避免状态丢失
- 显示条件：`streaming && thinkingStatus && !currentResponse && (toolCalls.length === 0 || toolCalls.every(tc => tc.status === 'completed'))`


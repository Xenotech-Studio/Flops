import { mergeDocumentBlocks } from '../flops-chat-ui';

/** 从服务端存的 "Message metadata (not user speech): sent_at=...; ..." 系统消息里解析出 metadata，供下一条 user 使用 */
export function parseMessageMetadataFromSystemContent(content) {
  if (!content || typeof content !== 'string') return null;
  const sentAtMatch = content.match(/sent_at=([^;\s]+)/);
  if (!sentAtMatch) return null;
  const meta = { timestamp: sentAtMatch[1] };
  const deviceIdMatch = content.match(/device_id=([^;\s]+)/);
  if (deviceIdMatch && deviceIdMatch[1] !== 'null' && deviceIdMatch[1] !== 'undefined')
    meta.device_id = deviceIdMatch[1];
  return meta;
}

export function serverMessageToLocal(msg, inheritedMetadata) {
  if (!msg || typeof msg.role !== 'string') return null;
  const role = msg.role;
  const content = typeof msg.content === 'string' ? msg.content : '';
  if (role === 'system') return null;
  if (role === 'user') {
    const metadata = inheritedMetadata || msg.metadata || null;
    return { role: 'user', content, metadata };
  }
  if (role === 'assistant') {
    return { role: 'assistant', content, blocks: [{ type: 'text', content }] };
  }
  return null;
}

/** 从单条 tool 消息解析 result（content 常为 JSON 字符串） */
export function parseToolMessageResult(msg) {
  if (!msg || msg.role !== 'tool') return null;
  const raw = typeof msg.content === 'string' ? msg.content : '';
  if (!raw.trim()) return null;
  try {
    return JSON.parse(raw);
  } catch (_) {
    return raw;
  }
}

/** 将服务端的一轮 assistant/tool 序列合并成一条本地 assistant（含 blocks：按顺序 text + tool 卡片） */
export function coalesceAssistantTurn(messages) {
  if (!messages || messages.length === 0) return null;
  const blocks = [];
  let fullContent = '';
  let i = 0;
  while (i < messages.length) {
    const msg = messages[i];
    if (msg.role === 'assistant') {
      const raw = (msg.content != null ? String(msg.content) : '').trim();
      const text = raw || '';
      if (text) {
        blocks.push({ type: 'text', content: text });
        fullContent += (fullContent ? '\n\n' : '') + text;
      }
      const toolCalls = Array.isArray(msg.tool_calls) ? msg.tool_calls : [];
      if (toolCalls.length > 0) {
        for (let j = 0; j < toolCalls.length; j++) {
          const tc = toolCalls[j];
          const fn = typeof tc === 'object' && tc && tc.function ? tc.function : {};
          const name = fn.name != null && fn.name !== '' ? fn.name : 'unknown';
          const args =
            typeof fn.arguments === 'string'
              ? fn.arguments
              : JSON.stringify(fn.arguments != null ? fn.arguments : {});
          const toolMsg = messages[i + 1 + j];
          const result = toolMsg && toolMsg.role === 'tool' ? parseToolMessageResult(toolMsg) : null;
          blocks.push({
            type: 'tool',
            tool_name: name,
            status: 'completed',
            arguments: args,
            result,
          });
        }
        i += 1 + toolCalls.length;
        continue;
      }
      i++;
    } else if (msg.role === 'tool') {
      i++;
    } else {
      i++;
    }
  }
  if (blocks.length === 0) return null;
  const mergedBlocks = mergeDocumentBlocks(blocks);
  return {
    role: 'assistant',
    content: fullContent || '(empty)',
    blocks: mergedBlocks,
  };
}

/** 把服务端消息列表转为本地列表：过滤 system；把 metadata 挂到 user 上；将 assistant+tool*+assistant 合并成一条带 blocks 的 assistant */
export function rawMessagesToLocal(rawMessages) {
  let pendingMetadata = null;
  const out = [];
  let assistantGroup = [];
  function flushAssistantGroup() {
    const one = coalesceAssistantTurn(assistantGroup);
    if (one) out.push(one);
    assistantGroup = [];
  }
  for (const msg of rawMessages || []) {
    if (!msg || typeof msg.role !== 'string') continue;
    if (msg.role === 'system') {
      const parsed = parseMessageMetadataFromSystemContent(msg.content);
      if (parsed) pendingMetadata = parsed;
      continue;
    }
    if (msg.role === 'user') {
      flushAssistantGroup();
      const inherited = pendingMetadata;
      pendingMetadata = null;
      const local = serverMessageToLocal(msg, inherited);
      if (local) out.push(local);
      continue;
    }
    if (msg.role === 'assistant' || msg.role === 'tool') {
      assistantGroup.push(msg);
      continue;
    }
  }
  flushAssistantGroup();
  return out;
}

export { mergeDocumentBlocks };

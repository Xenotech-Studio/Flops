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

/**
 * 服务端 messages 为「原始」OpenAI 式列表；usage_runs[].last_message_index 是该数组下标。
 * 界面用 rawMessagesToLocal 合并为更少的 assistant 气泡，下标与原始不一致。
 * 本函数将「原始下标」映射到合并后的本地 assistant 消息下标（与 messages.map 中 assistant 的 idx 对齐）。
 */
export function mapRawMessageIndexToLocalAssistantIndex(rawMessages) {
  const rawToLocal = new Map();
  let pendingMetadata = null;
  const out = [];
  let assistantGroup = [];

  function flushAssistantGroup() {
    if (assistantGroup.length === 0) return;
    const groupMsgs = assistantGroup.map((x) => x.msg);
    const one = coalesceAssistantTurn(groupMsgs);
    if (one) {
      out.push(one);
      const localAssistantIdx = out.length - 1;
      for (const { rawIndex } of assistantGroup) {
        rawToLocal.set(rawIndex, localAssistantIdx);
      }
    }
    assistantGroup = [];
  }

  const arr = rawMessages || [];
  for (let i = 0; i < arr.length; i++) {
    const msg = arr[i];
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
      assistantGroup.push({ msg, rawIndex: i });
      continue;
    }
  }
  flushAssistantGroup();
  return rawToLocal;
}

/** 将 usage 的 last_message_index（原始下标）解析为本地 assistant 气泡下标 */
export function resolveLocalAssistantIndexFromRawUsageIndex(rawToLocal, rawIdx) {
  if (!(rawToLocal instanceof Map) || typeof rawIdx !== 'number' || rawIdx < 0) return -1;
  if (rawToLocal.has(rawIdx)) return rawToLocal.get(rawIdx);
  for (let d = 1; d <= 12; d++) {
    const j = rawIdx - d;
    if (j >= 0 && rawToLocal.has(j)) return rawToLocal.get(j);
  }
  return -1;
}

export { mergeDocumentBlocks };

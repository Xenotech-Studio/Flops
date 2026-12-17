import { injectionBlock, injectionKeys, injectionText } from "./injectionIdentity.mjs";
import { mergeDocumentBlocks } from '../flops-chat-ui/utils/mergeDocumentBlocks.js';
import { isRawTaskEventInRunInjection } from '../flops-chat-ui/utils/assistantTurnBoundary.js';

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

/** 服务端 isMeta user：不入 UI，且不打断 assistant+tool 连续合并（判定须与 serverMessageToLocal 一致） */
export function rawUserMessageIsMetaOnly(msg) {
  if (!msg || typeof msg.role !== 'string' || msg.role !== 'user') return false;
  return msg.isMeta === true || (msg.metadata && msg.metadata.isMeta === true);
}

/** 后台任务完成事件（isMeta user + kind=task_event）：不进 LLM 视角，但要在对话流里渲染成一条全宽灰条 */
export function rawUserMessageIsTaskEvent(msg) {
  if (!msg || msg.role !== 'user') return false;
  if (msg.kind !== 'task_event') return false;
  return msg.isMeta === true || (msg.metadata && msg.metadata.isMeta === true);
}

/** task_event 原始消息 → 独立气泡（触发：自成一个 turn 头） */
function taskEventToLocal(msg) {
  return {
    _msg_id: msg._msg_id ?? null,
    role: 'task_event',
    content: typeof msg.content === 'string' ? msg.content : '',
    task_event: msg.task_event || null,
    arrival: msg.arrival || 'trigger',
  };
}

/** task_event 原始消息 → assistant turn 内的 inline block（穿插：并入当前工作块，不另起 turn） */
function taskEventToBlock(msg) {
  return {
    _msg_id: msg._msg_id ?? null,
    type: 'task_event',
    content: typeof msg.content === 'string' ? msg.content : '',
    task_event: msg.task_event || null,
    arrival: msg.arrival || 'injection',
  };
}

/** 穿插判定：arrival==='injection' 的 task_event 仅在同一 run 续跑时并入当前 assistant turn 渲染 */
function rawTaskEventIsInjection(rawMessages, index, assistantGroup) {
  return isRawTaskEventInRunInjection(rawMessages, index, assistantGroup);
}

/** P2 真实用户消息的「立刻穿插」：role=user、arrival=injection、非 task_event、非纯 meta */
function rawUserMessageIsInjection(msg) {
  return (
    !!msg &&
    msg.role === 'user' &&
    msg.kind !== 'task_event' &&
    msg.arrival === 'injection' &&
    !rawUserMessageIsMetaOnly(msg)
  );
}

/** 原地合并 provider_activity（语义与 providerActivity.mergeProviderActivity 一致，按 provider_key 索引避免 O(B) 扫描与整数组复制） */
function appendOrMergeProviderActivityInPlace(blocks, providerIndex, event, scope = '') {
  if (!event || (event.event !== 'hosted_tool' && event.event !== 'citations')) return false;
  const id = `${scope}:${event.event}:${event.id || event.item_id || 'source'}`;
  const existingIdx = providerIndex.get(id);
  const prevActivity = existingIdx !== undefined ? blocks[existingIdx].activity : undefined;
  const activity = {
    ...(prevActivity || {}),
    ...event,
    provider_type:
      event.provider_type ||
      (event.type !== 'provider_activity' ? event.type : undefined) ||
      prevActivity?.provider_type,
  };
  const next = { type: 'provider_activity', provider_key: id, activity };
  if (existingIdx === undefined) {
    providerIndex.set(id, blocks.length);
    blocks.push(next);
    return true;
  }
  blocks[existingIdx] = next;
  return false;
}

/** 原地 upsert 穿插用户消息（语义与 injectionIdentity.upsertInjection 一致：命中最小下标并维护覆盖后键值变更） */
function appendOrUpsertInjectionInPlace(blocks, injectionKeyIndex, msg) {
  const block = injectionBlock(msg);
  if (!injectionText(block)) return false;
  const incomingKeys = injectionKeys(block);
  let matchIdx = -1;
  for (let k = 0; k < incomingKeys.length; k++) {
    const indices = injectionKeyIndex.get(incomingKeys[k]);
    if (!indices) continue;
    for (const idx of indices) {
      if (matchIdx === -1 || idx < matchIdx) matchIdx = idx;
    }
  }
  if (matchIdx < 0) {
    const newIdx = blocks.length;
    blocks.push(block);
    for (let k = 0; k < incomingKeys.length; k++) {
      const key = incomingKeys[k];
      let indices = injectionKeyIndex.get(key);
      if (!indices) {
        indices = new Set();
        injectionKeyIndex.set(key, indices);
      }
      indices.add(newIdx);
    }
    return true;
  }
  const prev = blocks[matchIdx];
  const prevKeys = injectionKeys(prev);
  const merged = { ...prev, ...block };
  blocks[matchIdx] = merged;
  const nextKeys = injectionKeys(merged);
  for (let k = 0; k < prevKeys.length; k++) {
    const key = prevKeys[k];
    if (!nextKeys.includes(key)) {
      const indices = injectionKeyIndex.get(key);
      if (indices) {
        indices.delete(matchIdx);
        if (indices.size === 0) injectionKeyIndex.delete(key);
      }
    }
  }
  for (let k = 0; k < nextKeys.length; k++) {
    const key = nextKeys[k];
    let indices = injectionKeyIndex.get(key);
    if (!indices) {
      indices = new Set();
      injectionKeyIndex.set(key, indices);
    }
    indices.add(matchIdx);
  }
  return false;
}

export function serverMessageToLocal(msg, inheritedMetadata) {
  if (!msg || typeof msg.role !== 'string') return null;
  const role = msg.role;
  const rawContent = msg.content;
  const content =
    typeof rawContent === 'string'
      ? rawContent
      : Array.isArray(rawContent)
        ? rawContent
        : '';
  if (role === 'system') return null;
  if (role === 'user') {
    if (rawUserMessageIsTaskEvent(msg)) return taskEventToLocal(msg);
    if (rawUserMessageIsMetaOnly(msg)) return null;
    // 旧 system 消息只补时间/设备；不能覆盖掉 Ref 明文或解密错误状态。
    const metadata = inheritedMetadata ? { ...(msg.metadata || {}), ...inheritedMetadata } : (msg.metadata || null);
    return { role: 'user', content, metadata, _msg_id: msg._msg_id ?? null, arrival: msg.arrival ?? null };
  }
  if (role === 'assistant') {
    const text = typeof rawContent === 'string' ? rawContent : '';
    const llm = msg.metadata && typeof msg.metadata.llm === 'object' ? msg.metadata.llm : null;
    const blocks = [{ type: 'text', content: text }];
    const displayEvents = msg.metadata?.responses_display;
    if (displayEvents && displayEvents.length > 0) {
      const providerIndex = new Map();
      for (let i = 0; i < displayEvents.length; i++) {
        appendOrMergeProviderActivityInPlace(blocks, providerIndex, displayEvents[i], msg._msg_id);
      }
    }
    return {
      role: 'assistant', content: text, blocks,
      _msg_id: msg._msg_id ?? null,
      run_id: msg.run_id ?? null,
      ...(llm ? { llmCalls: [llm] } : null),
      ...(msg.metadata && msg.metadata.audio ? { metadata: { audio: msg.metadata.audio } } : null),
    };
  }
  return null;
}

/** 从单条 tool 消息解析 result（content 常为 JSON 字符串；兼容已反序列化对象） */
export function parseToolMessageResult(msg) {
  if (!msg || msg.role !== 'tool') return null;
  if (msg.content && typeof msg.content === 'object' && !Array.isArray(msg.content)) {
    return msg.content;
  }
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
  let providerIndex = null;
  let injectionKeyIndex = null;
  let fullContent = '';
  let groupRunId = null;
  let groupAudio = null;   // 服务端 TTS 落库的音频（metadata.audio），挂在本 run 某条 assistant 上
  const llmCalls = [];     // 本气泡内每条 assistant 消息（= 一次 LLM 调用）的 metadata.llm，供消息详情弹窗
  const toolByCallId = new Map();
  for (let k = 0; k < messages.length; k++) {
    const m = messages[k];
    if (m && m.role === 'tool' && m.tool_call_id != null && String(m.tool_call_id)) {
      toolByCallId.set(String(m.tool_call_id), m);
    }
  }
  let i = 0;
  while (i < messages.length) {
    const msg = messages[i];
    if (msg.role === 'assistant') {
      // run 边界标记：这条气泡归属哪个 run（取本组 assistant 的 run_id）。供前端恢复时按 run 粒度
      // 决定 truncate（只砍 active run 的未完成输出，保留其它 run 的已落库内容）。
      if (msg.run_id != null) groupRunId = msg.run_id;
      if (msg.metadata && msg.metadata.audio) groupAudio = msg.metadata.audio;
      if (msg.metadata && msg.metadata.llm && typeof msg.metadata.llm === 'object') {
        llmCalls.push(msg.metadata.llm);
      }
      // 推理 / 思考字段（多别名兼容，与 server reasoning_wire 对齐）：先于正文渲染为可折叠思考块
      const reasoningRaw =
        (typeof msg.reasoning_content === 'string' && msg.reasoning_content) ||
        (typeof msg.thinking === 'string' && msg.thinking) ||
        (typeof msg.reasoning === 'string' && msg.reasoning) ||
        '';
      if (reasoningRaw && reasoningRaw.trim()) {
        // server 把"思考耗时"写到 ass 消息的 reasoning_seconds（首个 reasoning chunk → 首个
        // content chunk / 流结束），反序列化时塞到 block.seconds，ThinkingBlock 摘要里显示。
        // 没有这个字段时（老消息 / 非主对话）就显示"思考完成"不带秒数。
        const rsRaw =
          typeof msg.reasoning_seconds === 'number'
            ? msg.reasoning_seconds
            : Number(msg.reasoning_seconds);
        const seconds = Number.isFinite(rsRaw) && rsRaw > 0 ? rsRaw : null;
        const block = { type: 'thinking', content: reasoningRaw, closed: true, llm_index: llmCalls.length - 1 };
        if (seconds != null) block.seconds = seconds;
        blocks.push(block);
      }
      const displayEvents = msg.metadata?.responses_display;
      if (displayEvents && displayEvents.length > 0) {
        if (!providerIndex) providerIndex = new Map();
        const scope = msg._msg_id || llmCalls.length;
        for (let k = 0; k < displayEvents.length; k++) {
          appendOrMergeProviderActivityInPlace(blocks, providerIndex, displayEvents[k], scope);
        }
      }
      const raw = (msg.content != null ? String(msg.content) : '').trim();
      const text = raw || '';
      if (text) {
        blocks.push({ type: 'text', content: text, llm_index: llmCalls.length - 1 });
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
          const tcId = tc && tc.id != null ? String(tc.id) : '';
          const posMsg = messages[i + 1 + j];
          const toolMsg =
            posMsg && posMsg.role === 'tool' && (!tcId || !posMsg.tool_call_id || String(posMsg.tool_call_id) === tcId)
              ? posMsg
              : (tcId ? toolByCallId.get(tcId) || null : posMsg);
          const result = toolMsg && toolMsg.role === 'tool' ? parseToolMessageResult(toolMsg) : null;
          blocks.push({
            type: 'tool',
            tool_name: name,
            status: 'completed',
            arguments: args,
            result,
            tool_call_id: (tc && tc.id) || null,
            llm_index: llmCalls.length - 1,
          });
        }
        i += 1 + toolCalls.length;
        continue;
      }
      i++;
    } else if (msg.role === 'tool') {
      i++;
    } else if (msg.role === 'user' && msg.kind === 'task_event') {
      // 穿插进当前 turn 的后台任务事件：作为 inline block 嵌在工作流里
      blocks.push(taskEventToBlock(msg));
      i++;
    } else if (rawUserMessageIsInjection(msg)) {
      // P2 用户「立刻穿插」：作为 inline block 嵌在当前 assistant 工作块里
      if (!injectionKeyIndex) injectionKeyIndex = new Map();
      appendOrUpsertInjectionInPlace(blocks, injectionKeyIndex, msg);
      i++;
    } else {
      i++;
    }
  }
  if (blocks.length === 0) return null;
  const mergedBlocks = mergeDocumentBlocks(blocks);
  let canonicalReply = null;
  for (let k = messages.length - 1; k >= 0; k--) {
    const m = messages[k];
    if (m.role === 'assistant' && m._msg_id) {
      canonicalReply = m;
      break;
    }
  }
  const eventAnchor = canonicalReply?.metadata?.background_event_anchor;
  return {
    role: 'assistant',
    content: fullContent || '(empty)',
    blocks: mergedBlocks,
    _msg_id: canonicalReply?._msg_id ?? null,
    run_id: groupRunId,
    ...(llmCalls.length ? { llmCalls } : null),
    ...(groupAudio || eventAnchor ? {
      metadata: {
        ...(groupAudio ? { audio: groupAudio } : null),
        ...(eventAnchor ? { background_event_anchor: eventAnchor } : null),
      },
    } : null),
  };
}

/** 把服务端消息列表转为本地列表：过滤 system；把 metadata 挂到 user 上；将 assistant+tool*+assistant 合并成一条带 blocks 的 assistant */
export function rawMessagesToLocal(rawMessages) {
  let pendingMetadata = null;
  const out = [];
  let assistantGroup = [];
  // 每条本地消息的「起始 raw 下标」（窗口内）。配合 messageWindowMeta.viewStart 得到
  // 不随上滚 prepend / 追加 append 漂移的全局稳定 key，供虚拟列表保住滚动锚点（取经 FlopsMobile）。
  let groupStartRawIndex = -1;
  let groupRunIdKey = null;
  function flushAssistantGroup() {
    const one = coalesceAssistantTurn(assistantGroup);
    if (one) {
      if (groupStartRawIndex >= 0) one._key = groupStartRawIndex;
      out.push(one);
    }
    assistantGroup = [];
    groupStartRawIndex = -1;
    groupRunIdKey = null;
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
      if (rawUserMessageIsInjection(msg) && assistantGroup.length > 0) {
        // P2 用户穿插：并入当前 assistant turn（coalesce 成 inline block），不另起独立气泡
        assistantGroup.push(msg);
        pendingMetadata = null;
        continue;
      }
      if (rawUserMessageIsTaskEvent(msg)) {
        // 穿插：有正在进行的 turn 就并入它（coalesce 成 inline block），不另起 turn 头
        if (rawTaskEventIsInjection(arr, i, assistantGroup) && assistantGroup.length > 0) {
          assistantGroup.push(msg);
          pendingMetadata = null;
          continue;
        }
        // 触发（或无活跃 turn 的穿插兜底）：独立 turn 头
        flushAssistantGroup();
        pendingMetadata = null;
        out.push({ ...taskEventToLocal(msg), _key: i });
        continue;
      }
      if (rawUserMessageIsMetaOnly(msg)) {
        pendingMetadata = null;
        continue;
      }
      flushAssistantGroup();
      const inherited = pendingMetadata;
      pendingMetadata = null;
      const local = serverMessageToLocal(msg, inherited);
      if (local) {
        local._key = i;
        out.push(local);
      }
      continue;
    }
    if (msg.role === 'assistant' || msg.role === 'tool') {
      // run 边界：不同 run 的 assistant 不并入同一气泡 —— 让恢复时的 truncate 能按 run 粒度精确
      // 保留挂起轮、砍除续起轮的未完成输出。视觉上的「一轮」由 VirtualMessageList 的
      // isContinuationAssistant（相邻 assistant 无 user/task_event 分隔）归并，互不影响。
      // 正常单 run 多 step 的 assistant 共享同一 run_id，仍合并成一条，行为不变。
      if (msg.role === 'assistant' && msg.run_id != null) {
        const nextRunIdKey = String(msg.run_id);
        if (groupRunIdKey !== null && groupRunIdKey !== nextRunIdKey) {
          flushAssistantGroup();
        }
        if (groupRunIdKey === null) groupRunIdKey = nextRunIdKey;
      }
      if (assistantGroup.length === 0) groupStartRawIndex = i;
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
      if (rawUserMessageIsInjection(msg) && assistantGroup.length > 0) {
        assistantGroup.push({ msg, rawIndex: i });
        pendingMetadata = null;
        continue;
      }
      if (rawUserMessageIsTaskEvent(msg)) {
        if (rawTaskEventIsInjection(arr, i, assistantGroup) && assistantGroup.length > 0) {
          assistantGroup.push({ msg, rawIndex: i });
          pendingMetadata = null;
          continue;
        }
        flushAssistantGroup();
        pendingMetadata = null;
        out.push(taskEventToLocal(msg));
        continue;
      }
      if (rawUserMessageIsMetaOnly(msg)) {
        pendingMetadata = null;
        continue;
      }
      flushAssistantGroup();
      const inherited = pendingMetadata;
      pendingMetadata = null;
      const local = serverMessageToLocal(msg, inherited);
      if (local) out.push(local);
      continue;
    }
    if (msg.role === 'assistant' || msg.role === 'tool') {
      if (msg.role === 'assistant' && assistantGroup.length > 0 && msg.run_id != null) {
        const gr = assistantGroup.find((x) => x.msg.role === 'assistant' && x.msg.run_id != null);
        if (gr && String(gr.msg.run_id) !== String(msg.run_id)) {
          flushAssistantGroup();
        }
      }
      assistantGroup.push({ msg, rawIndex: i });
      continue;
    }
  }
  flushAssistantGroup();
  return rawToLocal;
}

/**
 * 原始 messages 每条记录下标 → rawMessagesToLocal 合并后的「气泡」下标（user 一条一泡，assistant+tool 多合一泡）。
 * 用于将后端的 covers_exclusive_end（原始下标）对齐到 Chat 里 messages.map 的 idx。
 */
export function mapRawMessageIndexToLocalBubbleIndex(rawMessages) {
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
      const localIdx = out.length - 1;
      for (const { rawIndex } of assistantGroup) {
        rawToLocal.set(rawIndex, localIdx);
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
      if (rawUserMessageIsInjection(msg) && assistantGroup.length > 0) {
        // P2 用户穿插：并入当前 assistant 气泡（flush 时由组内统一 set），与 rawMessagesToLocal 一致；
        // 漏了这条分支会让 injection 被当独立气泡 + 打断合并，气泡下标整体上漂，分界线被错算到末尾。
        assistantGroup.push({ msg, rawIndex: i });
        pendingMetadata = null;
        continue;
      }
      if (rawUserMessageIsTaskEvent(msg)) {
        if (rawTaskEventIsInjection(arr, i, assistantGroup) && assistantGroup.length > 0) {
          // 穿插并入当前 assistant 气泡：映射到该气泡下标（flush 时由组内统一 set）
          assistantGroup.push({ msg, rawIndex: i });
          pendingMetadata = null;
          continue;
        }
        flushAssistantGroup();
        pendingMetadata = null;
        out.push(taskEventToLocal(msg));
        rawToLocal.set(i, out.length - 1);
        continue;
      }
      if (rawUserMessageIsMetaOnly(msg)) {
        pendingMetadata = null;
        continue;
      }
      flushAssistantGroup();
      const inherited = pendingMetadata;
      pendingMetadata = null;
      const local = serverMessageToLocal(msg, inherited);
      if (local) {
        out.push(local);
        rawToLocal.set(i, out.length - 1);
      }
      continue;
    }
    if (msg.role === 'assistant' || msg.role === 'tool') {
      if (msg.role === 'assistant' && assistantGroup.length > 0 && msg.run_id != null) {
        const gr = assistantGroup.find((x) => x.msg.role === 'assistant' && x.msg.run_id != null);
        if (gr && String(gr.msg.run_id) !== String(msg.run_id)) {
          flushAssistantGroup();
        }
      }
      assistantGroup.push({ msg, rawIndex: i });
      continue;
    }
  }
  flushAssistantGroup();
  return rawToLocal;
}

/**
 * covers_exclusive_end：逐字区首条在「原始」messages 中的下标 e → 在该本地气泡**之前**插入 UI 分隔线（下标与 rawMessagesToLocal 输出一致）。
 */
export function rawCoversExclusiveEndToLocalInsertBeforeIndex(rawMessages, coversExclusiveEnd) {
  const e =
    typeof coversExclusiveEnd === 'number' && Number.isFinite(coversExclusiveEnd)
      ? Math.floor(coversExclusiveEnd)
      : NaN;
  const arr = rawMessages || [];
  if (!Array.isArray(arr) || arr.length === 0 || !Number.isFinite(e) || e < 0 || e >= arr.length) {
    return null;
  }
  const map = mapRawMessageIndexToLocalBubbleIndex(arr);
  if (!map.has(e)) return null;
  return map.get(e);
}

/**
 * 与 mergeDocumentBlocks 同步：在「合并前」blocks 中下标 insertBeforePre 之前插入 UI 时，对应到合并后 blocks 的下标。
 */
function insertBeforePreMergeToPostMerge(blocks, insertBeforePre) {
  if (insertBeforePre <= 0) return 0;
  if (!blocks || blocks.length === 0) return 0;
  let i = 0;
  let post = 0;
  while (i < blocks.length) {
    if (insertBeforePre === i) return post;
    const b = blocks[i];
    if (b.type === 'tool' && b.tool_name === 'start_doc_recording') {
      let j = i + 1;
      while (j < blocks.length) {
        const next = blocks[j];
        if (next.type === 'text') {
          if (insertBeforePre === j) return post;
          j++;
        } else if (next.type === 'tool' && next.tool_name === 'stop_doc_recording') {
          if (insertBeforePre === j) return post;
          j++;
          break;
        } else {
          break;
        }
      }
      post++;
      i = j;
      continue;
    }
    post++;
    i++;
  }
  return post;
}

/** 扫描原始列表，返回包含 raw 下标 e 的那一段 assistant+tool 连续组（与 rawMessagesToLocal 分组一致） */
function extractAssistantGroupContainingRawIndex(arr, e) {
  let assistantGroup = [];
  let groupContainsE = false;
  for (let i = 0; i < arr.length; i++) {
    if (i > e && !groupContainsE) return null;
    const msg = arr[i];
    if (!msg || typeof msg.role !== 'string') continue;
    if (msg.role === 'system') continue;
    if (msg.role === 'user') {
      // 穿插（task_event / 用户）并入当前组，不作边界（与 rawMessagesToLocal 一致）
      if (
        (rawTaskEventIsInjection(arr, i, assistantGroup) || rawUserMessageIsInjection(msg)) &&
        assistantGroup.length > 0
      ) {
        assistantGroup.push({ msg, rawIndex: i });
        if (i === e) groupContainsE = true;
        continue;
      }
      if (rawUserMessageIsTaskEvent(msg)) {
        if (groupContainsE) return assistantGroup;
        assistantGroup = [];
        continue;
      }
      if (rawUserMessageIsMetaOnly(msg)) {
        continue;
      }
      if (groupContainsE) return assistantGroup;
      assistantGroup = [];
      continue;
    }
    if (msg.role === 'assistant' || msg.role === 'tool') {
      if (msg.role === 'assistant' && assistantGroup.length > 0 && msg.run_id != null) {
        const gr = assistantGroup.find((x) => x.msg.role === 'assistant' && x.msg.run_id != null);
        if (gr && String(gr.msg.run_id) !== String(msg.run_id)) {
          if (groupContainsE) return assistantGroup;
          assistantGroup = [];
        }
      }
      assistantGroup.push({ msg, rawIndex: i });
      if (i === e) groupContainsE = true;
      continue;
    }
  }
  if (groupContainsE) return assistantGroup;
  return null;
}

/**
 * 对单段 assistant 组做与 coalesceAssistantTurn 相同的展开，并记录每个合并前 block 对应的「起始」原始下标。
 */
function buildPreMergeBlocksWithRawStarts(group) {
  const blocks = [];
  const starts = [];
  let providerIndex = null;
  let injectionKeyIndex = null;
  const messages = group.map((x) => x.msg);
  let i = 0;
  while (i < messages.length) {
    const msg = messages[i];
    const rawIdx = group[i].rawIndex;
    if (msg.role === 'assistant') {
      const displayEvents = msg.metadata?.responses_display;
      if (displayEvents && displayEvents.length > 0) {
        if (!providerIndex) providerIndex = new Map();
        const scope = msg._msg_id || rawIdx;
        for (let k = 0; k < displayEvents.length; k++) {
          if (appendOrMergeProviderActivityInPlace(blocks, providerIndex, displayEvents[k], scope)) {
            starts.push(rawIdx);
          }
        }
      }
      const raw = (msg.content != null ? String(msg.content) : '').trim();
      const text = raw || '';
      if (text) {
        blocks.push({ type: 'text', content: text });
        starts.push(rawIdx);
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
          // 未结对的 tool_call（assistant 声明了 N 个但 < N 个 tool result 跟着，比如对话
          // 在中途崩 / 还没收到尾部 result）：group[i+1+j] 为 undefined。回落到 assistant
          // 本身的 rawIdx 让 starts 数组长度一致，不抛
          const groupEntry = group[i + 1 + j];
          const toolRawIdx = groupEntry ? groupEntry.rawIndex : rawIdx;
          blocks.push({
            type: 'tool',
            tool_name: name,
            status: 'completed',
            arguments: args,
            result,
            tool_call_id: (tc && tc.id) || null,
          });
          starts.push(toolRawIdx);
        }
        i += 1 + toolCalls.length;
        continue;
      }
      i++;
    } else if (msg.role === 'tool') {
      i++;
    } else if (msg.role === 'user' && msg.kind === 'task_event') {
      // 与 coalesceAssistantTurn 对齐：穿插事件也产出一个 inline block
      blocks.push(taskEventToBlock(msg));
      starts.push(rawIdx);
      i++;
    } else if (rawUserMessageIsInjection(msg)) {
      if (!injectionKeyIndex) injectionKeyIndex = new Map();
      appendOrUpsertInjectionInPlace(blocks, injectionKeyIndex, msg);
      starts.push(rawIdx);
      i++;
    } else {
      i++;
    }
  }
  return { blocks, starts };
}

function findInsertBeforePreIndex(starts, e) {
  for (let b = 0; b < starts.length; b++) {
    if (starts[b] >= e) return b;
  }
  return starts.length;
}

/**
 * covers_exclusive_end = e：逐字区从原始 messages[e] 起。
 * - 若 messages[e] 为 user：在合并列表中该 user 气泡**前**插分界（与原先 beforeBubble 一致）。
 * - 若为 assistant/tool：在该 assistant 合并气泡内、对应**原始行 e** 所参与的第一段 UI block **前**插分界（可落在文本与工具卡之间）。
 */
export function rawCoversExclusiveEndToVisualPlacement(rawMessages, coversExclusiveEnd) {
  const e =
    typeof coversExclusiveEnd === 'number' && Number.isFinite(coversExclusiveEnd)
      ? Math.floor(coversExclusiveEnd)
      : NaN;
  const arr = rawMessages || [];
  if (!Array.isArray(arr) || arr.length === 0 || !Number.isFinite(e) || e < 0 || e >= arr.length) {
    return null;
  }
  const msgAtE = arr[e];
  if (!msgAtE || typeof msgAtE.role !== 'string') return null;

  const bubbleMap = mapRawMessageIndexToLocalBubbleIndex(arr);
  if (!bubbleMap.has(e)) return null;
  const localIdx = bubbleMap.get(e);

  if (msgAtE.role === 'user') {
    return { kind: 'beforeBubble', insertBeforeIndex: localIdx, coversExclusiveEndRaw: e };
  }

  if (msgAtE.role !== 'assistant' && msgAtE.role !== 'tool') return null;

  const group = extractAssistantGroupContainingRawIndex(arr, e);
  if (!group || group.length === 0) return null;

  const { blocks: preBlocks, starts } = buildPreMergeBlocksWithRawStarts(group);
  const insertBeforePre = findInsertBeforePreIndex(starts, e);
  const insertBeforeBlockIndex = insertBeforePreMergeToPostMerge(preBlocks, insertBeforePre);

  return {
    kind: 'insideAssistant',
    assistantMessageIndex: localIdx,
    insertBeforeBlockIndex,
    coversExclusiveEndRaw: e,
  };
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

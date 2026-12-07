import test from 'node:test';
import assert from 'node:assert/strict';

import {
  parseMessageMetadataFromSystemContent,
  rawUserMessageIsMetaOnly,
  rawUserMessageIsTaskEvent,
  serverMessageToLocal,
  parseToolMessageResult,
  coalesceAssistantTurn,
  rawMessagesToLocal,
  mapRawMessageIndexToLocalAssistantIndex,
  mapRawMessageIndexToLocalBubbleIndex,
  rawCoversExclusiveEndToLocalInsertBeforeIndex,
  rawCoversExclusiveEndToVisualPlacement,
  resolveLocalAssistantIndexFromRawUsageIndex,
  mergeDocumentBlocks,
} from './messageTransform.js';
import { injectionBlock, upsertInjection } from './injectionIdentity.mjs';
import { isRawTaskEventInRunInjection } from '../flops-chat-ui/utils/assistantTurnBoundary.js';

/**
 * Exact pre-optimization reference implementation of messageTransform.js
 * (using linear findIndex + full-array copy/splice + assistantGroup.find/some + array reverse).
 */
function refMergeProviderActivity(blocks, event, scope = '') {
  if (!event || !['hosted_tool', 'citations'].includes(event.event)) return blocks;
  const id = `${scope}:${event.event}:${event.id || event.item_id || 'source'}`;
  const index = blocks.findIndex((b) => b.type === 'provider_activity' && b.provider_key === id);
  const activity = {
    ...(index >= 0 ? blocks[index].activity : {}),
    ...event,
    provider_type:
      event.provider_type ||
      (event.type !== 'provider_activity' ? event.type : undefined) ||
      blocks[index]?.activity?.provider_type,
  };
  const next = { type: 'provider_activity', provider_key: id, activity };
  return index < 0 ? [...blocks, next] : blocks.map((b, i) => (i === index ? next : b));
}

function refTaskEventToLocal(msg) {
  return {
    _msg_id: msg._msg_id ?? null,
    role: 'task_event',
    content: typeof msg.content === 'string' ? msg.content : '',
    task_event: msg.task_event || null,
    arrival: msg.arrival || 'trigger',
  };
}

function refTaskEventToBlock(msg) {
  return {
    _msg_id: msg._msg_id ?? null,
    type: 'task_event',
    content: typeof msg.content === 'string' ? msg.content : '',
    task_event: msg.task_event || null,
    arrival: msg.arrival || 'injection',
  };
}

function refRawTaskEventIsInjection(rawMessages, index, assistantGroup) {
  return isRawTaskEventInRunInjection(rawMessages, index, assistantGroup);
}

function refRawUserMessageIsInjection(msg) {
  return (
    !!msg &&
    msg.role === 'user' &&
    msg.kind !== 'task_event' &&
    msg.arrival === 'injection' &&
    !rawUserMessageIsMetaOnly(msg)
  );
}

function refServerMessageToLocal(msg, inheritedMetadata) {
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
    if (rawUserMessageIsTaskEvent(msg)) return refTaskEventToLocal(msg);
    if (rawUserMessageIsMetaOnly(msg)) return null;
    const metadata = inheritedMetadata ? { ...(msg.metadata || {}), ...inheritedMetadata } : (msg.metadata || null);
    return { role: 'user', content, metadata, _msg_id: msg._msg_id ?? null, arrival: msg.arrival ?? null };
  }
  if (role === 'assistant') {
    const text = typeof rawContent === 'string' ? rawContent : '';
    const llm = msg.metadata && typeof msg.metadata.llm === 'object' ? msg.metadata.llm : null;
    return {
      role: 'assistant',
      content: text,
      blocks: (msg.metadata?.responses_display || []).reduce(
        (out, event) => refMergeProviderActivity(out, event, msg._msg_id),
        [{ type: 'text', content: text }],
      ),
      _msg_id: msg._msg_id ?? null,
      run_id: msg.run_id ?? null,
      ...(llm ? { llmCalls: [llm] } : null),
      ...(msg.metadata && msg.metadata.audio ? { metadata: { audio: msg.metadata.audio } } : null),
    };
  }
  return null;
}

function refCoalesceAssistantTurn(messages) {
  if (!messages || messages.length === 0) return null;
  const blocks = [];
  let fullContent = '';
  let groupRunId = null;
  let groupAudio = null;
  const llmCalls = [];
  let i = 0;
  while (i < messages.length) {
    const msg = messages[i];
    if (msg.role === 'assistant') {
      if (msg.run_id != null) groupRunId = msg.run_id;
      if (msg.metadata && msg.metadata.audio) groupAudio = msg.metadata.audio;
      if (msg.metadata && msg.metadata.llm && typeof msg.metadata.llm === 'object') {
        llmCalls.push(msg.metadata.llm);
      }
      const reasoningRaw =
        (typeof msg.reasoning_content === 'string' && msg.reasoning_content) ||
        (typeof msg.thinking === 'string' && msg.thinking) ||
        (typeof msg.reasoning === 'string' && msg.reasoning) ||
        '';
      if (reasoningRaw && reasoningRaw.trim()) {
        const rsRaw =
          typeof msg.reasoning_seconds === 'number'
            ? msg.reasoning_seconds
            : Number(msg.reasoning_seconds);
        const seconds = Number.isFinite(rsRaw) && rsRaw > 0 ? rsRaw : null;
        const block = { type: 'thinking', content: reasoningRaw, closed: true, llm_index: llmCalls.length - 1 };
        if (seconds != null) block.seconds = seconds;
        blocks.push(block);
      }
      for (const activity of msg.metadata?.responses_display || []) {
        blocks.splice(0, blocks.length, ...refMergeProviderActivity(blocks, activity, msg._msg_id || llmCalls.length));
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
          const toolMsg = messages[i + 1 + j];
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
      blocks.push(refTaskEventToBlock(msg));
      i++;
    } else if (msg.role === 'user' && msg.arrival === 'injection') {
      blocks.splice(0, blocks.length, ...upsertInjection(blocks, injectionBlock(msg)));
      i++;
    } else {
      i++;
    }
  }
  if (blocks.length === 0) return null;
  const mergedBlocks = mergeDocumentBlocks(blocks);
  const canonicalReply = [...messages].reverse().find((m) => m.role === 'assistant' && m._msg_id);
  const eventAnchor = canonicalReply?.metadata?.background_event_anchor;
  return {
    role: 'assistant',
    content: fullContent || '(empty)',
    blocks: mergedBlocks,
    _msg_id: canonicalReply?._msg_id ?? null,
    run_id: groupRunId,
    ...(llmCalls.length ? { llmCalls } : null),
    ...(groupAudio || eventAnchor
      ? {
          metadata: {
            ...(groupAudio ? { audio: groupAudio } : null),
            ...(eventAnchor ? { background_event_anchor: eventAnchor } : null),
          },
        }
      : null),
  };
}

function refRawMessagesToLocal(rawMessages) {
  let pendingMetadata = null;
  const out = [];
  let assistantGroup = [];
  let groupStartRawIndex = -1;
  function flushAssistantGroup() {
    const one = refCoalesceAssistantTurn(assistantGroup);
    if (one) {
      if (groupStartRawIndex >= 0) one._key = groupStartRawIndex;
      out.push(one);
    }
    assistantGroup = [];
    groupStartRawIndex = -1;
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
      if (refRawUserMessageIsInjection(msg) && assistantGroup.length > 0) {
        assistantGroup.push(msg);
        pendingMetadata = null;
        continue;
      }
      if (rawUserMessageIsTaskEvent(msg)) {
        if (refRawTaskEventIsInjection(arr, i, assistantGroup) && assistantGroup.length > 0) {
          assistantGroup.push(msg);
          pendingMetadata = null;
          continue;
        }
        flushAssistantGroup();
        pendingMetadata = null;
        out.push({ ...refTaskEventToLocal(msg), _key: i });
        continue;
      }
      if (rawUserMessageIsMetaOnly(msg)) {
        pendingMetadata = null;
        continue;
      }
      flushAssistantGroup();
      const inherited = pendingMetadata;
      pendingMetadata = null;
      const local = refServerMessageToLocal(msg, inherited);
      if (local) {
        local._key = i;
        out.push(local);
      }
      continue;
    }
    if (msg.role === 'assistant' || msg.role === 'tool') {
      if (msg.role === 'assistant' && assistantGroup.length > 0 && msg.run_id != null) {
        const _gr = assistantGroup.find((m) => m.role === 'assistant' && m.run_id != null);
        if (_gr && String(_gr.run_id) !== String(msg.run_id)) {
          flushAssistantGroup();
        }
      }
      if (assistantGroup.length === 0) groupStartRawIndex = i;
      assistantGroup.push(msg);
      continue;
    }
  }
  flushAssistantGroup();
  return out;
}

function refMapRawMessageIndexToLocalBubbleIndex(rawMessages) {
  const rawToLocal = new Map();
  let pendingMetadata = null;
  const out = [];
  let assistantGroup = [];
  function flushAssistantGroup() {
    if (assistantGroup.length === 0) return;
    const one = refCoalesceAssistantTurn(assistantGroup.map((x) => x.msg));
    if (one) {
      out.push(one);
      const localIdx = out.length - 1;
      for (const { rawIndex } of assistantGroup) rawToLocal.set(rawIndex, localIdx);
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
      if (refRawUserMessageIsInjection(msg) && assistantGroup.length > 0) {
        assistantGroup.push({ msg, rawIndex: i });
        pendingMetadata = null;
        continue;
      }
      if (rawUserMessageIsTaskEvent(msg)) {
        if (refRawTaskEventIsInjection(arr, i, assistantGroup) && assistantGroup.length > 0) {
          assistantGroup.push({ msg, rawIndex: i });
          pendingMetadata = null;
          continue;
        }
        flushAssistantGroup();
        pendingMetadata = null;
        out.push(refTaskEventToLocal(msg));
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
      const local = refServerMessageToLocal(msg, inherited);
      if (local) {
        out.push(local);
        rawToLocal.set(i, out.length - 1);
      }
      continue;
    }
    if (msg.role === 'assistant' || msg.role === 'tool') {
      if (msg.role === 'assistant' && assistantGroup.length > 0 && msg.run_id != null) {
        const _gr = assistantGroup.find((x) => x.msg.role === 'assistant' && x.msg.run_id != null);
        if (_gr && String(_gr.msg.run_id) !== String(msg.run_id)) {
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

function refInsertBeforePreMergeToPostMerge(blocks, insertBeforePre) {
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

function refExtractAssistantGroupContainingRawIndex(arr, e) {
  let assistantGroup = [];
  for (let i = 0; i < arr.length; i++) {
    const msg = arr[i];
    if (!msg || typeof msg.role !== 'string') continue;
    if (msg.role === 'system') continue;
    if (msg.role === 'user') {
      if ((refRawTaskEventIsInjection(arr, i, assistantGroup) || refRawUserMessageIsInjection(msg)) && assistantGroup.length > 0) {
        assistantGroup.push({ msg, rawIndex: i });
        continue;
      }
      if (rawUserMessageIsTaskEvent(msg)) {
        if (assistantGroup.some((x) => x.rawIndex === e)) return assistantGroup;
        assistantGroup = [];
        continue;
      }
      if (rawUserMessageIsMetaOnly(msg)) {
        continue;
      }
      if (assistantGroup.some((x) => x.rawIndex === e)) return assistantGroup;
      assistantGroup = [];
      continue;
    }
    if (msg.role === 'assistant' || msg.role === 'tool') {
      if (msg.role === 'assistant' && assistantGroup.length > 0 && msg.run_id != null) {
        const _gr = assistantGroup.find((x) => x.msg.role === 'assistant' && x.msg.run_id != null);
        if (_gr && String(_gr.msg.run_id) !== String(msg.run_id)) {
          if (assistantGroup.some((x) => x.rawIndex === e)) return assistantGroup;
          assistantGroup = [];
        }
      }
      assistantGroup.push({ msg, rawIndex: i });
      continue;
    }
  }
  if (assistantGroup.some((x) => x.rawIndex === e)) return assistantGroup;
  return null;
}

function refBuildPreMergeBlocksWithRawStarts(group) {
  const blocks = [];
  const starts = [];
  const messages = group.map((x) => x.msg);
  let i = 0;
  while (i < messages.length) {
    const msg = messages[i];
    const rawIdx = group[i].rawIndex;
    if (msg.role === 'assistant') {
      for (const activity of msg.metadata?.responses_display || []) {
        const before = blocks.length;
        blocks.splice(0, blocks.length, ...refMergeProviderActivity(blocks, activity, msg._msg_id || rawIdx));
        for (let b = before; b < blocks.length; b++) starts.push(rawIdx);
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
      blocks.push(refTaskEventToBlock(msg));
      starts.push(rawIdx);
      i++;
    } else if (msg.role === 'user' && msg.arrival === 'injection') {
      blocks.splice(0, blocks.length, ...upsertInjection(blocks, injectionBlock(msg)));
      starts.push(rawIdx);
      i++;
    } else {
      i++;
    }
  }
  return { blocks, starts };
}

function refRawCoversExclusiveEndToVisualPlacement(rawMessages, coversExclusiveEnd) {
  const e =
    typeof coversExclusiveEnd === 'number' && Number.isFinite(coversExclusiveEnd)
      ? Math.floor(coversExclusiveEnd)
      : NaN;
  const arr = rawMessages || [];
  if (!Array.isArray(arr) || arr.length === 0 || !Number.isFinite(e) || e < 0 || e >= arr.length) return null;
  const msgAtE = arr[e];
  if (!msgAtE || typeof msgAtE.role !== 'string') return null;
  const bubbleMap = refMapRawMessageIndexToLocalBubbleIndex(arr);
  if (!bubbleMap.has(e)) return null;
  const localIdx = bubbleMap.get(e);
  if (msgAtE.role === 'user') {
    return { kind: 'beforeBubble', insertBeforeIndex: localIdx, coversExclusiveEndRaw: e };
  }
  if (msgAtE.role !== 'assistant' && msgAtE.role !== 'tool') return null;
  const group = refExtractAssistantGroupContainingRawIndex(arr, e);
  if (!group || group.length === 0) return null;
  const { blocks: preBlocks, starts } = refBuildPreMergeBlocksWithRawStarts(group);
  let insertBeforePre = starts.length;
  for (let b = 0; b < starts.length; b++) {
    if (starts[b] >= e) {
      insertBeforePre = b;
      break;
    }
  }
  const insertBeforeBlockIndex = refInsertBeforePreMergeToPostMerge(preBlocks, insertBeforePre);
  return {
    kind: 'insideAssistant',
    assistantMessageIndex: localIdx,
    insertBeforeBlockIndex,
    coversExclusiveEndRaw: e,
  };
}

function assertFullParity(rawMessages, label = '') {
  assert.deepEqual(rawMessagesToLocal(rawMessages), refRawMessagesToLocal(rawMessages), `${label}: rawMessagesToLocal`);
  assert.deepEqual(
    mapRawMessageIndexToLocalBubbleIndex(rawMessages),
    refMapRawMessageIndexToLocalBubbleIndex(rawMessages),
    `${label}: mapRawMessageIndexToLocalBubbleIndex`,
  );
  for (let e = -1; e <= rawMessages.length; e++) {
    assert.deepEqual(
      rawCoversExclusiveEndToVisualPlacement(rawMessages, e),
      refRawCoversExclusiveEndToVisualPlacement(rawMessages, e),
      `${label}: visualPlacement e=${e}`,
    );
  }
}

test('streaming incremental updates: prefix-by-prefix parity with unpaired tools, hosted_tool updates & injections', () => {
  const fullStream = [
    { role: 'system', content: 'Message metadata (not user speech): sent_at=2026-12-02T10:00:00Z; device_id=mac-1' },
    { role: 'user', content: 'Analyze repo and write doc', _msg_id: 'u-1' },
    {
      role: 'assistant',
      _msg_id: 'a-1',
      run_id: 'run-A',
      reasoning_content: 'Planning tool calls',
      reasoning_seconds: 1.5,
      metadata: {
        llm: { model: 'm-1', prompt_tokens: 50, completion_tokens: 10 },
        responses_display: [
          { event: 'hosted_tool', id: 'ws-1', type: 'web_search', status: 'in_progress' },
          { event: 'ignored_event', id: 'x' },
          { event: 'hosted_tool', id: 'ws-1', type: 'provider_activity', status: 'completed', query: 'flops' },
          { event: 'citations', item_id: 'c-1', urls: ['https://a.example'] },
          { event: 'citations', urls: ['https://fallback.example'] },
        ],
      },
      content: 'Starting search',
      tool_calls: [
        { id: 'tc-1', function: { name: 'search', arguments: '{"q":"a"}' } },
        { id: 'tc-2', function: { name: 'start_doc_recording', arguments: { title: 'Spec' } } },
      ],
    },
    { role: 'tool', content: '{"hits":3}' },
    { role: 'tool', content: 'recorded' },
    {
      role: 'user',
      arrival: 'injection',
      client_msg_id: 'inj-1',
      content: 'Focus on edge cases',
    },
    {
      role: 'assistant',
      _msg_id: 'a-2',
      run_id: 'run-A',
      content: 'Recorded document body line',
      tool_calls: [{ id: 'tc-3', function: { name: 'stop_doc_recording', arguments: '{}' } }],
    },
    { role: 'tool', content: '{"saved":true}' },
    // Duplicate injection updating previous block by client_msg_id + attaching _msg_id
    {
      role: 'user',
      arrival: 'injection',
      client_msg_id: 'inj-1',
      _msg_id: 'um-1',
      content: 'Focus on edge cases (confirmed)',
    },
    // Inline task_event injection
    {
      role: 'user',
      isMeta: true,
      kind: 'task_event',
      arrival: 'injection',
      _msg_id: 'te-1',
      content: 'Background job finished',
      task_event: { status: 'done' },
    },
    // Final assistant reply in same run with audio + anchor
    {
      role: 'assistant',
      _msg_id: 'a-3',
      run_id: 'run-A',
      content: 'All done.',
      metadata: {
        audio: { url: '/audio/1.mp3' },
        background_event_anchor: 'anchor-9',
        llm: { model: 'm-1', prompt_tokens: 120, completion_tokens: 30 },
      },
    },
  ];

  // Replay every streaming prefix (including mid-tool unpaired tool_call at prefix length 4)
  for (let len = 1; len <= fullStream.length; len++) {
    assertFullParity(fullStream.slice(0, len), `prefix=${len}`);
  }
});

test('injection identity edge cases: missing IDs, cross-key min-index, key erasure on overwrite, metadata fallback, empty text', () => {
  const raw = [
    { role: 'user', content: 'start', _msg_id: 'u0' },
    { role: 'assistant', content: 'working', _msg_id: 'a0', run_id: 'r1' },
    // Empty/whitespace injection: must be skipped by upsert, starts still matches ref
    { role: 'user', arrival: 'injection', client_msg_id: 'empty-1', content: '   ' },
    // Block A (index 1): only client_msg_id 'c1'
    { role: 'user', arrival: 'injection', client_msg_id: 'c1', content: 'first c1' },
    // Block B (index 2): only _msg_id 'm1'
    { role: 'user', arrival: 'injection', _msg_id: 'm1', content: 'first m1' },
    // Missing IDs: must append two separate blocks without collapsing
    { role: 'user', arrival: 'injection', content: 'anon-1' },
    { role: 'user', arrival: 'injection', content: 'anon-2' },
    // Cross-key match: has BOTH c1 and m1 -> must match minimum index (Block A, NOT Block B)
    { role: 'user', arrival: 'injection', client_msg_id: 'c1', _msg_id: 'm1', content: 'merged into A' },
    // Overwrite Block A with client_msg_id='c1' and _msg_id=undefined -> erases message:m1 from Block A!
    { role: 'user', arrival: 'injection', client_msg_id: 'c1', content: 'A cleared m1' },
    // Now incoming _msg_id='m1' MUST match Block B (not Block A, whose _msg_id was cleared to undefined)!
    { role: 'user', arrival: 'injection', _msg_id: 'm1', content: 'updated B after A cleared m1' },
    // Metadata client_msg_id survival: Block C gets client_msg_id via metadata + _msg_id='m2'
    { role: 'user', arrival: 'injection', metadata: { client_msg_id: 'meta-c2' }, _msg_id: 'm2', content: 'meta-1' },
    // Update Block C by _msg_id='m2' without client_msg_id -> merged still keeps metadata.client_msg_id='meta-c2'
    { role: 'user', arrival: 'injection', _msg_id: 'm2', content: 'meta-2' },
    // Subsequent update by client_msg_id='meta-c2' MUST still hit Block C!
    { role: 'user', arrival: 'injection', client_msg_id: 'meta-c2', content: 'meta-3' },
    // Image-only injection (non-empty via injectionText fallback)
    { role: 'user', arrival: 'injection', id: 'img-id', content: [{ type: 'image_url', image_url: { url: 'x' } }] },
    { role: 'user', arrival: 'injection', id: 'img-id', content: [{ type: 'image_url', image_url: { url: 'y' } }] },
    { role: 'assistant', content: 'done', _msg_id: 'a1', run_id: 'r1' },
  ];

  assertFullParity(raw, 'injection-edges');

  const local = rawMessagesToLocal(raw);
  const injBlocks = local[1].blocks.filter((b) => b.type === 'user_injection');
  assert.equal(injBlocks.length, 6);
  assert.equal(injBlocks[0].content, 'A cleared m1');
  assert.equal(injBlocks[0]._msg_id, undefined);
  assert.equal(injBlocks[1].content, 'updated B after A cleared m1');
  assert.equal(injBlocks[2].content, 'anon-1');
  assert.equal(injBlocks[3].content, 'anon-2');
  assert.equal(injBlocks[4].content, 'meta-3');
  assert.equal(injBlocks[5].content[0].image_url.url, 'y');
});

test('run_id boundary splitting: leading orphan tools, late run_id, numeric/string run_id, multiple runs', () => {
  const raw = [
    // Orphan tool before any assistant
    { role: 'tool', content: '{"orphan":true}' },
    // Assistants with null/undefined run_id
    { role: 'assistant', content: 'step 0', _msg_id: 'a0' },
    { role: 'assistant', content: 'step 1', run_id: null, _msg_id: 'a1' },
    // First non-null run_id (numeric 100) attaches to current group without splitting
    { role: 'assistant', content: 'step 2', run_id: 100, _msg_id: 'a2' },
    // String '100' matches String(100) -> stays in same group
    { role: 'assistant', content: 'step 3', run_id: '100', _msg_id: 'a3' },
    // Null run_id inside run 100 stays in same group
    { role: 'assistant', content: 'step 4', run_id: null, _msg_id: 'a4' },
    // Different run_id '101' splits into a new bubble
    { role: 'assistant', content: 'run 101 start', run_id: '101', _msg_id: 'a5' },
    // Meta user does not split assistant group
    { role: 'user', isMeta: true, content: 'hidden meta' },
    { role: 'assistant', content: 'run 101 cont', run_id: 101, _msg_id: 'a6' },
    // Run 102 splits again
    { role: 'assistant', content: 'run 102', run_id: '102', _msg_id: 'a7' },
    // Trigger task_event starts independent bubble
    { role: 'user', isMeta: true, kind: 'task_event', arrival: 'trigger', _msg_id: 'te-trig', content: 'Triggered' },
  ];

  assertFullParity(raw, 'run-id-boundaries');

  const local = rawMessagesToLocal(raw);
  assert.equal(local.length, 4);
  assert.equal(local[0].run_id, '100');
  assert.equal(local[0]._key, 0);
  assert.equal(local[1].run_id, 101);
  assert.equal(local[1]._key, 6);
  assert.equal(local[2].run_id, '102');
  assert.equal(local[2]._key, 9);
  assert.equal(local[3].role, 'task_event');
});

test('serverMessageToLocal provider_activity scope parity (undefined vs null vs string)', () => {
  const cases = [
    {
      role: 'assistant',
      content: 'hi',
      metadata: {
        responses_display: [
          { event: 'hosted_tool', id: 'h1', type: 'web_search', status: 'in_progress' },
          { event: 'hosted_tool', id: 'h1', type: 'provider_activity', status: 'completed' },
          { event: 'citations', urls: ['https://u1'] },
          { event: 'citations', urls: ['https://u2'] },
          { event: 'unknown', id: 'ignored' },
        ],
      },
    },
    {
      role: 'assistant',
      _msg_id: null,
      content: 'null-id',
      metadata: {
        responses_display: [{ event: 'hosted_tool', item_id: 'i1', provider_type: 'code_interpreter' }],
      },
    },
    {
      role: 'assistant',
      _msg_id: 'msg-9',
      content: 'str-id',
      metadata: {
        responses_display: [
          { event: 'hosted_tool', id: 'h1', type: 'web_search', status: 'in_progress' },
          { event: 'hosted_tool', id: 'h1', status: 'completed' },
        ],
      },
    },
  ];
  for (const msg of cases) {
    assert.deepEqual(serverMessageToLocal(msg), refServerMessageToLocal(msg));
  }
});

test('coalesceAssistantTurn & index mapping helpers parity', () => {
  const raw = [
    { role: 'user', content: 'q1', _msg_id: 'u1' },
    {
      role: 'assistant',
      content: '',
      _msg_id: 'a1',
      run_id: 'r1',
      tool_calls: [{ id: 'tc1', function: { name: 'ls', arguments: {} } }],
    },
    { role: 'tool', content: 'plain text result' },
    { role: 'assistant', content: 'ans1', _msg_id: 'a2', run_id: 'r1' },
    { role: 'user', content: 'q2', _msg_id: 'u2' },
    { role: 'assistant', content: 'ans2', run_id: 'r2' }, // no _msg_id
  ];

  assert.deepEqual(coalesceAssistantTurn(raw.slice(1, 4)), refCoalesceAssistantTurn(raw.slice(1, 4)));
  const aMap = mapRawMessageIndexToLocalAssistantIndex(raw);
  assert.equal(aMap.get(1), 1);
  assert.equal(aMap.get(2), 1);
  assert.equal(aMap.get(3), 1);
  assert.equal(aMap.get(5), 3);
  assert.equal(resolveLocalAssistantIndexFromRawUsageIndex(aMap, 3), 1);
  assert.equal(rawCoversExclusiveEndToLocalInsertBeforeIndex(raw, 4), 2);
  assert.equal(rawCoversExclusiveEndToLocalInsertBeforeIndex(raw, 99), null);
  assertFullParity(raw, 'helpers-parity');
});

test('seeded fuzz differential parity across 60 synthetic conversations', () => {
  // Deterministic Mulberry32 PRNG
  let seed = 0x20261202;
  function rand() {
    seed |= 0;
    seed = (seed + 0x6d2b79f5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  }
  function pick(arr) {
    return arr[Math.floor(rand() * arr.length)];
  }

  const clientIds = ['c1', 'c2', 'c3', undefined];
  const msgIds = ['m1', 'm2', 'm3', undefined];
  const runIds = ['r1', 'r2', 1, 2, null, undefined];

  for (let conv = 0; conv < 60; conv++) {
    const raw = [];
    const len = 10 + Math.floor(rand() * 35);
    for (let i = 0; i < len; i++) {
      const r = rand();
      if (r < 0.08) {
        raw.push({
          role: 'system',
          content:
            rand() < 0.7
              ? `Message metadata (not user speech): sent_at=2026-12-02T00:00:${String(i).padStart(2, '0')}Z; device_id=d${conv}`
              : 'plain system',
        });
      } else if (r < 0.2) {
        raw.push({ role: 'user', content: `user-${conv}-${i}`, _msg_id: `u-${i}` });
      } else if (r < 0.25) {
        raw.push({ role: 'user', isMeta: true, content: 'meta-hidden' });
      } else if (r < 0.32) {
        raw.push({
          role: 'user',
          isMeta: true,
          kind: 'task_event',
          arrival: rand() < 0.6 ? 'injection' : 'trigger',
          _msg_id: `te-${i}`,
          content: `task-${i}`,
          task_event: { id: i },
        });
      } else if (r < 0.48) {
        const cid = pick(clientIds);
        const mid = pick(msgIds);
        const useMetaCid = rand() < 0.25 && cid;
        raw.push({
          role: 'user',
          arrival: 'injection',
          ...(cid && !useMetaCid ? { client_msg_id: cid } : null),
          ...(useMetaCid ? { metadata: { client_msg_id: cid } } : null),
          ...(mid ? { _msg_id: mid } : null),
          content: rand() < 0.15 ? '  ' : `inj-${conv}-${i}`,
        });
      } else if (r < 0.54) {
        raw.push({ role: 'tool', content: rand() < 0.5 ? JSON.stringify({ stray: i }) : 'raw-stray' });
      } else {
        const numTools = rand() < 0.5 ? 0 : 1 + Math.floor(rand() * 3);
        const toolCalls = [];
        for (let t = 0; t < numTools; t++) {
          const toolName = pick(['search', 'read', 'start_doc_recording', 'stop_doc_recording', '']);
          toolCalls.push({
            id: rand() < 0.8 ? `tc-${i}-${t}` : null,
            function: { name: toolName, arguments: rand() < 0.5 ? `{"t":${t}}` : { t } },
          });
        }
        const numActs = rand() < 0.45 ? 0 : 1 + Math.floor(rand() * 4);
        const acts = [];
        for (let a = 0; a < numActs; a++) {
          acts.push({
            event: pick(['hosted_tool', 'citations', 'other']),
            ...(rand() < 0.7 ? { id: pick(['act-1', 'act-2', 'act-3']) } : null),
            ...(rand() < 0.3 ? { item_id: 'item-1' } : null),
            type: pick(['web_search', 'provider_activity', 'code_interpreter']),
            status: pick(['in_progress', 'completed']),
            seq: a,
          });
        }
        raw.push({
          role: 'assistant',
          content: rand() < 0.3 ? '' : `asst-${conv}-${i}`,
          ...(rand() < 0.7 ? { _msg_id: `a-${conv}-${i}` } : null),
          run_id: pick(runIds),
          ...(rand() < 0.2 ? { reasoning_content: `think-${i}`, reasoning_seconds: rand() < 0.5 ? 2.1 : 0 } : null),
          metadata: {
            ...(rand() < 0.5 ? { llm: { model: 'm', tokens: i } } : null),
            ...(acts.length ? { responses_display: acts } : null),
            ...(rand() < 0.15 ? { audio: { id: i } } : null),
            ...(rand() < 0.15 ? { background_event_anchor: `anc-${i}` } : null),
          },
          ...(toolCalls.length ? { tool_calls: toolCalls } : null),
        });
        // Occasionally omit the last tool result to exercise unpaired tool_calls
        const paired = rand() < 0.2 ? Math.max(0, numTools - 1) : numTools;
        for (let t = 0; t < paired; t++) {
          raw.push({
            role: 'tool',
            content: rand() < 0.6 ? JSON.stringify({ ok: true, t }) : rand() < 0.5 ? 'text-res' : '',
          });
        }
      }
    }
    assertFullParity(raw, `fuzz-conv=${conv}`);
  }
});

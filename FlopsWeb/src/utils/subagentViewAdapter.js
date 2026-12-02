import { rawMessagesToLocal } from './messageTransform.js';
import { safeHostedArguments, safeHostedResult } from '../flops-chat-ui/ToolBlock/hostedToolDisplay.js';
import { resolveSubagentThinkingClosed } from '../flops-chat-ui/utils/thinkingBlockState.js';

const NATIVE_TYPES = new Set(['codex', 'claude', 'cursor', 'agy']);
const TOOL_STATUS = { completed: 'completed', done: 'completed', in_progress: 'running', searching: 'running', interpreting: 'running', failed: 'failed', incomplete: 'incomplete', cancelled: 'cancelled' };
const TERMINAL_STATUSES = new Set(['completed', 'done', 'failed', 'incomplete', 'cancelled']);
const ALIAS_KEYS = ['id', 'item_id', 'call_id'];
const isCount = value => Number.isSafeInteger(value) && value >= 0;

function findRoot(parent, idx) {
  let root = idx;
  while (parent[root] !== root) root = parent[root];
  while (parent[idx] !== root) {
    const next = parent[idx];
    parent[idx] = root;
    idx = next;
  }
  return root;
}

function mergeActivityRecords(previous, next) {
  return {
    ...previous,
    ...next,
    arguments: { ...safeHostedArguments(previous.arguments), ...safeHostedArguments(next.arguments) },
    result: { ...safeHostedResult(previous.result), ...safeHostedResult(next.result) },
    status:
      TERMINAL_STATUSES.has(previous.status) && !TERMINAL_STATUSES.has(next.status)
        ? previous.status
        : next.status ?? previous.status,
  };
}

// Display data only. Never inspect native Responses history, opaque reasoning, or tool_calls.
export function researchUsageDisplay(usage, searchPerformed) {
  const final = usage?.cost_status === 'final' && isCount(usage?.cost_in_usd_ticks);
  const cost = final ? `实际费用 $${(usage.cost_in_usd_ticks / 1e10).toFixed(6)}` : '最终费用未确认';
  const counts = [['x_search_calls', '搜索调用'], ['x_posts_fetched', '帖子'], ['x_users_fetched', '用户资料']]
    .filter(([key]) => isCount(usage?.[key])).map(([key, label]) => `${label} ${usage[key]}`);
  const details = [cost, ...counts];
  if (searchPerformed !== true) details.push('尚未确认执行 X 检索，不能视为最新搜索结果。');
  if (!final) details.push('中断或停止本地任务不保证上游停费，请以 xAI Console 账单为准。');
  return { usageHint: [cost, counts[0]].filter(Boolean).join(' · '), usageHoverTitle: details.join('\n') };
}

function safeSources(values) {
  return (Array.isArray(values) ? values : []).flatMap(source => {
    try {
      const url = new URL(source?.url);
      if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) return [];
      return [{ url: url.href, title: typeof source.title === 'string' ? source.title : url.href }];
    } catch { return []; }
  });
}

export function researchActivityBlocks(display) {
  const records = [];
  const parent = [];
  const identities = new Map();
  for (const event of Array.isArray(display) ? display : []) {
    if (!event || (event.event !== 'hosted_tool' && event.event !== 'citations')) continue;
    // A local list key is not a provider call ID. Anonymous events are not merged by guesswork.
    const aliases = [];
    for (let k = 0; k < ALIAS_KEYS.length; k++) {
      const key = ALIAS_KEYS[k];
      if (event[key] != null) aliases.push(`${event.event}:id:${event[key]}`);
    }
    if (Number.isInteger(event.output_index)) {
      aliases.push(`${event.event}:output:${event.output_index}`, `${event.event}:id:${event.output_index}`);
    }
    const matches = [];
    for (let a = 0; a < aliases.length; a++) {
      const rawTarget = identities.get(aliases[a]);
      if (rawTarget === undefined) continue;
      const root = findRoot(parent, rawTarget);
      if (!matches.includes(root)) matches.push(root);
    }
    if (matches.length > 1) matches.sort((a, b) => a - b);
    const index = matches[0];
    if (index !== undefined) {
      let merged = {};
      for (let m = 0; m < matches.length; m++) {
        merged = mergeActivityRecords(merged, records[matches[m]]);
      }
      records[index] = mergeActivityRecords(merged, event);
      for (let m = 1; m < matches.length; m++) {
        const other = matches[m];
        parent[other] = index;
        records[other] = null;
      }
      for (let a = 0; a < aliases.length; a++) identities.set(aliases[a], index);
    } else {
      const newIdx = records.length;
      parent.push(newIdx);
      records.push({ ...event });
      for (let a = 0; a < aliases.length; a++) identities.set(aliases[a], newIdx);
    }
  }
  return records.filter(Boolean).flatMap(event => {
    const citations = safeSources(event.event === 'citations' ? event.citations : event.sources);
    const sources = citations.length ? [{ type: 'provider_activity', activity: { event: 'citations', citations } }] : [];
    if (event.event === 'citations') return sources;
    const activity = {};
    for (const key of ['id', 'item_id', 'call_id', 'output_index', 'name', 'status', 'provider']) {
      if (typeof event[key] === 'string' || (key === 'output_index' && Number.isInteger(event[key]))) activity[key] = event[key];
    }
    const type = event.provider_type || event.type;
    if (typeof type === 'string' && type !== 'provider_activity') activity.type = type;
    const args = { ...safeHostedArguments({ query: event.query }), ...safeHostedArguments(event.arguments) };
    const result = safeHostedResult(event.result);
    if (typeof args.query === 'string') activity.query = args.query;
    const block = {
      type: 'tool', execution: 'server',
      tool_name: activity.name || activity.type || 'hosted_tool',
      status: TOOL_STATUS[activity.status] || 'unknown', provider_activity: activity,
      ...(Object.keys(args).length ? { arguments: JSON.stringify(args) } : {}),
      ...(Object.keys(result).length ? { result: JSON.stringify(result) } : {}),
    };
    // No invented arguments/results, local execution identity, elapsed time, or terminal completion.
    return [block, ...sources];
  });
}

function researchMessages(raw, data) {
  const lastAssistant = raw.findLastIndex(message => message?.role === 'assistant');
  return raw.flatMap((message, index) => {
    if (message?.role === 'user') return rawMessagesToLocal([message]);
    if (message?.role !== 'assistant') return [];
    const meta = message.metadata || {};
    const blocks = [];
    if (meta.reasoning_kind === 'summary' && typeof message.reasoning_content === 'string' && message.reasoning_content.trim()) {
      blocks.push({ type: 'thinking', content: message.reasoning_content, label: '研究过程摘要', preserveVisibility: true, closed: !meta.live_research });
    }
    blocks.push(...researchActivityBlocks(meta.responses_display));
    if (typeof message.content === 'string' && message.content.trim()) blocks.push({ type: 'text', content: message.content });
    const latest = index === lastAssistant;
    const usage = meta.x_research_usage ?? (latest ? data?.research_usage : null);
    return [{ role: 'assistant', content: message.content || '', blocks,
      _msg_id: message._msg_id, run_id: message.run_id,
      ...researchUsageDisplay(usage, meta.search_performed ?? (latest ? data?.search_performed : undefined)),
    }];
  });
}

/** All viewers return the same ChatMessageList messages. The adapters own format differences. */
export function adaptSubagentView({ agentType, data, rawMessages }) {
  if (!data || data.status === 'needs_authorization') return [];
  if (NATIVE_TYPES.has(agentType)) {
    const filtered = (Array.isArray(data.agent_blocks) ? data.agent_blocks : []).flatMap(block => {
      if (!block || typeof block !== 'object') return [];
      if (block.type === 'tool' || block.tool_name) return [{ ...block }];
      if (typeof block.content !== 'string' || !block.content.trim()) return [];
      return [{ ...block, type: block.type === 'thinking' ? 'thinking' : 'text' }];
    });
    const blocks = filtered.map((block, index) => (
      block.type === 'thinking'
        ? {
            ...block,
            closed: resolveSubagentThinkingClosed(filtered, index, Boolean(data.running)),
            preserveVisibility: block.preserveVisibility ?? true,
          }
        : block
    ));
    const preview = typeof data.prompt_preview === 'string' && data.prompt_preview.trim()
      ? [{ role: 'user', content: `任务预览：\n${data.prompt_preview}` }] : [];
    return [...preview, ...(blocks.length ? [{ role: 'assistant', blocks, content: '' }] : [])];
  }
  const raw = rawMessages ?? data.messages_full ?? data.messages ?? [];
  return agentType === 'grok' ? researchMessages(raw, data) : rawMessagesToLocal(raw);
}

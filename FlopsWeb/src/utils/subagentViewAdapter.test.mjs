import test from 'node:test';
import assert from 'node:assert/strict';

import { researchActivityBlocks, adaptSubagentView } from './subagentViewAdapter.js';
import { safeHostedArguments, safeHostedResult } from '../flops-chat-ui/ToolBlock/hostedToolDisplay.js';

const TOOL_STATUS = {
  completed: 'completed',
  done: 'completed',
  in_progress: 'running',
  searching: 'running',
  interpreting: 'running',
  failed: 'failed',
  incomplete: 'incomplete',
  cancelled: 'cancelled',
};

function refSafeSources(values) {
  return (Array.isArray(values) ? values : []).flatMap((source) => {
    try {
      const url = new URL(source?.url);
      if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) return [];
      return [{ url: url.href, title: typeof source.title === 'string' ? source.title : url.href }];
    } catch {
      return [];
    }
  });
}

/** Exact pre-optimization reference implementation of researchActivityBlocks (with full-Map rescan). */
function refResearchActivityBlocks(display) {
  const records = [];
  const identities = new Map();
  for (const event of Array.isArray(display) ? display : []) {
    if (!event || !['hosted_tool', 'citations'].includes(event.event)) continue;
    const aliases = ['id', 'item_id', 'call_id']
      .filter((key) => event[key] != null)
      .map((key) => `${event.event}:id:${event[key]}`);
    if (Number.isInteger(event.output_index)) {
      aliases.push(`${event.event}:output:${event.output_index}`, `${event.event}:id:${event.output_index}`);
    }
    const matches = [...new Set(aliases.map((key) => identities.get(key)).filter((v) => v !== undefined))].sort(
      (a, b) => a - b,
    );
    const index = matches[0];
    for (const alias of aliases) identities.set(alias, index ?? records.length);
    if (index !== undefined) {
      records[index] = [...matches.map((n) => records[n]), event].reduce(
        (previous, next) => ({
          ...previous,
          ...next,
          arguments: { ...safeHostedArguments(previous.arguments), ...safeHostedArguments(next.arguments) },
          result: { ...safeHostedResult(previous.result), ...safeHostedResult(next.result) },
          status:
            ['completed', 'done', 'failed', 'incomplete', 'cancelled'].includes(previous.status) &&
            !['completed', 'done', 'failed', 'incomplete', 'cancelled'].includes(next.status)
              ? previous.status
              : next.status ?? previous.status,
        }),
        {},
      );
      for (const [alias, target] of identities) if (matches.includes(target)) identities.set(alias, index);
      for (const other of matches.slice(1)) records[other] = null;
    } else {
      records.push({ ...event });
    }
  }
  return records.filter(Boolean).flatMap((event) => {
    const citations = refSafeSources(event.event === 'citations' ? event.citations : event.sources);
    const sources = citations.length ? [{ type: 'provider_activity', activity: { event: 'citations', citations } }] : [];
    if (event.event === 'citations') return sources;
    const activity = {};
    for (const key of ['id', 'item_id', 'call_id', 'output_index', 'name', 'status', 'provider']) {
      if (typeof event[key] === 'string' || (key === 'output_index' && Number.isInteger(event[key]))) {
        activity[key] = event[key];
      }
    }
    const type = event.provider_type || event.type;
    if (typeof type === 'string' && type !== 'provider_activity') activity.type = type;
    const args = { ...safeHostedArguments({ query: event.query }), ...safeHostedArguments(event.arguments) };
    const result = safeHostedResult(event.result);
    if (typeof args.query === 'string') activity.query = args.query;
    const block = {
      type: 'tool',
      execution: 'server',
      tool_name: activity.name || activity.type || 'hosted_tool',
      status: TOOL_STATUS[activity.status] || 'unknown',
      provider_activity: activity,
      ...(Object.keys(args).length ? { arguments: JSON.stringify(args) } : {}),
      ...(Object.keys(result).length ? { result: JSON.stringify(result) } : {}),
    };
    return [block, ...sources];
  });
}

test('transitive 3-way alias merge, output_index/id collision, terminal status & anonymous events parity', () => {
  const display = [
    // Record 0: only id='A'
    { event: 'hosted_tool', id: 'A', type: 'web_search', status: 'in_progress', arguments: { q: 'first' } },
    // Record 1: anonymous (must NOT merge with anything)
    { event: 'hosted_tool', type: 'code_interpreter', status: 'in_progress', query: 'anon-1' },
    // Record 2: only item_id='B'
    { event: 'hosted_tool', item_id: 'B', type: 'web_search', status: 'completed', result: { count: 2 } },
    // Record 3: only call_id='C' and output_index=7
    { event: 'hosted_tool', call_id: 'C', output_index: 7, type: 'web_search', status: 'searching', arguments: { page: 2 } },
    // Event merges Record 2 (B) and Record 3 (C) into index 2
    { event: 'hosted_tool', item_id: 'B', call_id: 'C', status: 'in_progress', arguments: { step: 2 } },
    // Event merges Record 0 (A) and Record 2 (via C, which now points transitively to 2 -> should merge into 0!)
    { event: 'hosted_tool', id: 'A', call_id: 'C', status: 'searching', result: { extra: true } },
    // Subsequent event referencing output_index=7 (originally on Record 3 -> 2 -> 0) MUST hit Record 0!
    {
      event: 'hosted_tool',
      output_index: 7,
      status: 'in_progress', // must NOT regress terminal 'completed' from Record 2
      sources: [
        { url: 'https://good.example/1', title: 'Good' },
        { url: 'javascript:alert(1)', title: 'Bad' },
        { url: 'https://user:pass@bad.example/2', title: 'Creds' },
      ],
    },
    // Second anonymous event: stays separate
    { event: 'hosted_tool', type: 'code_interpreter', status: 'completed', query: 'anon-2' },
    // Citations event + ignored event
    { event: 'ignored', id: 'A' },
    { event: 'citations', id: 'cit-1', citations: [{ url: 'https://cite.example/a', title: 'Cite A' }] },
  ];

  // Prefix-by-prefix streaming parity
  for (let len = 1; len <= display.length; len++) {
    assert.deepEqual(
      researchActivityBlocks(display.slice(0, len)),
      refResearchActivityBlocks(display.slice(0, len)),
      `prefix=${len}`,
    );
  }

  const out = researchActivityBlocks(display);
  const tools = out.filter((b) => b.type === 'tool');
  assert.equal(tools.length, 3); // merged A+B+C, anon-1, anon-2
  assert.equal(tools[0].status, 'completed'); // terminal status preserved against late in_progress
});

test('adaptSubagentView parity across grok, native, and needs_authorization', () => {
  assert.deepEqual(adaptSubagentView({ agentType: 'grok', data: { status: 'needs_authorization' } }), []);

  const grokRaw = [
    { role: 'user', content: 'Check X posts', _msg_id: 'u1' },
    {
      role: 'assistant',
      content: 'Findings',
      _msg_id: 'a1',
      run_id: 'r1',
      reasoning_content: 'Summary thought',
      metadata: {
        reasoning_kind: 'summary',
        live_research: true,
        responses_display: [
          { event: 'hosted_tool', id: 'x1', type: 'x_search', status: 'in_progress', query: 'flops' },
          { event: 'hosted_tool', id: 'x1', status: 'completed', result: { n: 5 } },
        ],
      },
    },
  ];
  const adapted = adaptSubagentView({ agentType: 'grok', data: { search_performed: true }, rawMessages: grokRaw });
  assert.equal(adapted.length, 2);
  assert.equal(adapted[1].blocks[0].type, 'thinking');
  assert.equal(adapted[1].blocks[0].closed, false);
  assert.equal(adapted[1].blocks[1].type, 'tool');
  assert.equal(adapted[1].blocks[1].status, 'completed');
});

test('seeded fuzz differential parity across 60 synthetic research activity streams', () => {
  let seed = 0x142026;
  const rand = () => {
    seed |= 0;
    seed = (seed + 0x6d2b79f5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
  const pick = (arr) => arr[Math.floor(rand() * arr.length)];

  const ids = ['k1', 'k2', 'k3', 'k4', 'k5', 'k6', 0, 1, null, undefined];
  const statuses = ['in_progress', 'searching', 'interpreting', 'completed', 'done', 'failed', 'cancelled', undefined];

  for (let trial = 0; trial < 60; trial++) {
    const len = 10 + Math.floor(rand() * 45);
    const display = [];
    for (let i = 0; i < len; i++) {
      const evType = pick(['hosted_tool', 'hosted_tool', 'hosted_tool', 'citations', 'other']);
      const ev = {
        event: evType,
        ...(rand() < 0.55 ? { id: pick(ids) } : null),
        ...(rand() < 0.4 ? { item_id: pick(ids) } : null),
        ...(rand() < 0.4 ? { call_id: pick(ids) } : null),
        ...(rand() < 0.3 ? { output_index: Math.floor(rand() * 5) } : null),
        type: pick(['web_search', 'x_search', 'provider_activity', 'code_interpreter']),
        status: pick(statuses),
        ...(rand() < 0.4 ? { arguments: { step: i, q: `q-${i}` } } : null),
        ...(rand() < 0.35 ? { result: { idx: i } } : null),
        ...(rand() < 0.25 ? { query: `query-${i}` } : null),
        ...(rand() < 0.25
          ? {
              [evType === 'citations' ? 'citations' : 'sources']: [
                { url: `https://ex.test/${trial}/${i}`, title: `T${i}` },
                { url: 'ftp://ignored.test/x', title: 'skip' },
              ],
            }
          : null),
      };
      display.push(ev);
    }
    assert.deepEqual(researchActivityBlocks(display), refResearchActivityBlocks(display), `trial=${trial}`);
  }
});

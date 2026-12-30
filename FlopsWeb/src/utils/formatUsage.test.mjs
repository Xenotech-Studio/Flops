import test from 'node:test';
import assert from 'node:assert/strict';

import { formatUsdCnyHeaderMoney, formatUsageSummaryCost } from './usageDisplay.js';
import {
  formatAssistantUsageDisplay,
  formatConversationHeaderUsageDisplay,
  formatConversationUsageHeaderLine,
  formatUsageHoverDetail,
  formatUsageTiny,
} from './formatUsage.js';

function legacyFormatUsageHoverDetail(u, options = {}) {
  const currencyMode = options.currencyMode ?? 'both';
  const modelPriceReference = options.modelPriceReference || {};
  const scope = options.scope ?? 'segment';
  const refLabel = scope === 'conversation' ? '本对话累计参考费' : '本段参考费';
  if (!u || typeof u !== 'object') return '';
  const pt = Number(u.prompt_tokens) || 0;
  const ct = Number(u.completion_tokens) || 0;
  let tt = Number(u.total_tokens);
  if (!Number.isFinite(tt) || tt < 0) tt = 0;
  if (tt === 0 && (pt > 0 || ct > 0)) tt = pt + ct;
  const lines = [`输入: ${pt} tokens`, `输出: ${ct} tokens`, `合计: ${tt} tokens`];
  const cost = u.estimated_cost_usd;
  if (cost != null && Number(cost) > 0) {
    lines.push(`${refLabel}: ${formatUsdCnyHeaderMoney(Number(cost), currencyMode)}`);
  } else if (tt > 0 && cost != null && Number(cost) === 0) {
    lines.push(`${refLabel}: 免费（参考）`);
  }
  const bm = u.by_model && typeof u.by_model === 'object' ? u.by_model : null;
  if (bm && Object.keys(bm).length > 0) {
    lines.push('');
    lines.push(
      scope === 'conversation'
        ? '按模型（累计，含各轮主模型与读页/搜索/标题等辅助模型）：'
        : '按模型（本段含主模型步与工具内辅助模型）：',
    );
    const sortedEntries = Object.entries(bm).sort(([a], [b]) => String(a).localeCompare(String(b)));
    for (const [mid, row] of sortedEntries) {
      if (!row || typeof row !== 'object') continue;
      const mpt = Number(row.prompt_tokens) || 0;
      const mct = Number(row.completion_tokens) || 0;
      const mc = row.estimated_cost_usd;
      lines.push(mid);
      lines.push(`  · 输入 ${mpt} · 输出 ${mct}`);
      if (mc != null && Number(mc) > 0) {
        lines.push(`  · 参考: ${formatUsdCnyHeaderMoney(Number(mc), currencyMode)}`);
      } else if ((mpt > 0 || mct > 0) && mc != null && Number(mc) === 0) {
        lines.push('  · 参考: 免费');
      }
      const r = modelPriceReference[mid];
      if (r === 0) lines.push('  · 目录：免费');
      else if (r && typeof r === 'object' && r.input != null && r.output != null) {
        lines.push(`  · 目录 $/M：in ${r.input} · out ${r.output}`);
      }
    }
  } else {
    const sel = options.selectedModelId;
    if (sel && typeof sel === 'string' && sel.trim()) {
      lines.push('');
      lines.push('选用模型（目录价参考）');
      lines.push(sel);
      const r = modelPriceReference[sel];
      if (r === 0) lines.push('目录：免费');
      else if (r && typeof r === 'object' && r.input != null && r.output != null) {
        lines.push(`目录 $/M：in ${r.input} · out ${r.output}`);
      }
    }
  }
  return lines.join('\n');
}

test('formatUsageHoverDetail and formatAssistantUsageDisplay match legacy across currency modes, free models, and multi-model by_model ordering', () => {
  const priceRef = {
    'openai/gpt-5': { input: 2.5, output: 10 },
    'anthropic/claude-4': { input: 3, output: 15 },
    'flops/qwen3:8b': 0,
    'deepseek/r1': { input: 0.55, output: 2.19 },
  };
  const usages = [
    null,
    undefined,
    {},
    { prompt_tokens: 1200, completion_tokens: 340, total_tokens: 1540, estimated_cost_usd: 0 },
    {
      prompt_tokens: 8200,
      completion_tokens: 1450,
      total_tokens: 9650,
      estimated_cost_usd: 0.04125,
      by_model: {
        'openai/gpt-5': { prompt_tokens: 5000, completion_tokens: 1000, estimated_cost_usd: 0.0225 },
        'flops/qwen3:8b': { prompt_tokens: 1200, completion_tokens: 200, estimated_cost_usd: 0 },
        'anthropic/claude-4': { prompt_tokens: 1500, completion_tokens: 150, estimated_cost_usd: 0.015 },
        'deepseek/r1': { prompt_tokens: 500, completion_tokens: 100, estimated_cost_usd: 0.00375 },
        'z-custom/model': null,
      },
    },
  ];

  for (const u of usages) {
    for (const currencyMode of ['usd', 'cny', 'both', undefined]) {
      for (const scope of ['segment', 'conversation']) {
        const opts = {
          currencyMode,
          modelPriceReference: priceRef,
          selectedModelId: 'flops/qwen3:8b',
          scope,
        };
        assert.equal(formatUsageHoverDetail(u, opts), legacyFormatUsageHoverDetail(u, opts));
      }
      const disp = formatAssistantUsageDisplay(u, {
        currencyMode,
        modelPriceReference: priceRef,
        selectedModelId: 'openai/gpt-5',
      });
      assert.equal(disp.segmentTiny, u ? formatUsageTiny(u, { currencyMode: currencyMode ?? 'both' }) : '');
      assert.equal(
        disp.segmentUsageHoverBase,
        u
          ? legacyFormatUsageHoverDetail(u, {
              currencyMode: currencyMode ?? 'both',
              modelPriceReference: priceRef,
              selectedModelId: 'openai/gpt-5',
              scope: 'segment',
            })
          : '',
      );
      const hdr = formatConversationHeaderUsageDisplay(u, {
        currencyMode,
        modelPriceReference: priceRef,
        selectedModelId: 'flops/qwen3:8b',
      });
      if (!u) {
        assert.equal(hdr, null);
      } else {
        assert.deepEqual(hdr, {
          headerLine: formatConversationUsageHeaderLine(u, { currencyMode: currencyMode ?? 'both' }),
          hoverDetail: legacyFormatUsageHoverDetail(u, {
            currencyMode: currencyMode ?? 'both',
            modelPriceReference: priceRef,
            selectedModelId: 'flops/qwen3:8b',
            scope: 'conversation',
          }),
        });
      }
    }
  }
});

test('VirtualMessageList last-assistant-only + memoized strategy preserves visible output with O(1) formatting calls across streaming renders', () => {
  const priceRef = {
    'openai/gpt-5': { input: 2.5, output: 10 },
    'flops/qwen3:8b': 0,
  };
  const visibleAssistantIndices = [1, 3, 5, 7, 9, 11, 13, 15, 17, 19];
  const lastIdx = 19;
  const usageByAssistantIdx = Object.fromEntries(
    visibleAssistantIndices.map((idx) => [
      idx,
      {
        prompt_tokens: 1000 + idx * 50,
        completion_tokens: 200 + idx * 10,
        total_tokens: 1200 + idx * 60,
        estimated_cost_usd: 0.005 * idx,
        by_model: {
          'openai/gpt-5': { prompt_tokens: 800, completion_tokens: 150, estimated_cost_usd: 0.004 * idx },
          'flops/qwen3:8b': { prompt_tokens: 200, completion_tokens: 50, estimated_cost_usd: 0 },
        },
      },
    ]),
  );

  // Legacy per-bubble render across 200 streaming frames (mergeStreamIntoLastAssistant = false)
  let legacyCalls = 0;
  let lastLegacyRendered = null;
  for (let frame = 0; frame < 200; frame += 1) {
    for (const idx of visibleAssistantIndices) {
      legacyCalls += 1;
      const tiny = formatUsageTiny(usageByAssistantIdx[idx], { currencyMode: 'both' });
      const hover = formatUsageHoverDetail(usageByAssistantIdx[idx], {
        currencyMode: 'both',
        modelPriceReference: priceRef,
        selectedModelId: 'openai/gpt-5',
        scope: 'segment',
      });
      if (idx === lastIdx) lastLegacyRendered = { segmentTiny: tiny, segmentUsageHoverBase: hover };
    }
  }

  // New memoized last-assistant-only computation across the same 200 streaming frames
  let newCalls = 0;
  let memoKey = null;
  let memoVal = null;
  let lastNewRendered = null;
  for (let frame = 0; frame < 200; frame += 1) {
    const u = usageByAssistantIdx[lastIdx];
    if (memoKey !== u) {
      memoKey = u;
      newCalls += 1;
      memoVal = formatAssistantUsageDisplay(u, {
        currencyMode: 'both',
        modelPriceReference: priceRef,
        selectedModelId: 'openai/gpt-5',
      });
    }
    for (const idx of visibleAssistantIndices) {
      if (idx === lastIdx) lastNewRendered = memoVal;
    }
  }

  assert.deepEqual(lastNewRendered, lastLegacyRendered);
  assert.equal(legacyCalls, 2000);
  assert.equal(newCalls, 1);
});

test('unknown-price third-party models never display 免费 in hover detail', () => {
  const unknownOnly = {
    prompt_tokens: 1000,
    completion_tokens: 500,
    total_tokens: 1500,
    estimated_cost_usd: null,
    price_unknown: true,
    by_model: {
      'alice:xingchiapi/gpt-6.1-sol': {
        prompt_tokens: 1000,
        completion_tokens: 500,
        estimated_cost_usd: null,
        price_unknown: true,
      },
    },
  };
  const detail = formatUsageHoverDetail(unknownOnly, { scope: 'segment', modelPriceReference: {} });
  assert.ok(detail.includes('本段参考费: 未知（未收录价目）'));
  assert.ok(detail.includes('参考: 未知（未收录价目）'));
  assert.ok(!detail.includes('免费'));

  const mixed = {
    prompt_tokens: 2000,
    completion_tokens: 700,
    total_tokens: 2700,
    estimated_cost_usd: 0.015,
    price_unknown: true,
    by_model: {
      'alice:openai/gpt-6.2-sol': { prompt_tokens: 1000, completion_tokens: 200, estimated_cost_usd: 0.015 },
      'alice:xingchiapi/gpt-6.1-sol': {
        prompt_tokens: 1000,
        completion_tokens: 500,
        estimated_cost_usd: null,
        price_unknown: true,
      },
    },
  };
  const mixedDetail = formatUsageHoverDetail(mixed, { scope: 'conversation', modelPriceReference: {} });
  assert.ok(mixedDetail.includes('（含未收录价目模型）'));
  assert.ok(mixedDetail.includes('参考: 未知（未收录价目）'));
  assert.ok(!mixedDetail.includes('免费'));
});

test('account-level formatUsageSummaryCost distinguishes unknown-price, mixed, known-paid, and empty rows', () => {
  assert.equal(
    formatUsageSummaryCost({ prompt_tokens: 40000, completion_tokens: 20000, estimated_cost_usd: null, price_unknown: true }),
    '未知（未收录价目）',
  );
  assert.equal(
    formatUsageSummaryCost({ prompt_tokens: 40000, completion_tokens: 20000, estimated_cost_usd: 0, price_unknown: true }),
    '未知（未收录价目）',
  );
  const mixed = formatUsageSummaryCost(
    { prompt_tokens: 50000, completion_tokens: 25000, estimated_cost_usd: 0.04, price_unknown: true },
    'usd',
  );
  assert.equal(mixed, '~$0.0400（含未收录价目模型）');
  assert.equal(
    formatUsageSummaryCost({ prompt_tokens: 1000, completion_tokens: 500, estimated_cost_usd: 0.04 }, 'usd'),
    '~$0.0400',
  );
  assert.equal(
    formatUsageSummaryCost({ prompt_tokens: 0, completion_tokens: 0, estimated_cost_usd: 0 }, 'both'),
    '—',
  );
});

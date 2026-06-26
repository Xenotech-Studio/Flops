import { formatUsdCnyHeaderMoney } from './usageDisplay.js';

/**
 * 展示服务端 usage / 参考价；币种由 currencyMode 控制。
 * 代币侧只展示「已消耗总量」一条数字，金额单独展示，避免冗长。
 */

function totalTokensFromUsage(u) {
  if (!u || typeof u !== 'object') return 0;
  let tt = Number(u.total_tokens);
  if (!Number.isFinite(tt) || tt < 0) tt = 0;
  const pt = Number(u.prompt_tokens) || 0;
  const ct = Number(u.completion_tokens) || 0;
  if (tt === 0 && (pt > 0 || ct > 0)) tt = pt + ct;
  return tt;
}

/** 每条助手回复旁：已耗 token 总数 + 参考价 */
export function formatUsageTiny(u, options) {
  const currencyMode = options?.currencyMode ?? 'both';
  if (!u || typeof u !== 'object') return '';
  const tt = totalTokensFromUsage(u);
  const cost = u.estimated_cost_usd;
  const costStr =
    cost != null && Number(cost) > 0 ? ` · ${formatUsdCnyHeaderMoney(Number(cost), currencyMode)}` : '';
  return `耗 ${tt} tok${costStr}`;
}

/** 长文案：本对话累计（若仍有地方引用） */
export function formatConversationUsageTotal(us, options) {
  const currencyMode = options?.currencyMode ?? 'both';
  if (!us || typeof us !== 'object') return '';
  const tt = totalTokensFromUsage(us);
  const cost = us.estimated_cost_usd;
  const costStr =
    cost != null && Number(cost) > 0 ? ` · ${formatUsdCnyHeaderMoney(Number(cost), currencyMode)}` : '';
  return `本对话耗 ${tt} tok${costStr}（参考）`;
}

/** 顶栏标题旁：对话累计已耗 token + 参考价 */
export function formatConversationUsageHeaderLine(us, options) {
  const currencyMode = options?.currencyMode ?? 'both';
  if (!us || typeof us !== 'object') return '';
  const tt = totalTokensFromUsage(us);
  const money = formatUsdCnyHeaderMoney(us.estimated_cost_usd, currencyMode);
  const tok = `共 ${tt} tok`;
  return money ? `${tok} · ${money}` : tok;
}

/** 目录价说明（$/M tokens），与后端 MODEL_PRICE_REFERENCE 一致 */
function formatCatalogPriceForModel(modelId, modelPriceReference) {
  if (!modelId || !modelPriceReference || typeof modelPriceReference !== 'object') return '';
  const r = modelPriceReference[modelId];
  if (r === 0) return '目录：免费';
  if (r && typeof r === 'object') {
    const inp = r.input;
    const out = r.output;
    if (inp != null && out != null) return `目录 $/M：in ${inp} · out ${out}`;
  }
  return '';
}

/**
 * 悬停详情：输入/输出/合计 token、本段或本对话参考费、按模型拆分及目录价。
 * @param {object} [options]
 * @param {'segment'|'conversation'} [options.scope]
 * @param {Record<string, unknown>} [options.modelPriceReference] 来自 /api/models/config
 * @param {string} [options.selectedModelId] 当前选用模型（无 by_model 时用于展示目录价）
 */
export function formatUsageHoverDetail(u, options = {}) {
  const currencyMode = options.currencyMode ?? 'both';
  const modelPriceReference = options.modelPriceReference || {};
  const scope = options.scope ?? 'segment';
  const refLabel = scope === 'conversation' ? '本对话累计参考费' : '本段参考费';

  if (!u || typeof u !== 'object') return '';
  const pt = Number(u.prompt_tokens) || 0;
  const ct = Number(u.completion_tokens) || 0;
  const tt = totalTokensFromUsage(u);
  const lines = [];
  lines.push(`输入: ${pt} tokens`);
  lines.push(`输出: ${ct} tokens`);
  lines.push(`合计: ${tt} tokens`);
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
        lines.push(`  · 参考: 免费`);
      }
      const cat = formatCatalogPriceForModel(mid, modelPriceReference);
      if (cat) lines.push(`  · ${cat}`);
    }
  } else {
    const sel = options.selectedModelId;
    if (sel && typeof sel === 'string' && sel.trim()) {
      lines.push('');
      lines.push('选用模型（目录价参考）');
      lines.push(sel);
      const cat = formatCatalogPriceForModel(sel, modelPriceReference);
      if (cat) lines.push(cat);
    }
  }
  return lines.join('\n');
}

/**
 * 当前会话若有 active 上下文摘要，返回「按服务端原始消息条数」计的已压缩比例 0–100（null 表示无摘要或未生效）。
 * 与后端语义一致：covers_exclusive_end = e 表示 messages[0..e-1] 已并入摘要，比例 ≈ e / len。
 */
export function getConversationContextCompressMessagePercent(conversation) {
  if (!conversation || typeof conversation !== 'object') return null;
  const aidRaw = conversation.active_context_summary_id;
  const aid = typeof aidRaw === 'string' ? aidRaw.trim() : '';
  const raw = conversation.messages;
  if (!aid || !Array.isArray(raw) || raw.length === 0) return null;
  const sums = conversation.context_summaries;
  const active = Array.isArray(sums) ? sums.find((s) => s && typeof s === 'object' && s.id === aid) : null;
  if (!active) return null;
  const e = active.covers_exclusive_end;
  if (typeof e !== 'number' || !Number.isFinite(e)) return null;
  const ei = Math.floor(e);
  if (ei <= 0 || ei > raw.length) return null;
  const pct = Math.round((ei / raw.length) * 100);
  return Math.min(100, Math.max(0, pct));
}

/** 将正整数格式化为简短中文单位（万），用于 L1 字符提示 */
function approxChineseChars(n) {
  const x = Math.max(0, Math.round(Number(n)));
  if (!Number.isFinite(x)) return '';
  if (x < 10_000) return String(x);
  const wan = x / 10_000;
  const s = wan >= 100 ? wan.toFixed(0) : wan >= 10 ? wan.toFixed(1) : wan.toFixed(2);
  return `${s.replace(/\.0+$/, '').replace(/(\.\d*?)0+$/, '$1')}万`;
}

/**
 * 上下文压缩预算占比。**优先 token 口径**（与服务端压缩判定的真正依据一致——
 * 分子 total_projection_tokens = 摘要注入 + 逐字尾（含 user/tool_call 读时软裁），
 * 分母 verbatim_hard_max_tokens 是「压缩硬上限」而非模型上下文窗口）。
 * 老服务端无 token 字段时回退到旧的字符口径。返回 unit 供展示标注。
 */
function contextProjectionCombinedTotals(projection) {
  if (!projection || typeof projection !== 'object') return null;

  // —— 优先 token 口径（判定真正依据）——
  const totalTok = Number(projection.total_projection_tokens);
  const hardTok = Number(projection.verbatim_hard_max_tokens);
  const softTok = Number(projection.verbatim_max_tokens);
  const capTok =
    Number.isFinite(hardTok) && hardTok > 0
      ? hardTok
      : Number.isFinite(softTok) && softTok > 0
        ? softTok
        : NaN;
  if (Number.isFinite(totalTok) && totalTok >= 0 && Number.isFinite(capTok) && capTok > 0) {
    const pct = Math.min(100, Math.max(0, Math.round((totalTok / capTok) * 100)));
    return { total: totalTok, denom: capTok, pct, unit: 'tok' };
  }

  // —— 回退：字符口径（旧服务端）——
  const primary = Number(projection.primary_system_l1_chars);
  const sumInj = Number(projection.summary_injection_l1_chars);
  const tail = Number(projection.verbatim_tail_l1_chars);
  const tools = Number(projection.tools_schema_l1_chars);
  const hardCap = Number(projection.verbatim_hard_max_chars);
  const softCap = Number(projection.verbatim_max_chars);
  const cap =
    Number.isFinite(hardCap) && hardCap > 0
      ? hardCap
      : Number.isFinite(softCap) && softCap > 0
        ? softCap
        : NaN;
  const prim = Number.isFinite(primary) && primary > 0 ? primary : 0;
  const sumN = Number.isFinite(sumInj) && sumInj >= 0 ? sumInj : 0;
  const tailN = Number.isFinite(tail) && tail >= 0 ? tail : 0;
  const toolsN = Number.isFinite(tools) && tools >= 0 ? tools : 0;
  if (!Number.isFinite(cap) || cap <= 0) return null;
  const total = prim + sumN + tailN + toolsN;
  const pct = Math.min(100, Math.max(0, Math.round((total / cap) * 100)));
  return { total, denom: cap, pct, unit: 'char' };
}

/**
 * 上下文构成拆解：「系统部分」（系统 prompt + 工具定义 schema）与「对话部分」
 * （压缩摘要注入 + verbatim 逐字尾）。与 contextProjectionCombinedTotals 同口径：
 * 优先 token，老服务端回退字符。返回 { system, conversation, unit } 或 null。
 */
function contextProjectionBreakdown(projection) {
  if (!projection || typeof projection !== 'object') return null;
  const nz = (v) => {
    const x = Number(v);
    return Number.isFinite(x) && x > 0 ? x : 0;
  };

  // —— 优先 token 口径 ——
  const sysTok = nz(projection.primary_system_tokens) + nz(projection.tools_schema_tokens);
  const convTok = nz(projection.summary_injection_tok) + nz(projection.verbatim_tail_tokens);
  if (sysTok > 0 || convTok > 0) {
    return { system: sysTok, conversation: convTok, unit: 'tok' };
  }

  // —— 回退：字符口径（旧服务端）——
  const sysChar = nz(projection.primary_system_l1_chars) + nz(projection.tools_schema_l1_chars);
  const convChar = nz(projection.summary_injection_l1_chars) + nz(projection.verbatim_tail_l1_chars);
  if (sysChar > 0 || convChar > 0) {
    return { system: sysChar, conversation: convChar, unit: 'char' };
  }
  return null;
}

/** 占比详情的单位后缀：token 口径标 "tok"，字符口径标 "字"。 */
function _projUnitSuffix(c) {
  return c && c.unit === 'tok' ? ' tok' : '字';
}

/**
 * GET /api/conversations/:id 的 context_projection_l1 紧凑展示。
 */
export function formatContextProjectionL1Compact(projection) {
  const c = contextProjectionCombinedTotals(projection);
  if (!c) return '';
  return `压缩预算 ${c.pct}%·${approxChineseChars(c.total)}/${approxChineseChars(c.denom)}${_projUnitSuffix(c)}`;
}

/**
 * 环形进度：(主 system + 摘要注入 + 逐字尾) / (主 + 摘要注入 + 逐字上限)；无投影时退化为「条数已压缩」比例。
 */
export function getComposerContextRingPercent(conversation) {
  if (!conversation || typeof conversation !== 'object') return null;
  const p = conversation.context_projection_l1;
  if (p && typeof p === 'object') {
    const c = contextProjectionCombinedTotals(p);
    if (c) {
      return Math.min(100, Math.max(0, (c.total / c.denom) * 100));
    }
  }
  return getConversationContextCompressMessagePercent(conversation);
}

/** 无障碍等场景用的短句（与悬停详情同一信息密度）。 */
export function formatContextProjectionL1Aria(projection) {
  const c = contextProjectionCombinedTotals(projection);
  if (!c) return '';
  return `压缩预算约 ${approxChineseChars(c.total)}/${approxChineseChars(c.denom)}${_projUnitSuffix(c)}，${c.pct}%`;
}

/**
 * 输入框旁环形进度：悬停详情（短行、少废话）。
 */
export function formatContextComposerHoverDetail(conversation, options = {}) {
  const includeScrollHint = Boolean(options.includeScrollHint);
  const lines = [];
  const p = conversation?.context_projection_l1;
  if (p && typeof p === 'object') {
    const c = contextProjectionCombinedTotals(p);
    if (c && c.denom > 0) {
      lines.push(`压缩预算约 ${approxChineseChars(c.total)}/${approxChineseChars(c.denom)}${_projUnitSuffix(c)} · ${c.pct}%`);
      const b = contextProjectionBreakdown(p);
      if (b) {
        const suffix = _projUnitSuffix(b);
        lines.push(`系统 ${approxChineseChars(b.system)}${suffix}（含工具定义）`);
        lines.push(`对话 ${approxChineseChars(b.conversation)}${suffix}（摘要+逐字尾）`);
      }
      lines.push('（压缩预算，非模型上下文窗口）');
    }
  }
  const msgPct = getConversationContextCompressMessagePercent(conversation);
  if (msgPct != null) {
    lines.push(`约 ${msgPct}% 消息在摘要里`);
  }
  if (lines.length === 0) {
    const ringPct = getComposerContextRingPercent(conversation);
    if (ringPct != null) lines.push(`约 ${Math.round(ringPct)}%`);
  }
  if (includeScrollHint) {
    lines.push('点击跳转摘要分界');
  }
  return lines.join('\n');
}

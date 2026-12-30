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
  const hasUnknownPrice = u.price_unknown === true;
  if (cost != null && Number(cost) > 0) {
    lines.push(
      `${refLabel}: ${formatUsdCnyHeaderMoney(Number(cost), currencyMode)}${hasUnknownPrice ? '（含未收录价目模型）' : ''}`,
    );
  } else if (tt > 0 && (hasUnknownPrice || (cost == null && 'estimated_cost_usd' in u))) {
    lines.push(`${refLabel}: 未知（未收录价目）`);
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
      } else if ((mpt > 0 || mct > 0) && (row.price_unknown === true || (mc == null && 'estimated_cost_usd' in row))) {
        lines.push('  · 参考: 未知（未收录价目）');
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
 * Compute segment usage badge & hover tooltip strings for the single assistant
 * bubble that displays them (last assistant with visible toolbar).
 */
export function formatAssistantUsageDisplay(usage, options = {}) {
  if (!usage || typeof usage !== 'object') {
    return { segmentTiny: '', segmentUsageHoverBase: '' };
  }
  const currencyMode = options.currencyMode ?? 'both';
  return {
    segmentTiny: formatUsageTiny(usage, { currencyMode }),
    segmentUsageHoverBase: formatUsageHoverDetail(usage, {
      currencyMode,
      modelPriceReference: options.modelPriceReference,
      selectedModelId: options.selectedModelId,
      scope: 'segment',
    }),
  };
}

/**
 * Compute header conversation usage summary & hover tooltip strings once per
 * immutable `conversation.usage_stats` / currency / model-config change.
 */
export function formatConversationHeaderUsageDisplay(usageStats, options = {}) {
  if (!usageStats || typeof usageStats !== 'object') {
    return null;
  }
  const currencyMode = options.currencyMode ?? 'both';
  return {
    headerLine: formatConversationUsageHeaderLine(usageStats, { currencyMode }),
    hoverDetail: formatUsageHoverDetail(usageStats, {
      currencyMode,
      modelPriceReference: options.modelPriceReference,
      selectedModelId: options.selectedModelId,
      scope: 'conversation',
    }),
  };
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
 * 按会话与观测时间保留新的占用统计；未知值也是有效的失效通知。
 */
export function chooseContextUsageSnapshot(fresh, cached, conversationId) {
  const own = value => value?.version === 1 && value.conversation_id === conversationId;
  if (!own(fresh)) return own(cached) ? cached : null;
  if (!own(cached) || !(Number(cached.as_of) > Number(fresh.as_of))) return fresh;
  // Keep newer streamed observations across a slower GET response. Window metadata
  // can change independently, so retain the GET's window for the same call model.
  return { ...cached, selected_model_id: fresh.selected_model_id,
    window: fresh.model_id === cached.model_id ? fresh.window : cached.window };
}

/** Display-only view; never replace the server snapshot or its model/provenance.
 * A different full owner/model ID may reuse only a still-valid history count as
 * an approximation. Its window comes from that exact target's current catalog.
 */
export function deriveContextUsageView(conversation, options = {}) {
  const usage = conversation?.context_usage;
  if (!usage || usage.version !== 1 || usage.conversation_id !== conversation.id) return null;
  const selected = options.selectedModelId || conversation.model || usage.selected_model_id || usage.model_id;
  const modelChanged = Boolean(selected && usage.model_id && selected !== usage.model_id);
  let { current_tokens: total, basis, reason } = usage;
  // Do not let a model switch revive an invalid/unfinished history snapshot.
  if (usage.streaming && options.streamActive === false) {
    basis = 'unknown'; reason = 'awaiting_saved_snapshot';
  } else if (Number.isInteger(conversation.history_revision_seq)
    && Number.isInteger(usage.history_boundary?.history_revision)
    && conversation.history_revision_seq > usage.history_boundary.history_revision) {
    basis = 'unknown'; reason = 'history_changed';
  }
  if (!['input_usage_plus_estimate', 'wire_estimate'].includes(basis)
    || reason === 'history_changed' || !Number.isInteger(total) || total < 0) total = null;

  const validWindow = value => Number.isInteger(value?.tokens) && value.tokens > 0;
  const catalog = options.modelContextWindowInfo;
  const target = catalog && Object.hasOwn(catalog, selected) ? catalog[selected] : null;
  let window = validWindow(target) ? target : !modelChanged && validWindow(usage.window) ? usage.window : null;
  if (!window && validWindow(options.modelContextWindowDefaultInfo)) {
    // A server default is useful while a target entry is absent, but is never a
    // provider observation. Never borrow another owner's entry via market ID.
    window = { ...options.modelContextWindowDefaultInfo, source: 'default', is_fallback: true };
  }
  const crossModelEstimate = modelChanged && total != null;
  return { usage, selected, modelChanged, window, total, reason,
    basis: crossModelEstimate ? 'model_switch_estimate' : total == null ? 'unknown' : basis,
    estimated: crossModelEstimate || Boolean(usage.estimated),
    percent: total != null && window ? total / window.tokens * 100 : null };
}

export function getComposerContextRingPercent(conversation, options = {}) {
  // Only the SVG arc is bounded to a circle; the reported percentage is not capped.
  return deriveContextUsageView(conversation, options)?.percent ?? null;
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
  const value = deriveContextUsageView(conversation, options);
  const lines = [];
  if (!value) return '当前占用未知（等待上下文统计）';
  const { usage: u, selected, modelChanged, window, total, percent, basis, reason, estimated } = value;
  const fmt = value => approxChineseChars(value);
  const market = value => String(value || '').split(':').at(-1);
  // Same market with a changed owner must remain distinguishable in the tooltip.
  const label = id => id !== selected && market(id) === market(selected) ? String(id) : market(id);
  if (percent != null) {
    lines.push(`当前${estimated ? '约 ' : ' '}${fmt(total)}/${fmt(window.tokens)} tok · ${Number(percent.toFixed(1))}%`);
    if (percent > 100) lines.push('超过模型窗口');
  } else {
    lines.push('当前占用未知');
  }
  if (modelChanged) {
    lines.push(`当前选择 ${market(u.model_id) === market(selected) ? selected : market(selected)}`);
    if (basis === 'model_switch_estimate') {
      lines.push('切换模型后的预估，尚无该模型实测');
      lines.push(`沿用 ${label(u.model_id)} 的历史数量；分词与投影可能不同`);
    }
  }
  const last = u.last_input;
  if (Number.isInteger(last?.tokens) && last.tokens >= 0) {
    lines.push(`上次输入 ${fmt(last.tokens)} tok（实测${basis === 'input_usage_plus_estimate' ? '' : '，仅供对照'}）`);
    if (last.model_id && (modelChanged || last.model_id !== u.model_id)) lines.push(`输入来自 ${label(last.model_id)}`);
  }
  if (basis !== 'unknown' && u.basis === 'input_usage_plus_estimate' && Number.isInteger(u.estimated_added_tokens)) {
    lines.push(`后续新增 ${fmt(u.estimated_added_tokens)} tok（估算）`);
  } else if (basis !== 'unknown' && u.basis === 'wire_estimate') {
    lines.push('按当前发送投影估算，未沿用旧输入基准');
  } else if (basis === 'unknown') {
    lines.push(reason === 'history_changed' ? '历史已变更，等待重新估算'
      : reason === 'awaiting_saved_snapshot' ? '生成已结束，等待已保存统计'
        : reason === 'final_wire_unavailable' ? '等待下一请求的最终投影（裁剪、救回或图片转换）'
        : '历史记录缺少可验证的发送边界');
  }
  if (window) {
    const source = window.source;
    const origin = source === 'provider' ? '官方查询'
      : source === 'third_party_catalog' ? '第三方目录申报'
        : source === 'admin' ? '管理员设置'
          : source === 'node' ? '节点上报'
            : source === 'platform_query' ? '平台查询，回退值' : '配置估算';
    lines.push(`模型窗口 ${fmt(window.tokens)} tok（${origin}）`);
  } else {
    lines.push('目标模型窗口待加载');
  }
  if (u.streaming && reason !== 'awaiting_saved_snapshot') lines.push('生成中；仅计将回传且尚未落库的内容');
  if (options.includeScrollHint) lines.push('点击跳转摘要分界');
  return lines.join('\n');
}

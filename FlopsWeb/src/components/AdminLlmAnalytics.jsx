import { useCallback, useEffect, useRef, useState } from 'react';
import * as echarts from 'echarts';
import './AdminLlmAnalytics.css';
import AdminMobileDisclosure from './AdminMobileDisclosure.jsx';

const API_BASE = '/api';
const LAYER_LABELS = {
  'system.soul': 'SOUL', 'system.memory': '记忆', 'system.platform': '平台规则',
  'system.runtime': '运行时', 'system.skills': 'Skills', 'root.tools_schema': '工具 schema',
  'history.user': '用户', 'history.assistant_text': '助手正文', 'history.assistant_reasoning': '思考',
  'history.tool_calls': '工具调用', 'history.tool_results': '工具结果', 'history.summary': '摘要',
  'history.images': '图片', 'root.wire_overhead_estimate': 'wire 开销',
};
const COLORS = ['#4263eb', '#0b7285', '#2b8a3e', '#e67700', '#c2255c', '#6741d9', '#495057'];
const integer = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 0 });
const token = (value) => integer.format(Number(value || 0));
const pct = (value) => `${(Number(value || 0) * 100).toFixed(1)}%`;
const milliseconds = (value) => value == null ? '—' : `${(Number(value) / 1000).toFixed(2)} s`;

function Chart({ option }) {
  const host = useRef(null);
  useEffect(() => {
    if (!host.current || !option) return undefined;
    const chart = echarts.init(host.current, null, { renderer: 'canvas' });
    chart.setOption(option);
    const observer = new ResizeObserver(() => chart.resize());
    observer.observe(host.current);
    return () => { observer.disconnect(); chart.dispose(); };
  }, [option]);
  return <div className="llm-analytics-chart" ref={host} />;
}

function BudgetTable({ budget }) {
  return <div className="llm-analytics-budget-table">
    {budget.map((item, index) => (
      <div className="llm-analytics-budget-row" key={item.key}>
        <span className="llm-analytics-swatch" style={{ background: COLORS[index % COLORS.length] }} />
        <span>{LAYER_LABELS[item.key] || item.key}</span>
        <b>{token(item.tokens)}</b>
        <span className="llm-analytics-muted">{pct(item.share)}</span>
      </div>
    ))}
  </div>;
}

export default function AdminLlmAnalytics({ getAuthHeaders }) {
  const [days, setDays] = useState(7);
  const [model, setModel] = useState('');
  const [data, setData] = useState(null);
  const [availableModels, setAvailableModels] = useState([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [progress, setProgress] = useState(null);
  const requestSequenceRef = useRef(0);
  const invalidateVisibleResult = useCallback(() => {
    // 用户一改筛选就立刻令旧结果失效，而不是等 effect 发起下一请求后才
    // 处理。这样旧响应和旧数字都不能短暂伪装成新筛选的结果。
    requestSequenceRef.current += 1;
    setData(null);
    setError('');
  }, []);
  const [darkTheme, setDarkTheme] = useState(
    () => typeof document !== 'undefined' && document.documentElement.dataset.theme === 'dark',
  );
  useEffect(() => {
    const root = document.documentElement;
    const sync = () => setDarkTheme(root.dataset.theme === 'dark');
    const observer = new MutationObserver(sync);
    observer.observe(root, { attributes: true, attributeFilter: ['data-theme'] });
    return () => observer.disconnect();
  }, []);
  const load = useCallback(async (force = false) => {
    const requestSequence = ++requestSequenceRef.current;
    setLoading(true); setError('');
    try {
      const params = new URLSearchParams({ days: String(days) });
      if (model) params.set('model', model);
      if (force) params.set('refresh', 'true');
      const response = await fetch(`${API_BASE}/admin/llm-analytics?${params}`, { headers: getAuthHeaders() });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(body.detail || `请求失败 (${response.status})`);
      // 切换范围/模型时可能与尚未完成的旧请求重叠。旧响应绝不能把
      // 新选择的数据覆盖回去，否则选择器变了、下方数字却不变。
      if (requestSequence !== requestSequenceRef.current) return;
      if (Array.isArray(body.available_models)) setAvailableModels(body.available_models);
      setData(body);
    } catch (err) {
      if (requestSequence === requestSequenceRef.current) setError(err?.message || String(err));
    } finally {
      if (requestSequence === requestSequenceRef.current) setLoading(false);
    }
  }, [days, getAuthHeaders, model]);
  useEffect(() => { load(); }, [load]);
  useEffect(() => {
    if (!loading) {
      setProgress(null);
      return undefined;
    }
    let disposed = false;
    const pollProgress = async () => {
      try {
        const params = new URLSearchParams({ days: String(days) });
        if (model) params.set('model', model);
        const response = await fetch(`${API_BASE}/admin/llm-analytics/progress?${params}`, {
          headers: getAuthHeaders(),
        });
        const body = await response.json().catch(() => null);
        if (!disposed && response.ok && body?.active) setProgress(body);
      } catch {
        // The primary analytics request owns user-visible errors.  Progress is
        // best-effort and must never turn a successful result into an error.
      }
    };
    void pollProgress();
    const timer = window.setInterval(pollProgress, 500);
    return () => { disposed = true; window.clearInterval(timer); };
  }, [days, getAuthHeaders, loading, model]);

  const chartText = darkTheme ? '#a3a3a3' : '#525252';
  const chartLine = darkTheme ? '#404040' : '#e5e5e5';
  const chartTooltipBg = darkTheme ? '#262626' : '#ffffff';
  const chartBase = { textStyle: { color: chartText }, tooltip: { trigger: 'axis', backgroundColor: chartTooltipBg, borderColor: chartLine, textStyle: { color: darkTheme ? '#e5e5e5' : '#262626' } } };
  const trendOption = data ? {
    ...chartBase, color: COLORS, grid: { left: 52, right: 48, top: 26, bottom: 40 },
    xAxis: { type: 'category', data: data.trends.map((v) => v.date.slice(5)), axisTick: { show: false }, axisLine: { lineStyle: { color: chartLine } }, axisLabel: { color: chartText } },
    yAxis: [{ type: 'value', name: '请求', nameTextStyle: { color: chartText }, axisLine: { lineStyle: { color: chartLine } }, axisLabel: { color: chartText }, splitLine: { lineStyle: { color: chartLine } } }, { type: 'value', name: 'Token', nameTextStyle: { color: chartText }, axisLabel: { color: chartText, formatter: (v) => `${Math.round(v / 1000)}k` }, splitLine: { show: false } }],
    series: [
      { name: '请求数', type: 'line', smooth: true, data: data.trends.map((v) => v.requests) },
      { name: 'Prompt token', type: 'line', smooth: true, yAxisIndex: 1, data: data.trends.map((v) => v.prompt_tokens) },
    ],
  } : null;
  const qualityOption = data ? {
    ...chartBase, color: ['#0b7285', '#c92a2a'], grid: { left: 52, right: 48, top: 26, bottom: 40 },
    xAxis: { type: 'category', data: data.trends.map((v) => v.date.slice(5)), axisTick: { show: false }, axisLine: { lineStyle: { color: chartLine } }, axisLabel: { color: chartText } },
    yAxis: [{ type: 'value', name: '缓存率', nameTextStyle: { color: chartText }, axisLine: { lineStyle: { color: chartLine } }, axisLabel: { color: chartText, formatter: (v) => `${Math.round(v * 100)}%` }, splitLine: { lineStyle: { color: chartLine } } }, { type: 'value', name: 'TTFT (s)', nameTextStyle: { color: chartText }, axisLabel: { color: chartText, formatter: (v) => `${(v / 1000).toFixed(0)}s` }, splitLine: { show: false } }],
    series: [
      { name: '缓存命中率', type: 'line', smooth: true, data: data.trends.map((v) => v.cache_hit_rate) },
      { name: '平均 TTFT', type: 'line', smooth: true, yAxisIndex: 1, data: data.trends.map((v) => v.avg_ttft_ms) },
    ],
  } : null;
  const budgetOption = data ? {
    ...chartBase, color: COLORS, tooltip: { ...chartBase.tooltip, trigger: 'item', valueFormatter: (v) => token(v) },
    series: [{ type: 'pie', radius: ['52%', '74%'], label: { show: false }, data: data.budget.filter((v) => v.tokens > 0).map((v) => ({ name: LAYER_LABELS[v.key] || v.key, value: v.tokens })) }],
  } : null;
  const overview = data?.overview;
  const progressPercent = Math.max(0, Math.min(100, Number(progress?.percent || 0)));
  const isRecalculating = loading && Boolean(data);
  return <section className="llm-analytics">
    <header className="llm-analytics-header">
      <div className="llm-analytics-heading"><h2>LLM 请求分析</h2><AdminMobileDisclosure label="统计口径与计算说明" className="admin-analytics-help"><p>仅聚合 Redis 消息元数据；不展示或传输消息原文。缓存 5 分钟，首次计算会扫描一次消息索引。</p></AdminMobileDisclosure></div>
      <div className="llm-analytics-controls">
        <select aria-label="统计时间范围" value={days} onChange={(e) => { invalidateVisibleResult(); setDays(Number(e.target.value)); }}><option value={1}>近 1 天</option><option value={7}>近 7 天</option><option value={14}>近 14 天</option><option value={30}>近 30 天</option></select>
        <select aria-label="统计模型" value={model} onChange={(e) => { invalidateVisibleResult(); setModel(e.target.value); }}><option value="">全部模型</option>{availableModels.map((item) => <option key={item} value={item}>{item}</option>)}</select>
        <button type="button" className={`llm-analytics-recalculate${loading ? ' is-calculating' : ''}`} onClick={() => load(true)} disabled={loading} style={{ '--llm-analytics-progress': `${progressPercent}%` }}><span>{isRecalculating ? `重新计算… ${progressPercent}%` : loading ? `计算中… ${progressPercent}%` : '重新计算'}</span></button>
      </div>
    </header>
    {error && <div className="llm-analytics-error">{error}</div>}
    {!data && !error ? <div className="llm-analytics-computing"><div>正在计算聚合数据… {progressPercent}%</div><div className="llm-analytics-progress" role="progressbar" aria-label="聚合计算进度" aria-valuemin="0" aria-valuemax="100" aria-valuenow={progressPercent}><span style={{ width: `${progressPercent}%` }} /></div></div> : null}
    {data && <>
      <div className="llm-analytics-note">范围：{data.range.start.slice(0, 10)} 至 {data.range.end.slice(0, 10)} · {data.range.model ? `模型 ${data.range.model}` : '全部模型'} · telemetry 覆盖 {pct(overview.telemetry_coverage)}（{token(overview.telemetry_requests)} / {token(overview.requests)}）{data.cache?.hit ? ` · 缓存 ${data.cache.age_seconds}s${data.cache.stale ? (data.cache.refreshing ? '（后台更新中）' : '（等待更新）') : ''}` : ''}</div>
      <div className="llm-analytics-cards">
        <article><span>请求数</span><b>{token(overview.requests)}</b><small>prompt {token(overview.prompt_tokens)}</small></article>
        <article><span>缓存命中</span><b>{pct(overview.cache_hit_rate)}</b><small>{token(overview.cached_tokens)} cached tokens</small></article>
        <article><span>TTFT P50 / P90</span><b>{milliseconds(overview.ttft_p50_ms)}</b><small>P90 {milliseconds(overview.ttft_p90_ms)}</small></article>
        <article><span>估算误差 P50</span><b>{pct(data.accuracy.relative_error_p50)}</b><small>供应商 − 本地 {token(data.accuracy.provider_minus_estimate_p50)}</small></article>
      </div>
      <div className="llm-analytics-grid">
        <article className="llm-analytics-panel"><h3>请求与 Prompt 趋势</h3><Chart option={trendOption} /></article>
        <article className="llm-analytics-panel"><h3>缓存与 TTFT 趋势</h3><Chart option={qualityOption} /></article>
        <article className="llm-analytics-panel llm-analytics-budget"><h3>预算分层（估算）</h3><Chart option={budgetOption} /><BudgetTable budget={data.budget} /></article>
        <article className="llm-analytics-panel"><h3>估算器健康度</h3><dl className="llm-analytics-health"><dt>有真值样本</dt><dd>{token(data.accuracy.samples)}</dd><dt>残差均值（供应商 − 估算）</dt><dd>{token(data.accuracy.provider_minus_estimate_mean)}</dd><dt>相对误差 P50</dt><dd>{pct(data.accuracy.relative_error_p50)}</dd><dt>相对误差 P90</dt><dd>{pct(data.accuracy.relative_error_p90)}</dd></dl><p className="llm-analytics-muted">正残差表示本地低估；负残差表示本地高估。</p></article>
      </div>
      <article className="llm-analytics-panel"><h3>模型对比</h3><div className="llm-analytics-table-wrap"><table><thead><tr><th>模型</th><th>线路</th><th>请求</th><th>平均 Prompt</th><th>缓存率</th><th>TTFT P50 / P90</th><th>误差 P50 / P90</th></tr></thead><tbody>{data.models.map((row) => <tr key={row.model}><td>{row.model}</td><td>{row.family}</td><td>{token(row.requests)}</td><td>{token(row.avg_prompt_tokens)}</td><td>{pct(row.cache_hit_rate)}</td><td>{milliseconds(row.ttft_p50_ms)} / {milliseconds(row.ttft_p90_ms)}</td><td>{pct(row.relative_error_p50)} / {pct(row.relative_error_p90)}</td></tr>)}</tbody></table></div></article>
    </>}
  </section>;
}

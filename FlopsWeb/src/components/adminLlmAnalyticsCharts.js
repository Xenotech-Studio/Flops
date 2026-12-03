export const LAYER_LABELS = {
  'system.soul': 'SOUL',
  'system.memory': '记忆',
  'system.platform': '平台规则',
  'system.runtime': '运行时',
  'system.skills': 'Skills',
  'root.tools_schema': '工具 schema',
  'history.user': '用户',
  'history.assistant_text': '助手正文',
  'history.assistant_reasoning': '思考',
  'history.tool_calls': '工具调用',
  'history.tool_results': '工具结果',
  'history.summary': '摘要',
  'history.images': '图片',
  'root.wire_overhead_estimate': 'wire 开销',
};

export const COLORS = ['#4263eb', '#0b7285', '#2b8a3e', '#e67700', '#c2255c', '#6741d9', '#495057'];

const integer = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 0 });
export const formatTokenCount = (value) => integer.format(Number(value || 0));

const EMPTY_CHART_OPTIONS = Object.freeze({
  trendOption: null,
  qualityOption: null,
  budgetOption: null,
});

export function buildAdminLlmChartOptions(data, darkTheme) {
  if (!data) return EMPTY_CHART_OPTIONS;
  const chartText = darkTheme ? '#a3a3a3' : '#525252';
  const chartLine = darkTheme ? '#404040' : '#e5e5e5';
  const chartTooltipBg = darkTheme ? '#262626' : '#ffffff';
  const chartBase = {
    textStyle: { color: chartText },
    tooltip: {
      trigger: 'axis',
      backgroundColor: chartTooltipBg,
      borderColor: chartLine,
      textStyle: { color: darkTheme ? '#e5e5e5' : '#262626' },
    },
  };
  const dates = data.trends.map((v) => v.date.slice(5));
  const trendOption = {
    ...chartBase,
    color: COLORS,
    grid: { left: 52, right: 48, top: 26, bottom: 40 },
    xAxis: {
      type: 'category',
      data: dates,
      axisTick: { show: false },
      axisLine: { lineStyle: { color: chartLine } },
      axisLabel: { color: chartText },
    },
    yAxis: [
      {
        type: 'value',
        name: '请求',
        nameTextStyle: { color: chartText },
        axisLine: { lineStyle: { color: chartLine } },
        axisLabel: { color: chartText },
        splitLine: { lineStyle: { color: chartLine } },
      },
      {
        type: 'value',
        name: 'Token',
        nameTextStyle: { color: chartText },
        axisLabel: { color: chartText, formatter: (v) => `${Math.round(v / 1000)}k` },
        splitLine: { show: false },
      },
    ],
    series: [
      { name: '请求数', type: 'line', smooth: true, data: data.trends.map((v) => v.requests) },
      { name: 'Prompt token', type: 'line', smooth: true, yAxisIndex: 1, data: data.trends.map((v) => v.prompt_tokens) },
    ],
  };
  const qualityOption = {
    ...chartBase,
    color: ['#0b7285', '#c92a2a'],
    grid: { left: 52, right: 48, top: 26, bottom: 40 },
    xAxis: {
      type: 'category',
      data: dates,
      axisTick: { show: false },
      axisLine: { lineStyle: { color: chartLine } },
      axisLabel: { color: chartText },
    },
    yAxis: [
      {
        type: 'value',
        name: '缓存率',
        nameTextStyle: { color: chartText },
        axisLine: { lineStyle: { color: chartLine } },
        axisLabel: { color: chartText, formatter: (v) => `${Math.round(v * 100)}%` },
        splitLine: { lineStyle: { color: chartLine } },
      },
      {
        type: 'value',
        name: 'TTFT (s)',
        nameTextStyle: { color: chartText },
        axisLabel: { color: chartText, formatter: (v) => `${(v / 1000).toFixed(0)}s` },
        splitLine: { show: false },
      },
    ],
    series: [
      { name: '缓存命中率', type: 'line', smooth: true, data: data.trends.map((v) => v.cache_hit_rate) },
      { name: '平均 TTFT', type: 'line', smooth: true, yAxisIndex: 1, data: data.trends.map((v) => v.avg_ttft_ms) },
    ],
  };
  const budgetOption = {
    ...chartBase,
    color: COLORS,
    tooltip: { ...chartBase.tooltip, trigger: 'item', valueFormatter: (v) => formatTokenCount(v) },
    series: [
      {
        type: 'pie',
        radius: ['52%', '74%'],
        label: { show: false },
        data: data.budget
          .filter((v) => v.tokens > 0)
          .map((v) => ({ name: LAYER_LABELS[v.key] || v.key, value: v.tokens })),
      },
    ],
  };
  return { trendOption, qualityOption, budgetOption };
}

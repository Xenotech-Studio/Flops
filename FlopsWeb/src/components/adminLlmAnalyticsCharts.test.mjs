import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import {
  buildAdminLlmChartOptions,
  COLORS,
  formatTokenCount,
  LAYER_LABELS,
} from './adminLlmAnalyticsCharts.js';

function legacyBuildOptions(data, darkTheme) {
  const integer = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 0 });
  const token = (value) => integer.format(Number(value || 0));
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
  return { trendOption, qualityOption, budgetOption };
}

function stripFunctions(value) {
  return JSON.parse(JSON.stringify(value));
}

const SAMPLE_DATA = {
  trends: [
    { date: '2026-11-30', requests: 120, prompt_tokens: 450000, cache_hit_rate: 0.425, avg_ttft_ms: 820 },
    { date: '2026-12-01', requests: 185, prompt_tokens: 682100, cache_hit_rate: 0.612, avg_ttft_ms: 1340 },
    { date: '2026-12-02', requests: 0, prompt_tokens: 0, cache_hit_rate: 0, avg_ttft_ms: null },
  ],
  budget: [
    { key: 'system.soul', tokens: 123456, share: 0.35 },
    { key: 'history.images', tokens: 0, share: 0 },
    { key: 'custom.unmapped_layer', tokens: 9876, share: 0.05 },
  ],
};

test('buildAdminLlmChartOptions matches legacy structure and formatters in light and dark themes', () => {
  for (const darkTheme of [false, true]) {
    const legacy = legacyBuildOptions(SAMPLE_DATA, darkTheme);
    const actual = buildAdminLlmChartOptions(SAMPLE_DATA, darkTheme);

    assert.deepEqual(stripFunctions(actual.trendOption), stripFunctions(legacy.trendOption));
    assert.deepEqual(stripFunctions(actual.qualityOption), stripFunctions(legacy.qualityOption));
    assert.deepEqual(stripFunctions(actual.budgetOption), stripFunctions(legacy.budgetOption));

    for (const v of [0, 499, 500, 12450, 999999]) {
      assert.equal(
        actual.trendOption.yAxis[1].axisLabel.formatter(v),
        legacy.trendOption.yAxis[1].axisLabel.formatter(v),
      );
      assert.equal(
        actual.budgetOption.tooltip.valueFormatter(v),
        legacy.budgetOption.tooltip.valueFormatter(v),
      );
    }
    for (const v of [0, 0.126, 0.5, 1]) {
      assert.equal(
        actual.qualityOption.yAxis[0].axisLabel.formatter(v),
        legacy.qualityOption.yAxis[0].axisLabel.formatter(v),
      );
    }
    for (const v of [0, 820, 1500, 2499]) {
      assert.equal(
        actual.qualityOption.yAxis[1].axisLabel.formatter(v),
        legacy.qualityOption.yAxis[1].axisLabel.formatter(v),
      );
    }
  }
});

test('buildAdminLlmChartOptions handles null data and filters zero-token budget rows', () => {
  const empty1 = buildAdminLlmChartOptions(null, false);
  const empty2 = buildAdminLlmChartOptions(undefined, true);
  assert.equal(empty1, empty2);
  assert.deepEqual(empty1, { trendOption: null, qualityOption: null, budgetOption: null });

  const { budgetOption } = buildAdminLlmChartOptions(SAMPLE_DATA, false);
  assert.deepEqual(budgetOption.series[0].data, [
    { name: 'SOUL', value: 123456 },
    { name: 'custom.unmapped_layer', value: 9876 },
  ]);
  assert.equal(formatTokenCount(null), '0');
  assert.equal(formatTokenCount(1234567), '1,234,567');
});

test('AdminLlmAnalytics memoizes chart options and reuses mounted ECharts instances', () => {
  const src = fs.readFileSync(new URL('./AdminLlmAnalytics.jsx', import.meta.url), 'utf8');
  assert.match(src, /const Chart = memo\(/);
  assert.match(src, /useMemo\(\s*\(\) => buildAdminLlmChartOptions\(data, darkTheme\),\s*\[data, darkTheme\]/);
  assert.match(src, /echarts\.init\(host, null, \{ renderer: 'canvas' \}\)/);
  assert.match(src, /chart\.setOption\(option, \{ notMerge: true \}\)/);
});

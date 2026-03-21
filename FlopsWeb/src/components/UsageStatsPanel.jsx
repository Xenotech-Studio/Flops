import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import { formatUsdCnyEstimate } from '../utils/usageDisplay.js';

/**
 * 用量列表（按月 / 按日），与账户菜单、设置页共用。
 */
export default function UsageStatsPanel({
  usageSummary,
  loading,
  error,
  noteClassName = 'usage-stats-note',
  sectionClassName = 'usage-stats-section',
  labelClassName = 'usage-stats-label',
  listClassName = 'usage-stats-list',
  dailyClassName = 'usage-stats-daily',
  monthClassName = 'usage-stats-month',
  dateClassName = 'usage-stats-date',
  numsClassName = 'usage-stats-nums',
  mutedClassName = 'usage-stats-muted',
  errClassName = 'usage-stats-err',
}) {
  const { usageCurrencyDisplay } = useDisplaySettings();
  const monthly = usageSummary?.monthly_totals || [];
  const dailyWithData = (usageSummary?.daily || []).filter((d) => d.has_data);

  return (
    <>
      <p className={noteClassName}>UTC 按日累计；金额为本地价目表预估，非真实账单。</p>
      {loading ? <p className={mutedClassName}>加载中…</p> : null}
      {error ? <p className={errClassName}>{error}</p> : null}
      {!loading && !error && usageSummary ? (
        <>
          <div className={sectionClassName}>
            <div className={labelClassName}>按月汇总（窗口内）</div>
            <ul className={listClassName}>
              {monthly.length === 0 ? (
                <li className={mutedClassName}>暂无数据</li>
              ) : (
                monthly.map((m) => (
                  <li key={m.month}>
                    <span className={monthClassName}>{m.month}</span>
                    <span className={numsClassName}>
                      {m.prompt_tokens} in / {m.completion_tokens} out ·{' '}
                      {formatUsdCnyEstimate(m.estimated_cost_usd, usageCurrencyDisplay)}
                    </span>
                  </li>
                ))
              )}
            </ul>
          </div>
          <div className={sectionClassName}>
            <div className={labelClassName}>有数据的日期（最近 90 天）</div>
            <ul className={dailyClassName}>
              {dailyWithData.length === 0 ? (
                <li className={mutedClassName}>暂无</li>
              ) : (
                dailyWithData.map((d) => (
                  <li key={d.date}>
                    <span className={dateClassName}>{d.date}</span>
                    <span className={numsClassName}>
                      {d.prompt_tokens} in / {d.completion_tokens} out ·{' '}
                      {formatUsdCnyEstimate(d.estimated_cost_usd, usageCurrencyDisplay)}
                    </span>
                  </li>
                ))
              )}
            </ul>
          </div>
        </>
      ) : null}
    </>
  );
}

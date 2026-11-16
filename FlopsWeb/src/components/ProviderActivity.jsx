import './ProviderActivity.css';
const LABELS = { view_image: '图片理解', view_x_video: '视频理解', x_search_call: 'X 检索', custom_tool_call: 'X 检索', web_search_call: '联网搜索', file_search_call: '文件检索', code_interpreter_call: '代码运行', image_generation_call: '图片生成', mcp_call: '远端工具', mcp_list_tools: '远端工具目录' };
const STATUS = { completed: '完成', failed: '失败', incomplete: '未完成', in_progress: '进行中', searching: '搜索中', interpreting: '运行中' };
function safeUrl(value) {
  try { const url = new URL(value); return ['http:', 'https:'].includes(url.protocol) && !url.username && !url.password ? url.href : null; } catch { return null; }
}
export default function ProviderActivity({ activity }) {
  const citations = activity.event === 'citations';
  const sources = citations ? activity.citations : activity.sources;
  return <details className="provider-activity" open={citations || undefined}>
    <summary>{citations ? '来源' : `${activity.provider === 'xai' ? 'Grok' : 'Codex'} · ${LABELS[activity.name] || LABELS[activity.provider_type || activity.type] || '托管工具'} · ${STATUS[activity.status] || '进行中'}`}</summary>
    {activity.query ? <p>{activity.query}</p> : null}
    {activity.code ? <pre>{activity.code}</pre> : null}
    {activity.output ? <pre>{activity.output}</pre> : null}
    {Array.isArray(sources) ? <ul>{sources.map((source, i) => {
      const url = safeUrl(source.url);
      return url ? <li key={`${url}:${i}`}><a href={url} target="_blank" rel="noopener noreferrer">{source.title || url}</a></li> : null;
    })}</ul> : null}
  </details>;
}

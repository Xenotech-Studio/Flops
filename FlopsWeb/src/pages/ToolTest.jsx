import { useState, useEffect, useRef, useCallback } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import { ToolBlockRenderer, ReadPagesNiceResult, FlowDocItemMetaProvider, deriveKAgentFromBlob, wrapKAgentForWire, base64ToBytes } from '../flops-chat-ui';
import { getTransportPubkey, getStorage } from '../userSystem/index.js';
import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import { civilDateParts, todayCivilDate } from '../flowtask-core';
import '../flops-chat-ui/chat-ui.css';
import './ToolTest.css';
import { mergeToolResultChunk } from '../flops-chat-ui/utils/toolResultPatch.js';
const API_BASE = '/api';
/** 与对话内手动停止写入的占位结果一致（ToolCardFrame「打断」） */
function makeToolTestUserAbortResult() {
  return { cancelled: true, error: 'Cancelled by user' };
}

async function postToolTestCancel(getAuthHeaders) {
  try {
    await fetch(`${API_BASE}/tools/test/cancel`, {
      method: 'POST',
      headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    });
  } catch {
    /* ignore */
  }
}

async function interruptToolTestStream(getAuthHeaders, streamAcRef) {
  await postToolTestCancel(getAuthHeaders);
  streamAcRef.current?.abort();
}

function createToolTestOnAborted(toolName, setLoading, setLiveBlock, setResult, setError) {
  return () => {
    setError(null);
    setLoading(false);
    const r = makeToolTestUserAbortResult();
    setResult(r);
    setLiveBlock((prev) =>
      prev
        ? mergeToolTestStreamFinalBlock(prev, toolName, { arguments: prev.arguments }, r)
        : {
            type: 'tool',
            tool_name: toolName,
            status: 'completed',
            arguments: '{}',
            result: r,
          },
    );
  };
}

/** 执行中显示「停止」，与对话内停止同属：先通知服务端 cancel_tool，再 abort SSE */
function ToolTestSubmitRow({ loading, loadingLabel, idleLabel, onStop }) {
  return (
    <div className="tool-test-form-actions">
      <button type="submit" disabled={loading}>
        {loading ? loadingLabel : idleLabel}
      </button>
      {loading ? (
        <button type="button" className="tool-test-form-stop" onClick={onStop}>
          停止
        </button>
      ) : null}
    </div>
  );
}

const STORAGE_KEY = 'flops_tool_test_params';
const DEFAULT_TREE_WIDTH = 260;
const DEFAULT_PARAMS_WIDTH = 320;
const MIN_TREE_WIDTH = 180;
const MIN_PARAMS_WIDTH = 240;
const STORAGE_KEY_SELECTION = 'flops_tool_test_selection';
const STORAGE_KEY_COLLAPSED = 'flops_tool_test_collapsed';

/** 将 domain_path 转为 URL 段（去掉 /tools/ 前缀）。根 "/tools" → "_root" 哨兵，
 * 否则 URL 会出现双斜杠 /tools-test//memory_recall 而 react-router 无法匹配。 */
function domainPathToSegment(domainPath) {
  if (!domainPath || typeof domainPath !== 'string') return '';
  if (domainPath === '/tools') return '_root';
  const p = domainPath.replace(/^\/tools\/?/, '').replace(/^\/+/, '') || '';
  return p;
}

/** 将 URL 段还原为 domain_path */
function segmentToDomainPath(segment) {
  if (!segment || typeof segment !== 'string') return '';
  if (segment === '_root') return '/tools';
  const decoded = decodeURIComponent(segment).replace(/^\/+/, '');
  return decoded ? `/tools/${decoded}` : '';
}

function getStoredParams(toolName) {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return {};
    const all = JSON.parse(raw);
    return all[toolName] || {};
  } catch {
    return {};
  }
}

function setStoredParams(toolName, params) {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    const all = raw ? JSON.parse(raw) : {};
    all[toolName] = params;
    localStorage.setItem(STORAGE_KEY, JSON.stringify(all));
  } catch (_) {}
}

function getStoredSelection() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY_SELECTION);
    if (!raw) return null;
    const o = JSON.parse(raw);
    if (o && typeof o.domain_path === 'string' && typeof o.tool_name === 'string') return o;
    return null;
  } catch {
    return null;
  }
}

function setStoredSelection(selected) {
  try {
    if (selected) {
      localStorage.setItem(STORAGE_KEY_SELECTION, JSON.stringify(selected));
    } else {
      localStorage.removeItem(STORAGE_KEY_SELECTION);
    }
  } catch (_) {}
}

function getStoredCollapsed() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY_COLLAPSED);
    if (!raw) return {};
    const o = JSON.parse(raw);
    return typeof o === 'object' && o !== null ? o : {};
  } catch {
    return {};
  }
}

function setStoredCollapsed(collapsed) {
  try {
    localStorage.setItem(STORAGE_KEY_COLLAPSED, JSON.stringify(collapsed));
  } catch (_) {}
}

/** fetch_url 结果归一：单条平铺在顶层、批量在 results 映射里，统一成 [{key,row}] */
function fetchUrlTestRows(result) {
  if (!result || typeof result !== 'object') return [];
  const r = result.result ?? result;
  const rows = r && typeof r === 'object' ? r.results : null;
  if (rows && typeof rows === 'object' && !Array.isArray(rows)) {
    return Object.entries(rows).map(([key, row]) => ({ key, row: row || {} }));
  }
  if (r && typeof r === 'object' && (r.status_code != null || r.kind || r.error)) {
    return [{ key: String(r.source_url || r.url || 'url'), row: r }];
  }
  return [];
}

/** 当前支持在页面上测试的工具名（须与 server.py TOOLS_TESTABLE 对齐） */
const TESTABLE_TOOLS = new Set([
  'search_engine', 'fetch_url_rendered', 'fetch_url',
  'get_current_time', 'get_weather', 'get_lunar_calendar', 'get_moon_phase',
  'local_list_files', 'local_read_file', 'local_write_file', 'local_edit_file', 'local_exec_command', 'local_delete', 'local_powershell_help', 'local_detect_run_summary', 'local_cursor_agent',
  'local_file_to_attachment_url', 'local_url_to_workspace_file',
  'install_skill_on_executor', 'invoke_skill_on_executor',
  'doc_get_tree',
  'doc_delete',
  'doc_move',
  'doc_read',
  'doc_write_as_md',
  'doc_edit_as_md',
  'doc_patch_as_md',
  'typer_test', 'progress_test', 'generate_article_test',
  'get_tasks', 'list_flowtask_projects', 'show_task_tree_in_project',
  'memory_recall',
]);

function isTestable(toolName) {
  return TESTABLE_TOOLS.has(toolName);
}

/** 需选执行端、经 WebSocket run_tool 的工具（与 server 侧 local_* / install_skill / invoke_skill 路由一致） */
function isExecutorTool(toolName) {
  return (
    typeof toolName === 'string' &&
    (toolName.startsWith('local_') ||
      toolName === 'install_skill_on_executor' ||
      toolName === 'invoke_skill_on_executor')
  );
}

const STORAGE_KEY_EXECUTOR = 'flops_tool_test_device_id';
function getStoredExecutorId() {
  try {
    return localStorage.getItem(STORAGE_KEY_EXECUTOR) || '';
  } catch {
    return '';
  }
}
function setStoredExecutorId(id) {
  try {
    if (id) localStorage.setItem(STORAGE_KEY_EXECUTOR, id);
    else localStorage.removeItem(STORAGE_KEY_EXECUTOR);
  } catch (_) {}
}

/** 在 catalog 中校验 selected 是否有效 */
function validateSelection(catalog, selected) {
  if (!selected || !catalog.packages) return null;
  const pkg = catalog.packages.find((p) => p.path === selected.domain_path);
  if (!pkg) return null;
  const hasTool = (pkg.tools || []).some((t) => (t.name || '') === selected.tool_name);
  return hasTool ? selected : null;
}

/**
 * 调用流式工具测试 API，解析 SSE，与聊天界面同一套协议（tool_call_start/delta/ready/executing + tool_result_chunk/tool_result）。
 * onChunk(block) 每次 block 更新时调用；onResult(result, requestPayload) 收到 tool_result 时调用；onError(message) 失败时调用。
 * signal / onAborted：用户点击「停止」时中止读取 SSE；本地工具需配合 POST /api/tools/test/cancel 向执行端发 cancel_tool。
 */
async function runToolTestStream({
  domainPath,
  toolName,
  arguments: args,
  getAuthHeaders,
  onChunk,
  onResult,
  onError,
  signal,
  onAborted,
  extraBody = null,   // 合并进 POST body 的额外顶层字段（如 bound_agent_id）
  extraHeaders = null, // 合并进 HTTP headers 的字段（如 X-Flops-K-Agent-Wire）
}) {
  const requestPayload = {
    domain_path: domainPath,
    tool_name: toolName,
    arguments: args ?? {},
    ...(extraBody && typeof extraBody === 'object' ? extraBody : {}),
  };
  let res;
  try {
    res = await fetch(`${API_BASE}/tools/test/stream`, {
      method: 'POST',
      headers: {
        ...getAuthHeaders(),
        'Content-Type': 'application/json',
        ...(extraHeaders && typeof extraHeaders === 'object' ? extraHeaders : {}),
      },
      body: JSON.stringify(requestPayload),
      signal,
    });
  } catch (e) {
    if (e?.name === 'AbortError' || signal?.aborted) {
      onAborted?.();
      return;
    }
    onError(e.message || '网络错误');
    return;
  }
  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    onError(data.detail || data.error || res.statusText);
    return;
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  let currentBlock = null;
  let liveResult = {};

  const handleSseData = (data) => {
    if (data.type === 'tool_call_start') {
      currentBlock = {
        type: 'tool',
        tool_name: data.name || toolName,
        status: 'pending',
        arguments: '',
        result: null,
      };
      onChunk(currentBlock);
      return false;
    }
    if (data.type === 'tool_call_delta') {
      if (currentBlock) {
        currentBlock = {
          ...currentBlock,
          arguments: (currentBlock.arguments || '') + (data.arguments_delta || ''),
        };
        onChunk(currentBlock);
      }
      return false;
    }
    if (data.type === 'tool_call_ready') {
      if (currentBlock) {
        currentBlock = {
          ...currentBlock,
          arguments: data.arguments ?? currentBlock.arguments ?? '{}',
          status: 'waiting',
        };
        onChunk(currentBlock);
      }
      return false;
    }
    if (data.type === 'tool_call_executing') {
      if (currentBlock) {
        currentBlock = {
          ...currentBlock,
          status: 'running',
          result:
            currentBlock.result != null && typeof currentBlock.result === 'object'
              ? { ...currentBlock.result }
              : {},
        };
        onChunk(currentBlock);
      }
      return false;
    }
    if (data.type === 'tool_result_chunk') {
      if (currentBlock) {
        liveResult = mergeToolResultChunk(liveResult, data);
        currentBlock = { ...currentBlock, status: 'running', result: { ...liveResult } };
        onChunk(currentBlock);
      }
      return false;
    }
    if (data.type === 'tool_result') {
      const final = data.result != null ? data.result : { success: true };
      onResult(final, requestPayload);
      return true;
    }
    return false;
  };

  /** 与 Chat.jsx consumeReader 一致：按 \\n 切行解析 data: JSON（不依赖 \\n\\n，避免代理/分帧导致尾包丢事件） */
  const drainBufferLines = () => {
    let newlineIndex;
    while ((newlineIndex = buffer.indexOf('\n')) !== -1) {
      const rawLine = buffer.slice(0, newlineIndex);
      buffer = buffer.slice(newlineIndex + 1);
      const line = rawLine.replace(/\r$/, '').trim();
      if (!line) continue;
      if (!line.startsWith('data: ')) continue;
      const jsonStr = line.slice(6).trim();
      if (!jsonStr) continue;
      try {
        const data = JSON.parse(jsonStr);
        if (handleSseData(data)) return true;
      } catch (_) {}
    }
    return false;
  };

  try {
    while (true) {
      if (signal?.aborted) {
        try {
          await reader.cancel();
        } catch (_) {}
        onAborted?.();
        return;
      }
      let done;
      let value;
      try {
        ({ done, value } = await reader.read());
      } catch (readErr) {
        if (readErr?.name === 'AbortError' || signal?.aborted) {
          onAborted?.();
          return;
        }
        throw readErr;
      }
      if (value) {
        buffer += decoder.decode(value, { stream: true });
      }
      if (done) {
        buffer += decoder.decode();
      }
      if (drainBufferLines()) return;
      if (done) break;
    }
    if (signal?.aborted) {
      onAborted?.();
      return;
    }
    // 流结束但最后一行可能没有尾换行（少数代理/客户端分帧）
    const tail = buffer.trim();
    if (tail.startsWith('data: ')) {
      const jsonStr = tail.slice(6).trim();
      if (jsonStr) {
        try {
          const data = JSON.parse(jsonStr);
          if (handleSseData(data)) return;
        } catch (_) {}
      }
    }
    onError('流结束未收到结果');
  } catch (e) {
    if (e?.name === 'AbortError' || signal?.aborted) {
      onAborted?.();
      return;
    }
    onError(e.message || '流读取失败');
  }
}

/**
 * 模拟 LLM 流式：将完整 requestPayload 的 JSON 字符串逐块输出，用于「调用JSON」tab。
 * 当 isActive 且 payload 存在时，从 '' 开始按块（约 2–8 字符、35–50ms）追加，返回当前已输出字符串。
 */
function useStreamRequestJson(payload, isActive) {
  const [streamed, setStreamed] = useState('');
  useEffect(() => {
    if (!isActive || payload == null) return;
    const full = JSON.stringify(payload, null, 2);
    setStreamed('');
    let i = 0;
    const t = setInterval(() => {
      if (i >= full.length) {
        clearInterval(t);
        return;
      }
      const chunkSize = Math.min(
        Math.max(2, Math.floor(2 + Math.random() * 6)),
        full.length - i
      );
      i += chunkSize;
      setStreamed(full.slice(0, i));
    }, 40);
    return () => clearInterval(t);
  }, [isActive, payload]);
  return streamed;
}

/** 构造与对话列表同构的 tool block，供 ToolBlockRenderer 渲染「结果（模拟）」 */
function buildSimulateBlock(toolName, requestPayload, result) {
  const args = requestPayload?.arguments;
  const argsStr =
    typeof args === 'object' && args !== null
      ? JSON.stringify(args)
      : typeof args === 'string'
        ? args
        : '{}';
  return {
    type: 'tool',
    tool_name: toolName,
    status: 'completed',
    arguments: argsStr,
    result: result,
  };
}

/** 流式 tool_result_chunk 合并的字段（如 attachment_transfer）在最终 tool_result 到达时不应被整份覆盖 */
function mergeToolTestStreamFinalBlock(prev, toolName, payload, res) {
  if (!prev) return buildSimulateBlock(toolName, payload, res);
  const base =
    prev.result != null && typeof prev.result === 'object' && !Array.isArray(prev.result) ? prev.result : {};
  const finalRes = res != null && typeof res === 'object' && !Array.isArray(res) ? res : {};
  return { ...prev, status: 'completed', result: { ...base, ...finalRes } };
}

// ---------- 结果展示：仅渲染当前 tab 的内容体（供 ToolTestResultPanel 使用） ----------
function ToolTestResultBody({
  domainPath,
  toolName,
  result,
  requestPayload,
  liveBlock,
  streamedRequestJson,
  tab,
  toolCardViewMode,
  setToolCardMode,
}) {
  if (tab === 'request') {
    // 优先使用「整段 JSON 流式」模拟（与真实 LLM 逐字输出一致）；否则用 liveBlock.arguments 或 requestPayload
    if (streamedRequestJson != null && streamedRequestJson !== '') {
      return <pre className="tool-test-result-raw">{streamedRequestJson}</pre>;
    }
    const displayPayload =
      liveBlock != null && liveBlock.arguments != null
        ? { domain_path: domainPath, tool_name: toolName, arguments: liveBlock.arguments }
        : requestPayload;
    if (displayPayload == null) return null;
    return <pre className="tool-test-result-raw">{JSON.stringify(displayPayload, null, 2)}</pre>;
  }
  const displayResult = result ?? liveBlock?.result;
  if (tab === 'json') {
    if (displayResult == null) return null;
    return <pre className="tool-test-result-raw">{JSON.stringify(displayResult, null, 2)}</pre>;
  }
  if (tab === 'simulate') {
    const block =
      liveBlock != null && liveBlock.tool_name === toolName
        ? liveBlock
        : result != null && requestPayload != null
          ? buildSimulateBlock(toolName, requestPayload, result)
          : null;
    if (!block) return null;
    const cardKey = 'tool-test-simulate';
    return (
      <div className="tool-cards-wrap">
        <ToolBlockRenderer
          block={block}
          cardKey={cardKey}
          conversationId={undefined}
          toolCardViewMode={toolCardViewMode}
          setToolCardMode={setToolCardMode}
          stickyExpandVisibleByKey={{}}
          fileCardScrollRefs={{}}
          onSafetyDecision={undefined}
          submittingSafetyReviewId={null}
        />
      </div>
    );
  }
  if (displayResult == null) return null;
  return <ToolResultNiceView toolName={toolName} result={displayResult} />;
}

// 整个右侧结果区域：无结果时占位提示，有结果或流式 block 时顶部 tab + 内容，默认选中结果（模拟）
function ToolTestResultPanel({ domainPath, toolName, result, error, requestPayload, liveBlock, streamedRequestJson }) {
  const [tab, setTab] = useState('simulate');
  const [toolCardViewMode, setToolCardViewMode] = useState({ 'tool-test-simulate': 'preview' });
  const setToolCardMode = useCallback((cardKey, mode) => {
    setToolCardViewMode((prev) => ({ ...prev, [cardKey]: mode }));
  }, []);
  const hasContent = result || liveBlock || error || (streamedRequestJson != null && streamedRequestJson !== '');
  return (
    <>
      {error && <div className="tool-test-error">{error}</div>}
      {!hasContent && (
        <div className="tool-test-result-placeholder">运行工具以获取结果</div>
      )}
      {hasContent && (
        <>
          <div className="tool-test-result-tabs">
            <button
              type="button"
              className={tab === 'request' ? 'active' : ''}
              onClick={() => setTab('request')}
            >
              调用JSON
            </button>
            <button
              type="button"
              className={tab === 'simulate' ? 'active' : ''}
              onClick={() => setTab('simulate')}
            >
              结果（模拟）
            </button>
            <button
              type="button"
              className={tab === 'nice' ? 'active' : ''}
              onClick={() => setTab('nice')}
            >
              结果（友好显示）
            </button>
            <button
              type="button"
              className={tab === 'json' ? 'active' : ''}
              onClick={() => setTab('json')}
            >
              结果（JSON）
            </button>
          </div>
          <div className="tool-test-result-body">
            <ToolTestResultBody
              domainPath={domainPath}
              toolName={toolName}
              result={result}
              requestPayload={requestPayload}
              liveBlock={liveBlock}
              streamedRequestJson={streamedRequestJson}
              tab={tab}
              toolCardViewMode={toolCardViewMode}
              setToolCardMode={setToolCardMode}
            />
          </div>
        </>
      )}
    </>
  );
}

/** 工具测试「结果」tab：任务树头部摘要 + 代码区复制 */
function ToolResultTaskTreeNice({ treeStr, titleLine, summaryText }) {
  const [copied, setCopied] = useState(false);
  const handleCopy = useCallback(
    async (e) => {
      e.stopPropagation();
      try {
        if (navigator.clipboard?.writeText) {
          await navigator.clipboard.writeText(treeStr);
          setCopied(true);
          setTimeout(() => setCopied(false), 1500);
        }
      } catch {
        /* ignore */
      }
    },
    [treeStr],
  );
  return (
    <div className="tool-result-nice tool-result-task-tree">
      <div className="tool-result-task-tree-header-bar">
        {titleLine ? (
          <div className="tool-result-task-tree-header-title">{titleLine}</div>
        ) : null}
        {summaryText ? (
          <div className="tool-result-task-tree-header-summary">{summaryText}</div>
        ) : null}
      </div>
      <div className="tool-result-task-tree-pre-wrap">
        <button
          type="button"
          className="tool-result-task-tree-copy-btn"
          onClick={handleCopy}
          aria-label={copied ? "已复制" : "复制任务树"}
        >
          {copied ? "已复制" : "复制"}
        </button>
        <pre className="tool-result-task-tree-pre">{treeStr}</pre>
      </div>
    </div>
  );
}

function ToolResultNiceView({ toolName, result }) {
  const ok = result && (result.success !== false && !result.error);
  const res = result?.result ?? result;
  const msg = result?.message ?? result?.error;

  if (toolName === 'get_current_time') {
    const time = typeof res === 'string' ? res : (res?.current_time ?? res?.result ?? '');
    return (
      <div className="tool-result-nice tool-result-time">
        <div className="tool-result-time-value">{time}</div>
        {msg && <p className="tool-result-msg">{msg}</p>}
      </div>
    );
  }

  if (toolName === 'get_moon_phase' && res && typeof res === 'object') {
    return (
      <div className="tool-result-nice tool-result-moon">
        <div className="tool-result-moon-emoji">{res.phase_emoji || '🌙'}</div>
        <div className="tool-result-moon-date">{res.date}</div>
        <div className="tool-result-moon-name">{res.phase_name}</div>
        {res.phase_percent != null && (
          <div className="tool-result-moon-bar">
            <div className="tool-result-moon-bar-fill" style={{ width: `${Math.min(100, res.phase_percent)}%` }} />
            <span>{res.phase_percent}%</span>
          </div>
        )}
        {msg && <p className="tool-result-msg">{msg}</p>}
      </div>
    );
  }

  if (toolName === 'get_lunar_calendar' && res && typeof res === 'object') {
    return (
      <div className="tool-result-nice tool-result-lunar">
        {res.solar_date && <div className="tool-result-row"><span>公历</span><strong>{res.solar_date}</strong></div>}
        {res.lunar_display && <div className="tool-result-row"><span>农历</span><strong>{res.lunar_display}</strong></div>}
        {res.festival && <div className="tool-result-row"><span>节日</span><strong>{res.festival}</strong></div>}
        {res.festival_year_lunar != null && <div className="tool-result-row"><span>农历年</span><strong>{res.festival_year_lunar}</strong></div>}
        {msg && <p className="tool-result-msg">{msg}</p>}
      </div>
    );
  }

  if (toolName === 'get_weather' && res && typeof res === 'object') {
    const cur = res.current ?? res;
    const loc = res.location ?? '';
    return (
      <div className="tool-result-nice tool-result-weather">
        {loc && <div className="tool-result-weather-loc">{loc}</div>}
        {cur && typeof cur === 'object' && (
          <div className="tool-result-weather-current">
            <span className="tool-result-weather-desc">{cur.weather_desc ?? cur.weather_code ?? ''}</span>
            {cur.temperature_2m != null && <span>{cur.temperature_2m}°C</span>}
            {cur.relative_humidity_2m != null && <span>湿度 {cur.relative_humidity_2m}%</span>}
            {cur.wind_speed_10m != null && <span>风速 {cur.wind_speed_10m} km/h</span>}
          </div>
        )}
        {res.daily && res.daily.time && res.daily.time.length > 0 && (
          <div className="tool-result-weather-daily">
            <h4>逐日</h4>
            <ul>{res.daily.time.slice(0, 7).map((t, i) => (
              <li key={t}>
                {t}
                {res.daily.temperature_2m_max?.[i] != null && ` 最高 ${res.daily.temperature_2m_max[i]}°C`}
                {res.daily.temperature_2m_min?.[i] != null && ` 最低 ${res.daily.temperature_2m_min[i]}°C`}
              </li>
            ))}</ul>
          </div>
        )}
        {msg && <p className="tool-result-msg">{msg}</p>}
      </div>
    );
  }

  if (toolName === 'search_engine') {
    const items = result?.results ?? result?.links ?? (Array.isArray(res) ? res : []);
    return (
      <div className="tool-result-nice tool-result-search">
        {msg && <p className="tool-result-msg">{msg}</p>}
        {Array.isArray(items) && items.length > 0 ? (
          <div className="tool-result-search-cards">
            {items.slice(0, 20).map((item, i) => (
              <div key={i} className="tool-result-search-card">
                <div className="tool-result-search-title">{item.title || item.name || '无标题'}</div>
                <div className="tool-result-search-link-line">
                  <span className="tool-result-search-link-label">link</span>
                  <a href={item.url || item.link} target="_blank" rel="noopener noreferrer" className="tool-result-search-url">{item.url || item.link || ''}</a>
                </div>
                {(item.desc || item.snippet || item.description) && (
                  <div className="tool-result-search-desc">{item.desc || item.snippet || item.description}</div>
                )}
              </div>
            ))}
          </div>
        ) : (
          <p className="tool-result-muted">无结果或结构不同，请查看 JSON 源码。</p>
        )}
      </div>
    );
  }

  if (toolName === 'read_page_subagent' || toolName === 'fetch_url_rendered') {
    // fetch_url_rendered 一个工具两种产出：有 readings 走概括 UI，否则落到下面的原文 pages 分支
    const readings = res?.readings ?? result?.readings;
    if (toolName === 'read_page_subagent' || (readings && typeof readings === 'object')) {
      return (
        <div className="tool-result-nice">
          <ReadPagesNiceResult result={result} />
        </div>
      );
    }
  }

  if (toolName === 'fetch_url') {
    const rows = fetchUrlTestRows(result);
    if (rows.length) {
      return (
        <div className="tool-result-nice tool-result-fetch-url">
          {rows.map(({ key, row }) => (
            <div key={key} className="tool-result-fetch-plain-block">
              <div className="tool-result-fetch-plain-title">{row.source_url || key}</div>
              <div className={row.error || row.http_error ? 'tool-result-status error' : 'tool-result-muted'}>
                {row.error
                  ? row.error
                  : [row.status_code, (row.content_type || '').split(';')[0], row.kind]
                      .filter(Boolean)
                      .join(' · ')}
              </div>
              {row.kind === 'image' && row.url ? (
                <a href={row.url} target="_blank" rel="noopener noreferrer">
                  <img
                    src={row.url}
                    alt={row.filename || 'fetched'}
                    style={{ maxWidth: '320px', maxHeight: '220px', borderRadius: 4 }}
                  />
                </a>
              ) : null}
              {row.unsupported_for_inline ? (
                <div className="tool-result-muted">{row.note}</div>
              ) : null}
              {typeof row.body_text === 'string' && row.body_text ? (
                <pre className="tool-result-fetch-plain-pre">
                  {row.body_text.length > 4000 ? `${row.body_text.slice(0, 4000)}…` : row.body_text}
                </pre>
              ) : null}
            </div>
          ))}
        </div>
      );
    }
  }

  if (toolName === 'read_page_raw' || toolName === 'fetch_url_rendered') {
    const pages = res?.pages ?? result?.pages;
    if (pages && typeof pages === 'object' && !Array.isArray(pages)) {
      const keys = Object.keys(pages);
      return (
        <div className="tool-result-nice tool-result-fetch-plain">
          {keys.map((k) => {
            const p = pages[k];
            const txt = typeof p?.text_plain === 'string' ? p.text_plain : '';
            const preview = txt.length > 4000 ? `${txt.slice(0, 4000)}…` : txt;
            return (
              <div key={k} className="tool-result-fetch-plain-block">
                <div className="tool-result-fetch-plain-title">{p?.title || k}</div>
                {p?.error ? <div className="tool-result-status error">{p.error}</div> : null}
                {p?.truncated ? <div className="tool-result-muted">（已截断）</div> : null}
                <pre className="tool-result-fetch-plain-pre">{preview || '（无正文）'}</pre>
              </div>
            );
          })}
        </div>
      );
    }
  }

  if (toolName === 'show_task_tree_in_project') {
    const treeStr =
      typeof res?.tree === "string"
        ? res.tree
        : typeof result?.tree === "string"
          ? result.tree
          : "";
    if (result?.error || res?.error || result?.success === false) {
      return (
        <div className="tool-result-nice tool-result-task-tree">
          <div className="tool-result-status error">
            {result?.error || res?.error || "失败"}
          </div>
        </div>
      );
    }
    if (treeStr) {
      const pname = result?.project_name ?? res?.project_name;
      const pid = result?.project_id ?? res?.project_id;
      const titleLine = pname || pid ? `项目：${pname || pid}` : null;
      const summaryText = typeof msg === "string" && msg.trim() ? msg.trim() : null;
      return (
        <ToolResultTaskTreeNice
          treeStr={treeStr}
          titleLine={titleLine}
          summaryText={summaryText}
        />
      );
    }
  }

  if (toolName === 'doc_get_tree') {
    const treeStr =
      typeof res?.tree === 'string'
        ? res.tree
        : typeof result?.tree === 'string'
          ? result.tree
          : '';
    if (result?.error || res?.error || result?.success === false) {
      return (
        <div className="tool-result-nice tool-result-task-tree">
          <div className="tool-result-status error">
            {result?.error || res?.error || '失败'}
          </div>
        </div>
      );
    }
    if (treeStr) {
      const summaryText = typeof result?.message === 'string' && result.message.trim()
        ? result.message.trim()
        : null;
      const meta = result?.meta && typeof result.meta === 'object' ? result.meta : null;
      const metaLine = meta
        ? `节点 ${meta.node_count ?? '—'} 个 · 根 ${meta.root_count ?? '—'} 个 · 完整 id`
        : null;
      return (
        <ToolResultTaskTreeNice
          treeStr={treeStr}
          titleLine={metaLine}
          summaryText={summaryText}
        />
      );
    }
    if (Array.isArray(result?.tree)) {
      const byId = {};
      result.tree.forEach((n) => { byId[n.id] = n; });
      const walk = (id, depth) => {
        const n = byId[id];
        if (!n) return [];
        const children = (n.children || []).map((cid) => walk(cid, depth + 1)).flat();
        return [{ ...n, _depth: depth }, ...children];
      };
      const roots = result.tree.filter((n) => !n.parentId || !byId[n.parentId]);
      const list = roots.flatMap((r) => walk(r.id, 0));
      return (
        <div className="tool-result-nice tool-result-doctree">
          <ul className="tool-result-doctree-list">
            {list.map((n) => (
              <li key={n.id} style={{ paddingLeft: (n._depth || 0) * 16 }}>
                <span className="tool-result-doctree-type">{n.type || 'node'}</span>
                <strong>{n.name || n.id}</strong>
                <code className="tool-result-doctree-id">{n.id}</code>
              </li>
            ))}
          </ul>
        </div>
      );
    }
  }

  if (toolName === 'doc_read') {
    const md = typeof result?.markdown === 'string' ? result.markdown : '';
    if (result?.success === false || result?.error) {
      return (
        <div className="tool-result-nice tool-result-read-doc">
          <div className="tool-result-status error">{result.error || '失败'}</div>
        </div>
      );
    }
    if (md) {
      return (
        <div className="tool-result-nice tool-result-read-doc">
          <div className="tool-result-status success">成功</div>
          {typeof msg === 'string' && msg.trim() && msg !== md ? (
            <p className="tool-result-msg">{msg}</p>
          ) : null}
          <pre className="tool-result-markdown">{md}</pre>
        </div>
      );
    }
    return (
      <div className="tool-result-nice tool-result-read-doc">
        <div className={`tool-result-status ${ok ? 'success' : 'error'}`}>{ok ? '成功' : '失败'}</div>
        <p className="tool-result-muted">无 markdown 正文</p>
      </div>
    );
  }

  if (
    ['doc_delete', 'doc_move', 'doc_write_as_md', 'doc_edit_as_md', 'doc_patch_as_md'].includes(toolName)
  ) {
    return (
      <div className="tool-result-nice tool-result-flowdoc">
        <div className={`tool-result-status ${ok ? 'success' : 'error'}`}>{ok ? '成功' : '失败'}</div>
        {msg && <p className="tool-result-msg">{msg}</p>}
        {result?.deleted?.length > 0 && <p>已删除: {result.deleted.join(', ')}</p>}
        {result?.errors?.length > 0 && <ul>{result.errors.map((e, i) => <li key={i}>{e.item_id}: {e.error}</li>)}</ul>}
        {result?.item && <p>已移动: {JSON.stringify(result.item)}</p>}
        {res && typeof res === 'string' && <pre className="tool-result-markdown">{res}</pre>}
      </div>
    );
  }

  if (toolName?.startsWith('local_')) {
    const err = result?.error;
    const success = result?.success === true && !err;
    const writtenPath = result?.path ?? result?.written_path ?? result?.file_path;
    if ((toolName === 'local_write_file' || toolName === 'local_edit_file') && success) {
      return (
        <div className="tool-result-nice tool-result-local">
          <div className="tool-result-status success">成功</div>
          <p className="tool-result-msg">{toolName === 'local_write_file' ? '文件已写入' : '文件已修改'}{writtenPath ? `：${writtenPath}` : ''}</p>
        </div>
      );
    }
    const out = result?.stdout ?? result?.output ?? (typeof res === 'string' ? res : null);
    const stderr = result?.stderr;
    const exitCode = result?.exit_code ?? result?.exitCode;
    const entries = result?.entries ?? res?.entries;
    const content = result?.content ?? res?.content ?? (typeof res === 'string' ? res : null);
    const summary = result?.summary ?? res?.summary ?? res?.run_summary;
    return (
      <div className="tool-result-nice tool-result-local">
        {err && <div className="tool-result-status error">{err}</div>}
        {!err && <div className="tool-result-status success">成功</div>}
        {exitCode != null && <div className="tool-result-row"><span>退出码</span><strong>{exitCode}</strong></div>}
        {out && <pre className="tool-result-stdout">{out}</pre>}
        {stderr && <pre className="tool-result-stderr">{stderr}</pre>}
        {content && <pre className="tool-result-file">{content}</pre>}
        {summary && <pre className="tool-result-summary">{typeof summary === 'string' ? summary : JSON.stringify(summary, null, 2)}</pre>}
        {Array.isArray(entries) && entries.length > 0 && (
          <ul className="tool-result-list">
            {entries.map((e, i) => (
              <li key={i}>
                {e.name ?? e.path ?? e}
                {e.type === 'dir' ? ' 📁' : ''}
              </li>
            ))}
          </ul>
        )}
        {!err && !out && !stderr && !content && !summary && !(Array.isArray(entries) && entries.length > 0) && (
          <p className="tool-result-muted">请查看 JSON 源码了解完整结构。</p>
        )}
      </div>
    );
  }

  return (
    <div className="tool-result-nice tool-result-fallback">
      {msg && <p className="tool-result-msg">{msg}</p>}
      {ok && <div className="tool-result-status success">成功</div>}
      <p className="tool-result-muted">该工具暂无专用友好展示，请切换至 JSON 源码查看。</p>
    </div>
  );
}

/** 可拖拽宽度的左右分栏：左侧固定宽，中间拖拽条，右侧自适应 */
function ResizablePanelLayout({ leftWidth, onLeftWidthChange, minLeft = MIN_PARAMS_WIDTH, left, right }) {
  const dragRef = useRef({ active: false, startX: 0, startW: 0 });

  const handleMove = useCallback((e) => {
    if (!dragRef.current.active) return;
    const diff = e.clientX - dragRef.current.startX;
    const newW = Math.max(minLeft, dragRef.current.startW + diff);
    onLeftWidthChange(newW);
  }, [minLeft, onLeftWidthChange]);

  const handleEnd = useCallback(() => {
    dragRef.current.active = false;
    document.removeEventListener('mousemove', handleMove);
    document.removeEventListener('mouseup', handleEnd);
    document.body.style.cursor = '';
    document.body.style.userSelect = '';
  }, [handleMove]);

  const handleStart = useCallback((e) => {
    e.preventDefault();
    dragRef.current = { active: true, startX: e.clientX, startW: leftWidth };
    document.addEventListener('mousemove', handleMove);
    document.addEventListener('mouseup', handleEnd);
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';
  }, [leftWidth, handleMove, handleEnd]);

  return (
    <div className="tool-test-panel-layout">
      <aside className="tool-test-panel-params" style={{ width: leftWidth }}>
        {left}
      </aside>
      <div
        className="tool-test-resize-handle tool-test-resize-handle-params"
        style={{ left: `${leftWidth - 2}px` }}
        onMouseDown={handleStart}
        aria-label="拖拽调整参数栏宽度"
      />
      <div className="tool-test-panel-result">{right}</div>
    </div>
  );
}

export default function ToolTest() {
  const navigate = useNavigate();
  const { packagePath: urlPackagePath, toolName: urlToolName } = useParams();
  const { getAuthHeaders } = useAuthContext();
  const [catalog, setCatalog] = useState({ packages: [] });
  const [loading, setLoading] = useState(true);
  const [collapsed, setCollapsed] = useState(getStoredCollapsed);
  const [selected, setSelected] = useState(null);
  const initialSyncDone = useRef(false);

  const [treeSidebarWidth, setTreeSidebarWidth] = useState(DEFAULT_TREE_WIDTH);
  const [paramsSidebarWidth, setParamsSidebarWidth] = useState(DEFAULT_PARAMS_WIDTH);
  const layoutSaveTimeoutRef = useRef(null);
  const treeDragRef = useRef({ active: false, startX: 0, startW: 0 });

  const saveLayoutPrefs = useCallback((updates) => {
    const payload = { ...updates };
    if (layoutSaveTimeoutRef.current) clearTimeout(layoutSaveTimeoutRef.current);
    layoutSaveTimeoutRef.current = setTimeout(async () => {
      try {
        await fetch(`${API_BASE}/user/layout-preferences`, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
      } catch (e) {
        console.error('保存布局偏好失败', e);
      }
      layoutSaveTimeoutRef.current = null;
    }, 400);
  }, [getAuthHeaders]);

  const handleTreeResizeMove = useCallback((e) => {
    if (!treeDragRef.current.active) return;
    const diff = e.clientX - treeDragRef.current.startX;
    const newW = Math.max(MIN_TREE_WIDTH, treeDragRef.current.startW + diff);
    setTreeSidebarWidth(newW);
    saveLayoutPrefs({ tool_test_tree_width: newW });
  }, [saveLayoutPrefs]);

  const handleTreeResizeEnd = useCallback(() => {
    treeDragRef.current.active = false;
    document.removeEventListener('mousemove', handleTreeResizeMove);
    document.removeEventListener('mouseup', handleTreeResizeEnd);
    document.body.style.cursor = '';
    document.body.style.userSelect = '';
  }, [handleTreeResizeMove]);

  const handleTreeResizeStart = useCallback((e) => {
    e.preventDefault();
    treeDragRef.current = { active: true, startX: e.clientX, startW: treeSidebarWidth };
    document.addEventListener('mousemove', handleTreeResizeMove);
    document.addEventListener('mouseup', handleTreeResizeEnd);
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';
  }, [treeSidebarWidth, handleTreeResizeMove, handleTreeResizeEnd]);

  const handleParamsWidthChange = useCallback((newW) => {
    setParamsSidebarWidth(newW);
    saveLayoutPrefs({ tool_test_params_width: newW });
  }, [saveLayoutPrefs]);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        setLoading(true);
        const [catalogRes, prefsRes] = await Promise.all([
          fetch(`${API_BASE}/tools/catalog`, { headers: getAuthHeaders() }),
          fetch(`${API_BASE}/user/layout-preferences`, { headers: getAuthHeaders() }),
        ]);
        if (!cancelled) {
          if (catalogRes.ok) {
            const data = await catalogRes.json();
            setCatalog(data);
          }
          if (prefsRes.ok) {
            const prefs = await prefsRes.json();
            if (typeof prefs.tool_test_tree_width === 'number' && prefs.tool_test_tree_width >= MIN_TREE_WIDTH) {
              setTreeSidebarWidth(prefs.tool_test_tree_width);
            }
            if (typeof prefs.tool_test_params_width === 'number' && prefs.tool_test_params_width >= MIN_PARAMS_WIDTH) {
              setParamsSidebarWidth(prefs.tool_test_params_width);
            }
          }
        }
      } catch (e) {
        if (!cancelled) console.error(e);
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, [getAuthHeaders]);

  useEffect(() => {
    return () => {
      document.removeEventListener('mousemove', handleTreeResizeMove);
      document.removeEventListener('mouseup', handleTreeResizeEnd);
      if (layoutSaveTimeoutRef.current) clearTimeout(layoutSaveTimeoutRef.current);
    };
  }, [handleTreeResizeMove, handleTreeResizeEnd]);

  // URL 与 localStorage 同步：catalog 加载后根据 URL 或本地持久化决定 selected
  useEffect(() => {
    if (loading || !catalog.packages || catalog.packages.length === 0) return;
    if (initialSyncDone.current) return;
    initialSyncDone.current = true;

    let nextSelected = null;
    if (urlPackagePath && urlToolName) {
      const domainPath = segmentToDomainPath(urlPackagePath);
      const toolName = decodeURIComponent(urlToolName);
      nextSelected = validateSelection(catalog, { domain_path: domainPath, tool_name: toolName });
      if (!nextSelected) {
        navigate('/tools-test', { replace: true });
      }
    }
    if (!nextSelected) {
      const stored = getStoredSelection();
      nextSelected = validateSelection(catalog, stored);
      if (nextSelected) {
        const seg = encodeURIComponent(domainPathToSegment(nextSelected.domain_path));
        const tool = encodeURIComponent(nextSelected.tool_name);
        navigate(`/tools-test/${seg}/${tool}`, { replace: true });
      }
    }
    if (nextSelected) setSelected(nextSelected);
  }, [loading, catalog, urlPackagePath, urlToolName, navigate]);

  // 折叠状态持久化
  useEffect(() => {
    setStoredCollapsed(collapsed);
  }, [collapsed]);

  const togglePackage = (path) => {
    setCollapsed((prev) => ({ ...prev, [path]: !prev[path] }));
  };

  const handleSelectTool = (domainPath, toolName) => {
    const next = { domain_path: domainPath, tool_name: toolName };
    setSelected(next);
    setStoredSelection(next);
    const seg = encodeURIComponent(domainPathToSegment(domainPath));
    const tool = encodeURIComponent(toolName);
    navigate(`/tools-test/${seg}/${tool}`);
  };

  return (
    <div className="tool-test-page">
      <header className="tool-test-header">
        <h1>工具测试</h1>
        <button type="button" className="tool-test-back" onClick={() => navigate('/')}>
          返回对话
        </button>
      </header>
      <div className="tool-test-body">
        <aside className="tool-test-sidebar" style={{ width: treeSidebarWidth }}>
          {loading ? (
            <div className="tool-test-sidebar-loading">加载中…</div>
          ) : (
            <ul className="tool-test-tree">
              {(catalog.packages || []).map((pkg) => {
                const isCollapsed = collapsed[pkg.path];
                const tools = pkg.tools || [];
                return (
                  <li key={pkg.path} className="tool-test-tree-package">
                    <button
                      type="button"
                      className="tool-test-tree-package-btn"
                      onClick={() => togglePackage(pkg.path)}
                      aria-expanded={!isCollapsed}
                    >
                      <span className="tool-test-tree-chevron">{isCollapsed ? '▶' : '▼'}</span>
                      <span>{pkg.path}</span>
                    </button>
                    {!isCollapsed && (
                      <ul className="tool-test-tree-tools">
                        {tools.map((t) => {
                          const toolName = t.name || '';
                          const active = selected?.domain_path === pkg.path && selected?.tool_name === toolName;
                          return (
                            <li key={toolName}>
                              <button
                                type="button"
                                className={`tool-test-tree-tool-btn ${active ? 'active' : ''}`}
                                onClick={() => handleSelectTool(pkg.path, toolName)}
                              >
                                {toolName}
                              </button>
                            </li>
                          );
                        })}
                      </ul>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
        </aside>
        <div
          className="tool-test-resize-handle tool-test-resize-handle-tree"
          style={{ left: `${treeSidebarWidth - 2}px` }}
          onMouseDown={handleTreeResizeStart}
          aria-label="拖拽调整工具列宽度"
        />
        <main className="tool-test-main">
          {!selected ? (
            <div className="tool-test-placeholder">请在左侧选择要测试的工具</div>
          ) : isTestable(selected.tool_name) ? (
            selected.tool_name === 'memory_recall' ? (
              <MemoryRecallTestPanel
                domainPath={selected.domain_path}
                toolName={selected.tool_name}
                getAuthHeaders={getAuthHeaders}
                paramsSidebarWidth={paramsSidebarWidth}
                onParamsResize={handleParamsWidthChange}
              />
            ) : selected.tool_name === 'search_engine' ? (
              <SearchTestPanel
                domainPath={selected.domain_path}
                toolName={selected.tool_name}
                getAuthHeaders={getAuthHeaders}
                paramsSidebarWidth={paramsSidebarWidth}
                onParamsResize={handleParamsWidthChange}
              />
            ) : selected.tool_name === 'fetch_url_rendered' ? (
              <FetchUrlRenderedTestPanel
                domainPath={selected.domain_path}
                toolName={selected.tool_name}
                getAuthHeaders={getAuthHeaders}
                paramsSidebarWidth={paramsSidebarWidth}
                onParamsResize={handleParamsWidthChange}
              />
            ) : selected.tool_name === 'fetch_url' ? (
              <FetchUrlTestPanel
                domainPath={selected.domain_path}
                toolName={selected.tool_name}
                getAuthHeaders={getAuthHeaders}
                paramsSidebarWidth={paramsSidebarWidth}
                onParamsResize={handleParamsWidthChange}
              />
            ) : isExecutorTool(selected.tool_name) ? (
              <ExecutorTestWrap
                selected={selected}
                getAuthHeaders={getAuthHeaders}
                paramsSidebarWidth={paramsSidebarWidth}
                onParamsResize={handleParamsWidthChange}
              />
            ) : selected.domain_path === '/tools/planning' ? (
              <PlanningTestPanel
                domainPath={selected.domain_path}
                toolName={selected.tool_name}
                getAuthHeaders={getAuthHeaders}
                paramsSidebarWidth={paramsSidebarWidth}
                onParamsResize={handleParamsWidthChange}
              />
            ) : selected.domain_path === '/tools/flowdoc' ? (
              <FlowDocItemMetaProvider conversationId={undefined} getAuthHeaders={getAuthHeaders}>
                <FlowDocTestPanel
                  domainPath={selected.domain_path}
                  toolName={selected.tool_name}
                  getAuthHeaders={getAuthHeaders}
                  paramsSidebarWidth={paramsSidebarWidth}
                  onParamsResize={handleParamsWidthChange}
                />
              </FlowDocItemMetaProvider>
            ) : selected.domain_path === '/tools/dev' ? (
              <DevToolsTestPanel
                domainPath={selected.domain_path}
                toolName={selected.tool_name}
                getAuthHeaders={getAuthHeaders}
                paramsSidebarWidth={paramsSidebarWidth}
                onParamsResize={handleParamsWidthChange}
              />
            ) : (
              <GeneralAstroTestPanel
                domainPath={selected.domain_path}
                toolName={selected.tool_name}
                getAuthHeaders={getAuthHeaders}
                paramsSidebarWidth={paramsSidebarWidth}
                onParamsResize={handleParamsWidthChange}
              />
            )
          ) : (
            <div className="tool-test-unsupported">暂不支持测试</div>
          )}
        </main>
      </div>
    </div>
  );
}

function SearchTestPanel({ domainPath, toolName, getAuthHeaders, paramsSidebarWidth, onParamsResize }) {
  const stored = getStoredParams('search_engine');
  const [queriesText, setQueriesText] = useState(stored.queriesText ?? '');
  const [resultsPerQuery, setResultsPerQuery] = useState(
    stored.resultsPerQuery !== undefined ? Number(stored.resultsPerQuery) : 10
  );
  const [topN, setTopN] = useState(stored.topN !== undefined ? Number(stored.topN) : 0);
  const [searchGoal, setSearchGoal] = useState(stored.searchGoal ?? '');
  const validModes = ['tencent-api', 'google_serp_api', 'bing_serp_api', 'ddg_serp_api'];
  const [searchMode, setSearchMode] = useState(
    stored.searchMode && validModes.includes(stored.searchMode) ? stored.searchMode : 'tencent-api'
  );
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);
  const [lastRequest, setLastRequest] = useState(null);
  const [liveBlock, setLiveBlock] = useState(null);
  const streamedRequestJson = useStreamRequestJson(lastRequest, loading);
  const saveTimeoutRef = useRef(null);
  const streamAcRef = useRef(null);

  useEffect(() => {
    if (saveTimeoutRef.current) clearTimeout(saveTimeoutRef.current);
    saveTimeoutRef.current = setTimeout(() => {
      setStoredParams('search_engine', {
        queriesText,
        resultsPerQuery,
        topN,
        searchGoal,
        searchMode,
      });
    }, 400);
    return () => {
      if (saveTimeoutRef.current) clearTimeout(saveTimeoutRef.current);
    };
  }, [queriesText, resultsPerQuery, topN, searchGoal, searchMode]);

  const handleSubmit = async (e) => {
    e.preventDefault();
    const queries = queriesText
      .split('\n')
      .map((s) => s.trim())
      .filter(Boolean);
    if (!queries.length) {
      setError('请至少输入一条搜索词');
      return;
    }
    const args = {
      queries,
      results_per_query: resultsPerQuery,
      search_mode: searchMode,
    };
    if (queries.length > 1) {
      if (!searchGoal.trim()) {
        setError('多条搜索时请填写「搜索目标」');
        return;
      }
      args.top_n = Math.max(1, topN) || 5;
      args.search_goal = searchGoal.trim();
    } else if (topN > 0) {
      args.top_n = topN;
      if (searchGoal.trim()) args.search_goal = searchGoal.trim();
    }
    setError(null);
    setResult(null);
    setLastRequest({ domain_path: domainPath, tool_name: toolName, arguments: args });
    setLiveBlock(null);
    setLoading(true);
    streamAcRef.current = new AbortController();
    const onAborted = createToolTestOnAborted(toolName, setLoading, setLiveBlock, setResult, setError);
    await runToolTestStream({
      domainPath,
      toolName,
      arguments: args,
      getAuthHeaders,
      signal: streamAcRef.current.signal,
      onAborted,
      onChunk: setLiveBlock,
      onResult: (res, payload) => {
        setResult(res);
        setLastRequest(payload);
        setLiveBlock((prev) => mergeToolTestStreamFinalBlock(prev, toolName, payload, res));
        setLoading(false);
      },
      onError: (msg) => {
        setError(msg);
        setLoading(false);
      },
    });
  };

  return (
    <div className="tool-test-panel">
      <ResizablePanelLayout
        leftWidth={paramsSidebarWidth ?? DEFAULT_PARAMS_WIDTH}
        onLeftWidthChange={onParamsResize}
        left={
          <>
            <div className="tool-test-params-title">search_engine</div>
            <form onSubmit={handleSubmit} className="tool-test-form">
            <label>
              <span>搜索词（每行一条，多条将并行搜索）</span>
              <textarea
                value={queriesText}
                onChange={(e) => setQueriesText(e.target.value)}
                rows={4}
                placeholder="例如：React 18 新特性"
              />
            </label>
            <label>
              <span>每条查询结果数 (1–50)</span>
              <input
                type="number"
                min={1}
                max={50}
                value={resultsPerQuery}
                onChange={(e) => setResultsPerQuery(Number(e.target.value) || 10)}
              />
            </label>
            <label>
              <span>搜索目标（多条搜索时必填，用于 top_n 筛选）</span>
              <input
                type="text"
                value={searchGoal}
                onChange={(e) => setSearchGoal(e.target.value)}
                placeholder="例如：对比 A 与 B、综述某主题"
              />
            </label>
            <label>
              <span>Top N（合并后保留条数，0 表示不筛）</span>
              <input
                type="number"
                min={0}
                value={topN}
                onChange={(e) => setTopN(Number(e.target.value) || 0)}
              />
            </label>
            <label>
              <span>搜索引擎</span>
              <select value={searchMode} onChange={(e) => setSearchMode(e.target.value)}>
                <option value="tencent-api">腾讯云 API（默认）</option>
                <option value="google_serp_api">Google SerpAPI（最优质，需 SERPAPI_API_KEY）</option>
                <option value="bing_serp_api">Bing SerpAPI（备选）</option>
                <option value="ddg_serp_api">DuckDuckGo SerpAPI（备选）</option>
              </select>
            </label>
            <ToolTestSubmitRow
              loading={loading}
              loadingLabel="执行中…"
              idleLabel="执行搜索"
              onStop={() => interruptToolTestStream(getAuthHeaders, streamAcRef)}
            />
          </form>
          </>
        }
        right={
          <ToolTestResultPanel
            domainPath={domainPath}
            toolName="search_engine"
            result={result}
            error={error}
            requestPayload={lastRequest}
            liveBlock={liveBlock}
            streamedRequestJson={streamedRequestJson}
          />
        }
      />
    </div>
  );
}

function MemoryRecallTestPanel({ domainPath, toolName, getAuthHeaders, paramsSidebarWidth, onParamsResize }) {
  const stored = getStoredParams('memory_recall');
  const [query, setQuery] = useState(stored.query ?? '');
  const [url, setUrl] = useState(stored.url ?? '');
  const [agentIds, setAgentIds] = useState([]);
  const [selectedAgent, setSelectedAgent] = useState(stored.agentId ?? '');
  const [agentProfile, setAgentProfile] = useState(null); // { agent_id, encrypted, k_agent_blob, ... }
  const [agentProfileLoading, setAgentProfileLoading] = useState(false);
  // K_user 从本机 user storage 静默读，不暴露给用户编辑——加密 agent 必须先在
  // FlopsWeb 完成 Phase 1 加密登录把 K_user 持久化才能解记忆。
  const kUserB64 = (() => {
    try { return getStorage().getKUser() || ''; } catch { return ''; }
  })();
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);
  const [lastRequest, setLastRequest] = useState(null);
  const [liveBlock, setLiveBlock] = useState(null);
  const streamedRequestJson = useStreamRequestJson(lastRequest, loading);
  const streamAcRef = useRef(null);

  // 拉 agent 列表
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch(`${API_BASE}/agentf/agent-ids`, { headers: getAuthHeaders() });
        if (!res.ok || cancelled) return;
        const data = await res.json();
        const ids = Array.isArray(data?.agent_ids) ? data.agent_ids : [];
        setAgentIds(ids);
        // 默认选中：localStorage 里存的（如有），否则首个
        if (!selectedAgent && ids.length > 0) setSelectedAgent(ids[0]);
      } catch {
        /* ignore */
      }
    })();
    return () => { cancelled = true; };
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  // 选中 agent 后拉 profile（拿 encrypted 标记 + k_agent_blob）
  useEffect(() => {
    if (!selectedAgent) { setAgentProfile(null); return; }
    let cancelled = false;
    setAgentProfileLoading(true);
    (async () => {
      try {
        const res = await fetch(`${API_BASE}/agent/profile?agent_id=${encodeURIComponent(selectedAgent)}`, { headers: getAuthHeaders() });
        if (!res.ok || cancelled) { setAgentProfile(null); return; }
        const data = await res.json();
        if (!cancelled) setAgentProfile(data || null);
      } catch {
        if (!cancelled) setAgentProfile(null);
      } finally {
        if (!cancelled) setAgentProfileLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, [selectedAgent, getAuthHeaders]);

  useEffect(() => {
    setStoredParams('memory_recall', { query, url, agentId: selectedAgent });
  }, [query, url, selectedAgent]);

  const isEncryptedAgent = !!(agentProfile && agentProfile.encrypted);
  const hasKAgentBlob = !!(agentProfile && agentProfile.k_agent_blob);
  const kUserMissing = isEncryptedAgent && !kUserB64.trim();
  const submitDisabled = !selectedAgent || kUserMissing;

  const handleSubmit = async (e) => {
    e.preventDefault();
    const q = query.trim();
    const u = url.trim();
    if (q && u) { setError('query 与 url 互斥，请只填一个'); return; }
    if (!q && !u) { setError('请填写 query 或 url 其一'); return; }
    if (!selectedAgent) { setError('请选择一个 agent'); return; }

    let extraHeaders = null;
    if (isEncryptedAgent && hasKAgentBlob) {
      try {
        const kUserBytes = base64ToBytes(kUserB64.trim());
        if (!kUserBytes || kUserBytes.length !== 32) throw new Error('K_user 不是 32 字节');
        const kAgentBytes = deriveKAgentFromBlob(agentProfile.k_agent_blob, kUserBytes);
        const pubPem = await getTransportPubkey();
        if (!pubPem) throw new Error('拿不到 transport pubkey');
        const wireB64 = wrapKAgentForWire(kAgentBytes, pubPem);
        extraHeaders = { 'X-Flops-K-Agent-Wire': wireB64 };
      } catch (cryptoErr) {
        setError(`K_agent 派生 / 打包失败：${cryptoErr?.message || cryptoErr}`);
        return;
      }
    }

    const args = {};
    if (q) args.query = q;
    if (u) args.url = u;

    setError(null);
    setResult(null);
    setLastRequest({ domain_path: domainPath, tool_name: toolName, arguments: args });
    setLiveBlock(null);
    setLoading(true);
    streamAcRef.current = new AbortController();
    const onAborted = createToolTestOnAborted(toolName, setLoading, setLiveBlock, setResult, setError);
    await runToolTestStream({
      domainPath,
      toolName,
      arguments: args,
      getAuthHeaders,
      signal: streamAcRef.current.signal,
      onAborted,
      onChunk: setLiveBlock,
      onResult: (res, payload) => {
        setResult(res);
        setLastRequest(payload);
        setLiveBlock((prev) => mergeToolTestStreamFinalBlock(prev, toolName, payload, res));
        setLoading(false);
      },
      onError: (msg) => {
        setError(msg);
        setLoading(false);
      },
      extraBody: { bound_agent_id: selectedAgent },
      extraHeaders,
    });
  };

  return (
    <div className="tool-test-panel">
      <ResizablePanelLayout
        leftWidth={paramsSidebarWidth ?? DEFAULT_PARAMS_WIDTH}
        onLeftWidthChange={onParamsResize}
        left={
          <>
            <div className="tool-test-params-title">memory_recall</div>
            <form onSubmit={handleSubmit} className="tool-test-form">
              <p className="tool-test-form-hint">
                从当前 user 的某个 agent 的可检索记忆里 grep。query：自然语言问句（小模型抽关键词 + 跨记忆 grep）。
                url：直接读某记忆文件全文（与命中 source 同款路径）。
              </p>

              <label>
                <span>Agent</span>
                <select
                  value={selectedAgent}
                  onChange={(e) => setSelectedAgent(e.target.value)}
                >
                  {agentIds.length === 0 && <option value="">（加载中…）</option>}
                  {agentIds.map((aid) => (
                    <option key={aid} value={aid}>{aid}</option>
                  ))}
                </select>
              </label>
              {selectedAgent && (
                <p className="tool-test-form-hint" style={{ marginTop: '-6px' }}>
                  {agentProfileLoading
                    ? '加载 agent profile…'
                    : isEncryptedAgent
                      ? <span style={{ color: '#4a7bb8' }}>● 加密 agent</span>
                      : <span style={{ color: '#7a7' }}>● 明文 agent</span>
                  }
                </p>
              )}

              {kUserMissing && (
                <p className="tool-test-form-hint" style={{ color: 'var(--color-text-muted)' }}>
                  未登录加密，无法查询加密 agent 的记忆——请先在 FlopsWeb 完成 Phase 1 加密登录（K_user 写进本机 localStorage）后再回来。
                </p>
              )}

              <label>
                <span>query（与 url 互斥）</span>
                <textarea
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  rows={3}
                  placeholder="例如：何英钒"
                  disabled={!!url.trim()}
                />
              </label>
              <label>
                <span>url（与 query 互斥）</span>
                <input
                  type="text"
                  value={url}
                  onChange={(e) => setUrl(e.target.value)}
                  placeholder={selectedAgent ? `flops-memory://${selectedAgent}/MEMORY.md` : 'flops-memory://default/MEMORY.md'}
                  disabled={!!query.trim()}
                />
              </label>

              <ToolTestSubmitRow
                loading={loading}
                loadingLabel="检索中…"
                idleLabel={
                  !selectedAgent
                    ? '需选 agent'
                    : kUserMissing
                      ? '未登录加密'
                      : '执行'
                }
                onStop={() => interruptToolTestStream(getAuthHeaders, streamAcRef)}
              />
            </form>
          </>
        }
        right={
          <ToolTestResultPanel
            domainPath={domainPath}
            toolName={toolName}
            result={result}
            error={error}
            requestPayload={lastRequest}
            liveBlock={liveBlock}
            streamedRequestJson={streamedRequestJson}
          />
        }
      />
    </div>
  );
}

function FetchUrlRenderedTestPanel({ domainPath, toolName, getAuthHeaders, paramsSidebarWidth, onParamsResize }) {
  const stored = getStoredParams('fetch_url_rendered');
  const [urlsText, setUrlsText] = useState(stored.urlsText ?? '');
  const [summarize, setSummarize] = useState(stored.summarize === true);
  const [goal, setGoal] = useState(stored.goal ?? '');
  const [maxTextChars, setMaxTextChars] = useState(
    stored.maxTextChars != null && String(stored.maxTextChars) !== '' ? String(stored.maxTextChars) : '',
  );
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);
  const [lastRequest, setLastRequest] = useState(null);
  const [liveBlock, setLiveBlock] = useState(null);
  const streamedRequestJson = useStreamRequestJson(lastRequest, loading);
  const saveTimeoutRef = useRef(null);
  const streamAcRef = useRef(null);

  useEffect(() => {
    if (saveTimeoutRef.current) clearTimeout(saveTimeoutRef.current);
    saveTimeoutRef.current = setTimeout(() => {
      setStoredParams('fetch_url_rendered', { urlsText, summarize, goal, maxTextChars });
    }, 400);
    return () => {
      if (saveTimeoutRef.current) clearTimeout(saveTimeoutRef.current);
    };
  }, [urlsText, summarize, goal, maxTextChars]);

  const handleSubmit = async (e) => {
    e.preventDefault();
    const urls = urlsText
      .split('\n')
      .map((s2) => s2.trim())
      .filter(Boolean);
    if (!urls.length) {
      setError('请至少输入一个 URL');
      return;
    }
    const items = urls.map((url) => ({ url }));
    // 字段顺序与 schema 一致：summarize / goal 在 items 之前
    const args = {};
    if (summarize) {
      args.summarize = true;
      const g = goal.trim();
      if (g) args.goal = g;
    }
    args.items = items;
    if (!summarize) {
      const m = maxTextChars.trim();
      if (m) {
        const n = parseInt(m, 10);
        if (!Number.isNaN(n) && n > 0) args.max_text_chars = n;
      }
    }
    setError(null);
    setResult(null);
    setLastRequest({ domain_path: domainPath, tool_name: toolName, arguments: args });
    setLiveBlock(null);
    setLoading(true);
    streamAcRef.current = new AbortController();
    const onAborted = createToolTestOnAborted(toolName, setLoading, setLiveBlock, setResult, setError);
    await runToolTestStream({
      domainPath,
      toolName,
      arguments: args,
      getAuthHeaders,
      signal: streamAcRef.current.signal,
      onAborted,
      onChunk: setLiveBlock,
      onResult: (res, payload) => {
        setResult(res);
        setLastRequest(payload);
        setLiveBlock((prev) => mergeToolTestStreamFinalBlock(prev, toolName, payload, res));
        setLoading(false);
      },
      onError: (msg) => {
        setError(msg);
        setLoading(false);
      },
    });
  };

  return (
    <div className="tool-test-panel">
      <div className="tool-test-panel-layout">
        <aside className="tool-test-panel-params">
          <div className="tool-test-params-title">fetch_url_rendered</div>
          <form onSubmit={handleSubmit} className="tool-test-form">
            <label className="tool-test-form-checkbox">
              <input
                type="checkbox"
                checked={summarize}
                onChange={(e) => setSummarize(e.target.checked)}
              />
              <span>summarize（过概括模型出摘要要点；不勾选则返回瘦身原文）</span>
            </label>
            {summarize ? (
              <label>
                <span>阅读目标 goal（可选）</span>
                <input
                  type="text"
                  value={goal}
                  onChange={(e) => setGoal(e.target.value)}
                  placeholder="例如：提取产品价格与规格"
                />
              </label>
            ) : (
              <label>
                <span>max_text_chars（可选，默认约 32000）</span>
                <input
                  type="text"
                  inputMode="numeric"
                  value={maxTextChars}
                  onChange={(e) => setMaxTextChars(e.target.value)}
                  placeholder="留空使用默认"
                />
              </label>
            )}
            <label>
              <span>URL 列表（每行一个）</span>
              <textarea
                value={urlsText}
                onChange={(e) => setUrlsText(e.target.value)}
                rows={5}
                placeholder="https://example.com/page1\nhttps://example.com/page2"
              />
            </label>
            <ToolTestSubmitRow
              loading={loading}
              loadingLabel="执行中…"
              idleLabel={summarize ? '执行阅读' : '抓取原文'}
              onStop={() => interruptToolTestStream(getAuthHeaders, streamAcRef)}
            />
          </form>
        </aside>
        <div className="tool-test-panel-result">
          <ToolTestResultPanel
            domainPath={domainPath}
            toolName="fetch_url_rendered"
            result={result}
            error={error}
            requestPayload={lastRequest}
            liveBlock={liveBlock}
            streamedRequestJson={streamedRequestJson}
          />
        </div>
      </div>
    </div>
  );
}

function FetchUrlTestPanel({ domainPath, toolName, getAuthHeaders, paramsSidebarWidth, onParamsResize }) {
  const stored = getStoredParams('fetch_url');
  const [urlsText, setUrlsText] = useState(stored.urlsText ?? '');
  const [timeoutSec, setTimeoutSec] = useState(
    stored.timeoutSec != null && String(stored.timeoutSec) !== '' ? String(stored.timeoutSec) : '',
  );
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);
  const [lastRequest, setLastRequest] = useState(null);
  const [liveBlock, setLiveBlock] = useState(null);
  const streamedRequestJson = useStreamRequestJson(lastRequest, loading);
  const saveTimeoutRef = useRef(null);
  const streamAcRef = useRef(null);

  useEffect(() => {
    if (saveTimeoutRef.current) clearTimeout(saveTimeoutRef.current);
    saveTimeoutRef.current = setTimeout(() => {
      setStoredParams('fetch_url', { urlsText, timeoutSec });
    }, 400);
    return () => {
      if (saveTimeoutRef.current) clearTimeout(saveTimeoutRef.current);
    };
  }, [urlsText, timeoutSec]);

  const handleSubmit = async (e) => {
    e.preventDefault();
    const urls = urlsText
      .split('\n')
      .map((s2) => s2.trim())
      .filter(Boolean);
    if (!urls.length) {
      setError('请至少输入一个 URL');
      return;
    }
    // 单条走 url（结果平铺在顶层），多条走 urls（结果在 results 映射里）——与工具语义一致
    const args = urls.length === 1 ? { url: urls[0] } : { urls };
    const t = timeoutSec.trim();
    if (t) {
      const n = Number(t);
      if (Number.isFinite(n) && n > 0) args.timeout = n;
    }
    setError(null);
    setResult(null);
    setLastRequest({ domain_path: domainPath, tool_name: toolName, arguments: args });
    setLiveBlock(null);
    setLoading(true);
    streamAcRef.current = new AbortController();
    const onAborted = createToolTestOnAborted(toolName, setLoading, setLiveBlock, setResult, setError);
    await runToolTestStream({
      domainPath,
      toolName,
      arguments: args,
      getAuthHeaders,
      signal: streamAcRef.current.signal,
      onAborted,
      onChunk: setLiveBlock,
      onResult: (res, payload) => {
        setResult(res);
        setLastRequest(payload);
        setLiveBlock((prev) => mergeToolTestStreamFinalBlock(prev, toolName, payload, res));
        setLoading(false);
      },
      onError: (msg) => {
        setError(msg);
        setLoading(false);
      },
    });
  };

  return (
    <div className="tool-test-panel">
      <div className="tool-test-panel-layout">
        <aside className="tool-test-panel-params">
          <div className="tool-test-params-title">fetch_url</div>
          <form onSubmit={handleSubmit} className="tool-test-form">
            <label>
              <span>timeout（可选，秒，默认 25）</span>
              <input
                type="text"
                inputMode="numeric"
                value={timeoutSec}
                onChange={(e) => setTimeoutSec(e.target.value)}
                placeholder="留空使用默认"
              />
            </label>
            <label>
              <span>URL 列表（每行一个；单条走 url，多条走 urls）</span>
              <textarea
                value={urlsText}
                onChange={(e) => setUrlsText(e.target.value)}
                rows={5}
                placeholder="https://example.com/data.json\nhttps://example.com/pic.png"
              />
            </label>
            <ToolTestSubmitRow
              loading={loading}
              loadingLabel="取回中…"
              idleLabel="取回 URL"
              onStop={() => interruptToolTestStream(getAuthHeaders, streamAcRef)}
            />
          </form>
        </aside>
        <div className="tool-test-panel-result">
          <ToolTestResultPanel
            domainPath={domainPath}
            toolName="fetch_url"
            result={result}
            error={error}
            requestPayload={lastRequest}
            liveBlock={liveBlock}
            streamedRequestJson={streamedRequestJson}
          />
        </div>
      </div>
    </div>
  );
}

/** show_task_tree_in_project 的 include_task_fields，与 Flops server TASK_TREE_EXTRA_FIELD_KEYS 一致 */
const SHOW_TASK_TREE_INCLUDE_FIELD_OPTIONS = [
  { value: 'startdatetime', label: '开始时间 · startdatetime（仅区间起点，不是 DDL）' },
  { value: 'enddatetime', label: '截止时间 / DDL · enddatetime（到期看此字段）' },
  { value: 'lastediteddatetime', label: '最后编辑 · lastediteddatetime' },
  { value: 'createddatetime', label: '创建时间 · createddatetime' },
  { value: 'completed_time', label: '完成时间 · completed_time' },
  { value: 'priority', label: '优先级 · priority' },
  { value: 'note', label: '备注 · note' },
  { value: 'type', label: '类型 · type' },
  { value: 'doing', label: '进行中 · doing（仅进行中时显示）' },
  { value: 'acceptance_status', label: '验收 / 测试 · acceptance_status（仅已完成且非「完全完成」时）' },
  { value: 'creator', label: '创建者 · creator' },
  { value: 'users', label: '负责人 · users' },
];

const SHOW_TASK_TREE_INCLUDE_ALLOWED = new Set(SHOW_TASK_TREE_INCLUDE_FIELD_OPTIONS.map((o) => o.value));

function normalizeStoredTaskTreeIncludeFields(stored) {
  const mapLegacy = (k) => (k === 'done_quality' ? 'acceptance_status' : k);
  const dedupe = (arr) => {
    const out = [];
    for (const x of arr) {
      if (!out.includes(x)) out.push(x);
    }
    return out;
  };
  if (Array.isArray(stored.taskTreeIncludeFields)) {
    return dedupe(
      stored.taskTreeIncludeFields
        .filter((x) => typeof x === 'string')
        .map((x) => mapLegacy(x.trim()))
        .filter((s) => SHOW_TASK_TREE_INCLUDE_ALLOWED.has(s)),
    );
  }
  if (typeof stored.taskTreeIncludeFieldsRaw === 'string' && stored.taskTreeIncludeFieldsRaw.trim()) {
    return dedupe(
      stored.taskTreeIncludeFieldsRaw
        .split(/[,，\s]+/)
        .map((s) => mapLegacy(s.trim()))
        .filter((s) => SHOW_TASK_TREE_INCLUDE_ALLOWED.has(s)),
    );
  }
  return [];
}

/** 下拉展开 + 复选框多选（无需 Ctrl+点击） */
function ToolTestIncludeFieldsMultiSelect({ value, onChange }) {
  const [open, setOpen] = useState(false);
  const ref = useRef(null);

  useEffect(() => {
    if (!open) return undefined;
    const onDocDown = (e) => {
      if (ref.current && !ref.current.contains(e.target)) setOpen(false);
    };
    document.addEventListener('mousedown', onDocDown);
    return () => document.removeEventListener('mousedown', onDocDown);
  }, [open]);

  const toggle = (v) => {
    if (value.includes(v)) onChange(value.filter((x) => x !== v));
    else onChange([...value, v]);
  };

  const triggerText =
    value.length === 0
      ? '选择要在树中附加的字段…'
      : `已选 ${value.length} 项（点击修改）`;

  return (
    <div className="tool-test-multiselect" ref={ref}>
      <span className="tool-test-multiselect-label">include_task_fields（可选）</span>
      <button
        type="button"
        className="tool-test-multiselect-trigger"
        aria-expanded={open}
        aria-haspopup="listbox"
        onClick={() => setOpen((o) => !o)}
      >
        {triggerText}
      </button>
      {open && (
        <div className="tool-test-multiselect-panel" role="listbox" aria-multiselectable="true">
          {SHOW_TASK_TREE_INCLUDE_FIELD_OPTIONS.map(({ value: v, label }) => (
            <label key={v} className="tool-test-multiselect-row">
              <input type="checkbox" checked={value.includes(v)} onChange={() => toggle(v)} />
              <span>{label}</span>
            </label>
          ))}
        </div>
      )}
      <p className="tool-test-multiselect-hint">与 FlowTask 任务 JSON 字段名一致；输出顺序与勾选顺序一致。</p>
    </div>
  );
}

/** Planning 工具包：get_tasks、list_flowtask_projects、show_task_tree_in_project */
function PlanningTestPanel({ domainPath, toolName, getAuthHeaders, paramsSidebarWidth, onParamsResize }) {
  const storageKey = `planning_${toolName}`;
  const stored = getStoredParams(storageKey);
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);
  const [lastRequest, setLastRequest] = useState(null);
  const [liveBlock, setLiveBlock] = useState(null);
  const streamedRequestJson = useStreamRequestJson(lastRequest, loading);
  const streamAcRef = useRef(null);

  const [year, setYear] = useState(stored.year ?? '');
  const [month, setMonth] = useState(stored.month ?? '');
  const [day, setDay] = useState(stored.day ?? '');
  const [doneChoice, setDoneChoice] = useState(stored.doneChoice ?? ''); // '' | 'true' | 'false'
  const [dateField, setDateField] = useState(
    stored.dateField && ['createddatetime', 'startdatetime', 'enddatetime', 'lastediteddatetime'].includes(stored.dateField)
      ? stored.dateField
      : 'createddatetime',
  );
  const [includeArchived, setIncludeArchived] = useState(Boolean(stored.includeArchived));
  const [projectId, setProjectId] = useState(stored.projectId ?? '');
  const [taskTreeFullIds, setTaskTreeFullIds] = useState(Boolean(stored.taskTreeFullIds));
  const [taskTreeIncludeFields, setTaskTreeIncludeFields] = useState(() =>
    normalizeStoredTaskTreeIncludeFields(stored),
  );

  useEffect(() => {
    if (toolName !== 'show_task_tree_in_project') return;
    const s = getStoredParams(storageKey);
    setTaskTreeIncludeFields(normalizeStoredTaskTreeIncludeFields(s));
  }, [storageKey, toolName]);

  useEffect(() => {
    const payload = {
      year,
      month,
      day,
      doneChoice,
      dateField,
      includeArchived,
      projectId,
      taskTreeFullIds,
    };
    if (toolName === 'show_task_tree_in_project') {
      payload.taskTreeIncludeFields = taskTreeIncludeFields;
    }
    setStoredParams(storageKey, payload);
  }, [
    storageKey,
    toolName,
    year,
    month,
    day,
    doneChoice,
    dateField,
    includeArchived,
    projectId,
    taskTreeFullIds,
    taskTreeIncludeFields,
  ]);

  const runTest = async (args) => {
    setError(null);
    setResult(null);
    setLastRequest({ domain_path: domainPath, tool_name: toolName, arguments: args });
    setLiveBlock(null);
    setLoading(true);
    streamAcRef.current = new AbortController();
    const onAborted = createToolTestOnAborted(toolName, setLoading, setLiveBlock, setResult, setError);
    await runToolTestStream({
      domainPath,
      toolName,
      arguments: args,
      getAuthHeaders,
      signal: streamAcRef.current.signal,
      onAborted,
      onChunk: setLiveBlock,
      onResult: (res, payload) => {
        setResult(res);
        setLastRequest(payload);
        setLiveBlock((prev) => mergeToolTestStreamFinalBlock(prev, toolName, payload, res));
        setLoading(false);
      },
      onError: (msg) => {
        setError(msg);
        setLoading(false);
      },
    });
  };

  const parseOptionalInt = (s) => {
    const t = String(s ?? '').trim();
    if (!t) return undefined;
    const n = parseInt(t, 10);
    return Number.isFinite(n) ? n : undefined;
  };

  const handleSubmit = (e) => {
    e.preventDefault();
    if (toolName === 'get_tasks') {
      const args = {};
      const y = parseOptionalInt(year);
      const m = parseOptionalInt(month);
      const d = parseOptionalInt(day);
      if (y !== undefined) args.year = y;
      if (m !== undefined) args.month = m;
      if (d !== undefined) args.day = d;
      if (doneChoice === 'true') args.done = true;
      if (doneChoice === 'false') args.done = false;
      args.date_field = dateField;
      runTest(args);
    } else if (toolName === 'list_flowtask_projects') {
      runTest(includeArchived ? { include_archived: true } : {});
    } else if (toolName === 'show_task_tree_in_project') {
      const pid = String(projectId || '').trim();
      if (!pid) {
        setError('请填写 project_id');
        return;
      }
      const args = { project_id: pid };
      if (taskTreeFullIds) args.full_task_ids = true;
      const fields = taskTreeIncludeFields.filter((s) => SHOW_TASK_TREE_INCLUDE_ALLOWED.has(s));
      if (fields.length) args.include_task_fields = fields;
      runTest(args);
    }
  };

  const planningTestable = ['get_tasks', 'list_flowtask_projects', 'show_task_tree_in_project'].includes(toolName);
  if (!planningTestable) {
    return (
      <div className="tool-test-panel">
        <div className="tool-test-unsupported">暂不支持测试</div>
      </div>
    );
  }

  return (
    <div className="tool-test-panel">
      <ResizablePanelLayout
        leftWidth={paramsSidebarWidth ?? DEFAULT_PARAMS_WIDTH}
        onLeftWidthChange={onParamsResize}
        left={
          <>
            <div className="tool-test-params-title">Planning：{toolName}</div>
            <p className="tool-test-form-hint">Planning 工具由服务端代调 FlowTask 接口。</p>
            <form onSubmit={handleSubmit} className="tool-test-form">
              {toolName === 'get_tasks' && (
                <>
                  <label>
                    <span>year（可选）</span>
                    <input type="number" value={year} onChange={(ev) => setYear(ev.target.value)} placeholder="如 2026" />
                  </label>
                  <label>
                    <span>month（可选，须配合 year）</span>
                    <input type="number" min={1} max={12} value={month} onChange={(ev) => setMonth(ev.target.value)} placeholder="1–12" />
                  </label>
                  <label>
                    <span>day（可选，须配合 month）</span>
                    <input type="number" min={1} max={31} value={day} onChange={(ev) => setDay(ev.target.value)} placeholder="1–31" />
                  </label>
                  <label>
                    <span>done（可选）</span>
                    <select value={doneChoice} onChange={(ev) => setDoneChoice(ev.target.value)}>
                      <option value="">不筛选</option>
                      <option value="true">仅已完成</option>
                      <option value="false">仅未完成</option>
                    </select>
                  </label>
                  <label>
                    <span>date_field</span>
                    <select value={dateField} onChange={(ev) => setDateField(ev.target.value)}>
                      <option value="createddatetime">createddatetime</option>
                      <option value="startdatetime">startdatetime</option>
                      <option value="enddatetime">enddatetime</option>
                      <option value="lastediteddatetime">lastediteddatetime</option>
                    </select>
                  </label>
                </>
              )}
              {toolName === 'list_flowtask_projects' && (
                <label className="tool-test-form-checkbox">
                  <input
                    type="checkbox"
                    checked={includeArchived}
                    onChange={(ev) => setIncludeArchived(ev.target.checked)}
                  />
                  <span>include_archived（包含已归档项目）</span>
                </label>
              )}
              {toolName === 'show_task_tree_in_project' && (
                <>
                  <label>
                    <span>project_id</span>
                    <input
                      type="text"
                      value={projectId}
                      onChange={(ev) => setProjectId(ev.target.value)}
                      placeholder="可先 list_flowtask_projects 获取 id"
                    />
                  </label>
                  <label className="tool-test-form-checkbox">
                    <input
                      type="checkbox"
                      checked={taskTreeFullIds}
                      onChange={(ev) => setTaskTreeFullIds(ev.target.checked)}
                    />
                    <span>full_task_ids（树中显示完整 UUID）</span>
                  </label>
                  <ToolTestIncludeFieldsMultiSelect value={taskTreeIncludeFields} onChange={setTaskTreeIncludeFields} />
                </>
              )}
              <ToolTestSubmitRow
                loading={loading}
                loadingLabel="执行中…"
                idleLabel="执行"
                onStop={() => interruptToolTestStream(getAuthHeaders, streamAcRef)}
              />
            </form>
          </>
        }
        right={
          <ToolTestResultPanel
            domainPath={domainPath}
            toolName={toolName}
            result={result}
            error={error}
            requestPayload={lastRequest}
            liveBlock={liveBlock}
            streamedRequestJson={streamedRequestJson}
          />
        }
      />
    </div>
  );
}

function FlowDocTestPanel({ domainPath, toolName, getAuthHeaders, paramsSidebarWidth, onParamsResize }) {
  const stored = getStoredParams(`flowdoc_${toolName}`);
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);
  const [lastRequest, setLastRequest] = useState(null);
  const [liveBlock, setLiveBlock] = useState(null);
  const streamedRequestJson = useStreamRequestJson(lastRequest, loading);
  const streamAcRef = useRef(null);
  const [rootId, setRootId] = useState(stored.rootId ?? '');
  const [itemIdsText, setItemIdsText] = useState(stored.itemIdsText ?? '');
  const [itemId, setItemId] = useState(stored.itemId ?? '');
  const [parentId, setParentId] = useState(stored.parentId ?? '');
  const [docId, setDocId] = useState(stored.docId ?? '');
  const [markdown, setMarkdown] = useState(stored.markdown ?? '');
  const [editOldString, setEditOldString] = useState(stored.editOldString ?? '');
  const [editNewString, setEditNewString] = useState(stored.editNewString ?? '');
  const [editReplaceAll, setEditReplaceAll] = useState(Boolean(stored.editReplaceAll));
  const [patchEditsJson, setPatchEditsJson] = useState(
    stored.patchEditsJson ?? '[\n  { "old_string": "", "new_string": "", "replace_all": false }\n]',
  );

  useEffect(() => {
    setStoredParams(`flowdoc_${toolName}`, {
      rootId,
      itemIdsText,
      itemId,
      parentId,
      docId,
      markdown,
      editOldString,
      editNewString,
      editReplaceAll,
      patchEditsJson,
    });
  }, [
    toolName,
    rootId,
    itemIdsText,
    itemId,
    parentId,
    docId,
    markdown,
    editOldString,
    editNewString,
    editReplaceAll,
    patchEditsJson,
  ]);

  const runTest = async (args) => {
    setError(null);
    setResult(null);
    setLastRequest({ domain_path: domainPath, tool_name: toolName, arguments: args });
    setLiveBlock(null);
    setLoading(true);
    streamAcRef.current = new AbortController();
    const onAborted = createToolTestOnAborted(toolName, setLoading, setLiveBlock, setResult, setError);
    await runToolTestStream({
      domainPath,
      toolName,
      arguments: args,
      getAuthHeaders,
      signal: streamAcRef.current.signal,
      onAborted,
      onChunk: setLiveBlock,
      onResult: (res, payload) => {
        setResult(res);
        setLastRequest(payload);
        setLiveBlock((prev) => mergeToolTestStreamFinalBlock(prev, toolName, payload, res));
        setLoading(false);
      },
      onError: (msg) => {
        setError(msg);
        setLoading(false);
      },
    });
  };

  const handleSubmit = (e) => {
    e.preventDefault();
    if (toolName === 'doc_get_tree') {
      runTest(rootId.trim() ? { root_id: rootId.trim() } : {});
    } else if (toolName === 'doc_delete') {
      const ids = itemIdsText.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean);
      if (!ids.length) {
        setError('请填写至少一个 item_id');
        return;
      }
      runTest({ item_ids: ids });
    } else if (toolName === 'doc_move') {
      if (!itemId.trim() || !parentId.trim()) {
        setError('请填写 item_id 与 parent_id');
        return;
      }
      runTest({ item_id: itemId.trim(), parent_id: parentId.trim() });
    } else if (toolName === 'doc_read') {
      if (!docId.trim()) {
        setError('请填写 doc_id');
        return;
      }
      runTest({ doc_id: docId.trim() });
    } else if (toolName === 'doc_write_as_md') {
      if (!docId.trim()) {
        setError('请填写 doc_id');
        return;
      }
      runTest({ doc_id: docId.trim(), markdown: markdown || '' });
    } else if (toolName === 'doc_edit_as_md') {
      if (!docId.trim()) {
        setError('请填写 doc_id');
        return;
      }
      if (!editOldString) {
        setError('请填写 old_string（须与文档正文完全一致，不可为空）');
        return;
      }
      runTest({
        doc_id: docId.trim(),
        old_string: editOldString,
        new_string: editNewString ?? '',
        ...(editReplaceAll ? { replace_all: true } : {}),
      });
    } else if (toolName === 'doc_patch_as_md') {
      if (!docId.trim()) {
        setError('请填写 doc_id');
        return;
      }
      let edits;
      try {
        edits = JSON.parse(patchEditsJson);
      } catch {
        setError('edits JSON 解析失败');
        return;
      }
      if (!Array.isArray(edits) || edits.length === 0) {
        setError('edits 须为非空 JSON 数组');
        return;
      }
      runTest({ doc_id: docId.trim(), edits });
    }
  };

  const flowdocTestable = [
    'doc_get_tree',
    'doc_delete',
    'doc_move',
    'doc_read',
    'doc_write_as_md',
    'doc_edit_as_md',
    'doc_patch_as_md',
  ].includes(toolName);
  if (!flowdocTestable) {
    return (
      <div className="tool-test-panel">
        <div className="tool-test-unsupported">暂不支持测试</div>
      </div>
    );
  }

  return (
    <div className="tool-test-panel">
      <ResizablePanelLayout
        leftWidth={paramsSidebarWidth ?? DEFAULT_PARAMS_WIDTH}
        onLeftWidthChange={onParamsResize}
        left={
          <>
            <div className="tool-test-params-title">FlowDoc：{toolName}</div>
            <form onSubmit={handleSubmit} className="tool-test-form">
            {toolName === 'doc_get_tree' && (
              <label><span>root_id（可选，只返回该节点为根的子树）</span><input type="text" value={rootId} onChange={(e) => setRootId(e.target.value)} placeholder="不填则返回完整树" /></label>
            )}
            {toolName === 'doc_delete' && (
              <label><span>item_ids（多个用逗号或空格分隔）</span><input type="text" value={itemIdsText} onChange={(e) => setItemIdsText(e.target.value)} placeholder="id1, id2" /></label>
            )}
            {toolName === 'doc_move' && (
              <>
                <label><span>item_id</span><input type="text" value={itemId} onChange={(e) => setItemId(e.target.value)} placeholder="要移动的文档/文件夹 ID" /></label>
                <label><span>parent_id</span><input type="text" value={parentId} onChange={(e) => setParentId(e.target.value)} placeholder="目标父节点 ID" /></label>
              </>
            )}
            {toolName === 'doc_read' && (
              <label><span>doc_id</span><input type="text" value={docId} onChange={(e) => setDocId(e.target.value)} placeholder="文档 ID" /></label>
            )}
            {toolName === 'doc_write_as_md' && (
              <>
                <label><span>doc_id</span><input type="text" value={docId} onChange={(e) => setDocId(e.target.value)} placeholder="目标文档 ID" /></label>
                <label><span>markdown（将完全替换文档内容）</span><textarea value={markdown} onChange={(e) => setMarkdown(e.target.value)} rows={6} placeholder="# 标题&#10;段落..." /></label>
              </>
            )}
            {toolName === 'doc_edit_as_md' && (
              <>
                <label><span>doc_id</span><input type="text" value={docId} onChange={(e) => setDocId(e.target.value)} placeholder="文档 ID" /></label>
                <label><span>old_string（须与 doc_read 正文一致；默认要求全文唯一出现）</span><textarea value={editOldString} onChange={(e) => setEditOldString(e.target.value)} rows={4} /></label>
                <label><span>new_string（可为空表示删除）</span><textarea value={editNewString} onChange={(e) => setEditNewString(e.target.value)} rows={4} /></label>
                <label className="tool-test-form-checkbox">
                  <input type="checkbox" checked={editReplaceAll} onChange={(e) => setEditReplaceAll(e.target.checked)} />
                  <span>replace_all（替换所有出现）</span>
                </label>
              </>
            )}
            {toolName === 'doc_patch_as_md' && (
              <>
                <label><span>doc_id</span><input type="text" value={docId} onChange={(e) => setDocId(e.target.value)} placeholder="文档 ID" /></label>
                <label>
                  <span>edits（JSON 数组；每项 old_string、new_string，可选 replace_all）</span>
                  <textarea value={patchEditsJson} onChange={(e) => setPatchEditsJson(e.target.value)} rows={10} spellCheck={false} />
                </label>
              </>
            )}
            <ToolTestSubmitRow
              loading={loading}
              loadingLabel="执行中…"
              idleLabel="执行"
              onStop={() => interruptToolTestStream(getAuthHeaders, streamAcRef)}
            />
          </form>
          </>
        }
        right={
          <ToolTestResultPanel
            domainPath={domainPath}
            toolName={toolName}
            result={result}
            error={error}
            requestPayload={lastRequest}
            liveBlock={liveBlock}
            streamedRequestJson={streamedRequestJson}
          />
        }
      />
    </div>
  );
}

function ExecutorTestWrap({ selected, getAuthHeaders, paramsSidebarWidth, onParamsResize }) {
  const [devices, setDevices] = useState([]);
  const [loadingDevices, setLoadingDevices] = useState(true);
  const [executorId, setExecutorId] = useState(getStoredExecutorId());

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        setLoadingDevices(true);
        const res = await fetch(`${API_BASE}/local_executor/devices`, { headers: getAuthHeaders() });
        if (!res.ok) throw new Error('获取执行端列表失败');
        const data = await res.json();
        if (!cancelled) setDevices(data.devices || []);
      } catch (e) {
        if (!cancelled) setDevices([]);
      } finally {
        if (!cancelled) setLoadingDevices(false);
      }
    })();
    return () => { cancelled = true; };
  }, [getAuthHeaders]);

  const online = (devices || []).filter((d) => d.online);
  const onlineIds = online.map((d) => String(d.device_id || '').trim()).filter(Boolean);

  useEffect(() => {
    if (loadingDevices || onlineIds.length === 0) return;
    const current = String(executorId || '').trim();
    if (!current || !onlineIds.includes(current)) {
      const next = onlineIds[0] || '';
      setExecutorId(next);
      setStoredExecutorId(next);
    }
  }, [loadingDevices, onlineIds.join(',')]); // 不依赖 executorId，避免覆盖用户选择

  const handleSelectExecutor = (e) => {
    const id = e.target.value || '';
    setExecutorId(id);
    setStoredExecutorId(id);
  };

  if (loadingDevices) {
    return (
      <div className="tool-test-panel">
        <div className="tool-test-loading">加载执行端列表…</div>
      </div>
    );
  }

  if (online.length === 0) {
    return (
      <div className="tool-test-panel tool-test-no-executor">
        <div className="tool-test-params-title">执行端：{selected.tool_name}</div>
        <div className="tool-test-no-executor-msg">没有执行端在线</div>
        <p className="tool-test-no-executor-hint">请先启动本地执行端并完成注册与心跳后再测试。</p>
      </div>
    );
  }

  const effectiveId = onlineIds.includes(executorId) ? executorId : onlineIds[0];

  return (
    <div className="tool-test-panel">
      <ExecutorToolTestPanel
        key={selected.tool_name}
        domainPath={selected.domain_path}
        toolName={selected.tool_name}
        getAuthHeaders={getAuthHeaders}
        executorId={effectiveId}
        onlineDevices={online}
        onSelectExecutor={handleSelectExecutor}
        paramsSidebarWidth={paramsSidebarWidth}
        onParamsResize={onParamsResize}
      />
    </div>
  );
}

/** 开发/测试工具包：typer_test、progress_test、generate_article_test */
function DevToolsTestPanel({ domainPath, toolName, getAuthHeaders, paramsSidebarWidth, onParamsResize }) {
  const storageKey = `dev_${toolName}`;
  const stored = getStoredParams(storageKey);
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);
  const [lastRequest, setLastRequest] = useState(null);
  const [liveBlock, setLiveBlock] = useState(null);
  const streamedRequestJson = useStreamRequestJson(lastRequest, loading);
  const streamAcRef = useRef(null);

  const [message, setMessage] = useState(stored.message ?? '你好，这是打字机测试。');
  const [delayPerChar, setDelayPerChar] = useState(stored.delayPerChar !== undefined ? Number(stored.delayPerChar) : 0.05);
  const [total, setTotal] = useState(stored.total !== undefined ? Number(stored.total) : 10);
  const [delay, setDelay] = useState(stored.delay !== undefined ? Number(stored.delay) : 0.3);
  const [topic, setTopic] = useState(stored.topic ?? '');

  useEffect(() => {
    setStoredParams(storageKey, { message, delayPerChar, total, delay, topic });
  }, [storageKey, message, delayPerChar, total, delay, topic]);

  const runTest = async (args) => {
    setError(null);
    setResult(null);
    setLastRequest({ domain_path: domainPath, tool_name: toolName, arguments: args });
    setLiveBlock(null);
    setLoading(true);
    streamAcRef.current = new AbortController();
    const onAborted = createToolTestOnAborted(toolName, setLoading, setLiveBlock, setResult, setError);
    await runToolTestStream({
      domainPath,
      toolName,
      arguments: args,
      getAuthHeaders,
      signal: streamAcRef.current.signal,
      onAborted,
      onChunk: setLiveBlock,
      onResult: (res, payload) => {
        setResult(res);
        setLastRequest(payload);
        setLiveBlock((prev) => mergeToolTestStreamFinalBlock(prev, toolName, payload, res));
        setLoading(false);
      },
      onError: (msg) => {
        setError(msg);
        setLoading(false);
      },
    });
  };

  const handleSubmit = (e) => {
    e.preventDefault();
    if (toolName === 'typer_test') {
      runTest({ message: message.trim() || '', delay_per_char: Number(delayPerChar) || 0.05 });
    } else if (toolName === 'progress_test') {
      runTest({ total: Number(total) || 10, delay: Number(delay) || 0.3 });
    } else if (toolName === 'generate_article_test') {
      runTest(topic.trim() ? { topic: topic.trim() } : {});
    }
  };

  return (
    <div className="tool-test-panel">
      <ResizablePanelLayout
        leftWidth={paramsSidebarWidth ?? DEFAULT_PARAMS_WIDTH}
        onLeftWidthChange={onParamsResize}
        left={
          <>
            <div className="tool-test-params-title">{toolName}</div>
            <form onSubmit={handleSubmit} className="tool-test-form">
              {toolName === 'typer_test' && (
                <>
                  <label><span>message</span><input type="text" value={message} onChange={(e) => setMessage(e.target.value)} placeholder="要逐字输出的内容" /></label>
                  <label><span>delay_per_char（秒）</span><input type="number" step="0.01" min="0" value={delayPerChar} onChange={(e) => setDelayPerChar(e.target.value)} /></label>
                </>
              )}
              {toolName === 'progress_test' && (
                <>
                  <label><span>total（步数）</span><input type="number" min="1" value={total} onChange={(e) => setTotal(e.target.value)} /></label>
                  <label><span>delay（秒/步）</span><input type="number" step="0.1" min="0" value={delay} onChange={(e) => setDelay(e.target.value)} /></label>
                </>
              )}
              {toolName === 'generate_article_test' && (
                <label><span>topic（可选）</span><input type="text" value={topic} onChange={(e) => setTopic(e.target.value)} placeholder="例如：春天的公园" /></label>
              )}
              <ToolTestSubmitRow
                loading={loading}
                loadingLabel="执行中…"
                idleLabel="执行"
                onStop={() => interruptToolTestStream(getAuthHeaders, streamAcRef)}
              />
            </form>
          </>
        }
        right={
          <ToolTestResultPanel
            domainPath={domainPath}
            toolName={toolName}
            result={result}
            error={error}
            requestPayload={lastRequest}
            liveBlock={liveBlock}
          />
        }
      />
    </div>
  );
}

function GeneralAstroTestPanel({ domainPath, toolName, getAuthHeaders, paramsSidebarWidth, onParamsResize }) {
  const stored = getStoredParams(toolName);
  const { timeZone } = useDisplaySettings();
  const today = civilDateParts(todayCivilDate(timeZone));
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);
  const [lastRequest, setLastRequest] = useState(null);
  const [liveBlock, setLiveBlock] = useState(null);
  const streamedRequestJson = useStreamRequestJson(lastRequest, loading);
  const streamAcRef = useRef(null);

  const [year, setYear] = useState(stored.year ?? today.year);
  const [month, setMonth] = useState(stored.month ?? today.month);
  const [day, setDay] = useState(stored.day ?? today.day);
  const [city, setCity] = useState(stored.city ?? '');
  const [startDate, setStartDate] = useState(stored.startDate ?? '');
  const [endDate, setEndDate] = useState(stored.endDate ?? '');
  const [solarDate, setSolarDate] = useState(stored.solarDate ?? '');
  const [festival, setFestival] = useState(stored.festival ?? '');
  const [festivalYear, setFestivalYear] = useState(stored.festivalYear ?? today.year);

  useEffect(() => {
    setStoredParams(toolName, { year, month, day, city, startDate, endDate, solarDate, festival, festivalYear });
  }, [toolName, year, month, day, city, startDate, endDate, solarDate, festival, festivalYear]);

  const runTest = async (args) => {
    setError(null);
    setResult(null);
    setLastRequest({ domain_path: domainPath, tool_name: toolName, arguments: args });
    setLiveBlock(null);
    setLoading(true);
    streamAcRef.current = new AbortController();
    const onAborted = createToolTestOnAborted(toolName, setLoading, setLiveBlock, setResult, setError);
    await runToolTestStream({
      domainPath,
      toolName,
      arguments: args,
      getAuthHeaders,
      signal: streamAcRef.current.signal,
      onAborted,
      onChunk: setLiveBlock,
      onResult: (res, payload) => {
        setResult(res);
        setLastRequest(payload);
        setLiveBlock((prev) => mergeToolTestStreamFinalBlock(prev, toolName, payload, res));
        setLoading(false);
      },
      onError: (msg) => {
        setError(msg);
        setLoading(false);
      },
    });
  };

  const handleSubmit = (e) => {
    e.preventDefault();
    if (toolName === 'get_current_time') {
      runTest({});
    } else if (toolName === 'get_moon_phase') {
      runTest({ year: Number(year), month: Number(month), day: Number(day) });
    } else if (toolName === 'get_weather') {
      const args = {};
      if (city.trim()) args.city = city.trim();
      if (startDate.trim()) args.start_date = startDate.trim();
      if (endDate.trim()) args.end_date = endDate.trim();
      runTest(args);
    } else if (toolName === 'get_lunar_calendar') {
      const args = {};
      if (solarDate.trim()) args.solar_date = solarDate.trim();
      if (festival.trim()) {
        args.festival = festival.trim();
        args.festival_year = Number(festivalYear) || today.year;
      }
      runTest(args);
    }
  };

  return (
    <div className="tool-test-panel">
      <ResizablePanelLayout
        leftWidth={paramsSidebarWidth ?? DEFAULT_PARAMS_WIDTH}
        onLeftWidthChange={onParamsResize}
        left={
          <>
            <div className="tool-test-params-title">{toolName}</div>
            <form onSubmit={handleSubmit} className="tool-test-form">
            {toolName === 'get_current_time' && (
              <p className="tool-test-form-hint">无需参数，直接获取当前服务器时间。</p>
            )}
            {toolName === 'get_moon_phase' && (
              <>
                <label><span>年</span><input type="number" value={year} onChange={(e) => setYear(e.target.value)} min={1900} max={2100} /></label>
                <label><span>月</span><input type="number" value={month} onChange={(e) => setMonth(e.target.value)} min={1} max={12} /></label>
                <label><span>日</span><input type="number" value={day} onChange={(e) => setDay(e.target.value)} min={1} max={31} /></label>
              </>
            )}
            {toolName === 'get_weather' && (
              <>
                <label><span>城市（可选）</span><input type="text" value={city} onChange={(e) => setCity(e.target.value)} placeholder="北京" /></label>
                <label><span>开始日期 YYYY-MM-DD（可选）</span><input type="text" value={startDate} onChange={(e) => setStartDate(e.target.value)} placeholder="2025-01-01" /></label>
                <label><span>结束日期 YYYY-MM-DD（可选）</span><input type="text" value={endDate} onChange={(e) => setEndDate(e.target.value)} placeholder="2025-01-07" /></label>
              </>
            )}
            {toolName === 'get_lunar_calendar' && (
              <>
                <label><span>公历日期 YYYY-MM-DD（可选）</span><input type="text" value={solarDate} onChange={(e) => setSolarDate(e.target.value)} placeholder="2025-01-29" /></label>
                <label><span>节日（可选，与年份二选一）</span><input type="text" value={festival} onChange={(e) => setFestival(e.target.value)} placeholder="春节、端午、中秋" /></label>
                <label><span>节日年份</span><input type="number" value={festivalYear} onChange={(e) => setFestivalYear(e.target.value)} min={1900} max={2100} /></label>
              </>
            )}
            <ToolTestSubmitRow
              loading={loading}
              loadingLabel="执行中…"
              idleLabel="执行"
              onStop={() => interruptToolTestStream(getAuthHeaders, streamAcRef)}
            />
          </form>
          </>
        }
        right={
          <ToolTestResultPanel
            domainPath={domainPath}
            toolName={toolName}
            result={result}
            error={error}
            requestPayload={lastRequest}
            liveBlock={liveBlock}
            streamedRequestJson={streamedRequestJson}
          />
        }
      />
    </div>
  );
}

function ExecutorToolTestPanel({ domainPath, toolName, getAuthHeaders, executorId, onlineDevices, onSelectExecutor, paramsSidebarWidth, onParamsResize }) {
  const stored = getStoredParams(toolName);
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);
  const [lastRequest, setLastRequest] = useState(null);
  const [liveBlock, setLiveBlock] = useState(null);
  const streamedRequestJson = useStreamRequestJson(lastRequest, loading);
  const streamAcRef = useRef(null);

  const [path, setPath] = useState(stored.path ?? '.');
  const [maxDepth, setMaxDepth] = useState(stored.maxDepth !== undefined ? stored.maxDepth : 2);
  const [maxBytes, setMaxBytes] = useState(stored.maxBytes !== undefined ? stored.maxBytes : 200000);
  const [command, setCommand] = useState(stored.command ?? '');
  const [cwd, setCwd] = useState(stored.cwd ?? '');
  const [timeoutSeconds, setTimeoutSeconds] = useState(stored.timeoutSeconds !== undefined ? stored.timeoutSeconds : 120);
  const [execDescription, setExecDescription] = useState(stored.description ?? '');
  const [deleteDescription, setDeleteDescription] = useState(stored.deleteDescription ?? '');
  const [prompt, setPrompt] = useState(stored.prompt ?? '');
  const [content, setContent] = useState(stored.content ?? '');
  const [oldString, setOldString] = useState(stored.oldString ?? '');
  const [newString, setNewString] = useState(stored.newString ?? '');

  const [skillSlug, setSkillSlug] = useState(stored.skillSlug ?? '');
  const [skillVersion, setSkillVersion] = useState(stored.skillVersion ?? '');
  const [skillsRelativePath, setSkillsRelativePath] = useState(stored.skillsRelativePath ?? '');
  const [skillOverwrite, setSkillOverwrite] = useState(Boolean(stored.skillOverwrite));
  const [clawhubSite, setClawhubSite] = useState(stored.clawhubSite ?? '');
  const [githubUrl, setGithubUrl] = useState(stored.githubUrl ?? '');
  const [githubRef, setGithubRef] = useState(stored.githubRef ?? '');
  const [skillInvokeArgs, setSkillInvokeArgs] = useState(stored.skillInvokeArgs ?? '');

  const [attachFolder, setAttachFolder] = useState(stored.attachFolder ?? '');
  const [attachOpTimeout, setAttachOpTimeout] = useState(
    stored.attachOpTimeout !== undefined && stored.attachOpTimeout !== null && stored.attachOpTimeout !== ''
      ? String(stored.attachOpTimeout)
      : ''
  );
  const [cosDirectUrl, setCosDirectUrl] = useState(stored.cosDirectUrl ?? '');
  const [destDir, setDestDir] = useState(stored.destDir ?? '.');
  const [urlSaveFilename, setUrlSaveFilename] = useState(stored.urlSaveFilename ?? '');

  useEffect(() => {
    if (toolName === 'install_skill_on_executor' || toolName === 'invoke_skill_on_executor') return;
    setStoredParams(toolName, {
      path,
      maxDepth,
      maxBytes,
      command,
      cwd,
      timeoutSeconds,
      description: execDescription,
      deleteDescription,
      prompt,
      content,
      oldString,
      newString,
      attachFolder,
      attachOpTimeout,
      cosDirectUrl,
      destDir,
      urlSaveFilename,
    });
  }, [
    toolName,
    path,
    maxDepth,
    maxBytes,
    command,
    cwd,
    timeoutSeconds,
    execDescription,
    deleteDescription,
    prompt,
    content,
    oldString,
    newString,
    attachFolder,
    attachOpTimeout,
    cosDirectUrl,
    destDir,
    urlSaveFilename,
  ]);

  useEffect(() => {
    if (toolName !== 'install_skill_on_executor') return;
    setStoredParams(toolName, {
      skillSlug,
      skillVersion,
      skillsRelativePath,
      skillOverwrite,
      clawhubSite,
      githubUrl,
      githubRef,
    });
  }, [toolName, skillSlug, skillVersion, skillsRelativePath, skillOverwrite, clawhubSite, githubUrl, githubRef]);

  useEffect(() => {
    if (toolName !== 'invoke_skill_on_executor') return;
    setStoredParams(toolName, {
      skillSlug,
      skillsRelativePath,
      skillInvokeArgs,
    });
  }, [toolName, skillSlug, skillsRelativePath, skillInvokeArgs]);

  const runTest = async (args) => {
    const fullArgs = { ...args, device_id: executorId };
    setError(null);
    setResult(null);
    setLastRequest({ domain_path: domainPath, tool_name: toolName, arguments: fullArgs });
    setLiveBlock(null);
    setLoading(true);
    streamAcRef.current = new AbortController();
    const onAborted = createToolTestOnAborted(toolName, setLoading, setLiveBlock, setResult, setError);
    await runToolTestStream({
      domainPath,
      toolName,
      arguments: fullArgs,
      getAuthHeaders,
      signal: streamAcRef.current.signal,
      onAborted,
      onChunk: setLiveBlock,
      onResult: (res, payload) => {
        setResult(res);
        setLastRequest(payload);
        setLiveBlock((prev) => mergeToolTestStreamFinalBlock(prev, toolName, payload, res));
        setLoading(false);
      },
      onError: (msg) => {
        setError(msg);
        setLoading(false);
      },
    });
  };

  const handleSubmit = (e) => {
    e.preventDefault();
    if (toolName === 'local_list_files') {
      runTest({ path: path || '.', max_depth: maxDepth });
    } else if (toolName === 'local_read_file') {
      if (!path.trim()) {
        setError('请填写文件路径');
        return;
      }
      runTest({ path: path.trim(), max_bytes: maxBytes });
    } else if (toolName === 'local_write_file') {
      if (!path.trim()) {
        setError('请填写文件路径');
        return;
      }
      runTest({ path: path.trim(), content });
    } else if (toolName === 'local_edit_file') {
      if (!path.trim()) {
        setError('请填写文件路径');
        return;
      }
      const oldVal = oldString.trim() || undefined;
      const newVal = newString;
      if (oldVal === undefined) {
        setError('请填写要替换的原文（old_string）');
        return;
      }
      runTest({ path: path.trim(), old_string: oldVal, new_string: newVal });
    } else if (toolName === 'local_exec_command') {
      if (!command.trim()) {
        setError('请填写命令');
        return;
      }
      runTest({ description: execDescription.trim() || undefined, command: command.trim(), cwd: cwd.trim() || undefined, timeout_seconds: timeoutSeconds });
    } else if (toolName === 'local_delete') {
      if (!path.trim()) {
        setError('请填写要删除的文件或目录路径');
        return;
      }
      if (!deleteDescription.trim()) {
        setError('请填写删除目的说明（description），供安全检察');
        return;
      }
      runTest({ path: path.trim(), description: deleteDescription.trim() });
    } else if (toolName === 'local_powershell_help') {
      runTest({});
    } else if (toolName === 'local_detect_run_summary') {
      runTest({ path: path.trim() || undefined });
    } else if (toolName === 'local_cursor_agent') {
      if (!prompt.trim()) {
        setError('请填写任务描述');
        return;
      }
      runTest({ prompt: prompt.trim(), cwd: cwd.trim() || undefined });
    } else if (toolName === 'local_file_to_attachment_url') {
      if (!path.trim()) {
        setError('请填写要上传的本地文件路径（path）');
        return;
      }
      const args = { path: path.trim() };
      if (attachFolder.trim()) args.folder = attachFolder.trim();
      const tmo = Number(attachOpTimeout);
      if (attachOpTimeout.trim() && Number.isFinite(tmo) && tmo > 0) args.timeout_seconds = Math.floor(tmo);
      runTest(args);
    } else if (toolName === 'local_url_to_workspace_file') {
      if (!cosDirectUrl.trim()) {
        setError('请填写 COS HTTPS 直链（url，须为 *.myqcloud.com）');
        return;
      }
      if (!destDir.trim()) {
        setError('请填写保存目录（directory）');
        return;
      }
      const args = { url: cosDirectUrl.trim(), directory: destDir.trim() };
      if (urlSaveFilename.trim()) args.filename = urlSaveFilename.trim();
      const tmo = Number(attachOpTimeout);
      if (attachOpTimeout.trim() && Number.isFinite(tmo) && tmo > 0) args.timeout_seconds = Math.floor(tmo);
      runTest(args);
    } else if (toolName === 'install_skill_on_executor') {
      const gh = githubUrl.trim();
      if (gh) {
        const args = { github_url: gh };
        if (githubRef.trim()) args.github_ref = githubRef.trim();
        if (skillSlug.trim()) args.skill_slug = skillSlug.trim();
        if (skillsRelativePath.trim()) args.skills_relative_path = skillsRelativePath.trim();
        if (skillOverwrite) args.overwrite = true;
        runTest(args);
        return;
      }
      const slug = skillSlug.trim();
      if (!slug) {
        setError('请填写 skill_slug，或填写 GitHub 仓库 URL');
        return;
      }
      const args = { registry: 'clawhub', skill_slug: slug };
      if (skillVersion.trim()) args.version = skillVersion.trim();
      if (skillsRelativePath.trim()) args.skills_relative_path = skillsRelativePath.trim();
      if (skillOverwrite) args.overwrite = true;
      if (clawhubSite.trim()) args.clawhub_site = clawhubSite.trim();
      runTest(args);
    } else if (toolName === 'invoke_skill_on_executor') {
      const slug = skillSlug.trim();
      if (!slug) {
        setError('请填写 skill_slug');
        return;
      }
      const inv = { skill_slug: slug };
      if (skillsRelativePath.trim()) inv.skills_relative_path = skillsRelativePath.trim();
      if (skillInvokeArgs.trim()) inv.args = skillInvokeArgs.trim();
      runTest(inv);
    }
  };

  const leftContent = (
    <>
      <div className="tool-test-params-title">执行端：{toolName}</div>
      {onlineDevices?.length > 0 && onSelectExecutor && (
        <div className="tool-test-executor-select">
          <label>
            <span>选择执行端</span>
            <select value={executorId} onChange={onSelectExecutor}>
              {onlineDevices.map((d) => (
                <option key={d.device_id} value={d.device_id}>
                  {d.device_name || d.device_id} {d.workspace_root ? `(${d.workspace_root})` : ''}
                </option>
              ))}
            </select>
          </label>
        </div>
      )}
      <form onSubmit={handleSubmit} className="tool-test-form">
        {toolName === 'local_list_files' && (
          <>
            <label><span>目录路径</span><input type="text" value={path} onChange={(e) => setPath(e.target.value)} placeholder=". 或 子目录" /></label>
            <label><span>递归深度</span><input type="number" value={maxDepth} onChange={(e) => setMaxDepth(Number(e.target.value) || 2)} min={1} max={10} /></label>
          </>
        )}
        {toolName === 'local_read_file' && (
          <>
            <label><span>文件路径</span><input type="text" value={path} onChange={(e) => setPath(e.target.value)} placeholder="README.md" /></label>
            <label><span>最大字节数</span><input type="number" value={maxBytes} onChange={(e) => setMaxBytes(Number(e.target.value) || 200000)} /></label>
          </>
        )}
        {toolName === 'local_write_file' && (
          <>
            <label><span>文件路径（相对工作区或绝对路径）</span><input type="text" value={path} onChange={(e) => setPath(e.target.value)} placeholder="test.txt 或 subdir/note.md" /></label>
            <label><span>文件内容（整文件覆盖写入）</span><textarea value={content} onChange={(e) => setContent(e.target.value)} rows={10} placeholder="输入要写入的完整内容..." /></label>
          </>
        )}
        {toolName === 'local_edit_file' && (
          <>
            <label><span>文件路径</span><input type="text" value={path} onChange={(e) => setPath(e.target.value)} placeholder="README.md" /></label>
            <label><span>要替换的原文（old_string，需与文件内连续片段完全一致）</span><textarea value={oldString} onChange={(e) => setOldString(e.target.value)} rows={3} placeholder="精确原文" /></label>
            <label><span>替换后的内容（new_string，留空表示删除该段）</span><textarea value={newString} onChange={(e) => setNewString(e.target.value)} rows={3} placeholder="新内容或留空" /></label>
          </>
        )}
        {toolName === 'local_exec_command' && (
          <>
            <label><span>目的（可选）</span><input type="text" value={execDescription} onChange={(e) => setExecDescription(e.target.value)} placeholder="列出目录、安装依赖 等" /></label>
            <label><span>命令</span><input type="text" value={command} onChange={(e) => setCommand(e.target.value)} placeholder="ls -la" /></label>
            <label><span>工作目录（可选）</span><input type="text" value={cwd} onChange={(e) => setCwd(e.target.value)} placeholder="." /></label>
            <label><span>超时秒数</span><input type="number" value={timeoutSeconds} onChange={(e) => setTimeoutSeconds(Number(e.target.value) || 120)} /></label>
          </>
        )}
        {toolName === 'local_delete' && (
          <>
            <p className="tool-test-form-hint">
              首次调用仅预检并走云端安全检察（可能需用户在对话里确认）；测试页不会自动代用户点确认。执行端须具备 executor.files.delete。
            </p>
            <label><span>路径（path）</span><input type="text" value={path} onChange={(e) => setPath(e.target.value)} placeholder="相对工作区或绝对路径" /></label>
            <label><span>删除目的（description，必填）</span><input type="text" value={deleteDescription} onChange={(e) => setDeleteDescription(e.target.value)} placeholder="例如：删除已卸载技能目录" /></label>
          </>
        )}
        {toolName === 'local_powershell_help' && (
          <p className="tool-test-form-hint">无需参数；返回 PowerShell 语法与 Flops 策略参考 JSON。直接点「运行」。</p>
        )}
        {toolName === 'local_detect_run_summary' && (
          <label><span>项目路径（可选）</span><input type="text" value={path} onChange={(e) => setPath(e.target.value)} placeholder="." /></label>
        )}
        {toolName === 'local_cursor_agent' && (
          <>
            <label><span>任务描述（prompt）</span><textarea value={prompt} onChange={(e) => setPrompt(e.target.value)} rows={4} placeholder="分析项目结构并输出 README 摘要" /></label>
            <label><span>工作目录（可选，相对 workspace_root）</span><input type="text" value={cwd} onChange={(e) => setCwd(e.target.value)} placeholder="FlowSeries/Flops" /></label>
          </>
        )}
        {toolName === 'local_file_to_attachment_url' && (
          <>
            <p className="tool-test-form-hint">
              执行端读取本地文件并上传到 COS，返回与聊天「+」附件同源的 HTTPS URL。须具备 executor.files.read。
            </p>
            <label>
              <span>文件路径（path）</span>
              <input type="text" value={path} onChange={(e) => setPath(e.target.value)} placeholder="相对工作区或绝对路径" />
            </label>
            <label>
              <span>folder（可选，COS 对象键前缀）</span>
              <input type="text" value={attachFolder} onChange={(e) => setAttachFolder(e.target.value)} placeholder="与 /api/file_to_url 的 folder 一致" />
            </label>
            <label>
              <span>timeout_seconds（可选，默认 7200）</span>
              <input type="number" value={attachOpTimeout} onChange={(e) => setAttachOpTimeout(e.target.value)} min={60} placeholder="大文件可适当增大" />
            </label>
          </>
        )}
        {toolName === 'local_url_to_workspace_file' && (
          <>
            <p className="tool-test-form-hint">
              从腾讯云 COS 直链下载到执行端目录。URL 须为 https 且主机名为 *.myqcloud.com。须具备 executor.files.write。
            </p>
            <label>
              <span>url（COS HTTPS 直链）</span>
              <input type="text" value={cosDirectUrl} onChange={(e) => setCosDirectUrl(e.target.value)} placeholder="https://…myqcloud.com/…" />
            </label>
            <label>
              <span>保存目录（directory）</span>
              <input type="text" value={destDir} onChange={(e) => setDestDir(e.target.value)} placeholder=". 或子目录" />
            </label>
            <label>
              <span>filename（可选，保存文件名）</span>
              <input type="text" value={urlSaveFilename} onChange={(e) => setUrlSaveFilename(e.target.value)} placeholder="不填则从 URL 或响应头推断" />
            </label>
            <label>
              <span>timeout_seconds（可选，默认 120）</span>
              <input type="number" value={attachOpTimeout} onChange={(e) => setAttachOpTimeout(e.target.value)} min={10} placeholder="下载超时秒数" />
            </label>
          </>
        )}
        {toolName === 'install_skill_on_executor' && (
          <>
            <p className="tool-test-form-hint">
              ClawHub：填 skill_slug。GitHub：填公开仓库 HTTPS。两种路径均由服务端拉 zip、上传 COS 并写 Redis 缓存，执行端从 COS 下载；仓库根须有 SKILL.md（GitHub zip 会剥单层目录）。需 Redis、COS；执行端须具备 executor.skills.install。
            </p>
            <label>
              <span>github_url（与 ClawHub 二选一）</span>
              <input
                type="text"
                value={githubUrl}
                onChange={(e) => setGithubUrl(e.target.value)}
                placeholder="https://github.com/titanwings/colleague-skill"
              />
            </label>
            <label>
              <span>github_ref（可选，未写在 /tree/… 时用）</span>
              <input type="text" value={githubRef} onChange={(e) => setGithubRef(e.target.value)} placeholder="main" />
            </label>
            <label>
              <span>skill_slug（ClawHub 必填；GitHub 可选，自定义目录名如 create-colleague）</span>
              <input
                type="text"
                value={skillSlug}
                onChange={(e) => setSkillSlug(e.target.value)}
                placeholder={'ClawHub 与 clawhub install <slug> 一致；GitHub 可留空则用仓库名'}
              />
            </label>
            <label>
              <span>version（可选）</span>
              <input type="text" value={skillVersion} onChange={(e) => setSkillVersion(e.target.value)} placeholder="留空则安装 latest" />
            </label>
            <label>
              <span>skills_relative_path（可选）</span>
              <input
                type="text"
                value={skillsRelativePath}
                onChange={(e) => setSkillsRelativePath(e.target.value)}
                placeholder=".flops/skills/my-pack 或 skills/my-pack"
              />
            </label>
            <label className="tool-test-form-checkbox">
              <input type="checkbox" checked={skillOverwrite} onChange={(e) => setSkillOverwrite(e.target.checked)} />
              <span>overwrite（目标目录已存在时先删除再写入）</span>
            </label>
            <label>
              <span>clawhub_site（可选）</span>
              <input type="text" value={clawhubSite} onChange={(e) => setClawhubSite(e.target.value)} placeholder="默认 https://clawhub.ai" />
            </label>
          </>
        )}
        {toolName === 'invoke_skill_on_executor' && (
          <>
            <p className="tool-test-form-hint">
              读取执行端 workspace 下已安装技能的 SKILL.md，激活 overlay 工具包并将正文注入本会话 system。执行端须具备 executor.skills.invoke；须已在对话中打开 /tools/skills。
            </p>
            <label>
              <span>skill_slug</span>
              <input
                type="text"
                value={skillSlug}
                onChange={(e) => setSkillSlug(e.target.value)}
                placeholder="与 skills 目录名一致，如 my-skill"
              />
            </label>
            <label>
              <span>skills_relative_path（可选）</span>
              <input
                type="text"
                value={skillsRelativePath}
                onChange={(e) => setSkillsRelativePath(e.target.value)}
                placeholder="不填则在 .flops/skills/{slug} 与 skills/{slug} 中查找；或显式写路径"
              />
            </label>
            <label>
              <span>args（可选）</span>
              <textarea
                value={skillInvokeArgs}
                onChange={(e) => setSkillInvokeArgs(e.target.value)}
                rows={3}
                placeholder="传给技能的参数或用户原话片段，将出现在注入正文前的「本技能调用参数」段"
              />
            </label>
          </>
        )}
        <ToolTestSubmitRow
          loading={loading}
          loadingLabel="执行中…"
          idleLabel="执行"
          onStop={() => interruptToolTestStream(getAuthHeaders, streamAcRef)}
        />
      </form>
    </>
  );

  return (
    <ResizablePanelLayout
      leftWidth={paramsSidebarWidth ?? DEFAULT_PARAMS_WIDTH}
      onLeftWidthChange={onParamsResize}
      left={leftContent}
      right={
        <ToolTestResultPanel
          domainPath={domainPath}
          toolName={toolName}
          result={result}
          error={error}
          requestPayload={lastRequest}
          liveBlock={liveBlock}
          streamedRequestJson={streamedRequestJson}
        />
      }
    />
  );
}

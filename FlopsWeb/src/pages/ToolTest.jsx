import { useState, useEffect, useRef } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import './ToolTest.css';

const API_BASE = '/api';
const STORAGE_KEY = 'flops_tool_test_params';
const STORAGE_KEY_SELECTION = 'flops_tool_test_selection';
const STORAGE_KEY_COLLAPSED = 'flops_tool_test_collapsed';

/** 将 domain_path 转为 URL 段（去掉 /tools/ 前缀） */
function domainPathToSegment(domainPath) {
  if (!domainPath || typeof domainPath !== 'string') return '';
  const p = domainPath.replace(/^\/tools\/?/, '').replace(/^\/+/, '') || '';
  return p;
}

/** 将 URL 段还原为 domain_path */
function segmentToDomainPath(segment) {
  if (!segment || typeof segment !== 'string') return '';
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

/** 当前支持在页面上测试的工具名 */
const TESTABLE_TOOLS = new Set(['search_engine', 'read_pages']);

function isTestable(toolName) {
  return TESTABLE_TOOLS.has(toolName);
}

/** 在 catalog 中校验 selected 是否有效 */
function validateSelection(catalog, selected) {
  if (!selected || !catalog.packages) return null;
  const pkg = catalog.packages.find((p) => p.path === selected.domain_path);
  if (!pkg) return null;
  const hasTool = (pkg.tools || []).some((t) => (t.name || '') === selected.tool_name);
  return hasTool ? selected : null;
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

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        setLoading(true);
        const res = await fetch(`${API_BASE}/tools/catalog`, { headers: getAuthHeaders() });
        if (!res.ok) throw new Error('加载工具目录失败');
        const data = await res.json();
        if (!cancelled) setCatalog(data);
      } catch (e) {
        if (!cancelled) console.error(e);
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, [getAuthHeaders]);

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
        <aside className="tool-test-sidebar">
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
                      <span>{pkg.name || pkg.path}</span>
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
        <main className="tool-test-main">
          {!selected ? (
            <div className="tool-test-placeholder">请在左侧选择要测试的工具</div>
          ) : isTestable(selected.tool_name) ? (
            selected.tool_name === 'search_engine' ? (
              <SearchTestPanel
                domainPath={selected.domain_path}
                toolName={selected.tool_name}
                getAuthHeaders={getAuthHeaders}
              />
            ) : (
              <ReadPagesTestPanel
                domainPath={selected.domain_path}
                toolName={selected.tool_name}
                getAuthHeaders={getAuthHeaders}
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

function SearchTestPanel({ domainPath, toolName, getAuthHeaders }) {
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
  const saveTimeoutRef = useRef(null);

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
    setLoading(true);
    try {
      const res = await fetch(`${API_BASE}/tools/test`, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ domain_path: domainPath, tool_name: toolName, arguments: args }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(data.detail || data.error || res.statusText);
        return;
      }
      setResult(data);
    } catch (e) {
      setError(e.message || '请求失败');
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="tool-test-panel">
      <h2>搜索 (search_engine)</h2>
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
        <button type="submit" disabled={loading}>
          {loading ? '执行中…' : '执行搜索'}
        </button>
      </form>
      {error && <div className="tool-test-error">{error}</div>}
      {result && (
        <div className="tool-test-result">
          <h3>结果</h3>
          <pre>{JSON.stringify(result, null, 2)}</pre>
        </div>
      )}
    </div>
  );
}

function ReadPagesTestPanel({ domainPath, toolName, getAuthHeaders }) {
  const stored = getStoredParams('read_pages');
  const [urlsText, setUrlsText] = useState(stored.urlsText ?? '');
  const [goal, setGoal] = useState(stored.goal ?? '');
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);
  const saveTimeoutRef = useRef(null);

  useEffect(() => {
    if (saveTimeoutRef.current) clearTimeout(saveTimeoutRef.current);
    saveTimeoutRef.current = setTimeout(() => {
      setStoredParams('read_pages', { urlsText, goal });
    }, 400);
    return () => {
      if (saveTimeoutRef.current) clearTimeout(saveTimeoutRef.current);
    };
  }, [urlsText, goal]);

  const handleSubmit = async (e) => {
    e.preventDefault();
    const urls = urlsText
      .split('\n')
      .map((s) => s.trim())
      .filter(Boolean);
    if (!urls.length) {
      setError('请至少输入一个 URL');
      return;
    }
    const items = urls.map((url) => ({ url }));
    const args = { items };
    if (goal.trim()) args.goal = goal.trim();
    setError(null);
    setResult(null);
    setLoading(true);
    try {
      const res = await fetch(`${API_BASE}/tools/test`, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ domain_path: domainPath, tool_name: toolName, arguments: args }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(data.detail || data.error || res.statusText);
        return;
      }
      setResult(data);
    } catch (e) {
      setError(e.message || '请求失败');
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="tool-test-panel">
      <h2>页面阅读总结 (read_pages)</h2>
      <form onSubmit={handleSubmit} className="tool-test-form">
        <label>
          <span>URL 列表（每行一个）</span>
          <textarea
            value={urlsText}
            onChange={(e) => setUrlsText(e.target.value)}
            rows={5}
            placeholder="https://example.com/page1\nhttps://example.com/page2"
          />
        </label>
        <label>
          <span>阅读目标（可选，说明要重点查找什么）</span>
          <input
            type="text"
            value={goal}
            onChange={(e) => setGoal(e.target.value)}
            placeholder="例如：提取产品价格与规格"
          />
        </label>
        <button type="submit" disabled={loading}>
          {loading ? '执行中…' : '执行阅读'}
        </button>
      </form>
      {error && <div className="tool-test-error">{error}</div>}
      {result && (
        <div className="tool-test-result">
          <h3>结果</h3>
          <pre>{JSON.stringify(result, null, 2)}</pre>
        </div>
      )}
    </div>
  );
}

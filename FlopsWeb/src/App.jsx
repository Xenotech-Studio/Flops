import { useCallback, useEffect, useMemo, useRef } from 'react';
import { BrowserRouter, Routes, Route, Navigate, Outlet, useLocation, useNavigate } from 'react-router-dom';
import { AuthProvider, useAuthContext } from './userSystem/app/index.js';
import { TopBarWidgetsProvider, TopBarWidgets } from './flops-chat-ui';
import { ADMIN_USER_IDS } from './constants.js';
import Login from './pages/Login';
import Intro from './pages/Intro';
import Docs from './pages/Docs';
import docsMetadata from './content/docs/_meta.json';
import Register from './pages/Register';
import ForgotPassword from './pages/ForgotPassword';
import Chat from './pages/Chat';
import Admin from './pages/Admin';
import ToolTest from './pages/ToolTest';
import Downloads from './pages/Downloads';
import SettingsModalOverlay from './components/SettingsModalOverlay.jsx';
import DownloadFrn from './pages/DownloadFrn';
import { DisplaySettingsProvider } from './context/DisplaySettingsContext.jsx';
import DocumentThemeSync from './components/DocumentThemeSync.jsx';
import BeaconReporter from './lib/BeaconReporter.jsx';
import './App.css';
import useLang from './hooks/useLang.js';
import { preferredLanguage } from './utils/publicLanguage.js';

// 保护路由组件
function ProtectedRoute({ children }) {
  const { en } = useLang();
  const { user, loading } = useAuthContext();
  const { pathname, search, hash } = useLocation();

  if (loading) {
    return <div style={{ display: 'flex', justifyContent: 'center', alignItems: 'center', height: '100%' }}>{en ? 'Loading…' : '加载中...'}</div>;
  }

  if (!user) {
    if (pathname === '/') {
      return preferredLanguage() === 'zh' ? <Navigate to={'/cn' + search + hash} replace /> : <Intro />;
    }
    return <Navigate to="/intro" replace />;
  }

  return children;
}

// 公开路由组件（如果已登录则重定向）
function PublicRoute({ children }) {
  const { en } = useLang();
  const { user, loading } = useAuthContext();

  if (loading) {
    return <div style={{ display: 'flex', justifyContent: 'center', alignItems: 'center', height: '100%' }}>{en ? 'Loading…' : '加载中...'}</div>;
  }

  if (user) {
    return <Navigate to="/" replace />;
  }

  return children;
}

// 管理员路由组件（仅限 ADMIN_USER_IDS 中的用户）
function AdminRoute({ children }) {
  const { user, loading } = useAuthContext();

  if (loading) {
    return <div style={{ display: 'flex', justifyContent: 'center', alignItems: 'center', height: '100%' }}>加载中...</div>;
  }

  if (!user) {
    return <Navigate to="/intro" replace />;
  }

  if (!ADMIN_USER_IDS.includes(user.id)) {
    return <Navigate to="/" replace />;
  }

  return children;
}

/**
 * 首页与 /c/:id 若用两个独立 Route 各渲染一份 Chat，从 / navigate 到 /c/:id 会卸载再挂载，
 * 首条消息的流式 fetch、defer ref、乐观 state 会全部丢失。pathless layout 只挂载一份 Chat，
 * 仅随 location 更新「当前会话 id」。
 */
function ChatPersistentLayout() {
  const { user, getAuthHeaders } = useAuthContext();
  const location = useLocation();
  const navigate = useNavigate();
  const prevNonSettingsPathRef = useRef('/');
  // 设置遮罩打开期间，Chat 的 routeConversationId / routeFlowtaskProjectId 仍返回上一次的值，
  // 否则 Chat 那边会 setMessages([]) + 取消正在跑的 GET，背后对话被清空。
  const lastConversationIdRef = useRef(undefined);
  const lastFlowtaskProjectIdRef = useRef(undefined);

  useEffect(() => {
    const p = location.pathname || '';
    if (!p.startsWith('/settings')) {
      prevNonSettingsPathRef.current = location.pathname + location.search + location.hash;
    }
  }, [location.pathname, location.search, location.hash]);

  const isSettingsPath = (location.pathname || '').startsWith('/settings');

  const routeConversationId = useMemo(() => {
    if (isSettingsPath) return lastConversationIdRef.current;
    const m = /^\/c\/([^/]+)\/?$/.exec(location.pathname || '');
    if (!m) return undefined;
    try {
      return decodeURIComponent(m[1]);
    } catch {
      return m[1];
    }
  }, [location.pathname, isSettingsPath]);

  const routeFlowtaskProjectId = useMemo(() => {
    if (isSettingsPath) return lastFlowtaskProjectIdRef.current;
    const m = /^\/project\/([^/]+)\/?$/.exec(location.pathname || '');
    if (!m) return undefined;
    try {
      return decodeURIComponent(m[1]);
    } catch {
      return m[1];
    }
  }, [location.pathname, isSettingsPath]);

  useEffect(() => {
    if (!isSettingsPath) {
      lastConversationIdRef.current = routeConversationId;
      lastFlowtaskProjectIdRef.current = routeFlowtaskProjectId;
    }
  }, [isSettingsPath, routeConversationId, routeFlowtaskProjectId]);

  const showSettingsModal = isSettingsPath;
  const closeSettingsModal = useCallback(() => {
    const to = prevNonSettingsPathRef.current || '/';
    navigate(to, { replace: true });
  }, [navigate]);

  return (
    <TopBarWidgetsProvider
      userId={user?.user_id || user?.id || ''}
      serverBaseUrl=""
      getAuthHeaders={getAuthHeaders}
    >
      <Outlet />
      <TopBarWidgets slot="top-right" className="web-topbar-widgets" />
      <Chat routeConversationId={routeConversationId} routeFlowtaskProjectId={routeFlowtaskProjectId} />
      {showSettingsModal ? <SettingsModalOverlay onClose={closeSettingsModal} /> : null}
    </TopBarWidgetsProvider>
  );
}

const legacySlugs = { 'quick-start': 'what-is-flops', concepts: 'what-is-flops', install: 'install-and-onboard', 'data-security': 'privacy-security', cases: 'scenarios', browser: 'cobrowser', tutorial: 'what-is-flops' };
const docsRedirects = docsMetadata.groups.flatMap((group) => group.pages.flatMap((page) =>
  (page.redirects || []).map((from) => ({ from, to: page.href }))));

function PublicRedirect({ to }) {
  const { search, hash } = useLocation();
  return <Navigate to={to + search + hash} replace />;
}

function LegacyEnglishRedirect() {
  const { pathname } = useLocation();
  return <PublicRedirect to={pathname.replace(/^\/en/, '')} />;
}

function AppRoutes() {
  const { lang } = useLang();
  useEffect(() => { document.documentElement.lang = lang === 'zh' ? 'zh-CN' : 'en'; }, [lang]);
  return (
    <Routes>
      <Route path="/en/docs/*" element={<LegacyEnglishRedirect />} />
      <Route path="/cn" element={<Intro />} />
      {['', '/cn'].map((prefix) => <Route key={prefix}>
        <Route path={`${prefix}/intro`} element={<Intro />} />
        <Route path={`${prefix}/docs`} element={<Docs key={prefix} />} />
        <Route path={`${prefix}/docs/build/*`} element={<Docs key={prefix} section="build" />} />
        {docsRedirects.map(({ from, to }) => <Route key={from} path={`${prefix}${from}`} element={<PublicRedirect to={`${prefix}${to}`} />} />)}
        {Object.entries(legacySlugs).map(([old, current]) => <Route key={old} path={`${prefix}/docs/${old}`} element={<PublicRedirect to={`${prefix}/docs/${current}`} />} />)}
        <Route path={`${prefix}/docs/:slug`} element={<Docs key={prefix} />} />
        <Route path={`${prefix}/docs/:area/:slug`} element={<Docs key={prefix} />} />
        <Route path={`${prefix}/download`} element={<Downloads />} />
        <Route path={`${prefix}/login`} element={<PublicRoute><Login /></PublicRoute>} />
        <Route path={`${prefix}/register`} element={<PublicRoute><Register /></PublicRoute>} />
      </Route>)}
      <Route
        path="/forgot-password"
        element={
          <PublicRoute>
            <ForgotPassword />
          </PublicRoute>
        }
      />
      <Route
        element={
          <ProtectedRoute>
            <ChatPersistentLayout />
          </ProtectedRoute>
        }
      >
        <Route index element={null} />
        <Route path="c/:conversationId" element={null} />
        <Route path="project/:projectId" element={null} />
        <Route path="settings/*" element={null} />
      </Route>
      <Route
        path="/admin"
        element={
          <AdminRoute>
            <Admin />
          </AdminRoute>
        }
      />
      <Route
        path="/devices"
        element={
          <ProtectedRoute>
            <Navigate to="/settings/devices" replace />
          </ProtectedRoute>
        }
      />
      <Route path="/download_frn" element={<DownloadFrn />} />
      <Route
        path="/tools-test/:packagePath/:toolName"
        element={
          <ProtectedRoute>
            <ToolTest />
          </ProtectedRoute>
        }
      />
      <Route
        path="/tools-test"
        element={
          <ProtectedRoute>
            <ToolTest />
          </ProtectedRoute>
        }
      />
    </Routes>
  );
}

function App() {
  return (
    <AuthProvider>
      <BeaconReporter />
      <DisplaySettingsProvider>
        <BrowserRouter>
          <DocumentThemeSync />
          <AppRoutes />
        </BrowserRouter>
      </DisplaySettingsProvider>
    </AuthProvider>
  );
}

export default App;

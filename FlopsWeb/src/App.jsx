import { useCallback, useEffect, useMemo, useRef } from 'react';
import { BrowserRouter, Routes, Route, Navigate, Outlet, useLocation, useNavigate } from 'react-router-dom';
import { AuthProvider, useAuthContext } from './userSystem/app/index.js';
import { ADMIN_USER_IDS } from './constants.js';
import Login from './pages/Login';
import Intro from './pages/Intro';
import Docs from './pages/Docs';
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

// 保护路由组件
function ProtectedRoute({ children }) {
  const { user, loading } = useAuthContext();

  if (loading) {
    return <div style={{ display: 'flex', justifyContent: 'center', alignItems: 'center', height: '100%' }}>加载中...</div>;
  }

  if (!user) {
    return <Navigate to="/intro" replace />;
  }

  return children;
}

// 公开路由组件（如果已登录则重定向）
function PublicRoute({ children }) {
  const { user, loading } = useAuthContext();

  if (loading) {
    return <div style={{ display: 'flex', justifyContent: 'center', alignItems: 'center', height: '100%' }}>加载中...</div>;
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
    <>
      <Outlet />
      <Chat routeConversationId={routeConversationId} routeFlowtaskProjectId={routeFlowtaskProjectId} />
      {showSettingsModal ? <SettingsModalOverlay onClose={closeSettingsModal} /> : null}
    </>
  );
}

function AppRoutes() {
  return (
    <Routes>
      <Route path="/intro" element={<Intro />} />
      <Route path="/docs" element={<Docs />} />
      <Route path="/docs/build" element={<Docs section="build" />} />
      <Route path="/docs/build/*" element={<Docs section="build" />} />
      <Route path="/docs/quick-start" element={<Navigate to="/docs/what-is-flops" replace />} />
      <Route path="/docs/concepts" element={<Navigate to="/docs/what-is-flops" replace />} />
      <Route path="/docs/install" element={<Navigate to="/docs/install-and-onboard" replace />} />
      <Route path="/docs/data-security" element={<Navigate to="/docs/privacy-security" replace />} />
      <Route path="/docs/cases" element={<Navigate to="/docs/scenarios" replace />} />
      <Route path="/docs/browser" element={<Navigate to="/docs/cobrowser" replace />} />
      <Route path="/docs/tutorial" element={<Navigate to="/docs/what-is-flops" replace />} />
      <Route path="/docs/:slug" element={<Docs />} />
      <Route path="/docs/:area/:slug" element={<Docs />} />
      <Route path="/en/docs" element={<Docs key="en" lang="en" />} />
      <Route path="/en/docs/build" element={<Docs key="en" lang="en" section="build" />} />
      <Route path="/en/docs/build/*" element={<Docs key="en" lang="en" section="build" />} />
      <Route path="/en/docs/quick-start" element={<Navigate to="/en/docs/what-is-flops" replace />} />
      <Route path="/en/docs/concepts" element={<Navigate to="/en/docs/what-is-flops" replace />} />
      <Route path="/en/docs/install" element={<Navigate to="/en/docs/install-and-onboard" replace />} />
      <Route path="/en/docs/data-security" element={<Navigate to="/en/docs/privacy-security" replace />} />
      <Route path="/en/docs/cases" element={<Navigate to="/en/docs/scenarios" replace />} />
      <Route path="/en/docs/browser" element={<Navigate to="/en/docs/cobrowser" replace />} />
      <Route path="/en/docs/tutorial" element={<Navigate to="/en/docs/what-is-flops" replace />} />
      <Route path="/en/docs/:slug" element={<Docs key="en" lang="en" />} />
      <Route path="/en/docs/:area/:slug" element={<Docs key="en" lang="en" />} />
      <Route
        path="/login"
        element={
          <PublicRoute>
            <Login />
          </PublicRoute>
        }
      />
      <Route
        path="/register"
        element={
          <PublicRoute>
            <Register />
          </PublicRoute>
        }
      />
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
      <Route path="/download" element={<Downloads />} />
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

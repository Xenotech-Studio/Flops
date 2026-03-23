import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom';
import { AuthProvider, useAuthContext } from './userSystem/app/index.js';
import { ADMIN_USER_IDS } from './constants.js';
import Login from './pages/Login';
import Chat from './pages/Chat';
import Admin from './pages/Admin';
import Devices from './pages/Devices';
import ToolTest from './pages/ToolTest';
import Settings from './pages/Settings';
import { DisplaySettingsProvider } from './context/DisplaySettingsContext.jsx';
import './App.css';

// 保护路由组件
function ProtectedRoute({ children }) {
  const { user, loading } = useAuthContext();

  if (loading) {
    return <div style={{ display: 'flex', justifyContent: 'center', alignItems: 'center', height: '100vh' }}>加载中...</div>;
  }

  if (!user) {
    return <Navigate to="/login" replace />;
  }

  return children;
}

// 公开路由组件（如果已登录则重定向）
function PublicRoute({ children }) {
  const { user, loading } = useAuthContext();

  if (loading) {
    return <div style={{ display: 'flex', justifyContent: 'center', alignItems: 'center', height: '100vh' }}>加载中...</div>;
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
    return <div style={{ display: 'flex', justifyContent: 'center', alignItems: 'center', height: '100vh' }}>加载中...</div>;
  }

  if (!user) {
    return <Navigate to="/login" replace />;
  }

  if (!ADMIN_USER_IDS.includes(user.id)) {
    return <Navigate to="/" replace />;
  }

  return children;
}

function AppRoutes() {
  return (
    <Routes>
      <Route
        path="/login"
        element={
          <PublicRoute>
            <Login />
          </PublicRoute>
        }
      />
      <Route
        path="/"
        element={
          <ProtectedRoute>
            <Chat />
          </ProtectedRoute>
        }
      />
      <Route
        path="/c/:conversationId"
        element={
          <ProtectedRoute>
            <Chat />
          </ProtectedRoute>
        }
      />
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
            <Devices />
          </ProtectedRoute>
        }
      />
      <Route
        path="/settings/:section"
        element={
          <ProtectedRoute>
            <Settings />
          </ProtectedRoute>
        }
      />
      <Route
        path="/settings"
        element={
          <ProtectedRoute>
            <Settings />
          </ProtectedRoute>
        }
      />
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
      <DisplaySettingsProvider>
        <BrowserRouter>
          <AppRoutes />
        </BrowserRouter>
      </DisplaySettingsProvider>
    </AuthProvider>
  );
}

export default App;

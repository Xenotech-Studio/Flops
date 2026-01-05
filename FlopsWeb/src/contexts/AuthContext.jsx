import { createContext, useContext, useState, useEffect } from 'react';
import { login as userSystemLogin, logout as userSystemLogout, validateLogin, authStorage } from '../userSystem';

const AuthContext = createContext(null);

export function AuthProvider({ children }) {
  const [user, setUser] = useState(null);
  const [token, setToken] = useState(null);
  const [loading, setLoading] = useState(true);

  // 从 userSystem 恢复登录状态
  useEffect(() => {
    const { userId, accessToken } = authStorage.get();
    if (userId && accessToken) {
      // 验证登录状态并获取用户信息
      validateLogin(
        (res) => {
          if (res.ok && res.user) {
            setUser(res.user);
            setToken(accessToken);
            // 保存用户信息到 localStorage（用于兼容）
            localStorage.setItem('user', JSON.stringify(res.user));
          } else {
            // 登录已过期，清除
            authStorage.clear();
            localStorage.removeItem('user');
          }
          setLoading(false);
        },
        (err) => {
          console.error('验证登录失败:', err);
          authStorage.clear();
          localStorage.removeItem('user');
          setLoading(false);
        }
      );
    } else {
      setLoading(false);
    }
  }, []);

  const login = async (userId, password) => {
    return new Promise((resolve, reject) => {
      userSystemLogin(
        { id: userId, password },
        (data) => {
          if (data?.message?.toLowerCase().includes('success') || data?.user) {
            setUser(data.user);
            setToken(data.access_token);
            // 保存用户信息到 localStorage（用于兼容）
            localStorage.setItem('user', JSON.stringify(data.user));
            resolve(data);
          } else {
            reject(new Error(data?.detail || '登录失败'));
          }
        },
        (err) => {
          reject(err);
        }
      );
    });
  };

  const logout = () => {
    userSystemLogout(
      () => {
        setUser(null);
        setToken(null);
        localStorage.removeItem('user');
      },
      (err) => {
        console.error('登出失败:', err);
        // 即使登出失败，也清除本地状态
        setUser(null);
        setToken(null);
        authStorage.clear();
        localStorage.removeItem('user');
      }
    );
  };

  const getAuthHeaders = () => {
    const { accessToken } = authStorage.get();
    if (!accessToken) return {};
    return {
      'Authorization': `Bearer ${accessToken}`,
    };
  };

  return (
    <AuthContext.Provider value={{ user, token, loading, login, logout, getAuthHeaders }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error('useAuth must be used within AuthProvider');
  }
  return context;
}


import { useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import { upsertUser } from '../userSystem/index.js';
import { getConfig } from '../userSystem/config.js';
import './Login.css';

function checkUserIdAvailable(userId) {
  const cfg = getConfig();
  return fetch(`${cfg.apiBase}/user/${encodeURIComponent(userId)}`)
    .then((res) => {
      if (res.status === 404) return true;
      if (res.ok) return false;
      return res.text().then((t) => {
        throw new Error(t || `HTTP ${res.status}`);
      });
    });
}

function createUser(userData) {
  return new Promise((resolve, reject) => {
    upsertUser(userData, resolve, reject);
  });
}

export default function Register() {
  const [userId, setUserId] = useState('');
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const { login } = useAuthContext();
  const navigate = useNavigate();

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError('');

    const id = userId.trim();
    if (!id) {
      setError('用户ID 不能为空');
      return;
    }
    if (id.includes(':')) {
      setError('用户ID 不能包含冒号');
      return;
    }
    if (password.length < 6) {
      setError('密码至少 6 个字符');
      return;
    }
    if (password !== confirm) {
      setError('两次输入的密码不一致');
      return;
    }

    setLoading(true);
    try {
      const available = await checkUserIdAvailable(id);
      if (!available) {
        setError('该用户ID 已被占用，请换一个');
        setLoading(false);
        return;
      }

      await createUser({
        id,
        password,
        created_at: new Date().toISOString(),
      });

      await login(id, password);
      navigate('/');
    } catch (err) {
      setError(err?.message || '注册失败');
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="login-container">
      <div className="login-box">
        <h1>注册</h1>
        <form onSubmit={handleSubmit}>
          <div className="form-group">
            <label htmlFor="reg-userId">用户ID</label>
            <input
              id="reg-userId"
              type="text"
              autoComplete="username"
              value={userId}
              onChange={(e) => setUserId(e.target.value)}
              required
              disabled={loading}
            />
          </div>
          <div className="form-group">
            <label htmlFor="reg-password">密码</label>
            <input
              id="reg-password"
              type="password"
              autoComplete="new-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
              disabled={loading}
            />
          </div>
          <div className="form-group">
            <label htmlFor="reg-confirm">确认密码</label>
            <input
              id="reg-confirm"
              type="password"
              autoComplete="new-password"
              value={confirm}
              onChange={(e) => setConfirm(e.target.value)}
              required
              disabled={loading}
            />
          </div>
          {error && <div className="error-message">{error}</div>}
          <button type="submit" disabled={loading} className="login-button">
            {loading ? '注册中...' : '注册'}
          </button>
        </form>
        <div className="login-alt-action">
          已有账号？<Link to="/login">直接登录</Link>
        </div>
      </div>
    </div>
  );
}

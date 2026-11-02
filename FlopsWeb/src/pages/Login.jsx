import usePublicCopy from '../hooks/usePublicCopy.js';
import { LOGIN_COPY } from '../i18n/publicCopy.js';
import { useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import {
  deriveSrpPassword,
  deriveKDK,
  unwrapKUser,
  kUserToStorageString,
} from '../userSystem/index.js';
import './Login.css';
import PublicHeader from '../components/PublicHeader.jsx';

/**
 * cookie-SSO 改造后 loginSRP 不再派生 K_user（旧版在 SDK 内做，重写时删了），登录后本机无
 * flops_kUser → 加密对话标题/正文全锁成 [encrypted title]。此处在宿主层收尾：登录成功、密码还在手时，
 * 用 SRP proof 响应里带回的 srp_salt + k_user_blob 派 KDK 解出 K_user 存进 localStorage。
 * - 只放在 Login.jsx（宿主、Flops 专属策略），不改子模块登录行为，E-Store 等其它产品不受影响。
 * - 走 cookie SSO 从别的产品直接跳进来的用户不经过本页 → 自然跳过（登录态有效、加密内容保持锁定，不报错）。
 * - 全程 best-effort：任何失败都不影响登录主流程。
 * - 账号无 k_user_blob（rollout 后不应发生；K_user 供给属注册/找回流程，不在登录生成）→ 跳过。
 */
async function materializeKUserAfterLogin(userId, password, loginData) {
  try {
    const u = loginData?.user || {};
    const salt = u.srp_salt;
    const blob = loginData?.k_user_blob || u.k_user_blob;
    if (!salt || !blob) return;
    const srpPw = await deriveSrpPassword(password, salt);
    const kdk = deriveKDK(srpPw, salt, userId);
    const kUser = unwrapKUser(blob, kdk);
    window.localStorage?.setItem('flops_kUser', kUserToStorageString(kUser));
  } catch (e) {
    console.warn('[K_user] 登录后派生失败（不影响登录，加密内容将保持锁定）:', e?.message || e);
  }
}

export default function Login() {
  const { t, path } = usePublicCopy(LOGIN_COPY);
  const [userId, setUserId] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const { login } = useAuthContext();
  const navigate = useNavigate();

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError('');
    setLoading(true);

    try {
      const loginData = await login(userId, password);
      // 登录成功、密码在手：补派生 K_user（best-effort，失败不阻塞跳转）
      await materializeKUserAfterLogin(userId, password, loginData);
      navigate('/');
    } catch (err) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="public-auth-page">
      <PublicHeader />
      <div className="login-container">
      <div className="login-box">
        <h1>{t("登录")}</h1>
        <form onSubmit={handleSubmit}>
          <div className="form-group">
            <label htmlFor="userId">{t("用户ID")}</label>
            <input
              id="userId"
              type="text"
              value={userId}
              onChange={(e) => setUserId(e.target.value)}
              required
              disabled={loading}
            />
          </div>
          <div className="form-group">
            <label htmlFor="password">{t("密码")}</label>
            <input
              id="password"
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
              disabled={loading}
            />
          </div>
          {error && <div className="error-message">{error}</div>}
          <button type="submit" disabled={loading} className="login-button">
            {loading ? t("登录中...") : t("登录")}
          </button>
        </form>
        <div className="login-alt-action">{t("还没有账号？")}<Link to={path('/register')}>{t("注册一个")}</Link>
          <span style={{ marginLeft: 12 }}>{t("忘密码？")}<Link to="/forgot-password">{t("恢复")}</Link>
          </span>
        </div>
      </div>
      </div>
    </div>
  );
}


import usePublicCopy from '../hooks/usePublicCopy.js';
import { REGISTER_COPY } from '../i18n/publicCopy.js';
import { useEffect, useRef, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import { getConfig } from '../userSystem/config.js';
import {
  prepareSRPCredentials,
  aesGcmEncrypt,
  base64ToBytes,
  bytesToBase64,
  authStorage,
} from '../userSystem/index.js';
import { obtainCaptcha, isCaptchaCanceled } from '../utils/captcha.js';
import { setCooldown as persistCooldown, remainingCooldown } from '../utils/cooldownStorage.js';
import './Login.css';
import PublicHeader from '../components/PublicHeader.jsx';

const EMAIL_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;

async function postJSON(path, body) {
  const cfg = getConfig();
  const res = await fetch(`${cfg.apiBase}${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  let data = null;
  try { data = await res.json(); } catch { /* ignore */ }
  if (!res.ok) {
    const msg = data?.detail || data?.message || `HTTP ${res.status}`;
    throw new Error(msg);
  }
  return data;
}

async function checkUserIdAvailable(userId) {
  const cfg = getConfig();
  const res = await fetch(`${cfg.apiBase}/user/${encodeURIComponent(userId)}`);
  if (res.status === 404) return true;
  if (res.ok) return false;
  const t = await res.text();
  throw new Error(t || `HTTP ${res.status}`);
}

export default function Register() {
  const { t, path } = usePublicCopy(REGISTER_COPY);
  const [userId, setUserId] = useState('');
  const [email, setEmail] = useState('');
  const [code, setCode] = useState('');
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [error, setError] = useState('');
  const [info, setInfo] = useState('');
  const [loading, setLoading] = useState(false);
  const [sending, setSending] = useState(false);
  const [cooldown, setCooldown] = useState(0);
  const [verifyToken, setVerifyToken] = useState('');
  const [verifiedEmail, setVerifiedEmail] = useState('');
  /** Tier 2 opt-in：勾选则生成 recovery_secret + 邮件发给用户 + 上传 k_user_recovery_blob。
   * 默认不勾选（让"只有你能解你的数据"是默认承诺）。 */
  const [recoveryOptIn, setRecoveryOptIn] = useState(false);
  const cooldownTimer = useRef(null);
  const { login } = useAuthContext();
  const navigate = useNavigate();

  useEffect(() => () => {
    if (cooldownTimer.current) clearInterval(cooldownTimer.current);
  }, []);

  const startCooldown = (seconds) => {
    setCooldown(seconds);
    if (cooldownTimer.current) clearInterval(cooldownTimer.current);
    cooldownTimer.current = setInterval(() => {
      setCooldown((s) => {
        if (s <= 1) {
          clearInterval(cooldownTimer.current);
          cooldownTimer.current = null;
          return 0;
        }
        return s - 1;
      });
    }, 1000);
  };

  // 刷新后还原冷却（与服务端 Redis cooldown 同口径）；当前邮箱有未过期记录就恢复倒计时。
  useEffect(() => {
    const target = email.trim().toLowerCase();
    const left = remainingCooldown('register', target);
    if (left > 0) startCooldown(left);
    else {
      setCooldown(0);
      if (cooldownTimer.current) {
        clearInterval(cooldownTimer.current);
        cooldownTimer.current = null;
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [email]);

  // 验过的邮箱被改动后，token 立即失效
  useEffect(() => {
    if (verifyToken && email.trim().toLowerCase() !== verifiedEmail) {
      setVerifyToken('');
      setVerifiedEmail('');
    }
  }, [email, verifyToken, verifiedEmail]);

  const handleSendCode = async () => {
    setError('');
    setInfo('');
    const target = email.trim().toLowerCase();
    if (!EMAIL_RE.test(target)) {
      setError(t("请输入正确的邮箱"));
      return;
    }
    setSending(true);
    try {
      let captchaCreds;
      try {
        captchaCreds = await obtainCaptcha();
      } catch (err) {
        if (isCaptchaCanceled(err)) return;
        throw err;
      }
      const data = await postJSON('/auth/send_email_code', {
        email: target,
        captcha_ticket: captchaCreds.ticket,
        captcha_randstr: captchaCreds.randstr,
      });
      const secs = data?.cooldown || 60;
      persistCooldown('register', target, secs);
      startCooldown(secs);
      setInfo(t("验证码已发送，请查收邮箱（含垃圾箱）"));
    } catch (err) {
      setError(err?.message || t("验证码发送失败"));
    } finally {
      setSending(false);
    }
  };

  const ensureVerifyToken = async () => {
    if (verifyToken && verifiedEmail === email.trim().toLowerCase()) {
      return verifyToken;
    }
    const target = email.trim().toLowerCase();
    const data = await postJSON('/auth/verify_email_code', {
      email: target,
      code: code.trim(),
    });
    const tok = data?.verify_token;
    if (!tok) throw new Error(t("验证码校验失败"));
    setVerifyToken(tok);
    setVerifiedEmail(target);
    return tok;
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError('');
    setInfo('');

    const id = userId.trim();
    const target = email.trim().toLowerCase();
    if (!id) return setError(t("用户ID 不能为空"));
    if (id.includes(':')) return setError(t("用户ID 不能包含冒号"));
    if (!EMAIL_RE.test(target)) return setError(t("请输入正确的邮箱"));
    if (!code.trim()) return setError(t("请填写邮箱验证码"));
    if (password.length < 6) return setError(t("密码至少 6 个字符"));
    if (password !== confirm) return setError(t("两次输入的密码不一致"));

    setLoading(true);
    try {
      const available = await checkUserIdAvailable(id);
      if (!available) {
        setError(t("该用户ID 已被占用，请换一个"));
        return;
      }
      const token = await ensureVerifyToken();
      // 客户端就把明文 → SRP 三件套 + K_user 体系；服务端不接触明文
      // k_user_blob：KDK 包的 K_user，server 只存不解
      // k_user_b64：本机 K_user 明文（base64），login 后会再次走 K_user materialize
      //             逻辑落盘到 localStorage，这里不重复落盘以避免顺序问题
      const { salt, verifier, envelope, k_user_blob, k_user_envelope, k_user_b64 } = await prepareSRPCredentials(id, password);
      // Tier 2 opt-in：生成 recovery_secret + k_user_recovery_blob，邮件发 secret 给用户
      let k_user_recovery_blob = null;
      let recoverySecretB64 = null;
      if (recoveryOptIn) {
        try {
          const recoverySecret = crypto.getRandomValues(new Uint8Array(32));
          const kUserBytes = base64ToBytes(k_user_b64);
          k_user_recovery_blob = bytesToBase64(aesGcmEncrypt(kUserBytes, recoverySecret));
          recoverySecretB64 = bytesToBase64(recoverySecret);
        } catch (e) {
          setError(`${t('恢复密钥生成失败：')}${e?.message || e}`);
          return;
        }
      }
      await postJSON('/auth/register', {
        id,
        srp_salt: salt,
        srp_verifier: verifier,
        password_envelope: envelope,
        k_user_blob,
        // Tier 3 recovery：K_user 用 steven.pub 包的 envelope。server 只存不解
        k_user_envelope,
        // Tier 2 recovery（opt-in）：K_user 用用户邮箱里那串 recovery_secret 包
        ...(k_user_recovery_blob ? { k_user_recovery_blob } : {}),
        email: target,
        verify_token: token,
      });
      await login(id, password);
      // 注册 + 登录都成功了再请求发恢复密钥邮件（用本人 Bearer token）
      if (recoveryOptIn && recoverySecretB64) {
        try {
          const { accessToken } = authStorage.get();
          if (accessToken) {
            await fetch(`${getConfig().apiBase}/auth/email_recovery_secret`, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${accessToken}` },
              body: JSON.stringify({ recovery_secret: recoverySecretB64 }),
            });
          }
        } catch (e) {
          // 邮件发送失败不阻塞注册；用户可以在设置里重发
          console.warn('email_recovery_secret failed:', e?.message || e);
        }
      }
      navigate('/');
    } catch (err) {
      setError(err?.message || t("注册失败"));
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="public-auth-page">
      <PublicHeader />
      <div className="login-container">
      <div className="login-box">
        <h1>{t("注册")}</h1>
        <form onSubmit={handleSubmit}>
          <div className="form-group">
            <label htmlFor="reg-userId">{t("用户ID")}</label>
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
            <label htmlFor="reg-email">{t("邮箱")}</label>
            <input
              id="reg-email"
              type="email"
              autoComplete="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              required
              disabled={loading}
            />
          </div>
          <div className="form-group">
            <label htmlFor="reg-code">{t("邮箱验证码")}</label>
            <div className="reg-code-row">
              <input
                id="reg-code"
                type="text"
                inputMode="numeric"
                pattern="\d*"
                maxLength={6}
                autoComplete="one-time-code"
                value={code}
                onChange={(e) => setCode(e.target.value.replace(/\D/g, ''))}
                required
                disabled={loading}
              />
              <button
                type="button"
                className="reg-send-code"
                onClick={handleSendCode}
                disabled={sending || loading || cooldown > 0 || !EMAIL_RE.test(email.trim())}
              >
                {sending ? t("发送中…") : cooldown > 0 ? t('{seconds}s 后重发').replace('{seconds}', cooldown) : t("获取验证码")}
              </button>
            </div>
          </div>
          <div className="form-group">
            <label htmlFor="reg-password">{t("密码")}</label>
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
            <label htmlFor="reg-confirm">{t("确认密码")}</label>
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
          <div className="form-group" style={{ marginTop: 4 }}>
            <label style={{ display: 'flex', alignItems: 'flex-start', gap: 8, cursor: 'pointer', fontSize: '0.85rem', lineHeight: 1.5 }}>
              <input
                type="checkbox"
                checked={recoveryOptIn}
                onChange={(e) => setRecoveryOptIn(e.target.checked)}
                disabled={loading}
                style={{ marginTop: 3 }}
              />
              <span style={{ color: 'var(--color-text-muted, #666)' }}>
                <strong style={{ color: 'var(--color-text-primary, #222)' }}>{t("生成恢复密钥并发到我的邮箱")}</strong>
                <br />
                <span style={{ fontSize: '0.78rem' }}>{t("勾选 = 这封邮件可以在你忘密码时恢复加密对话历史。**这意味着这封邮件就是你账户的备用钥匙**， 邮箱被攻破即数据可能泄露。**不勾选** = 真正只有你密码能解你的数据，但忘密码 + 设备都没了 = 数据永久丢失（除非走人工工单恢复，较慢）。")}</span>
              </span>
            </label>
          </div>
          {error && <div className="error-message">{error}</div>}
          {!error && info && <div className="info-message">{info}</div>}
          <button type="submit" disabled={loading} className="login-button">
            {loading ? t("注册中...") : t("注册")}
          </button>
        </form>
        <div className="login-alt-action">{t("已有账号？")}<Link to={path('/login')}>{t("直接登录")}</Link>
        </div>
      </div>
      </div>
    </div>
  );
}

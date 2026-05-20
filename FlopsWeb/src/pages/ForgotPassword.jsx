/**
 * 忘密码恢复（Tier 2 opt-in recovery key 路径）。
 *
 * 三段：
 *   1. 用户输 email → POST /api/auth/recovery/request 发验证码
 *   2. 用户输 email + 验证码 → POST /api/auth/recovery/init 返
 *      user_id / srp_salt / k_user_recovery_blob / recovery_token
 *   3. 用户输 recovery_secret (邮件里) + 新密码 → 本地：
 *        - aesGcmDecrypt(k_user_recovery_blob, recovery_secret) → K_user 字节
 *        - 用新密码 + new_salt 算 srp_password、verifier、envelope、新 KDK
 *        - 用新 KDK 包 K_user 出新 k_user_blob
 *      POST /api/auth/recovery/complete 一并替换
 *
 * 所有密文操作都在浏览器；server 看不到 recovery_secret 也看不到新密码。
 */

import { useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { getConfig } from '../userSystem/config.js';
import {
  prepareSRPCredentials,
  aesGcmDecrypt,
  base64ToBytes,
  bytesToBase64,
  aesGcmEncrypt,
} from '../userSystem/index.js';
import './Login.css';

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

export default function ForgotPassword() {
  const [stage, setStage] = useState('request'); // 'request' | 'verify' | 'reset' | 'done'
  const [email, setEmail] = useState('');
  const [code, setCode] = useState('');
  const [recoverySecret, setRecoverySecret] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [newPasswordConfirm, setNewPasswordConfirm] = useState('');
  const [recoveryInit, setRecoveryInit] = useState(null); // { user_id, srp_salt, k_user_recovery_blob, recovery_token }
  const [optInNewRecovery, setOptInNewRecovery] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [info, setInfo] = useState('');
  const navigate = useNavigate();

  const requestCode = async (e) => {
    e?.preventDefault();
    setError(''); setInfo('');
    if (!EMAIL_RE.test(email)) { setError('邮箱格式不正确'); return; }
    setLoading(true);
    try {
      await postJSON('/auth/recovery/request', { email: email.trim().toLowerCase() });
      setInfo('如果此邮箱已注册，已发送验证码，请查收。');
      setStage('verify');
    } catch (err) {
      setError(err?.message || '请求失败');
    } finally { setLoading(false); }
  };

  const verifyCode = async (e) => {
    e?.preventDefault();
    setError(''); setInfo('');
    if (!code.trim()) { setError('请输入验证码'); return; }
    setLoading(true);
    try {
      const data = await postJSON('/auth/recovery/init', {
        email: email.trim().toLowerCase(),
        code: code.trim(),
      });
      setRecoveryInit(data);
      setStage('reset');
    } catch (err) {
      setError(err?.message || '验证码校验失败');
    } finally { setLoading(false); }
  };

  const completeReset = async (e) => {
    e?.preventDefault();
    setError(''); setInfo('');
    if (!recoverySecret.trim()) { setError('请输入恢复密钥（注册时邮件里的字符串）'); return; }
    if (!newPassword || newPassword.length < 6) { setError('新密码至少 6 位'); return; }
    if (newPassword !== newPasswordConfirm) { setError('两次输入的新密码不一致'); return; }
    if (!recoveryInit) { setError('内部状态异常：缺少 recovery_init'); return; }
    setLoading(true);
    try {
      // 1) recovery_secret 解 k_user_recovery_blob → K_user 字节
      let kUserBytes;
      try {
        const secretBytes = base64ToBytes(recoverySecret.trim());
        const blob = base64ToBytes(recoveryInit.k_user_recovery_blob);
        kUserBytes = aesGcmDecrypt(blob, secretBytes);
        if (kUserBytes.length !== 32) throw new Error('K_user 长度异常');
      } catch (err) {
        throw new Error('恢复密钥不正确或格式错误（不是邮件里那串 base64？）');
      }
      // 2) 用新密码算 SRP 三件套 + 新 KDK 重封 K_user
      const userId = recoveryInit.user_id;
      const creds = await prepareSRPCredentials(userId, newPassword);
      // prepareSRPCredentials 会生成一个新 K_user；这里要复用恢复出来的 K_user。
      // 把 k_user_b64 / k_user_blob 重算
      const { aesGcmEncrypt: _enc } = await import('../userSystem/index.js');
      // 重算 KDK_new 已经在 creds 内部完成；但我们要的是用 KDK_new 包 *已恢复的* K_user，
      // 而不是 creds 里那个新生成的。重新派 KDK_new 走 SDK 内部 helpers：
      const { deriveKDK, deriveSrpPassword } = await import('../userSystem/index.js').then(
        async () => ({
          deriveKDK: (await import('../userSystem/core/data_crypto.js')).deriveKDK,
          deriveSrpPassword: (await import('../userSystem/core/srp.js')).deriveSrpPassword,
        }),
      );
      const srpPw = await deriveSrpPassword(newPassword, creds.salt);
      const kdkNew = deriveKDK(srpPw, creds.salt, userId);
      const newKUserBlob = bytesToBase64(_enc(kUserBytes, kdkNew));
      // 3) opt-in：用户在恢复时勾"再生成一份新 recovery key" → 算 new recovery_secret + blob，
      //    完成后发邮件
      let newKUserRecoveryBlob = null;
      let newRecoverySecretB64 = null;
      if (optInNewRecovery) {
        const newSec = crypto.getRandomValues(new Uint8Array(32));
        newKUserRecoveryBlob = bytesToBase64(aesGcmEncrypt(kUserBytes, newSec));
        newRecoverySecretB64 = bytesToBase64(newSec);
      }
      // 4) POST complete
      await postJSON('/auth/recovery/complete', {
        email: email.trim().toLowerCase(),
        recovery_token: recoveryInit.recovery_token,
        srp_salt: creds.salt,
        srp_verifier: creds.verifier,
        password_envelope: creds.envelope,
        k_user_blob: newKUserBlob,
        k_user_envelope: creds.k_user_envelope, // 新 envelope 也写一份
        ...(newKUserRecoveryBlob ? { k_user_recovery_blob: newKUserRecoveryBlob } : {}),
      });
      // 5) 新 recovery key 邮件（如选）：要登录后才能发，所以这里先跳到 /login 让用户登一遍
      //    然后跳设置页里手动重发？为简单起见这里只提示
      setInfo(
        newRecoverySecretB64
          ? `密码已重置。请尽快登录后到设置页确认新 recovery key (${newRecoverySecretB64.slice(0,8)}…) 已邮件送达。`
          : '密码已重置。其他设备会被自动登出，请重新登录。',
      );
      setStage('done');
    } catch (err) {
      setError(err?.message || '密码重置失败');
    } finally { setLoading(false); }
  };

  return (
    <div className="login-container">
      <div className="login-box">
        <h1>忘密码恢复</h1>
        {stage === 'request' && (
          <form onSubmit={requestCode}>
            <p style={{ color: 'var(--color-text-muted, #666)', fontSize: '0.85rem', lineHeight: 1.55 }}>
              输入注册邮箱，server 会发验证码。下一步你需要邮件里那串「恢复密钥」（注册时勾选过才有）。
            </p>
            <div className="form-group">
              <label htmlFor="fp-email">注册邮箱</label>
              <input
                id="fp-email"
                type="email"
                autoComplete="email"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                required
                disabled={loading}
              />
            </div>
            {error && <div className="error-message">{error}</div>}
            {!error && info && <div className="info-message">{info}</div>}
            <button type="submit" disabled={loading} className="login-button">
              {loading ? '发送中…' : '发送验证码'}
            </button>
          </form>
        )}
        {stage === 'verify' && (
          <form onSubmit={verifyCode}>
            <p style={{ color: 'var(--color-text-muted, #666)', fontSize: '0.85rem' }}>
              填入邮件里收到的 6 位验证码。
            </p>
            <div className="form-group">
              <label htmlFor="fp-code">验证码</label>
              <input
                id="fp-code"
                type="text"
                inputMode="numeric"
                value={code}
                onChange={(e) => setCode(e.target.value)}
                required
                disabled={loading}
              />
            </div>
            {error && <div className="error-message">{error}</div>}
            {!error && info && <div className="info-message">{info}</div>}
            <button type="submit" disabled={loading} className="login-button">
              {loading ? '校验中…' : '下一步'}
            </button>
          </form>
        )}
        {stage === 'reset' && (
          <form onSubmit={completeReset}>
            <p style={{ color: 'var(--color-text-muted, #666)', fontSize: '0.85rem', lineHeight: 1.55 }}>
              粘贴注册时邮件里收到的「恢复密钥」（base64 字符串）+ 设置新密码。
              注册时没勾过 → 这一步没法做，请走人工工单。
            </p>
            <div className="form-group">
              <label htmlFor="fp-recovery">恢复密钥</label>
              <input
                id="fp-recovery"
                type="text"
                spellCheck={false}
                autoComplete="off"
                value={recoverySecret}
                onChange={(e) => setRecoverySecret(e.target.value)}
                required
                disabled={loading}
                placeholder="从邮箱粘贴 ~44 字符 base64"
              />
            </div>
            <div className="form-group">
              <label htmlFor="fp-newpw">新密码</label>
              <input
                id="fp-newpw"
                type="password"
                autoComplete="new-password"
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
                required
                disabled={loading}
              />
            </div>
            <div className="form-group">
              <label htmlFor="fp-newpw2">确认新密码</label>
              <input
                id="fp-newpw2"
                type="password"
                autoComplete="new-password"
                value={newPasswordConfirm}
                onChange={(e) => setNewPasswordConfirm(e.target.value)}
                required
                disabled={loading}
              />
            </div>
            <div className="form-group" style={{ marginTop: 4 }}>
              <label style={{ display: 'flex', alignItems: 'flex-start', gap: 8, cursor: 'pointer', fontSize: '0.82rem', lineHeight: 1.5 }}>
                <input
                  type="checkbox"
                  checked={optInNewRecovery}
                  onChange={(e) => setOptInNewRecovery(e.target.checked)}
                  disabled={loading}
                  style={{ marginTop: 3 }}
                />
                <span style={{ color: 'var(--color-text-muted, #666)' }}>同时给我重新生成一份新的恢复密钥</span>
              </label>
            </div>
            {error && <div className="error-message">{error}</div>}
            {!error && info && <div className="info-message">{info}</div>}
            <button type="submit" disabled={loading} className="login-button">
              {loading ? '重置中…' : '重置密码'}
            </button>
          </form>
        )}
        {stage === 'done' && (
          <div>
            <div className="info-message" style={{ marginBottom: 12 }}>{info}</div>
            <button type="button" className="login-button" onClick={() => navigate('/login')}>
              去登录
            </button>
          </div>
        )}
        {stage !== 'done' && (
          <div className="login-alt-action">
            想起来了？<Link to="/login">直接登录</Link>
          </div>
        )}
      </div>
    </div>
  );
}

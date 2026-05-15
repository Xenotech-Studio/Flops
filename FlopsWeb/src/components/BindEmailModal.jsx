import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { getConfig } from '../userSystem/config.js';
import { getAuthHeaders } from '../userSystem/app/utils.js';
import { obtainCaptcha, isCaptchaCanceled } from '../utils/captcha.js';
import { setCooldown as persistCooldown, remainingCooldown } from '../utils/cooldownStorage.js';
import './BindEmailModal.css';

const EMAIL_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;

async function postJSON(path, body, withAuth = false) {
  const cfg = getConfig();
  const headers = { 'Content-Type': 'application/json' };
  if (withAuth) {
    const a = getAuthHeaders();
    if (a && a.Authorization) headers.Authorization = a.Authorization;
  }
  const res = await fetch(`${cfg.apiBase}${path}`, {
    method: 'POST',
    headers,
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

export default function BindEmailModal({ open, onClose, user, onSaved }) {
  const currentEmail = (user?.email || '').trim().toLowerCase();
  const isRebind = !!currentEmail;

  const [email, setEmail] = useState('');
  const [code, setCode] = useState('');
  const [error, setError] = useState('');
  const [info, setInfo] = useState('');
  const [sending, setSending] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [cooldown, setCooldown] = useState(0);
  const [verifyToken, setVerifyToken] = useState('');
  const [verifiedEmail, setVerifiedEmail] = useState('');
  const cooldownTimer = useRef(null);

  const reset = useCallback(() => {
    setEmail('');
    setCode('');
    setError('');
    setInfo('');
    setVerifyToken('');
    setVerifiedEmail('');
    setCooldown(0);
    if (cooldownTimer.current) clearInterval(cooldownTimer.current);
    cooldownTimer.current = null;
  }, []);

  useEffect(() => {
    if (open) reset();
  }, [open, reset]);

  useEffect(() => () => {
    if (cooldownTimer.current) clearInterval(cooldownTimer.current);
  }, []);

  // 已验过的邮箱被改动后立刻作废 token
  useEffect(() => {
    if (verifyToken && email.trim().toLowerCase() !== verifiedEmail) {
      setVerifyToken('');
      setVerifiedEmail('');
    }
  }, [email, verifyToken, verifiedEmail]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        onClose?.();
      }
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [open, onClose]);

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

  // 打开 modal / 换邮箱 时根据 localStorage 恢复剩余冷却
  useEffect(() => {
    if (!open) return;
    const t = email.trim().toLowerCase();
    const left = remainingCooldown('bind', t);
    if (left > 0) startCooldown(left);
    else {
      setCooldown(0);
      if (cooldownTimer.current) {
        clearInterval(cooldownTimer.current);
        cooldownTimer.current = null;
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, email]);

  const target = email.trim().toLowerCase();
  const targetValid = EMAIL_RE.test(target);
  const sameAsCurrent = isRebind && target && target === currentEmail;

  const handleSendCode = async () => {
    setError('');
    setInfo('');
    if (!targetValid) return setError('请输入正确的邮箱');
    if (sameAsCurrent) return setError('新邮箱与当前邮箱相同');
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
      persistCooldown('bind', target, secs);
      startCooldown(secs);
      setInfo('验证码已发送，请查收邮箱（含垃圾箱）');
    } catch (err) {
      setError(err?.message || '验证码发送失败');
    } finally {
      setSending(false);
    }
  };

  const ensureVerifyToken = async () => {
    if (verifyToken && verifiedEmail === target) return verifyToken;
    const data = await postJSON('/auth/verify_email_code', { email: target, code: code.trim() });
    const tok = data?.verify_token;
    if (!tok) throw new Error('验证码校验失败');
    setVerifyToken(tok);
    setVerifiedEmail(target);
    return tok;
  };

  const handleSubmit = async (e) => {
    e?.preventDefault?.();
    setError('');
    setInfo('');
    if (!targetValid) return setError('请输入正确的邮箱');
    if (sameAsCurrent) return setError('新邮箱与当前邮箱相同');
    if (!code.trim()) return setError('请填写邮箱验证码');

    setSubmitting(true);
    try {
      const tok = await ensureVerifyToken();
      await postJSON('/auth/bind_email', { email: target, verify_token: tok }, true);
      if (onSaved) await onSaved();
      onClose?.();
    } catch (err) {
      setError(err?.message || (isRebind ? '改绑失败' : '绑定失败'));
    } finally {
      setSubmitting(false);
    }
  };

  const title = useMemo(() => (isRebind ? '改绑邮箱' : '绑定邮箱'), [isRebind]);

  if (!open) return null;

  return (
    <div className="bind-email-overlay" role="presentation" onClick={onClose}>
      <div
        className="bind-email-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="bind-email-title"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="bind-email-header">
          <h2 id="bind-email-title" className="bind-email-title">{title}</h2>
          <button type="button" className="bind-email-close" onClick={onClose} aria-label="关闭">×</button>
        </div>

        <form className="bind-email-body" onSubmit={handleSubmit}>
          <div className="bind-email-current">
            当前邮箱：<code>{currentEmail || '未绑定'}</code>
          </div>

          <div className="bind-email-field">
            <label htmlFor="bind-email-input">{isRebind ? '新邮箱' : '邮箱'}</label>
            <input
              id="bind-email-input"
              type="email"
              autoComplete="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              disabled={submitting}
              required
            />
          </div>

          <div className="bind-email-field">
            <label htmlFor="bind-email-code">邮箱验证码</label>
            <div className="bind-email-code-row">
              <input
                id="bind-email-code"
                type="text"
                inputMode="numeric"
                pattern="\d*"
                maxLength={6}
                autoComplete="one-time-code"
                value={code}
                onChange={(e) => setCode(e.target.value.replace(/\D/g, ''))}
                disabled={submitting}
                required
              />
              <button
                type="button"
                className="bind-email-send-code"
                onClick={handleSendCode}
                disabled={sending || submitting || cooldown > 0 || !targetValid || sameAsCurrent}
              >
                {sending ? '发送中…' : cooldown > 0 ? `${cooldown}s 后重发` : '获取验证码'}
              </button>
            </div>
          </div>

          {error && <div className="bind-email-error" role="alert">{error}</div>}
          {!error && info && <div className="bind-email-info">{info}</div>}

          <div className="bind-email-footer">
            <button type="button" className="bind-email-btn bind-email-btn-cancel" onClick={onClose} disabled={submitting}>
              取消
            </button>
            <button type="submit" className="bind-email-btn bind-email-btn-save" disabled={submitting || !targetValid || !code.trim() || sameAsCurrent}>
              {submitting ? '提交中…' : '确定'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

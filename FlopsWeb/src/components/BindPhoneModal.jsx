import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { getConfig } from '../userSystem/config.js';
import { getAuthHeaders } from '../userSystem/app/utils.js';
import { obtainCaptcha, isCaptchaCanceled } from '../utils/captcha.js';
import { setCooldown as persistCooldown, remainingCooldown } from '../utils/cooldownStorage.js';
import './BindPhoneModal.css';

// 与后端 code_store.normalize_phone 一一对应：接受多种写法，统一收敛成 E.164。
// 前后端必须同规则，否则前端算出的冷却 key / 提交值与后端索引对不上。
const PHONE_JUNK_RE = /[\s\-()（）]/g;
const PHONE_CN_RE = /^1[3-9]\d{9}$/;

/** 返回 '+8613800138000'；非中国大陆手机号返回 ''（调用方据此判非法）。 */
function normalizePhone(raw) {
  if (!raw || typeof raw !== 'string') return '';
  let s = raw.replace(PHONE_JUNK_RE, '');
  if (s.startsWith('+86')) s = s.slice(3);
  else if (s.startsWith('0086')) s = s.slice(4);
  else if (s.length === 13 && s.startsWith('86')) s = s.slice(2);
  return PHONE_CN_RE.test(s) ? `+86${s}` : '';
}

/** E.164 → '+86 138 0013 8000'，仅用于展示，不改变存储/提交的值。 */
function displayPhone(e164) {
  if (!e164) return '';
  const m = /^\+86(\d{3})(\d{4})(\d{4})$/.exec(e164);
  return m ? `+86 ${m[1]} ${m[2]} ${m[3]}` : e164;
}

/**
 * 抛出的 Error 额外带 `status`（HTTP 状态码，网络层失败为 0）与 `detail`
 * （后端 detail 原文），让调用方能按场景给出可读提示，而不是只有一句
 * "发送失败"。后端已保证 detail 是可直接展示的中文 + 业务错误码。
 */
async function postJSON(path, body, withAuth = false) {
  const cfg = getConfig();
  const headers = { 'Content-Type': 'application/json' };
  if (withAuth) {
    const a = getAuthHeaders();
    if (a && a.Authorization) headers.Authorization = a.Authorization;
  }

  let res;
  try {
    res = await fetch(`${cfg.apiBase}${path}`, {
      method: 'POST',
      headers,
      body: JSON.stringify(body),
    });
  } catch {
    const netErr = new Error('网络连接失败，请检查网络后重试');
    netErr.status = 0;
    netErr.detail = '';
    throw netErr;
  }

  let data = null;
  try { data = await res.json(); } catch { /* 后端可能返回空体 */ }
  if (!res.ok) {
    const detail = String(data?.detail || data?.message || '').trim();
    const err = new Error(detail || `请求失败（HTTP ${res.status}）`);
    err.status = res.status;
    err.detail = detail;
    throw err;
  }
  return data;
}

/**
 * HTTP 错误 → 用户能看懂的一句话。
 * 后端各状态码的 detail 都已是可读中文（429 频控文案、502 "短信发送失败：套餐包余额
 * 不足（FailedOperation.InsufficientBalanceInSmsPackage）"），所以有 detail 就直接展示，
 * 这里只负责在 detail 缺失时兜底，以及把鉴权/网络这类无 detail 的场景说清楚。
 */
function describeError(err, fallback) {
  const status = err?.status;
  const detail = (err?.detail || '').trim();
  if (detail) return detail;
  switch (status) {
    case 0:   return err?.message || '网络连接失败，请检查网络后重试';
    case 400: return '请求参数有误，请检查后重试';
    case 401:
    case 403: return '登录状态已失效，请重新登录后再试';
    case 429: return '操作过于频繁，请稍后再试';
    case 502: return '短信发送失败，请稍后重试';
    case 503: return '短信服务暂未开启，请联系管理员';
    default:  return err?.message || fallback;
  }
}

/**
 * 手机号绑定 / 改绑弹窗。与 BindEmailModal 同构，三处差异源于短信是付费通道：
 *   1. 三个端点**全部要求登录态**（withAuth=true）；邮箱的 send 是匿名的
 *   2. 后端 captcha 未配置时直接 503 拒发，错误原样透出（不静默放行）
 *   3. 号码走 E.164 规范化后再提交，与后端 phone_index 的键保持一致
 */
export default function BindPhoneModal({ open, onClose, user, onSaved }) {
  const currentPhone = normalizePhone(user?.phone || '') || (user?.phone || '').trim();
  const isRebind = !!currentPhone;

  const [phone, setPhone] = useState('');
  const [code, setCode] = useState('');
  const [error, setError] = useState('');
  const [info, setInfo] = useState('');
  const [sending, setSending] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [cooldown, setCooldown] = useState(0);
  const [verifyToken, setVerifyToken] = useState('');
  const [verifiedPhone, setVerifiedPhone] = useState('');
  const cooldownTimer = useRef(null);

  const reset = useCallback(() => {
    setPhone('');
    setCode('');
    setError('');
    setInfo('');
    setVerifyToken('');
    setVerifiedPhone('');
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

  const target = normalizePhone(phone);
  const targetValid = !!target;

  // 已验过的号码被改动后立刻作废 token
  useEffect(() => {
    if (verifyToken && target !== verifiedPhone) {
      setVerifyToken('');
      setVerifiedPhone('');
    }
  }, [target, verifyToken, verifiedPhone]);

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

  // 打开 modal / 换号码 时根据 localStorage 恢复剩余冷却（scope 与邮箱分桶，互不干扰）
  useEffect(() => {
    if (!open) return;
    const left = remainingCooldown('bind_phone', target);
    if (left > 0) startCooldown(left);
    else {
      setCooldown(0);
      if (cooldownTimer.current) {
        clearInterval(cooldownTimer.current);
        cooldownTimer.current = null;
      }
    }
  }, [open, target]);

  const sameAsCurrent = isRebind && target && target === currentPhone;
  const showFormatHint = phone.trim().length > 0 && !targetValid;

  const handleSendCode = async () => {
    setError('');
    setInfo('');
    if (!targetValid) return setError('请输入正确的手机号（中国大陆 11 位）');
    if (sameAsCurrent) return setError('新手机号与当前手机号相同');
    setSending(true);
    try {
      let captchaCreds;
      try {
        captchaCreds = await obtainCaptcha();
      } catch (err) {
        if (isCaptchaCanceled(err)) return;
        throw err;
      }
      // 短信通道要求登录态（后端三个端点均 Depends(get_current_user_id)）
      const data = await postJSON('/auth/send_sms_code', {
        phone: target,
        captcha_ticket: captchaCreds.ticket,
        captcha_randstr: captchaCreds.randstr,
      }, true);
      const secs = data?.cooldown || 60;
      persistCooldown('bind_phone', target, secs);
      startCooldown(secs);
      setInfo('验证码短信已发送，请注意查收');
    } catch (err) {
      setError(describeError(err, '验证码发送失败'));
    } finally {
      setSending(false);
    }
  };

  const ensureVerifyToken = async () => {
    if (verifyToken && verifiedPhone === target) return verifyToken;
    const data = await postJSON('/auth/verify_sms_code', { phone: target, code: code.trim() }, true);
    const tok = data?.verify_token;
    if (!tok) throw new Error('验证码校验失败');
    setVerifyToken(tok);
    setVerifiedPhone(target);
    return tok;
  };

  const handleSubmit = async (e) => {
    e?.preventDefault?.();
    setError('');
    setInfo('');
    if (!targetValid) return setError('请输入正确的手机号（中国大陆 11 位）');
    if (sameAsCurrent) return setError('新手机号与当前手机号相同');
    if (!code.trim()) return setError('请填写短信验证码');

    setSubmitting(true);
    try {
      const tok = await ensureVerifyToken();
      await postJSON('/auth/bind_phone', { phone: target, verify_token: tok }, true);
      if (onSaved) await onSaved();
      onClose?.();
    } catch (err) {
      setError(describeError(err, isRebind ? '改绑失败' : '绑定失败'));
    } finally {
      setSubmitting(false);
    }
  };

  const title = useMemo(() => (isRebind ? '改绑手机号' : '绑定手机号'), [isRebind]);

  if (!open) return null;

  return (
    <div className="bind-phone-overlay" role="presentation" onClick={onClose}>
      <div
        className="bind-phone-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="bind-phone-title"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="bind-phone-header">
          <h2 id="bind-phone-title" className="bind-phone-title">{title}</h2>
          <button type="button" className="bind-phone-close" onClick={onClose} aria-label="关闭">×</button>
        </div>

        <form className="bind-phone-body" onSubmit={handleSubmit}>
          <div className="bind-phone-current">
            当前手机号：<code>{displayPhone(currentPhone) || '未绑定'}</code>
          </div>

          <div className="bind-phone-field">
            <label htmlFor="bind-phone-input">{isRebind ? '新手机号' : '手机号'}</label>
            <input
              id="bind-phone-input"
              type="tel"
              inputMode="tel"
              autoComplete="tel"
              maxLength={20}
              placeholder="13800138000"
              value={phone}
              onChange={(e) => setPhone(e.target.value.replace(/[^\d+\s-]/g, ''))}
              disabled={submitting}
              required
            />
            {showFormatHint && (
              <div className="bind-phone-hint">目前仅支持中国大陆 11 位手机号</div>
            )}
          </div>

          <div className="bind-phone-field">
            <label htmlFor="bind-phone-code">短信验证码</label>
            <div className="bind-phone-code-row">
              <input
                id="bind-phone-code"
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
                className="bind-phone-send-code"
                onClick={handleSendCode}
                disabled={sending || submitting || cooldown > 0 || !targetValid || sameAsCurrent}
              >
                {sending ? '发送中…' : cooldown > 0 ? `${cooldown}s 后重发` : '获取验证码'}
              </button>
            </div>
          </div>

          {error && <div className="bind-phone-error" role="alert">{error}</div>}
          {!error && info && <div className="bind-phone-info">{info}</div>}

          <div className="bind-phone-footer">
            <button type="button" className="bind-phone-btn bind-phone-btn-cancel" onClick={onClose} disabled={submitting}>
              取消
            </button>
            <button type="submit" className="bind-phone-btn bind-phone-btn-save" disabled={submitting || !targetValid || !code.trim() || sameAsCurrent}>
              {submitting ? '提交中…' : '确定'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

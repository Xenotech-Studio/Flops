import { useState, useCallback, useEffect } from 'react';
import { ChevronDown, Cloud, ExternalLink, Maximize2 } from 'lucide-react';
import { formatMessageTime, parseEncryptedSubagentDoneContent, parseWechatSender } from '../flops-chat-ui';
import { aesGcmDecrypt, base64ToBytes, getCachedKConv } from '../flops-chat-ui/crypto/index.js';

/** runtime_seconds → 紧凑文案（<60s 显示秒，否则分秒） */
export function formatTaskRuntime(sec) {
  const n = typeof sec === 'number' ? sec : Number(sec);
  if (!Number.isFinite(n) || n < 0) return null;
  if (n < 60) return `${Math.round(n)}s`;
  const m = Math.floor(n / 60);
  const s = Math.round(n % 60);
  return s ? `${m}m${s}s` : `${m}m`;
}

function CopyIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <rect x="9" y="9" width="13" height="13" rx="2" ry="2" />
      <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
    </svg>
  );
}
function CopiedCheckIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <polyline points="20 6 9 17 4 12" />
    </svg>
  );
}
function ReplayIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <polyline points="1 4 1 10 7 10" />
      <path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10" />
    </svg>
  );
}
/** 微信 logo（双气泡），品牌绿 #07C160——黑底气泡与浅底行都清晰。 */
function WechatIcon() {
  return (
    <svg width="15" height="15" viewBox="0 0 24 24" fill="#07C160" aria-hidden="true" style={{ flexShrink: 0 }}>
      <path d="M8.691 2.188C3.891 2.188 0 5.476 0 9.53c0 2.212 1.17 4.203 3.002 5.55a.59.59 0 0 1 .213.665l-.39 1.48c-.019.07-.048.141-.048.213 0 .163.13.295.29.295a.326.326 0 0 0 .167-.054l1.903-1.114a.864.864 0 0 1 .717-.098 10.16 10.16 0 0 0 2.837.403c.276 0 .543-.027.811-.05-.857-2.578.157-4.972 1.932-6.446 1.703-1.415 4.882-1.932 7.621-.403-.267-3.755-4.28-6.694-8.61-6.694zM5.785 5.991c.642 0 1.162.529 1.162 1.18a1.17 1.17 0 0 1-1.162 1.178A1.17 1.17 0 0 1 4.623 7.17c0-.651.52-1.18 1.162-1.18zm5.813 0c.642 0 1.162.529 1.162 1.18a1.17 1.17 0 0 1-1.162 1.178 1.17 1.17 0 0 1-1.162-1.178c0-.651.52-1.18 1.162-1.18zm5.34 2.867c-1.797-.052-3.746.512-5.28 1.786-1.72 1.428-2.687 3.72-1.78 6.22.942 2.453 3.666 4.229 6.884 4.229.826 0 1.622-.12 2.361-.336a.722.722 0 0 1 .598.082l1.584.926a.272.272 0 0 0 .14.047c.134 0 .24-.111.24-.247 0-.06-.023-.12-.038-.177l-.327-1.233a.582.582 0 0 1-.023-.156.49.49 0 0 1 .201-.398C23.024 18.48 24 16.82 24 14.98c0-3.21-2.931-5.837-6.656-6.088zM14.415 12.57c.535 0 .968.44.968.982a.976.976 0 0 1-.968.983.976.976 0 0 1-.969-.983c0-.542.434-.982.969-.982zm4.844 0c.535 0 .969.44.969.982a.976.976 0 0 1-.969.983.976.976 0 0 1-.968-.983c0-.542.433-.982.968-.982z" />
    </svg>
  );
}

/** 字节数 → 紧凑文案。后端那份 isMeta 正文里也有同款换算，这里是给卡片用的独立实现
 *  （前端拿到的是原始字节数，不该反过来去解析正文文本）。 */
export function formatTaskBytes(n) {
  const b = typeof n === 'number' ? n : Number(n);
  if (!Number.isFinite(b) || b <= 0) return null;
  const units = ['B', 'KB', 'MB', 'GB'];
  let v = b;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i += 1;
  }
  return i === 0 ? `${Math.round(v)} B` : `${v.toFixed(1)} ${units[i]}`;
}

/** subagent_kind → 人读标签。与服务端 subagent_start 的 agent_type 取值一一对应。 */
const SUBAGENT_KIND_LABEL = {
  flops: 'Flops 对话',
  grok: 'Grok X 研究',
  claude: 'Claude Code',
  cursor: 'Cursor',
  codex: 'Codex CLI',
  agy: 'Antigravity CLI',
};

function TaskEventField({ label, value, mono }) {
  if (value == null || value === '') return null;
  return (
    <div className="task-event-field">
      <span className="task-event-key">{label}</span>
      <span className={mono ? 'task-event-val task-event-val--mono' : 'task-event-val'}>
        {String(value)}
      </span>
    </div>
  );
}

const _HPKE_ALG = 'HPKE-X25519-HKDF-SHA256-AES256GCM';
const _HPKE_INFO = new TextEncoder().encode('flops:external-wait:completion-notification:v1');
const _HPKE_PREFIX = new TextEncoder().encode('HPKE-v1');
const _SUITE_KEM = new Uint8Array([0x4b, 0x45, 0x4d, 0x00, 0x20]);
const _SUITE_HPKE = new Uint8Array([0x48, 0x50, 0x4b, 0x45, 0x00, 0x20, 0x00, 0x01, 0x00, 0x02]);
const _X25519_PKCS8_PREFIX = new Uint8Array([
  0x30, 0x2e, 0x02, 0x01, 0x00, 0x30, 0x05, 0x06,
  0x03, 0x2b, 0x65, 0x6e, 0x04, 0x22, 0x04, 0x20,
]);

function _concatBytes(...parts) {
  const total = parts.reduce((sum, p) => sum + p.length, 0);
  const out = new Uint8Array(total);
  let off = 0;
  for (const p of parts) { out.set(p, off); off += p.length; }
  return out;
}

function _b64urlToBytes(value, minLen, maxLen) {
  if (typeof value !== 'string' || !value || value.includes('=')) return null;
  const std = value.replace(/-/g, '+').replace(/_/g, '/');
  const pad = '='.repeat((4 - (std.length % 4)) % 4);
  try {
    const raw = base64ToBytes(std + pad);
    if (raw.length < minLen || raw.length > maxLen) return null;
    return raw;
  } catch {
    return null;
  }
}

function _canonicalJsonBytes(obj) {
  const sortVal = v => Array.isArray(v) ? v.map(sortVal)
    : (v && typeof v === 'object' ? Object.fromEntries(Object.keys(v).sort().map(k => [k, sortVal(v[k])])) : v);
  return new TextEncoder().encode(JSON.stringify(sortVal(obj)));
}

async function _hmacSha256(keyBytes, dataBytes) {
  const subtle = globalThis.crypto?.subtle;
  const k = await subtle.importKey('raw', keyBytes, { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
  return new Uint8Array(await subtle.sign('HMAC', k, dataBytes));
}

async function _labeledExtract(suiteId, salt, label, ikm) {
  const effectiveSalt = salt.length ? salt : new Uint8Array(32);
  return _hmacSha256(effectiveSalt, _concatBytes(_HPKE_PREFIX, suiteId, new TextEncoder().encode(label), ikm));
}

async function _labeledExpand(suiteId, prk, label, info, len) {
  const lenBytes = new Uint8Array([(len >> 8) & 0xff, len & 0xff]);
  const labeledInfo = _concatBytes(lenBytes, _HPKE_PREFIX, suiteId, new TextEncoder().encode(label), info);
  let out = new Uint8Array(0);
  let t = new Uint8Array(0);
  for (let c = 1; out.length < len; c += 1) {
    t = await _hmacSha256(prk, _concatBytes(t, labeledInfo, new Uint8Array([c])));
    out = _concatBytes(out, t);
  }
  return out.subarray(0, len);
}

async function openSealedWaitNotification(ev, conversationId, userId, kConv) {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle || !kConv || !conversationId || !userId) return null;
  const sealed = ev?.notification_sealed;
  const keyCt = ev?.notification_key_ciphertext;
  const origin = ev?.origin;
  const waitId = ev?.wait_id;
  const requestId = ev?.notification_binding_id;
  const completionId = ev?.completion_id;
  const outcome = ev?.outcome || ev?.state;
  const resultRef = typeof ev?.result_ref === 'string' ? ev.result_ref : '';
  if (!sealed || typeof sealed !== 'object' || typeof keyCt !== 'string' || keyCt.length > 4096 ||
      ev.phase !== 'terminal' || ev.notification_conversation_id !== conversationId ||
      ev.notification_agent_id || sealed.v !== 1 || sealed.alg !== _HPKE_ALG ||
      typeof origin !== 'string' || !origin || typeof waitId !== 'string' || !waitId ||
      typeof requestId !== 'string' || !requestId || typeof completionId !== 'string' || !completionId ||
      typeof outcome !== 'string' || !outcome) {
    return null;
  }
  const pubRaw = _b64urlToBytes(sealed.pubkey, 32, 32);
  const encRaw = _b64urlToBytes(sealed.enc, 32, 32);
  const ctRaw = _b64urlToBytes(sealed.ciphertext, 17, 12000);
  if (!pubRaw || !encRaw || !ctRaw || !pubRaw.some(Boolean) || !encRaw.some(Boolean)) return null;
  try {
    const rawKeyCt = base64ToBytes(keyCt);
    if (rawKeyCt.length <= 28) return null;
    const scope = _canonicalJsonBytes([userId, conversationId, origin, requestId]);
    const wrapKey = await _hmacSha256(
      kConv, _concatBytes(new TextEncoder().encode('flops:external-wait:completion-key:v1\0'), scope),
    );
    const wrapAad = _canonicalJsonBytes([
      'flops:external-wait:completion-key:v1', userId, conversationId, origin, requestId, sealed.pubkey,
    ]);
    const aesWrapKey = await subtle.importKey('raw', wrapKey, { name: 'AES-GCM' }, false, ['decrypt']);
    const envPlain = new Uint8Array(await subtle.decrypt(
      { name: 'AES-GCM', iv: rawKeyCt.subarray(0, 12), additionalData: wrapAad },
      aesWrapKey, rawKeyCt.subarray(12),
    ));
    const env = JSON.parse(new TextDecoder().decode(envPlain));
    if (!env || env.v !== 1 || env.purpose !== 'external-wait-completion-key/v1' || env.alg !== _HPKE_ALG ||
        env.userId !== userId || env.conversationId !== conversationId || env.origin !== origin ||
        env.requestId !== requestId || env.pubkey !== sealed.pubkey) return null;
    const skRaw = _b64urlToBytes(env.sk, 32, 32);
    if (!skRaw) return null;
    const skKey = await subtle.importKey('pkcs8', _concatBytes(_X25519_PKCS8_PREFIX, skRaw), { name: 'X25519' }, false, ['deriveBits']);
    const encKey = await subtle.importKey('raw', encRaw, { name: 'X25519' }, false, []);
    const dh = new Uint8Array(await subtle.deriveBits({ name: 'X25519', public: encKey }, skKey, 256));
    if (dh.length !== 32 || !dh.some(Boolean)) return null;
    const eaePrk = await _labeledExtract(_SUITE_KEM, new Uint8Array(0), 'eae_prk', dh);
    const sharedSecret = await _labeledExpand(_SUITE_KEM, eaePrk, 'shared_secret', _concatBytes(encRaw, pubRaw), 32);
    const pskIdHash = await _labeledExtract(_SUITE_HPKE, new Uint8Array(0), 'psk_id_hash', new Uint8Array(0));
    const infoHash = await _labeledExtract(_SUITE_HPKE, new Uint8Array(0), 'info_hash', _HPKE_INFO);
    const ksContext = _concatBytes(new Uint8Array([0]), pskIdHash, infoHash);
    const secret = await _labeledExtract(_SUITE_HPKE, sharedSecret, 'secret', new Uint8Array(0));
    const hpkeKey = await _labeledExpand(_SUITE_HPKE, secret, 'key', ksContext, 32);
    const hpkeNonce = await _labeledExpand(_SUITE_HPKE, secret, 'base_nonce', ksContext, 12);
    const hpkeAad = _canonicalJsonBytes({
      v: 1, alg: _HPKE_ALG, wait_id: waitId, phase: 'terminal',
      origin, completion_id: completionId, outcome, result_ref: resultRef,
    });
    const aesHpkeKey = await subtle.importKey('raw', hpkeKey, { name: 'AES-GCM' }, false, ['decrypt']);
    const bodyPlain = new Uint8Array(await subtle.decrypt(
      { name: 'AES-GCM', iv: hpkeNonce, additionalData: hpkeAad }, aesHpkeKey, ctRaw,
    ));
    const body = JSON.parse(new TextDecoder().decode(bodyPlain));
    if (!body || body.v !== 1 || body.wait_id !== waitId || body.phase !== 'terminal' ||
        body.origin !== origin || body.completion_id !== completionId || body.outcome !== outcome ||
        body.result_ref !== resultRef || !body.notification || typeof body.notification !== 'object') return null;
    const { title, subtitle, url } = body.notification;
    const clean = (val, limit) => typeof val === 'string'
      ? [...val.replace(/[\p{Cc}\p{Cf}]/gu, '').trim()].slice(0, limit).join('') : '';
    return { title: clean(title, 120), subtitle: clean(subtitle, 240), url };
  } catch {
    return null;
  }
}

function openWaitNotification(ciphertext, conversationId, origin, phase, id, key) {
  if (!key || typeof ciphertext !== 'string' || ciphertext.length > 14_000) return null;
  try {
    const plain = aesGcmDecrypt(base64ToBytes(ciphertext), key);
    const envelope = JSON.parse(new TextDecoder().decode(plain));
    if (envelope.conversationId !== conversationId || envelope.origin !== origin ||
        envelope.phase !== phase || envelope.id !== id || !envelope.notification) return null;
    const { title, subtitle, url } = envelope.notification;
    const text = (value, limit) => typeof value === 'string'
      ? [...value.replace(/[\p{Cc}\p{Cf}]/gu, '').trim()].slice(0, limit).join('') : '';
    return { title: text(title, 120), subtitle: text(subtitle, 240), url };
  } catch (_) {
    return null;
  }
}

function externalWaitLink(raw, origin) {
  if (typeof raw !== 'string' || raw.length > 2048 || /[^\x21-\x7e]|\\/.test(raw)) return '';
  try {
    const url = new URL(raw);
    if (url.origin !== origin || url.username || url.password || !/^https?:\/\/[^/@]+(?:[/?#]|$)/i.test(raw)) return '';
    if (url.protocol !== 'https:' && !(url.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname))) return '';
    return url.href;
  } catch (_) {
    return '';
  }
}

/**
 * 执行端异步事件卡片（后台命令完成 / 浏览器下载 / 浏览器等待画面变化 …）。
 *
 * **标题、失败判定、展开字段三者都按 ev.kind 走**，不再假定"事件 = 后台命令退出"：
 * 那套假定在下载事件上会闹两个笑话——中间态 running 被判成失败染红，以及不论什么事件
 * 都叫「后台任务完成」、展开还全是 command/cwd/log 这些用不上的字段。
 * - variant='trigger'（agent 空闲被它唤醒、自成一轮）：排版对齐用户消息——右对齐、黑底气泡、
 *   同 max-width、顶部时间、底部小操作按钮（复制 / 重新处理）。
 * - variant='injection'（agent 工作期间穿插）：保持灰色全宽 inline 条。
 */
export default function TaskEventCard({
  taskEvent,
  conversationId,
  userId,
  conversationLocked = false,
  content,
  onReprocess,
  reprocessDisabled,
  variant = 'injection',
  onOpenSubagentView,
  onOpenConversation,
}) {
  const [open, setOpen] = useState(false);
  const [copied, setCopied] = useState(false);
  const [webSealedState, setWebSealedState] = useState(null);
  const ev = taskEvent || {};
  const status = String(ev.status || 'exited').trim();
  const exitCode = ev.exit_code;
  /** 事件种类。空 = 后台命令（历史唯一种类，旧执行端也不带这个字段）。 */
  const kind = String(ev.kind || '').trim();
  const isDownload = kind === 'browser_download';
  const isWait = kind === 'browser_wait';
  /** 子 agent 一轮跑完（异步档 track=notify）。三种执行体共用一张卡，靠 subagent_kind 分标签。 */
  const isSubagentDone = kind === 'subagent_done';
  /** 跨对话续接接管（superseded）：告知原发起对话控制权已交接，不冒充完成。 */
  const isSubagentHandoff = kind === 'subagent_handoff';
  /** 资源节点微信监听：来了新消息触发唤醒。不是"任务完成"，直接把消息内容显示出来。 */
  const isWechat = kind === 'wechat_message';
  // 外部网站等待（window.flops.waitForTask）：登记回执 / 终态回执。
  const isExternalWait = kind === 'external_wait';
  const coreProjection = isExternalWait && ev.core_projection && typeof ev.core_projection === 'object'
    ? ev.core_projection : null;
  const protectedRunStatus = isExternalWait && {
    needs_unlock: '解锁后可运行 Agent',
    authorization_failed: 'Agent 授权已失效，请重新授权',
    execution_failed: 'Agent 执行失败',
    stopped: 'Agent 已停止',
  }[coreProjection?.run_status || ev.protected_run_status];
  const hasSealedBackend = Boolean(
    isExternalWait && ev.notification_sealed && typeof ev.notification_sealed === 'object' &&
    typeof ev.notification_key_ciphertext === 'string' && ev.notification_key_ciphertext
  );
  const sealed = isExternalWait && !conversationLocked && conversationId &&
    ev.notification_conversation_id === conversationId && ev.notification_ciphertext;
  const coreNotification = (coreProjection?.state === 'opened' && !conversationLocked &&
    ev.protected_run_status !== 'notification_revoked' &&
    (!conversationId || !ev.notification_conversation_id || ev.notification_conversation_id === conversationId) &&
    coreProjection.notification && typeof coreProjection.notification === 'object')
    ? coreProjection.notification : null;
  const canWebOpenSealed = Boolean(
    hasSealedBackend && !coreNotification && !conversationLocked && conversationId && userId &&
    !ev.notification_agent_id && ev.protected_run_status !== 'notification_revoked' &&
    ev.notification_conversation_id === conversationId
  );
  const webSealedCacheKey = canWebOpenSealed
    ? `${conversationId}:${userId}:${ev.wait_id || ''}:${ev.notification_sealed?.enc || ''}`
    : '';
  useEffect(() => {
    let active = true;
    if (!canWebOpenSealed || !taskEvent) return undefined;
    const key = getCachedKConv(conversationId);
    if (!key) return undefined;
    void openSealedWaitNotification(taskEvent, conversationId, userId, key).then(opened => {
      if (active) setWebSealedState({ key: webSealedCacheKey, notification: opened });
    });
    return () => { active = false; };
  }, [canWebOpenSealed, webSealedCacheKey, taskEvent, conversationId, userId]);
  const webSealedNotification = canWebOpenSealed && webSealedState?.key === webSealedCacheKey
    ? webSealedState.notification : null;
  const decrypted = coreNotification || webSealedNotification || (sealed ? openWaitNotification(sealed, conversationId, ev.origin, ev.phase,
    ev.notification_binding_id, getCachedKConv(conversationId)) : null);
  const notification = (ev.notification_ciphertext || ev.notification_agent_ciphertext || hasSealedBackend) ? decrypted :
    isExternalWait && ev.notification && typeof ev.notification === 'object' ? ev.notification : null;
  const notificationTitle = typeof notification?.title === 'string' ? notification.title : '';
  const notificationSubtitle = typeof notification?.subtitle === 'string' ? notification.subtitle : '';
  const notificationLink = externalWaitLink(notification?.url, ev.origin);
  const xwState = String(ev.state || '').trim();
  const xwTitle = String(ev.phase || '') === 'registered'
    ? '网站任务等待已登记'
    : `网站任务${{ succeeded: '成功', failed: '失败', cancelled: '已被站点取消', revoked: '等待已撤销',
      expired: '等待中断', timed_out: '等待超时' }[xwState] || '等待结束'}`;
  const phase = String(ev.phase || '').trim();

  // 微信消息字段（events.py te 载荷）：会话名 / 发信人 / 正文 / 摘要 / 正文状态 / 时间。
  const wxSession = String(ev.session_name || '').trim();
  // sender 原始串混了 [N] 序号前缀 + [You were mentioned] 标记 → 清洗成纯名字（被@徽章已下线，仅取名字）。
  const { name: wxSender } = parseWechatSender(ev.sender);
  const wxText = String(ev.text || '').trim();
  const wxPreview = String(ev.preview || '').trim();
  const wxBodyState = String(ev.body_state || '').trim();
  const wxObservedAt = String(ev.observed_at || '').trim();
  // 图片消息：节点自动上传到 COS 的原图（events.py te.image / te.image_state）。ready/cached 且有 url 时
  // 直接在卡里贴缩略图（同一张 URL 也已作为 image_url 视觉块喂给了 LLM）。
  const wxImage = ev.image && typeof ev.image === 'object' ? ev.image : null;
  const wxImageUrl =
    wxImage && typeof wxImage.url === 'string' && ['ready', 'cached'].includes(String(ev.image_state || '').trim())
      ? wxImage.url.trim()
      : '';
  // 正文优先，读不到就退回会话列表摘要；正文暂缺时明确提示。
  const wxBody =
    wxBodyState === 'ready' && wxText
      ? wxText
      : wxPreview || (wxBodyState === 'deferred' ? '(正文暂缺，节点没抢到微信窗口)' : '');

  /** **只有明确的失败信号才算失败**，其余（含进行中、未知）一律中性。
   *
   *  从前是「不是 completed / exited 就算失败」——那是照"进程已退出"写的判据，它的世界里
   *  只有终态。浏览器下载带进来一个 running 中间态，于是「下载已开始」被整条染成红色，
   *  用户看到"一个失败一个成功"。反过来写之后，将来再加事件种类也不会被误伤。 */
  // 子 agent 完成/交接事件字段（三种执行体同构：flops=云端对话，claude/cursor=执行端 CLI）
  const saKind = String(ev.subagent_kind || '').trim().toLowerCase();
  const isAgyReceiptUnknown =
    isSubagentDone &&
    saKind === 'agy' &&
    (status.toLowerCase() === 'unknown' || ev.execution_status === 'unknown' || ev.result_state === 'receipt_unknown');

  const failed =
    !isWechat && // 微信消息不是"任务"，永远中性（否则默认 status='exited' 会误判/染色）
    !isSubagentHandoff &&
    !isAgyReceiptUnknown &&
    (['interrupted', 'cancelled', 'canceled', 'failed', 'error'].includes(status.toLowerCase()) ||
      (typeof exitCode === 'number' && exitCode !== 0) ||
      // CLI 型子 agent 完成事件带 agent_ok（false = 没跑成，含被超时/打断掐掉）
      (isSubagentDone && ev.agent_ok === false));

  const dlFilename = typeof ev.download_filename === 'string' ? ev.download_filename.trim() : '';
  const dlSavePath = typeof ev.download_save_path === 'string' ? ev.download_save_path.trim() : '';
  const dlUrl = typeof ev.download_url === 'string' ? ev.download_url.trim() : '';
  const dlTotal = formatTaskBytes(ev.download_total_bytes);
  const dlReceived = formatTaskBytes(ev.download_received_bytes);

  const waitChanged = !!ev.wait_changed;
  const waitReason = typeof ev.wait_reason === 'string' ? ev.wait_reason.trim() : '';
  const waitUrl = typeof ev.wait_url === 'string' ? ev.wait_url.trim() : '';
  const waitTitle = typeof ev.wait_title === 'string' ? ev.wait_title.trim() : '';
  const waitWindowId = typeof ev.wait_window_id === 'string' ? ev.wait_window_id.trim() : '';
  const waitElapsed = formatTaskRuntime(ev.wait_elapsed_seconds);
  const waitTimeout = formatTaskRuntime(ev.wait_timeout_seconds);

  const saLabel = SUBAGENT_KIND_LABEL[saKind] || '子 agent';
  const saCloud = saKind === 'flops' || saKind === 'grok';
  const saSession = String(ev.session_id || ev.child_conversation_id || '').trim();
  // 结论摘要：flops 走 summary（末条 assistant），CLI 走 result_text（stream-json 文本块拼接）
  // 加密对话（encrypted_content_only）：敏感字段仅存于已解密的 content 中，由此解析展示。
  const rawContent = typeof content === 'string' ? content.trim() : '';
  const encryptedSaParsed =
    isSubagentDone && ev.encrypted_content_only
      ? parseEncryptedSubagentDoneContent(rawContent, { locked: conversationLocked })
      : null;
  const saConclusion =
    String(ev.summary || ev.result_text || '').trim() ||
    (encryptedSaParsed?.conclusion || '');
  const saSubject =
    String(ev.title || ev.prompt_preview || ev.description || '').trim() ||
    (encryptedSaParsed?.title || '');
  const saErrorText =
    (ev.terminal_error && typeof ev.terminal_error === 'object'
      ? String(ev.terminal_error.message || ev.terminal_error.code || '').trim()
      : typeof ev.terminal_error === 'string'
        ? ev.terminal_error.trim()
        : '') ||
    (encryptedSaParsed?.errorText || '');
  const saEncryptedFallback =
    encryptedSaParsed && !saConclusion
      ? (encryptedSaParsed.fallbackBody || encryptedSaParsed.lockedNotice || '')
      : '';

  // 标题不再写死。下载事件分三态，等待事件分三态，其余保持原文案。
  //
  // 等待的三态直接对应执行端写的 status：completed（页面真变了）/ timed_out（这段时间内没动静）
  // / error（watcher 自己抛了）。**超时刻意不算失败**——工具本身就把"没等到"定义成一个正常
  // 结果（换个条件继续等即可），所以它既不进上面的 failed 判据，标题也不用"未完成"的说法。
  const title = isDownload
    ? phase === 'started'
      ? '浏览器下载已开始'
      : failed
        ? '浏览器下载未完成'
        : '浏览器下载完成'
    : isWait
      ? waitChanged
        ? '浏览器页面已变化'
        : failed
          ? '浏览器等待出错'
          : '浏览器等待超时'
      : isWechat
        ? wxSender || wxSession || '微信消息'
        : isSubagentHandoff
          ? `子 agent 已由其他对话续接 · ${saLabel}`
          : isSubagentDone
            ? isAgyReceiptUnknown
              ? `子 agent 回执未知 · ${saLabel}`
              : `子 agent ${failed ? '未完成' : '完成'} · ${saLabel}`
            : isExternalWait
            ? (notificationTitle || xwTitle)
            : '后台任务完成';

  // 中间那行「desc」槽位：后台命令用它显示 description，下载事件显示文件名，等待事件显示
  // 页面标题（拿不到就退回 URL）——那是这类事件里最该一眼看到的东西。
  const desc = isDownload
    ? dlFilename
    : isWait
      ? waitTitle || waitUrl
      : isWechat
        ? wxBody.replace(/\s+/g, ' ')
        : isSubagentHandoff
          ? '后续结果将发往新对话'
          : isSubagentDone
            ? saSubject
            : isExternalWait
            ? (notificationSubtitle || String(ev.origin || '') + (ev.title ? ' · ' + String(ev.title) : ''))
          : typeof ev.description === 'string'
            ? ev.description.trim()
            : '';
  const runtime = formatTaskRuntime(ev.runtime_seconds);
  const tail = typeof ev.log_tail === 'string' ? ev.log_tail.trim() : '';
  // 右侧摘要：下载看字节数、等待看耗时（exit_code / runtime 对它们都没有意义），其余保持原样。
  const summary = isDownload
    ? phase === 'started'
      ? dlTotal || '正在下载'
      : dlReceived && dlTotal
        ? `${dlReceived} / ${dlTotal}`
        : dlReceived || dlTotal || status
    : isWait
      ? [waitElapsed ? `等了 ${waitElapsed}` : null, waitTimeout ? `上限 ${waitTimeout}` : null]
          .filter(Boolean)
          .join(' · ') || status
      : isWechat
        ? '' // 折叠头不显示群名/会话名（只在展开详情的字段组里给），保留发信人名+正文
        : (isSubagentDone || isSubagentHandoff)
          ? [saSession ? `会话 ${saSession.slice(0, 8)}` : '', runtime].filter(Boolean).join(' · ')
          : [exitCode != null ? `${status} (exit_code=${exitCode})` : status, runtime]
              .filter(Boolean)
              .join(' · ');
  const logVal = ev.log_path
    ? `${ev.log_path}${typeof ev.log_size_bytes === 'number' ? ` (${ev.log_size_bytes} bytes)` : ''}`
    : '';

  const copyText =
    typeof content === 'string' && content.trim()
      ? content
      : `${title} ${desc} ${summary}`.trim();
  const handleCopy = useCallback(async () => {
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        await navigator.clipboard.writeText(copyText);
      } else {
        const ta = document.createElement('textarea');
        ta.value = copyText;
        ta.style.position = 'fixed';
        ta.style.left = '-9999px';
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        document.body.removeChild(ta);
      }
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      /* ignore */
    }
  }, [copyText]);

  // 子 agent 完成通知的两个入口按钮先算好，供 head 决定箭头位置。
  // 「查看对话」：完成事件带 session_id + agent_type，够打开同一个弹窗
  // （flops 加密 child 的结论不随事件明文带出，点开弹窗由父对话解密补足查看体验）。
  const canOpenView =
    (isSubagentDone || isSubagentHandoff) && saSession && SUBAGENT_KIND_LABEL[saKind] && typeof onOpenSubagentView === 'function';
  const viewBtn = canOpenView ? (
    <button
      type="button"
      className="task-event-viewbtn"
      title="查看对话"
      aria-label="查看对话"
      onClick={(e) => {
        e.stopPropagation();
        onOpenSubagentView({
          agentType: saKind,
          sessionId: saSession,
          title: saLabel,
          ...(saCloud ? {} : { deviceId: ev.device_id, cwd: ev.agent_cwd || ev.cwd }),
        });
      }}
    >
      <Maximize2 size={13} strokeWidth={2} aria-hidden="true" />
    </button>
  ) : null;
  // 「打开原对话」：仅 flops（claude/cursor 会话不是 Flops 对话，无处可跳）+ 有 session_id。
  const canOpenConv =
    isSubagentDone && saSession && saKind === 'flops' && typeof onOpenConversation === 'function';
  const openBtn = canOpenConv ? (
    <button
      type="button"
      className="task-event-viewbtn"
      title="打开原对话"
      aria-label="打开原对话"
      onClick={(e) => {
        e.stopPropagation();
        onOpenConversation(saSession);
      }}
    >
      <ExternalLink size={13} strokeWidth={2} aria-hidden="true" />
    </button>
  ) : null;
  const hasHeadButtons = Boolean(viewBtn || openBtn);
  // 无按钮：箭头留在 head 内（原字符样式，不动）。
  const headCaret = (
    <span
      className={open ? 'task-event-caret task-event-caret--open' : 'task-event-caret'}
      aria-hidden="true"
    >
      ⌄
    </span>
  );
  // 有按钮：箭头做成独立图标按钮，与查看/打开同款（.task-event-viewbtn：灰色/白色、hover 浅底、
  // 24px 命中区），ChevronDown 展开旋转 180°（.is-open + CSS transition）。
  const caretBtn = (
    <button
      type="button"
      className={`task-event-viewbtn task-event-caretbtn${open ? ' is-open' : ''}`}
      onClick={(e) => {
        e.stopPropagation();
        setOpen((v) => !v);
      }}
      title={open ? '收起' : '展开'}
      aria-label={open ? '收起' : '展开'}
      aria-expanded={open}
    >
      <ChevronDown size={14} strokeWidth={2} aria-hidden="true" />
    </button>
  );

  const primaryStatus = protectedRunStatus || (!(isSubagentDone || isSubagentHandoff) ? summary : '');
  const secondaryStatus = primaryStatus === summary ? '' : summary;
  const cloudLabel = isSubagentDone && saCloud ? '云端 Agent' : '';
  const headLabel = [title, cloudLabel, desc, secondaryStatus, primaryStatus].filter(Boolean).join(' · ');

  const head = (
    <button
      type="button"
      className={variant === 'trigger' ? 'task-event-head task-event-head--trigger' : 'task-event-head'}
      onClick={() => setOpen((v) => !v)}
      aria-expanded={open}
      title={headLabel}
      aria-label={headLabel}
    >
      {isWechat ? (
        <span className="task-event-wxicon" aria-hidden="true">
          <WechatIcon />
        </span>
      ) : (
        <span className="task-event-dot" aria-hidden="true" />
      )}
      <span className="task-event-text">
        <span className="task-event-main">
          <span className="task-event-title">{title}</span>
          {(cloudLabel || desc || secondaryStatus) && (
            <span className="task-event-preview">
              {cloudLabel && <span className="tool-card-cloud-agent task-event-cloud"><Cloud size={12} aria-hidden="true" />{cloudLabel}</span>}
              {desc && <span className="task-event-desc">{desc}</span>}
              {secondaryStatus && <span className="task-event-status">{secondaryStatus}</span>}
            </span>
          )}
        </span>
        {primaryStatus && <span className="task-event-status task-event-status--primary" role={protectedRunStatus ? 'status' : undefined}>{primaryStatus}</span>}
      </span>
      {hasHeadButtons ? null : headCaret}
    </button>
  );

  // 有入口按钮时：head(标题…摘要, flex:1) + 紧凑按钮组（打开原对话 / 查看对话 / 箭头，箭头最右）；
  // 否则头部原样。按钮组用 .task-event-actions 收拢（小间距），与 head 之间由 headrow 的 gap 拉开。
  const headBlock = hasHeadButtons ? (
    <div className="task-event-headrow">
      {head}
      <span className="task-event-actions">
        {openBtn}
        {viewBtn}
        {caretBtn}
      </span>
    </div>
  ) : (
    head
  );

  // 展开区按事件种类换字段组：exec 的 command/cwd/log 对下载毫无意义，而下载真正要给人看的
  // 是「文件叫什么、多大、存到哪、从哪来」——尤其**保存路径**，那是用户点开这张卡的首要目的。
  const bodyFields = isDownload ? (
    <>
      <TaskEventField label="文件" value={dlFilename} mono />
      <TaskEventField
        label={phase === 'started' ? '大小' : '已接收'}
        value={
          phase === 'started'
            ? dlTotal
            : dlReceived && dlTotal
              ? `${dlReceived} / ${dlTotal}`
              : dlReceived || dlTotal
        }
      />
      <TaskEventField label={phase === 'started' ? '将保存到' : '保存在'} value={dlSavePath} mono />
      <TaskEventField label="来源" value={dlUrl} mono />
      <TaskEventField label="device_id" value={ev.device_id} mono />
      <TaskEventField label="ended_at" value={ev.ended_at} />
    </>
  ) : isWait ? (
    // 等待事件真正要给人看的是「等的哪个页面、等到了没、凭什么算等到了」。
    // 触发条件只在真的变了时才有值（超时那一路没有 reason），空的自然被 TaskEventField 吃掉。
    <>
      <TaskEventField label="页面" value={waitTitle} />
      <TaskEventField label="URL" value={waitUrl} mono />
      <TaskEventField label="触发条件" value={waitReason} mono />
      <TaskEventField label="window_id" value={waitWindowId} mono />
      <TaskEventField
        label="等待"
        value={
          waitElapsed && waitTimeout
            ? `${waitElapsed} / 上限 ${waitTimeout}`
            : waitElapsed || waitTimeout
        }
      />
      <TaskEventField label="wait_id" value={ev.task_id} mono />
      <TaskEventField label="device_id" value={ev.device_id} mono />
      <TaskEventField label="ended_at" value={ev.ended_at} />
    </>
  ) : isWechat ? (
    <>
      <TaskEventField label="会话" value={wxSession} />
      <TaskEventField label="发信人" value={wxSender} />
      <TaskEventField label="时间" value={wxObservedAt} />
    </>
  ) : isSubagentHandoff ? (
    <>
      <TaskEventField label="子 agent" value={saLabel} />
      <TaskEventField label="session_id" value={saSession} mono />
      <TaskEventField label="task_id" value={ev.task_id} mono />
      {!saCloud ? <TaskEventField label="device_id" value={ev.device_id} mono /> : null}
      <TaskEventField label="状态" value="已由其他对话续接，后续结果将发往新对话" />
      <TaskEventField label="交接时间" value={ev.observed_at || ev.ended_at} />
    </>
  ) : isSubagentDone ? (
    <>
      <TaskEventField label="子 agent" value={saLabel} />
      <TaskEventField label="session_id" value={saSession} mono />
      <TaskEventField label="task_id" value={ev.task_id} mono />
      <TaskEventField label="模型" value={ev.model} mono />
      {!saCloud ? <TaskEventField label="cwd" value={ev.agent_cwd || ev.cwd} mono /> : null}
      <TaskEventField label="log" value={logVal} mono />
      {!saCloud ? <TaskEventField label="device_id" value={ev.device_id} mono /> : null}
      <TaskEventField label="后台工具" value={ev.background_tools_pending ? '回合结束时仍有后台工具在执行' : ''} />
      <TaskEventField label="错误" value={saErrorText} />
      <TaskEventField label="完成时间" value={ev.observed_at || ev.ended_at} />
    </>
  ) : (
    <>
      <TaskEventField label="task_id" value={ev.task_id} mono />
      <TaskEventField label="command" value={ev.command} mono />
      <TaskEventField label="cwd" value={ev.cwd} mono />
      <TaskEventField label="log" value={logVal} mono />
      <TaskEventField label="device_id" value={ev.device_id} mono />
      <TaskEventField label="ended_at" value={ev.ended_at} />
    </>
  );

  const hint = isDownload
    ? failed
      ? '下载没有正常结束。可以重新触发一次，或改用命令行下载。'
      : '文件已经在执行端本机，可直接用 local_read_file 处理它。'
    : isWait
      ? waitChanged
        ? '页面已经变化（多半是扫码/确认之类的操作做完了），agent 会接着往下做，不用再答一遍。'
        : '这段时间内页面没有变化——可能还没来得及操作，也可能变化不满足给定条件（不少站点扫码成功并不换 URL）。'
      : isWechat
        ? '这条来自你挂的微信监听器。要回复用 resource_node_wechat_send；不再监听用 resource_node_wechat_unwatch。'
        : isSubagentHandoff
          ? '本事件仅表示该子会话已由其他对话续接，不代表任务已完成；后续结果将发往新对话。'
          : isSubagentDone
            ? `看完整过程用 subagent_get_session(agent_type="${saKind || '…'}", session_id="${saSession || '…'}")；要它接着做用 subagent_continue。`
            : '完整输出用 local_read_file 读 log 路径（支持 offset/limit 分页）。';

  /** 兜底：将来出现我们还没写字段组的新 kind 时，直接把正文原样显示出来，
   *  免得卡片展开是一片空白（正文本来就是给人读的）。已知的几类不走这条。 */
  const unknownKind = !!kind && !isDownload && !isWait && !isSubagentDone && !isSubagentHandoff && !isWechat;

  const body = open ? (
    <div className={variant === 'trigger' ? 'task-event-body task-event-body--trigger' : 'task-event-body'}>
      {unknownKind && rawContent ? (
        <pre className="task-event-tail">{rawContent}</pre>
      ) : (
        <>
          {bodyFields}
          {notificationLink && (
            <button type="button" onClick={() => window.open(notificationLink, '_blank', 'noopener,noreferrer')}>
              打开站点结果页
            </button>
          )}
          {isWechat && (wxText || wxPreview) ? (
            <div className="task-event-tailwrap">
              <span className="task-event-key">{wxBodyState === 'ready' && wxText ? '正文' : '会话摘要'}</span>
              <div className="task-event-conclusion">{wxText || wxPreview}</div>
            </div>
          ) : null}
          {isWechat && wxImageUrl ? (
            <div className="task-event-tailwrap">
              <span className="task-event-key">图片</span>
              <a href={wxImageUrl} target="_blank" rel="noreferrer">
                <img className="task-event-wechat-image" src={wxImageUrl} alt="微信图片" loading="lazy" />
              </a>
            </div>
          ) : null}
          {isSubagentDone && saConclusion ? (
            <div className="task-event-tailwrap">
              <span className="task-event-key">它的结论</span>
              <div className="task-event-conclusion">{saConclusion}</div>
            </div>
          ) : null}
          {isSubagentDone && !saConclusion && saEncryptedFallback ? (
            <div className="task-event-tailwrap">
              <span className="task-event-key">完成详情</span>
              <div className="task-event-conclusion">{saEncryptedFallback}</div>
            </div>
          ) : null}
          {/* 子 agent 的 log 尾部是原始 stream-json，有结论时没必要再摆一遍；没结论
              （多半是没跑成）才放出来当诊断线索。 */}
          {tail && !(isSubagentDone && saConclusion) ? (
            <div className="task-event-tailwrap">
              <span className="task-event-key">
                输出片段（log 尾部）{ev.log_tail_truncated ? ' · 已截断' : ''}
              </span>
              <pre className="task-event-tail">{tail}</pre>
            </div>
          ) : null}
          <div className="task-event-hint">{hint}</div>
        </>
      )}
    </div>
  ) : null;

  // 触发：对齐用户消息排版（右对齐 / 黑底 / 同 max-width / 顶部时间 / 底部小操作按钮）
  if (variant === 'trigger') {
    const timeStr = ev.ended_at ? formatMessageTime(ev.ended_at) : '';
    return (
      <div className="user-bubble-wrap task-event-trigger-wrap">
        {timeStr ? <div className="user-message-time">{timeStr}</div> : null}
        <div
          className={
            failed
              ? 'bubble user-bubble task-event-trigger-bubble task-event-trigger-bubble--failed'
              : 'bubble user-bubble task-event-trigger-bubble'
          }
        >
          {headBlock}
          {notification && <div className="task-event-hint">Flops · {xwTitle} · 来源 {ev.origin}</div>}
          {body}
        </div>
        <div className="user-bubble-toolbar" aria-label="后台任务操作">
          <button
            type="button"
            className="markdown-copy-btn"
            onClick={() => void handleCopy()}
            title={copied ? '已复制' : '复制'}
            aria-label={copied ? '已复制' : '复制后台任务详情'}
          >
            {copied ? <CopiedCheckIcon /> : <CopyIcon />}
          </button>
          {typeof onReprocess === 'function' ? (
            <button
              type="button"
              className="markdown-copy-btn"
              onClick={onReprocess}
              disabled={!!reprocessDisabled}
              title="重新处理"
              aria-label="重新处理该后台事件"
            >
              <ReplayIcon />
            </button>
          ) : null}
        </div>
      </div>
    );
  }

  // 穿插：保持灰色全宽 inline
  return (
    <div className={failed ? 'task-event-row task-event-row--failed' : 'task-event-row'}>
      {headBlock}
      {notification && <div className="task-event-hint">Flops · {xwTitle} · 来源 {ev.origin}</div>}
      {body}
    </div>
  );
}

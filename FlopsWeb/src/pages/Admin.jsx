import { useState, useEffect, useLayoutEffect, useRef, useCallback, useMemo } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import {
  Check,
  Search,
  X,
  Trash2,
  Download,
  FileText,
  Copy,
  ChevronDown,
  ChevronRight,
  Ban,
  RotateCcw,
  FileCode2,
} from 'lucide-react';
import { useAuthContext, EditProfileModal } from '../userSystem/app/index.js';
import AccountMenu from '../components/AccountMenu';
import ServerHotReloadAction from '../components/ServerHotReloadAction.jsx';
import ModelCapabilityIcons from '../components/ModelCapabilityIcons.jsx';
import { marketIdOf } from '../utils/models.js';
import AdminLlmAnalytics from '../components/AdminLlmAnalytics.jsx';
import AdminMobileDisclosure from '../components/AdminMobileDisclosure.jsx';
import AdminContextWindowQuery from '../components/AdminContextWindowQuery.jsx';
import ContextWindow from '../components/ContextWindow.jsx';
import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import { formatUserDateTime, parseUserInstantEpoch } from '../utils/userTime.js';
import { ADMIN_USER_IDS } from '../constants.js';
import {
  ADMIN_SERVER_HEALTH_ENDPOINT,
  ADMIN_SERVER_HEALTH_POLL_MS,
  deriveServerHealthView,
  startVisiblePolling,
} from './adminServerHealthModel.js';
import './Admin.css';

const API_BASE = '/api';
const VISION_TEST_HELP = '通过统一 Flops LLM 客户端测试。能力按市场 ID 共享，ChatGPT OAuth 使用当前管理员已连接的订阅账号。每行「测试」并行运行各分项，右键能力图标可单独测试；图标深色=后端记录具备，浅色=未具备或未测。下方工具条可勾选「模拟主对话」「保存 llm_logs」；测试图链接与裁判、任务全文在「展开」里查看。';
const DEFAULT_COLUMN_WIDTH = 150;
// 这几个 tab 走"骨架行 + 慢加载提示"路径，不再被全局 loading 整页替换成"加载中..."（白屏）
const ADMIN_SKELETON_TABS = ['users', 'conversations', 'messages', 'contextCompress'];
/**
 * 文档式面板：内容是纵向堆叠的卡片而不是"表格 + 固定分页"。这些 tab 由 .admin-content 整体纵向滚动
 * （滚动条贴主区域最右侧），面板本身限宽居中；表格类 tab 仍在各自容器内滚动。
 */
const ADMIN_DOCUMENT_SCROLL_TABS = ['server', 'flopsHub', 'llmAnalytics'];
const ADMIN_SLOW_LOAD_HINT_MS = 3000;

/** Linux/macOS 终端一行安装（tar.gz/tgz variant）：与 GET /api/cli/install?version=&variant= 配套。 */
function buildCliBashPinnedInstallCommand(apiBase, version, variant) {
  const b = String(apiBase || '').trim().replace(/\/$/, '');
  if (!b || version == null || variant == null) return '';
  const q = new URLSearchParams({ version: String(version), variant: String(variant) });
  return `curl -fsSL '${b}/api/cli/install?${q.toString()}' | bash`;
}

/**
 * Windows PowerShell 一行安装（windows-x64 zip）：URL 内 & 必须靠 PS 内层 '...' 单引号保住。
 * Out-String 把 irm 的输出合并成单个字符串再交给 iex，避免其在某些调用路径下返回
 * 逐行字符串数组，导致 iex 逐元素执行把 try/catch 等多行结构拆散而报错。
 */
function buildCliPwshPinnedInstallCommand(apiBase, version, variant) {
  const b = String(apiBase || '').trim().replace(/\/$/, '');
  if (!b || version == null || variant == null) return '';
  const q = new URLSearchParams({ version: String(version), variant: String(variant) });
  return `powershell -c "irm '${b}/api/cli/install?${q.toString()}' | Out-String | iex"`;
}

/** .zip 等：仅复制下载 URL 的 curl 示例（备用直链） */
function buildCliDownloadCurlCommand(apiBase, filename) {
  const b = String(apiBase || '').trim().replace(/\/$/, '');
  const fn = String(filename || '').trim();
  if (!b || !fn) return '';
  const enc = encodeURIComponent(fn);
  const safeName = fn.replace(/\\/g, '\\\\').replace(/"/g, '\\"');
  return `curl -fSL '${b}/api/cli/download/${enc}' -o "${safeName}"`;
}

/** Resource Node CLI：与 GET /api/resource-node-cli/install?version=&variant= 配套 */
function buildRnCliPinnedInstallCommand(apiBase, version, variant) {
  const b = String(apiBase || '').trim().replace(/\/$/, '');
  if (!b || version == null || variant == null) return '';
  const q = new URLSearchParams({ version: String(version), variant: String(variant) });
  return `curl -fsSL '${b}/api/resource-node-cli/install?${q.toString()}' | bash`;
}

function buildRnCliDownloadCurlCommand(apiBase, filename) {
  const b = String(apiBase || '').trim().replace(/\/$/, '');
  const fn = String(filename || '').trim();
  if (!b || !fn) return '';
  const enc = encodeURIComponent(fn);
  const safeName = fn.replace(/\\/g, '\\\\').replace(/"/g, '\\"');
  return `curl -fSL '${b}/api/resource-node-cli/download/${enc}' -o "${safeName}"`;
}

/** 消息列表摘要：content 可能是 string、多段数组或单段 { type, text }（与 UserMessageContent 一致） */
function adminMessageContentToPlainString(content) {
  if (content == null) return '';
  if (typeof content === 'string') return content;
  if (typeof content === 'number' || typeof content === 'boolean') return String(content);
  if (Array.isArray(content)) {
    const parts = [];
    for (const p of content) {
      if (p && typeof p === 'object' && p.type === 'text' && typeof p.text === 'string') {
        parts.push(p.text);
      } else if (p && typeof p === 'object' && p.type === 'image_url') {
        parts.push('[图片]');
      } else if (p && typeof p === 'object' && p.type === 'flops_attachment') {
        parts.push(`[附件:${(p.filename && String(p.filename)) || 'file'}]`);
      } else {
        try {
          parts.push(typeof p === 'string' ? p : JSON.stringify(p));
        } catch {
          parts.push(String(p));
        }
      }
    }
    return parts.join(' ').trim();
  }
  if (typeof content === 'object' && content.type === 'text' && typeof content.text === 'string') {
    return content.text;
  }
  try {
    return JSON.stringify(content);
  } catch {
    return String(content);
  }
}

/** 把竖向滚轮 deltaY 转成横向 scrollLeft，让窄列里的单行内容用滚轮就能横向滚动。 */
function useHorizontalWheelScroll() {
  const ref = useRef(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    const onWheel = (e) => {
      // 只有当存在横向可滚动距离时才接管，避免锁死整个页面的纵向滚动
      if (el.scrollWidth <= el.clientWidth) return;
      const dy = e.deltaY;
      const dx = e.deltaX;
      // 已经是横向手势就保持原行为；纯纵向滚轮才转成横向
      if (Math.abs(dx) > Math.abs(dy)) return;
      e.preventDefault();
      el.scrollLeft += dy;
    };
    el.addEventListener('wheel', onWheel, { passive: false });
    return () => el.removeEventListener('wheel', onWheel);
  }, []);
  return ref;
}

// 能力图标（BrainHollow / BrainSpark / VisionCapabilityIcon）已抽到
// components/ModelCapabilityIcons.jsx，被 Admin / 聊天 ModelPicker / Allowlist 编辑共用。

/** 单分项右键浮层菜单。同时只渲染一个；点击空白 / Esc / 触发后自关闭。 */
function VisionCapContextMenu({ state, onClose, onConfirm }) {
  useEffect(() => {
    if (!state?.open) return undefined;
    const onDocMouseDown = (e) => {
      if (e.target && e.target.closest && e.target.closest('.admin-vision-cap-context-menu')) return;
      onClose();
    };
    const onKey = (e) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('mousedown', onDocMouseDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDocMouseDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [state?.open, onClose]);
  if (!state?.open) return null;
  const style = { left: `${state.x}px`, top: `${state.y}px` };
  return (
    <div className="admin-vision-cap-context-menu" style={style} role="menu">
      <button
        type="button"
        className="admin-vision-cap-context-menu-item"
        onClick={() => {
          onConfirm();
          onClose();
        }}
      >
        单独测试：{state.label}
      </button>
    </div>
  );
}

/** 用于摘要行配色：合格绿、失败/错误红、其余灰 */
/** 该分支是否「跑通了」——后端返回 persisted=false 即代表调用失败 / 上游空回包，不应作为能力评判。 */
function visionTestOutcomeIsSkipped(st) {
  if (!st || st.status !== 'done') return false;
  const d = st.data || {};
  for (const k of [
    'model_basic_text',
    'model_image_understanding',
    'model_text_reading',
    'model_thinking',
    'model_thinking_adaptive',
    'model_thinking_disabled',
  ]) {
    const sub = d[k];
    if (sub && sub.persisted === false && sub.skip_reason) return true;
  }
  return false;
}

function visionTestOutcomeSummaryTone(st) {
  if (!st) return 'muted';
  if (st.status === 'loading') return 'loading';
  // 跑没跑通的失败用 muted，不要红色 fail（避免误读为「模型不行」）
  if (st.status === 'error') return 'muted';
  const d = st.data || {};
  // 评委异常优先于 skipped/ok=false：被测模型已成功返回，不能误标为被测调用失败
  if (d.judge_error) return 'fail';
  if (visionTestOutcomeIsSkipped(st)) return 'muted';
  if (d.ok === false) return 'fail';
  if (d.pass === true) return 'pass';
  if (d.pass === false) return 'fail';
  return 'muted';
}

function visionTestSummaryToneClass(tone) {
  if (tone === 'pass') return 'admin-vision-test-sum-pass';
  if (tone === 'fail') return 'admin-vision-test-sum-fail';
  return 'admin-vision-test-sum-muted';
}

function VisionTestOutcomeSummaryColored({ st }) {
  const tone = visionTestOutcomeSummaryTone(st);
  const cls = visionTestSummaryToneClass(tone);
  const detail = visionTestOutcomeDetail(st);
  return (
    <span className={cls} title={detail || undefined}>
      {visionTestOutcomeSummaryLine(st)}
    </span>
  );
}

/** "思考：X · 自适应：Y" 两段；每段独立配色，但两段同属于一个 tab。 */
function VisionThinkingBothSummary({ st, ordinary, separateThinking = false }) {
  const { thk, thkA } = visionTestThinkingBothSummaryLines(st, ordinary, separateThinking);
  const toneOf = (text) => {
    if (text === '合格') return 'admin-vision-test-sum-pass';
    if (text === '未通过' || text === '评委异常') return 'admin-vision-test-sum-fail';
    return 'admin-vision-test-sum-muted';
  };
  return (
    <>
      <span className="admin-vision-test-sum-label">思考：</span>
      <span className={toneOf(thk)}>{thk}</span>
      <span className="admin-vision-test-sum-sep"> · </span>
      <span className="admin-vision-test-sum-label">自适应：</span>
      <span className={toneOf(thkA)}>{thkA}</span>
    </>
  );
}

/** 折叠摘要的一行短文案：只显示结论，不带长报错；详情见 title 与展开块。 */
function visionTestOutcomeSummaryLine(st) {
  if (!st) return '—';
  if (st.status === 'loading') return '运行中…';
  // HTTP 报错 / 上游空回包：调用本身没跑通，不是能力问题
  if (st.status === 'error') return '调用失败';
  const d = st.data || {};
  if (d.unsupported) return '不支持（跳过）';
  if (d.judge_error) return '评委异常';
  if (visionTestOutcomeIsSkipped(st)) return '调用失败';
  if (d.ok === false) return '调用失败';
  if (d.pass === true) return '合格';
  if (d.pass === false) return '未通过';
  return '未评分';
}

/** 折叠摘要 hover 时显示的完整详情，例如长报错或评委说明。 */
function visionTestOutcomeDetail(st) {
  if (!st) return '';
  if (st.status === 'loading') return '';
  if (st.status === 'error') return String(st.message || '请求失败');
  const d = st.data || {};
  if (d.judge_error) return String(d.judge_error);
  if (d.ok === false) return String(d.error || '未知错误');
  if (d.unsupported) return String(d.reason || '模型未声明支持此模式，已跳过测试');
  if (d.judge?.reason) return String(d.judge.reason);
  return '';
}

function visionTestFormatThinking(thinking) {
  if (thinking == null || thinking === '') return '';
  if (typeof thinking === 'string') return thinking;
  try {
    return JSON.stringify(thinking, null, 2);
  } catch {
    return String(thinking);
  }
}

/** 展开后完整结果（读图 / 字读共用）：未展开时仅外层 summary 一行；展开后含评委结论与完整模型回复等 */
function VisionTestOutcomeExpanded({ st }) {
  if (!st || st.status === 'loading') return null;
  if (st.status === 'error') {
    return (
      <span className="admin-vision-test-fail admin-vision-test-fail--emph" title={st.message}>
        错误：{st.message}
      </span>
    );
  }
  if (st.data?.ok === false && !st.data?.judge_error) {
    return (
      <span className="admin-vision-test-fail admin-vision-test-fail--emph" title={st.data?.error}>
        失败：{st.data?.error || '未知'}
      </span>
    );
  }
  const d = st.data || {};
  const replyRaw = d.subject_reply;
  const replyText =
    replyRaw == null || replyRaw === '' ? '' : String(replyRaw).trim() || String(replyRaw);
  const thinkingText = visionTestFormatThinking(d.thinking);
  const subcalls = Array.isArray(d.adaptive_subcalls) ? d.adaptive_subcalls : null;
  const thinkingKwargsText = formatThinkingKwargsPreview(d.thinking_kwargs);
  // 测试项名和「合格 / 不合格」由 tab 按钮的文本 + 颜色已经表达，这里不再重复。
  // 评委 reason（未通过时为什么没过）依然有用，单独一行。
  const judgeReason = d.unsupported
    ? String(d.reason || '模型未声明支持此模式，已跳过测试')
    : d.judge?.reason && d.pass !== true ? String(d.judge.reason) : '';
  return (
    <div className="admin-vision-test-result-block">
      {judgeReason ? (
        <div className="admin-vision-test-reason admin-vision-test-reason-row">{judgeReason}</div>
      ) : null}
      {d.reasoning_evidence?.sources?.length > 0 ? (
        <div className="admin-vision-test-reason admin-vision-test-reason-row">
          思考证据：摘要 {d.reasoning_evidence.reasoning_summary_chars || 0} 字符 · 上游加密推理 {d.reasoning_evidence.encrypted_content_chars || 0} 字符（仅记录长度；摘要不是隐藏推理全文）
        </div>
      ) : null}
      {d.judge_error ? (
        <div className="admin-vision-test-fail admin-vision-test-fail--emph" title={d.judge_error}>
          评委异常{d.judge_model_logical ? `（${d.judge_model_logical}）` : ''}：{d.judge_error}
        </div>
      ) : null}
      {d.simulate_full_agent_context ? (
        <div className="admin-vision-test-badge" title="本次请求含主对话式 system + tools">
          主对话模拟（tools={String(d.tools_in_request ?? '—')}）
        </div>
      ) : null}
      {thinkingKwargsText ? (
        <div
          className="admin-vision-test-oneline"
          title={`思考参数：${thinkingKwargsText}`}
        >
          思考参数：{thinkingKwargsText}
        </div>
      ) : null}
      {!subcalls && d.user_prompt ? (
        <div
          className="admin-vision-test-oneline"
          title={`提问：${d.user_prompt}`}
        >
          提问：{d.user_prompt}
        </div>
      ) : null}
      {subcalls ? (
        <div className="admin-vision-test-subcalls">
          {subcalls.map((sc, i) => (
            <VisionTestAdaptiveSubcall
              key={sc.vision_test_run_id || i}
              subcall={sc}
            />
          ))}
        </div>
      ) : (
        <>
          {replyText ? (
            <div className="admin-vision-test-reply-section">
              <div className="admin-vision-test-reply-section-title">被测模型回复（全文）</div>
              <pre className="admin-vision-test-reply-pre admin-vision-test-reply-pre--main">{replyText}</pre>
            </div>
          ) : (
            <div className="admin-vision-test-muted admin-vision-test-reply-missing">（无 subject_reply）</div>
          )}
          {thinkingText ? (
            <details className="admin-vision-test-details admin-vision-test-thinking-details">
              <summary>
                {d.reasoning_kind === 'summary' ? '可见思考摘要（非隐藏推理全文）' : '思考过程 / reasoning'}（{thinkingText.length} 字{formatThinkingSecondsSuffix(d.thinking_seconds)}）
              </summary>
              <pre className="admin-vision-test-reply-pre admin-vision-test-reply-pre--thinking">{thinkingText}</pre>
            </details>
          ) : null}
        </>
      )}
    </div>
  );
}

/** "· 12.34 秒"；秒数缺失或 ≤ 0 时返回空串，summary 只保留字数。 */
function formatThinkingSecondsSuffix(seconds) {
  const n = Number(seconds);
  if (!Number.isFinite(n) || n <= 0) return '';
  // < 10 秒保留两位小数，否则一位（避免长尾数字挤占）
  const formatted = n < 10 ? n.toFixed(2) : n.toFixed(1);
  return ` · ${formatted} 秒`;
}

/** 把 thinking_kwargs（如 {extra_body:{reasoning:{enabled:true}}}）压成一行 JSON 显示。 */
function formatThinkingKwargsPreview(kw) {
  if (!kw || typeof kw !== 'object') return '';
  try {
    const s = JSON.stringify(kw);
    return s === '{}' ? '（空 — 此模型不下发思考参数）' : s;
  } catch {
    return String(kw);
  }
}

/** 自适应思考的子调用卡片：易题 / 难题 各一张，独立 run_id + reply + thinking */
function VisionTestAdaptiveSubcall({ subcall }) {
  const reply = String(subcall.reply || '').trim();
  const thinking = visionTestFormatThinking(subcall.thinking);
  const thinkingLen = (subcall.thinking || '').length;
  return (
    <div className="admin-vision-test-subcall">
      <div className="admin-vision-test-subcall-h">
        <span className="admin-vision-test-subcall-label">{subcall.label}</span>
        <span className="admin-vision-test-muted admin-vision-test-subcall-prompt" title={subcall.prompt}>
          {subcall.prompt}
        </span>
      </div>
      {reply ? (
        <div className="admin-vision-test-reply-section">
          <div className="admin-vision-test-reply-section-title">被测模型回复</div>
          <pre className="admin-vision-test-reply-pre admin-vision-test-reply-pre--main">{reply}</pre>
        </div>
      ) : (
        <div className="admin-vision-test-muted admin-vision-test-reply-missing">（无回复）</div>
      )}
      {thinking ? (
        <details className="admin-vision-test-details admin-vision-test-thinking-details">
          <summary>
            思考过程 / reasoning（{thinkingLen} 字{formatThinkingSecondsSuffix(subcall.thinking_seconds)}）
          </summary>
          <pre className="admin-vision-test-reply-pre admin-vision-test-reply-pre--thinking">{thinking}</pre>
        </details>
      ) : (
        <div className="admin-vision-test-muted admin-vision-test-reply-missing">（无 reasoning）</div>
      )}
    </div>
  );
}

/** 测试按钮 hover：列出各分项的最后测试时间，未测过的标注「未测」 */
function visionTestModelLastTestedTitle(row, timeZone) {
  if (!row) return '';
  const branches = [
    ['基本', row.basic_text_updated_at],
    ['读图', row.image_understanding_updated_at],
    ['字读', row.text_reading_updated_at],
    ['思考', row.thinking_updated_at],
    ['自适应思考', row.thinking_adaptive_updated_at],
    ['不思考', row.thinking_disabled_updated_at],
  ];
  const fmt = (iso) => {
    if (!iso) return '未测';
    return formatUserDateTime(iso, timeZone, {
      year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
    }) || iso;
  };
  const lines = branches.map(([label, iso]) => `${label}：${fmt(iso)}`);
  const anyTested = branches.some(([, iso]) => !!iso);
  return anyTested
    ? `各分项最后测试时间：\n${lines.join('\n')}`
    : '该模型尚未跑过任何能力测试，点击触发';
}

function visionTestModelCombinedTitle(st, separateThinking = false) {
  if (!st || st.status !== 'done') return '';
  const basic = visionTestOutcomeSummaryLine(st.basic ?? null);
  const img = visionTestOutcomeSummaryLine(st.image ?? null);
  const txt = visionTestOutcomeSummaryLine(st.text ?? null);
  const { thk, thkA } = visionTestThinkingBothSummaryLines(st.thinkingBoth ?? null, st.thinking, separateThinking);
  const thkD = visionTestOutcomeSummaryLine(st.thinkingDisabled ?? null);
  return `基本：${basic}\n读图：${img}\n字读：${txt}\n思考：${thk}\n自适应：${thkA}\n不思考：${thkD}\n\n展开查看各分项完整回复、评委说明与 run_id 等`;
}

/** 从合并状态里抽出两条独立的摘要文本（思考 / 自适应），与单分项 summary 风格一致。 */
function visionTestThinkingBothSummaryLines(st, ordinary, separateThinking = false) {
  if (separateThinking) return {
    thk: ordinary ? visionTestOutcomeSummaryLine(ordinary) : '未测',
    thkA: st?.status === 'error' || st?.status === 'loading'
      ? visionTestOutcomeSummaryLine(st) : '不支持（跳过）',
  };
  if (!st) return { thk: '—', thkA: '—' };
  if (st.status === 'loading') return { thk: '运行中…', thkA: '运行中…' };
  if (st.status === 'error') return { thk: '调用失败', thkA: '调用失败' };
  if (st.data?.unsupported) return { thk: '未测', thkA: '不支持（跳过）' };
  const d = st.data || {};
  if (!d.judge_error && !d.judge_thinking?.judge_error) {
    if (visionTestOutcomeIsSkipped(st)) return { thk: '调用失败', thkA: '调用失败' };
    if (d.ok === false) return { thk: '调用失败', thkA: '调用失败' };
  }
  const toLine = (passVal, judgeErr) => {
    if (passVal === true) return '合格';
    if (passVal === false) return '未通过';
    if (judgeErr) return '评委异常';
    return '未评分';
  };
  return {
    thk: toLine(d.pass_thinking, d.judge_thinking?.judge_error),
    thkA: toLine(d.pass, d.judge_error),
  };
}

const VISION_TEST_BRANCH_DEFS = [
  { key: 'basic', label: '基本' },
  { key: 'image', label: '读图' },
  { key: 'text', label: '字读' },
  // 普通渠道保留双题合并；SIWC 使用独立普通思考和不支持的自适应分项。
  { key: 'thinkingBoth', label: '思考 / 自适应' },
  { key: 'thinkingDisabled', label: '不思考' },
];

const LABEL_BY_KIND = {
  basic_text: '基本',
  image_understanding: '读图',
  text_reading: '字读',
  thinking: '思考',
  thinking_adaptive: '思考 / 自适应',
  thinking_disabled: '不思考',
};

/** test_kind → 写入 visionRowState 的 branch key（单分项重测时定向更新用）。 */
const BRANCH_BY_KIND = {
  basic_text: 'basic',
  image_understanding: 'image',
  text_reading: 'text',
  thinking: 'thinking',
  thinking_adaptive: 'thinkingBoth',
  thinking_disabled: 'thinkingDisabled',
};

/** visionRowState 持久化：写到 localStorage，刷新页面后还能看到上次的测试详情。
 *  key 带 v1 版本号；字段不兼容时直接 bump 版本号丢弃旧数据即可。 */
const VISION_ROW_STATE_LS_KEY = 'flops_admin_vision_row_state_v1';
const VISION_ROW_BRANCH_KEYS = ['basic', 'image', 'text', 'thinking', 'thinkingBoth', 'thinkingDisabled'];

function loadVisionRowStateFromStorage() {
  if (typeof window === 'undefined' || !window.localStorage) return {};
  try {
    const raw = window.localStorage.getItem(VISION_ROW_STATE_LS_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return {};
    // 丢掉瞬态的 loading（刷新后不应该卡在"运行中"），error 保留供用户回看。
    const out = {};
    for (const [mid, row] of Object.entries(parsed)) {
      if (!row || typeof row !== 'object' || row.status === 'loading') continue;
      const cleaned = { ...row };
      for (const k of VISION_ROW_BRANCH_KEYS) {
        if (cleaned[k] && cleaned[k].status === 'loading') delete cleaned[k];
      }
      out[mid] = cleaned;
    }
    return out;
  } catch {
    return {};
  }
}

function persistVisionRowStateToStorage(state) {
  if (typeof window === 'undefined' || !window.localStorage) return;
  try {
    const sanitized = {};
    for (const [mid, row] of Object.entries(state || {})) {
      if (!row || typeof row !== 'object' || row.status === 'loading') continue;
      const cleaned = { ...row };
      for (const k of VISION_ROW_BRANCH_KEYS) {
        if (cleaned[k] && cleaned[k].status === 'loading') delete cleaned[k];
      }
      sanitized[mid] = cleaned;
    }
    window.localStorage.setItem(VISION_ROW_STATE_LS_KEY, JSON.stringify(sanitized));
  } catch (err) {
    // 配额超限 / 序列化异常：不影响测试本身，记一行就好
    // eslint-disable-next-line no-console
    console.warn('persist visionRowState failed', err);
  }
}

/** thinkingBoth 分支专用 tone：两个能力中"任一 fail = fail；两个 pass = pass；其余 muted"。 */
function visionTestThinkingBothTone(st) {
  if (!st) return 'muted';
  if (st.status === 'loading') return 'loading';
  if (st.status === 'error') return 'muted';
  if (visionTestOutcomeIsSkipped(st)) return 'muted';
  if (st.data?.ok === false) return 'fail';
  const d = st.data || {};
  const t = d.pass_thinking;
  const a = d.pass;
  if (t === false || a === false) return 'fail';
  if (t === true && a === true) return 'pass';
  return 'muted';
}

/** 展开后的分项详情：Tab 切换查看每个测试 */
function VisionTestModelBranchTabs({ st, separateThinking = false }) {
  const defs = VISION_TEST_BRANCH_DEFS.flatMap((def) =>
    separateThinking && def.key === 'thinkingBoth'
      ? [{ key: 'thinking', label: '思考' }, { key: 'thinkingBoth', label: '自适应' }] : [def]);
  const branches = defs.map((def) => {
    let sub = st?.[def.key] ?? null;
    if (separateThinking && def.key === 'thinkingBoth' && sub?.status !== 'error' && sub?.status !== 'loading') {
      sub = { status: 'done', data: { unsupported: true, pass: null,
        reason: '目录未声明 adaptive 档位，不支持（跳过）；普通思考单独验证。' } };
    }
    const tone =
      def.key === 'thinkingBoth' && !separateThinking
        ? visionTestThinkingBothTone(sub)
        : visionTestOutcomeSummaryTone(sub);
    return { ...def, sub, tone };
  });
  const firstFail = branches.find((b) => b.tone === 'fail');
  const defaultKey = firstFail?.key ?? branches[0].key;
  const [activeKey, setActiveKey] = useState(defaultKey);
  // 同一行展开多次（不同模型）时，st 变更要把默认 tab 落到当前模型的第一个 fail
  useEffect(() => {
    setActiveKey(defaultKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [st]);
  const active = branches.find((b) => b.key === activeKey) ?? branches[0];
  const tabnavRef = useHorizontalWheelScroll();
  return (
    <div className="admin-vision-test-branch-tabs">
      <div className="admin-vision-test-branch-tabnav" role="tablist" ref={tabnavRef}>
        {branches.map((b) => {
          const isActive = b.key === active.key;
          const summary = visionTestOutcomeSummaryLine(b.sub);
          return (
            <button
              key={b.key}
              type="button"
              role="tab"
              aria-selected={isActive}
              className={`admin-vision-test-branch-tab admin-vision-test-branch-tab--${b.tone}${isActive ? ' is-active' : ''}`}
              onClick={() => setActiveKey(b.key)}
              title={`${b.label}：${summary}`}
            >
              <span className={`admin-vision-test-branch-tab-dot admin-vision-test-branch-tab-dot--${b.tone}`} />
              <span className="admin-vision-test-branch-tab-label">{b.label}</span>
            </button>
          );
        })}
      </div>
      <div className="admin-vision-test-branch-tabpane" role="tabpanel">
        {active.key === 'thinkingBoth' && !separateThinking ? (
          <VisionTestThinkingBothExpanded st={active.sub} />
        ) : (
          <VisionTestOutcomeExpanded st={active.sub} />
        )}
      </div>
    </div>
  );
}

/** 思考 / 自适应思考的合并展开：上方一条"思考"判定 + 一条"自适应"判定，下方是共享的双题 subcalls。 */
function VisionTestThinkingBothExpanded({ st }) {
  if (!st || st.status === 'loading') {
    return (
      <div className="admin-vision-test-muted admin-vision-test-result-one-line">运行中…</div>
    );
  }
  if (st.status === 'error') {
    return (
      <span className="admin-vision-test-fail admin-vision-test-fail--emph" title={st.message}>
        错误：{st.message}
      </span>
    );
  }
  if (st.data?.ok === false && !st.data?.judge_error) {
    return (
      <span className="admin-vision-test-fail admin-vision-test-fail--emph" title={st.data?.error}>
        失败：{st.data?.error || '未知'}
      </span>
    );
  }
  const d = st.data || {};
  if (d.unsupported) {
    return <div className="admin-vision-test-muted admin-vision-test-result-block">已跳过：{d.reason || '模型未声明支持此模式'}</div>;
  }
  const subcalls = Array.isArray(d.adaptive_subcalls) ? d.adaptive_subcalls : null;
  const thinkingKwargsText = formatThinkingKwargsPreview(d.thinking_kwargs);
  return (
    <div className="admin-vision-test-result-block">
      <VisionThinkingDualVerdict
        label="思考"
        pass={d.pass_thinking}
        reason={d.judge_thinking?.reason}
        judgeError={d.judge_thinking?.judge_error}
      />
      <VisionThinkingDualVerdict
        label="自适应"
        pass={d.pass}
        reason={d.judge?.reason}
        judgeError={d.judge_error || d.judge?.judge_error}
      />
      {d.simulate_full_agent_context ? (
        <div className="admin-vision-test-badge" title="本次请求含主对话式 system + tools">
          主对话模拟（tools={String(d.tools_in_request ?? '—')}）
        </div>
      ) : null}
      {thinkingKwargsText ? (
        <div
          className="admin-vision-test-oneline"
          title={`思考参数：${thinkingKwargsText}`}
        >
          思考参数：{thinkingKwargsText}
        </div>
      ) : null}
      {subcalls ? (
        <div className="admin-vision-test-subcalls">
          {subcalls.map((sc, i) => (
            <VisionTestAdaptiveSubcall
              key={sc.vision_test_run_id || i}
              subcall={sc}
            />
          ))}
        </div>
      ) : (
        <div className="admin-vision-test-muted admin-vision-test-reply-missing">
          （此次测试未返回 subcalls 数据，可能是单分项调用前的旧结果）
        </div>
      )}
    </div>
  );
}

function VisionThinkingDualVerdict({ label, pass, reason, judgeError }) {
  let tone = 'admin-vision-test-sum-muted';
  let text = '未评分';
  if (pass === true) {
    tone = 'admin-vision-test-sum-pass';
    text = '合格';
  } else if (pass === false) {
    tone = 'admin-vision-test-sum-fail';
    text = '未通过';
  } else if (judgeError) {
    tone = 'admin-vision-test-sum-fail';
    text = '评委异常';
  }
  return (
    <div className="admin-vision-test-dual-verdict">
      <span className="admin-vision-test-sum-label">{label}：</span>
      <span className={tone}>{text}</span>
      {reason ? (
        <span className="admin-vision-test-reason" title={reason}>
          {' '}
          · {reason}
        </span>
      ) : null}
    </div>
  );
}

/** 每个模型一行：折叠为合并摘要；展开内分块展示详情 */
function AdminVisionTestModelOutcome({ st, separateThinking = false }) {
  const summaryTextRef = useHorizontalWheelScroll();
  if (!st) {
    return <span className="admin-vision-test-muted admin-vision-test-result-one-line">—</span>;
  }
  if (st.status === 'loading') {
    return (
      <span
        className="admin-vision-test-muted admin-vision-test-result-one-line"
        title="基本 / 读图 / 字读 / 思考 / 自适应思考 / 不思考 并行测试中…"
      >
        并行测试中…
      </span>
    );
  }
  if (st.status === 'error') {
    const msg = st.message || '';
    return (
      <span
        className="admin-vision-test-fail admin-vision-test-fail--emph admin-vision-test-result-one-line"
        title={msg}
      >
        {String(msg).length > 96 ? `${String(msg).slice(0, 94)}…` : msg}
      </span>
    );
  }
  if (st.status === 'done') {
    return (
      <details className="admin-vision-test-result-details">
        <summary
          className="admin-vision-test-result-summary"
          title={visionTestModelCombinedTitle(st, separateThinking)}
        >
          <span className="admin-vision-test-result-summary-text" ref={summaryTextRef}>
            <span className="admin-vision-test-sum-label">基本：</span>
            <VisionTestOutcomeSummaryColored st={st.basic} />
            <span className="admin-vision-test-sum-sep"> · </span>
            <span className="admin-vision-test-sum-label">读图：</span>
            <VisionTestOutcomeSummaryColored st={st.image} />
            <span className="admin-vision-test-sum-sep"> · </span>
            <span className="admin-vision-test-sum-label">字读：</span>
            <VisionTestOutcomeSummaryColored st={st.text} />
            <span className="admin-vision-test-sum-sep"> · </span>
            <VisionThinkingBothSummary st={st.thinkingBoth} ordinary={st.thinking} separateThinking={separateThinking} />
            <span className="admin-vision-test-sum-sep"> · </span>
            <span className="admin-vision-test-sum-label">不思考：</span>
            <VisionTestOutcomeSummaryColored st={st.thinkingDisabled} />
          </span>
          <span className="admin-vision-test-result-summary-hint">展开</span>
        </summary>
        <div className="admin-vision-test-result-expanded">
          <VisionTestModelBranchTabs st={st} separateThinking={separateThinking} />
        </div>
      </details>
    );
  }
  return <span className="admin-vision-test-muted admin-vision-test-result-one-line">—</span>;
}

function mergeVisionCatalogCapabilityRow(row, data) {
  if (!row || !data) return row;
  const mi = data.model_image_understanding;
  const mt = data.model_text_reading;
  // 同一次 thinking_adaptive 测试会同时持久化 thinking 与 thinking_adaptive 两个能力
  const mth = data.model_thinking;
  const mta = data.model_thinking_adaptive;
  const mtd = data.model_thinking_disabled;
  const mb = data.model_basic_text;
  if (
    !(
      mi?.persisted ||
      mt?.persisted ||
      mth?.persisted ||
      mta?.persisted ||
      mtd?.persisted ||
      mb?.persisted
    )
  )
    return row;
  const next = { ...row };
  if (mi?.persisted) {
    next.supports_image_understanding = !!mi.supports_image_understanding;
    next.image_understanding_updated_at = mi.updated_at ?? null;
    next.image_understanding_last_run_id = mi.last_vision_test_run_id ?? null;
  }
  if (mt?.persisted) {
    next.supports_text_reading = !!mt.supports_text_reading;
    next.text_reading_updated_at = mt.updated_at ?? null;
    next.text_reading_last_run_id = mt.last_vision_test_run_id ?? null;
  }
  if (mth?.persisted) {
    next.supports_thinking = !!mth.supports_thinking;
    next.thinking_updated_at = mth.updated_at ?? null;
    next.thinking_last_run_id = mth.last_vision_test_run_id ?? null;
    next.thinking_evidence = mth.evidence ?? null;
  }
  if (mta?.persisted) {
    next.supports_thinking_adaptive = !!mta.supports_thinking_adaptive;
    next.thinking_adaptive_updated_at = mta.updated_at ?? null;
    next.thinking_adaptive_last_run_id = mta.last_vision_test_run_id ?? null;
    // thinking 一项从顶层扁平字段读（同一次测试推断的）
    if (typeof data.supports_thinking === 'boolean') {
      next.supports_thinking = data.supports_thinking;
      next.thinking_updated_at = data.thinking_updated_at ?? mta.updated_at ?? null;
      next.thinking_last_run_id = data.thinking_last_run_id ?? mta.last_vision_test_run_id ?? null;
    }
  }
  if (mtd?.persisted) {
    next.supports_thinking_disabled = !!mtd.supports_thinking_disabled;
    next.thinking_disabled_updated_at = mtd.updated_at ?? null;
    next.thinking_disabled_last_run_id = mtd.last_vision_test_run_id ?? null;
  }
  if (mb?.persisted) {
    next.supports_basic_text = !!mb.supports_basic_text;
    next.basic_text_updated_at = mb.updated_at ?? null;
    next.basic_text_last_run_id = mb.last_vision_test_run_id ?? null;
  }
  return next;
}

/** 用户 / 对话 / 消息表第一列复选框固定宽度，不参与列宽拖拽与持久化 */
const CHECKBOX_COLUMN_WIDTH = 52;
/** 上下文压缩表列宽（无列宽拖拽） */
const CONTEXT_COMPRESS_COL_WIDTHS = [200, 120, 200, 72, 72, 220, 100, 160, 100];

function getContextCompressCellStyle(index) {
  const w = CONTEXT_COMPRESS_COL_WIDTHS[index] ?? DEFAULT_COLUMN_WIDTH;
  return { width: `${w}px`, minWidth: `${w}px` };
}

function parsePositiveInt(raw, fallback) {
  const n = parseInt(String(raw ?? ''), 10);
  if (!Number.isFinite(n) || n < 1) return fallback;
  return n;
}

function artifactEntryLines(entryOrObject) {
  if (!entryOrObject || typeof entryOrObject !== 'object') return [];
  const c = entryOrObject.changes;
  if (!Array.isArray(c)) return [];
  return c.map((x) => String(x ?? '').trim()).filter(Boolean);
}

/** artifact_changelog：整库数组（新）或单对象（旧），按该发行版本取说明条目 */
function artifactChangelogLinesForRelease(artifact, releaseVersion) {
  if (artifact == null) return [];
  if (Array.isArray(artifact)) {
    const ver = String(releaseVersion ?? '').trim();
    const entry = artifact.find((e) => e && String(e.version) === ver);
    return artifactEntryLines(entry);
  }
  return artifactEntryLines(artifact);
}

/** core_changelog 为 python_core/changelog.json 风格的数组，按随包 Core 版本取 changes */
function coreChangelogLinesForBundled(coreChangelog, bundledVersion) {
  const blocks = Array.isArray(coreChangelog) ? coreChangelog : [];
  const bcv = bundledVersion != null ? String(bundledVersion).trim() : '';
  if (bcv) {
    const hit = blocks.find((c) => c && String(c.version) === bcv);
    const ch = hit?.changes;
    return Array.isArray(ch) ? ch.map((x) => String(x ?? '').trim()).filter(Boolean) : [];
  }
  if (blocks.length === 1 && Array.isArray(blocks[0]?.changes)) {
    return blocks[0].changes.map((x) => String(x ?? '').trim()).filter(Boolean);
  }
  return [];
}

function desktopRowBuildChangelogMeta(row) {
  const win = row.win32;
  const darArm = row.darwinArm64;
  const darX64 = row.darwinX64;
  const winArt = artifactChangelogLinesForRelease(win?.artifact_changelog, row.version);
  const darArmArt = artifactChangelogLinesForRelease(darArm?.artifact_changelog, row.version);
  const darX64Art = artifactChangelogLinesForRelease(darX64?.artifact_changelog, row.version);
  const darArt = [...darArmArt, ...darX64Art];
  const winStr = JSON.stringify(winArt);
  const darStr = JSON.stringify(darArt);
  const artifactSameAcrossPlatforms = winStr === darStr && (winArt.length > 0 || darArt.length > 0);
  const bcv = (win?.bundled_core_version || darArm?.bundled_core_version || darX64?.bundled_core_version || '').trim();
  const coreBlocks = win?.core_changelog ?? darArm?.core_changelog ?? darX64?.core_changelog;
  const coreLines = coreChangelogLinesForBundled(coreBlocks, bcv);
  const artifactCount = artifactSameAcrossPlatforms ? winArt.length : winArt.length + darArt.length;
  const totalCount = artifactCount + coreLines.length;
  const hasAny = totalCount > 0;
  return {
    winArt,
    darArt,
    artifactSameAcrossPlatforms,
    bcv,
    coreLines,
    hasAny,
    totalCount,
  };
}

function cliRowBuildChangelogMeta(r) {
  const art = artifactChangelogLinesForRelease(r?.artifact_changelog, r.version);
  const bcv = (r?.bundled_core_version || '').trim();
  const coreLines = coreChangelogLinesForBundled(r?.core_changelog, bcv);
  const totalCount = art.length + coreLines.length;
  return { art, bcv, coreLines, hasAny: totalCount > 0, totalCount };
}

/** 弹窗内：桌面或 CLI 的构建说明正文 */
function AdminReleaseChangelogModalBody({ kind, meta }) {
  if (kind === 'desktop') {
    const dMeta = meta;
    return (
      <div className="admin-release-changelog-modal-scroll">
        {!dMeta.hasAny ? (
          <p className="admin-release-changelog-empty">暂无上传的 artifact / Core 说明。</p>
        ) : (
          <>
            {dMeta.artifactSameAcrossPlatforms ? (
              <div className="admin-release-notes-section">
                <div className="admin-release-notes-section-title">桌面发行说明</div>
                <ul className="admin-release-notes-list">
                  {(dMeta.winArt.length ? dMeta.winArt : dMeta.darArt).map((line, i) => (
                    <li key={`a-${i}`}>{line}</li>
                  ))}
                </ul>
              </div>
            ) : (
              <>
                {dMeta.winArt.length > 0 ? (
                  <div className="admin-release-notes-section">
                    <div className="admin-release-notes-section-title">Windows 包（artifact）</div>
                    <ul className="admin-release-notes-list">
                      {dMeta.winArt.map((line, i) => (
                        <li key={`w-${i}`}>{line}</li>
                      ))}
                    </ul>
                  </div>
                ) : null}
                {dMeta.darArt.length > 0 ? (
                  <div className="admin-release-notes-section">
                    <div className="admin-release-notes-section-title">Mac 包（Apple / Intel artifact）</div>
                    <ul className="admin-release-notes-list">
                      {dMeta.darArt.map((line, i) => (
                        <li key={`m-${i}`}>{line}</li>
                      ))}
                    </ul>
                  </div>
                ) : null}
              </>
            )}
            {dMeta.coreLines.length > 0 ? (
              <div className="admin-release-notes-section">
                <div className="admin-release-notes-section-title">
                  随包 Core{dMeta.bcv ? `（v${dMeta.bcv}）` : ''}
                </div>
                <ul className="admin-release-notes-list">
                  {dMeta.coreLines.map((line, i) => (
                    <li key={`c-${i}`}>{line}</li>
                  ))}
                </ul>
              </div>
            ) : null}
          </>
        )}
      </div>
    );
  }
  const cMeta = meta;
  return (
    <div className="admin-release-changelog-modal-scroll">
      {!cMeta.hasAny ? (
        <p className="admin-release-changelog-empty">暂无上传的 artifact / Core 说明。</p>
      ) : (
        <>
          {cMeta.art.length > 0 ? (
            <div className="admin-release-notes-section">
              <div className="admin-release-notes-section-title">CLI / Headless 发行说明</div>
              <ul className="admin-release-notes-list">
                {cMeta.art.map((line, i) => (
                  <li key={`a-${i}`}>{line}</li>
                ))}
              </ul>
            </div>
          ) : null}
          {cMeta.coreLines.length > 0 ? (
            <div className="admin-release-notes-section">
              <div className="admin-release-notes-section-title">
                随包 Core{cMeta.bcv ? `（v${cMeta.bcv}）` : ''}
              </div>
              <ul className="admin-release-notes-list">
                {cMeta.coreLines.map((line, i) => (
                  <li key={`c-${i}`}>{line}</li>
                ))}
              </ul>
            </div>
          ) : null}
        </>
      )}
    </div>
  );
}

const DEFAULT_ADMIN_FILTERS = {
  users: { column: '', value: '' },
  conversations: { column: '', value: '' },
  messages: { column: '', value: '' },
  desktop: { column: '', value: '' },
  android: { column: '', value: '' },
  cli: { column: '', value: '' },
  rnDesktop: { column: '', value: '' },
  rnCli: { column: '', value: '' },
  contextCompress: { column: '', value: '' },
  resourceNodes: { column: '', value: '' },
  clawhubHot: { column: '', value: '' },
  visionTest: { column: '', value: '' },
  llmAnalytics: { column: '', value: '' },
};

/** 侧栏仅重组既有 tab；tab / URL / 加载逻辑仍由原有 activeTab 负责。 */
const ADMIN_NAV_GROUPS = [
  {
    id: 'tables', label: '数据表',
    tabs: ['users', 'subscriptionEntitlements', 'conversations', 'messages', 'contextCompress'],
  },
  { id: 'caches', label: '缓存表', tabs: [], empty: '暂无独立缓存表' },
  {
    id: 'subsystems', label: '子系统',
    tabs: ['resourceNodes', 'clawhubHot', 'flopsHub'],
  },
  {
    id: 'releases', label: '版本发布',
    tabs: ['desktop', 'android', 'cli', 'rnDesktop', 'rnCli'],
  },
  {
    id: 'monitoring', label: '统计与监控',
    tabs: ['llmAnalytics', 'visionTest', 'server'],
  },
];
const ADMIN_SIDEBAR_GROUPS_LS_KEY = 'flops:admin-sidebar-groups';

function adminNavGroupForTab(tab) {
  return ADMIN_NAV_GROUPS.find((group) => group.tabs.includes(tab))?.id || 'tables';
}

function readAdminSidebarExpandedGroups(fallbackGroupId) {
  const allowed = new Set(ADMIN_NAV_GROUPS.map((group) => group.id));
  if (typeof window === 'undefined' || !window.localStorage) {
    return new Set([fallbackGroupId]);
  }
  try {
    const raw = window.localStorage.getItem(ADMIN_SIDEBAR_GROUPS_LS_KEY);
    if (raw == null) return new Set([fallbackGroupId]);
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return new Set([fallbackGroupId]);
    return new Set(parsed.filter((groupId) => typeof groupId === 'string' && allowed.has(groupId)));
  } catch {
    return new Set([fallbackGroupId]);
  }
}

/** 首屏与带 query 直链时，tab/筛选与 URL 一致，避免后一个 useEffect 仍用 initial activeTab=users 误载全量 */
function getInitialAdminStateFromUrl() {
  if (typeof window === 'undefined') {
    return { activeTab: 'users', filters: { ...DEFAULT_ADMIN_FILTERS }, filterExpanded: false };
  }
  const p = new URLSearchParams(window.location.search);
  const tab = p.get('tab') || 'users';
  const fc = p.get('filter_column') || '';
  const fv = p.get('filter_value') || '';
  return {
    activeTab: tab,
    filters: { ...DEFAULT_ADMIN_FILTERS, [tab]: { column: fc, value: fv } },
    filterExpanded: !!(fc || fv),
  };
}

/** 对话历史 JSON：主按钮为无压缩全量；右侧下拉可选「与发 LLM 一致（含摘要）」 */
function AdminLlmHistorySplitDownload({ onDownload, disabled, variant = 'toolbar' }) {
  const [menuOpen, setMenuOpen] = useState(false);
  const wrapRef = useRef(null);
  useEffect(() => {
    if (!menuOpen) return;
    const close = (e) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target)) setMenuOpen(false);
    };
    document.addEventListener('mousedown', close);
    return () => document.removeEventListener('mousedown', close);
  }, [menuOpen]);
  const mod = variant === 'table' ? ' admin-llm-history-dl--table' : ' admin-llm-history-dl--toolbar';
  return (
    <div className={`admin-llm-history-dl${mod}`} ref={wrapRef}>
      <button
        type="button"
        className="admin-llm-history-dl__main"
        disabled={disabled}
        onClick={() => onDownload('expanded')}
        title="全量展开（无上下文压缩）"
      >
        <Download size={16} aria-hidden />
        <span>{disabled ? '导出中…' : '下载'}</span>
      </button>
      <button
        type="button"
        className="admin-llm-history-dl__caret"
        disabled={disabled}
        onClick={() => setMenuOpen((o) => !o)}
        aria-expanded={menuOpen}
        aria-haspopup="menu"
        title="其他导出格式"
      >
        <ChevronDown size={16} aria-hidden />
      </button>
      {menuOpen && (
        <ul className="admin-llm-history-dl__menu" role="menu">
          <li role="none">
            <button
              type="button"
              className="admin-llm-history-dl__menu-item"
              role="menuitem"
              onClick={() => {
                onDownload('expanded');
                setMenuOpen(false);
              }}
            >
              全量展开（无上下文压缩）
            </button>
          </li>
          <li role="none">
            <button
              type="button"
              className="admin-llm-history-dl__menu-item"
              role="menuitem"
              onClick={() => {
                onDownload('llm_projection');
                setMenuOpen(false);
              }}
            >
              与发 LLM 一致（含摘要投影）
            </button>
          </li>
        </ul>
      )}
    </div>
  );
}

/**
 * 发布状态 + 操作单元格：已发布 / 已上传 / 已作废 三态，供桌面端、Resource Node 桌面、
 * Android、CLI 四个发布列表共用，保证四处一致。
 * - closed=true 时「发布」按钮禁用并说明原因；「作废」按钮切换为「恢复」。
 * - 作废是较重操作，点击后二次确认；作废动作同时把 published 置 false（避免「已发布又作废」的中间态）。
 */
function AdminReleaseStatusCell({
  label,
  published,
  closed,
  closeReason,
  cosUrl,
  downloadTitle = '下载',
  onSetPublished,
  onSetClosed,
  onDelete,
}) {
  const statusClass = closed ? 'is-closed' : published ? 'is-published' : 'is-uploaded';
  const statusText = closed ? '已作废' : published ? '已发布' : '已上传';
  const hasCloseReason = closed && !!(closeReason && closeReason.trim());
  const statusTextRef = useRef(null);
  const [reasonCardPos, setReasonCardPos] = useState(null);
  const handleToggleClosed = () => {
    if (!closed) {
      if (!window.confirm(`确定要将「${label}」标记为作废吗？\n作废后将不可发布、不可分发、不可安装，需先恢复才能再次操作。`)) return;
    }
    onSetClosed(!closed);
  };
  const showReasonCard = () => {
    if (!hasCloseReason) return;
    const rect = statusTextRef.current?.getBoundingClientRect();
    if (!rect) return;
    // 向下展开、右边缘对齐触发元素右边缘（用 right 定位，卡片向左延伸），避免顶到页面右侧/侧边栏。
    // 触发元素太靠左时，左侧可用宽度可能不够放下默认宽度的卡片：收窄卡片（钳到 160px 下限）
    // 而不是改变对齐方向，保证「右对齐向左延伸」始终成立。
    const viewportGutter = 8;
    const cardMaxWidth = 320; // 与 Admin.css .admin-close-reason-card 的 max-width 保持一致
    const cardMinWidth = 160;
    const right = window.innerWidth - rect.right;
    const availableWidth = rect.right - viewportGutter;
    const maxWidth = Math.max(cardMinWidth, Math.min(cardMaxWidth, availableWidth));
    setReasonCardPos({ top: rect.bottom + 4, right, maxWidth });
  };
  const hideReasonCard = () => setReasonCardPos(null);
  return (
    <div className={`flex-table-cell admin-desktop-platform-cell admin-desktop-col-platform ${statusClass}`}>
      <span
        ref={statusTextRef}
        className={`admin-desktop-platform-status-text${hasCloseReason ? ' has-close-reason' : ''}`}
        onMouseEnter={showReasonCard}
        onMouseLeave={hideReasonCard}
      >
        {statusText}
      </span>
      {hasCloseReason && reasonCardPos && (
        <div
          className="admin-close-reason-card"
          style={{ top: reasonCardPos.top, right: reasonCardPos.right, maxWidth: reasonCardPos.maxWidth }}
          onMouseEnter={showReasonCard}
          onMouseLeave={hideReasonCard}
        >
          {closeReason}
        </div>
      )}
      <span className="admin-desktop-actions">
        {cosUrl && (
          <a href={cosUrl} target="_blank" rel="noopener noreferrer" className="admin-desktop-icon-btn" title={downloadTitle}>
            <Download size={16} />
          </a>
        )}
        {published ? (
          <button type="button" className="admin-desktop-icon-btn" onClick={() => onSetPublished(false)} title="取消发布">
            <X size={16} />
          </button>
        ) : (
          <button
            type="button"
            className="admin-desktop-icon-btn"
            onClick={() => onSetPublished(true)}
            disabled={closed}
            title={closed ? '已作废版本不可发布，请先恢复' : '发布'}
          >
            <Check size={16} />
          </button>
        )}
        <button
          type="button"
          className="admin-desktop-icon-btn"
          onClick={handleToggleClosed}
          title={closed ? '恢复（取消作废）' : '作废（标记为不可发布 / 不可分发）'}
        >
          {closed ? <RotateCcw size={16} /> : <Ban size={16} />}
        </button>
        <button type="button" className="admin-desktop-icon-btn admin-desktop-icon-btn-danger" onClick={onDelete} title="删除">
          <Trash2 size={16} />
        </button>
      </span>
    </div>
  );
}

function AdminSubscriptionEntitlements({ getAuthHeaders, draft, setDraft }) {
  const [mapping, setMapping] = useState(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const endpoint = `${API_BASE}/admin/subscription-entitlements`;
  const dirty = Object.keys(draft).length > 0;

  const load = useCallback(async (signal) => {
    setLoading(true);
    setError('');
    try {
      const res = await fetch(endpoint, { headers: getAuthHeaders(), signal });
      if (!res.ok) throw new Error(`读取订阅权益失败（${res.status}）`);
      setMapping(await res.json());
    } catch (err) {
      if (!signal?.aborted) setError(err.message);
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [endpoint, getAuthHeaders]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  const edit = (tier, id, checked) => {
    setError('');
    setDraft((previous) => {
      const next = { ...previous };
      const changes = { ...next[tier.id] };
      if (checked === tier.entitlements.includes(id)) delete changes[id];
      else changes[id] = checked;
      if (Object.keys(changes).length) next[tier.id] = changes;
      else delete next[tier.id];
      return next;
    });
  };

  const save = async () => {
    setSaving(true);
    setError('');
    let current = mapping;
    try {
      for (const [tierId, changes] of Object.entries(draft)) {
        const tier = current.tiers.find(({ id }) => id === tierId);
        if (!tier) throw new Error('订阅档位已变更，请刷新后重试');
        const entitlements = Object.keys(current.entitlements).filter(
          (id) => changes[id] ?? tier.entitlements.includes(id),
        );
        const res = await fetch(`${endpoint}/${encodeURIComponent(tierId)}`, {
          method: 'PUT',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ entitlements }),
        });
        if (!res.ok) throw new Error(`${tier.label}保存失败（${res.status}）`);
        current = await res.json();
        setMapping(current);
        setDraft((previous) => {
          if (previous[tierId] !== changes) return previous;
          const next = { ...previous };
          delete next[tierId];
          return next;
        });
      }
    } catch (err) {
      setError(`${err.message}。未保存的编辑已保留。`);
    } finally {
      setSaving(false);
    }
  };

  return (
    <section className="admin-table-panel admin-table-panel--compact" aria-labelledby="admin-entitlements-title">
      <header className="admin-entitlements-toolbar">
        <h2 id="admin-entitlements-title">订阅权益</h2>
        <div className="admin-entitlements-actions">
          {dirty ? (
            <>
              <button type="button" className="filter-toggle-button" disabled={loading || saving}
                onClick={() => { setDraft({}); setError(''); }}>
                撤销编辑
              </button>
              <button type="button" className="filter-toggle-button" disabled={loading || saving || !mapping}
                onClick={() => void save()}>
                保存编辑
              </button>
            </>
          ) : (
            <button type="button" className="filter-toggle-button" disabled>未编辑</button>
          )}
          <button type="button" className="filter-toggle-button" disabled={loading || saving}
            onClick={() => void load()}>
            刷新
          </button>
        </div>
      </header>
      {(loading || saving) && (
        <div className="admin-entitlements-status" role="status">{loading ? '刷新中…' : '保存中…'}</div>
      )}
      {error && <div role="alert" className="admin-rn-banner admin-rn-banner--error">{error}</div>}
      {mapping && (
        <div className="admin-table-panel-scroll">
          <table className="admin-entitlements-table" aria-labelledby="admin-entitlements-title">
            <thead>
              <tr>
                <th scope="col">订阅档位</th>
                {Object.entries(mapping.entitlements).map(([id, label]) => (
                  <th key={id} scope="col">{label}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              <tr>
                <th scope="row">普通用户</th>
                {Object.keys(mapping.entitlements).map((id) => (
                  <td key={id} className="admin-entitlements-readonly">无权益（不可编辑）</td>
                ))}
              </tr>
              {mapping.tiers.map((tier) => (
                <tr key={tier.id}>
                  <th scope="row">{tier.label}</th>
                  {Object.entries(mapping.entitlements).map(([id, label]) => (
                    <td key={id}>
                      <input type="checkbox" aria-label={`${tier.label} ${label}`}
                        checked={draft[tier.id]?.[id] ?? tier.entitlements.includes(id)}
                        disabled={loading || saving}
                        onChange={(event) => edit(tier, id, event.target.checked)} />
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function AdminUserIdSearch({ applied, onSearch }) {
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState('');
  const inputRef = useRef(null);
  const buttonRef = useRef(null);

  useLayoutEffect(() => {
    if (editing) {
      inputRef.current?.focus();
      inputRef.current?.select();
    }
  }, [editing]);

  const close = () => {
    setEditing(false);
    requestAnimationFrame(() => buttonRef.current?.focus());
  };

  return editing ? (
    <form className="admin-user-id-search" role="search" aria-label="按 ID 筛选用户"
      onSubmit={(event) => {
        event.preventDefault();
        onSearch(value.trim());
        close();
      }}
      onKeyDown={(event) => {
        if (event.key === 'Escape') {
          event.preventDefault();
          close();
        }
      }}>
      <input ref={inputRef} type="text" aria-label="用户 ID" placeholder="用户 ID"
        value={value} onChange={(event) => setValue(event.target.value)} />
      <button type="submit" aria-label="应用 ID 搜索" title="搜索">
        <Search aria-hidden="true" />
      </button>
    </form>
  ) : (
    <>
      <span>ID</span>
      <button ref={buttonRef} className="admin-user-id-search-toggle" type="button"
        aria-label="搜索用户 ID" title={applied ? `当前 ID 筛选：${applied}` : '搜索用户 ID'}
        onClick={() => { setValue(applied); setEditing(true); }}>
        <Search aria-hidden="true" />
      </button>
    </>
  );
}

function Admin() {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const { user, token, getAuthHeaders, logout, checkAuth } = useAuthContext();
  const { timeZone } = useDisplaySettings();
  const initialFromUrlRef = useRef();
  if (initialFromUrlRef.current === undefined) {
    initialFromUrlRef.current = getInitialAdminStateFromUrl();
  }
  const urlInit = initialFromUrlRef.current;
  const [users, setUsers] = useState([]);
  const [entitlementDraft, setEntitlementDraft] = useState({});
  const hasEntitlementDraft = Object.keys(entitlementDraft).length > 0;
  useEffect(() => {
    if (!hasEntitlementDraft) return undefined;
    const warn = (event) => {
      event.preventDefault();
      event.returnValue = '';
    };
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [hasEntitlementDraft]);
  const [conversations, setConversations] = useState([]);
  const [messages, setMessages] = useState([]);
  const [conversationsTotal, setConversationsTotal] = useState(0);
  const [messagesTotal, setMessagesTotal] = useState(0);
  const [conversationsPageMeta, setConversationsPageMeta] = useState({ page: 1, totalPages: 0 });
  const [messagesPageMeta, setMessagesPageMeta] = useState({ page: 1, totalPages: 0 });
  const [contextCompressItems, setContextCompressItems] = useState([]);
  const [contextCompressTotal, setContextCompressTotal] = useState(0);
  const [contextCompressPageMeta, setContextCompressPageMeta] = useState({ page: 1, totalPages: 0 });
  const ccDetailRequestRef = useRef(0);
  const [ccDetail, setCcDetail] = useState({
    open: false,
    loading: false,
    error: '',
    data: null,
  });
  const [desktopReleases, setDesktopReleases] = useState([]);
  const [androidReleases, setAndroidReleases] = useState([]);
  const [cliReleases, setCliReleases] = useState([]);
  const [rnDesktopReleases, setRnDesktopReleases] = useState([]);
  const [rnCliReleases, setRnCliReleases] = useState([]);
  /** 与 /api/cli/info 的 api_base 一致，用于拼用户可复制的安装命令 */
  const [cliPublicApiBase, setCliPublicApiBase] = useState('');
  const [cliInstallCmdCopyKey, setCliInstallCmdCopyKey] = useState('');
  /** Resource Node CLI：与 /api/resource-node-cli/info 一致 */
  const [rnCliPublicApiBase, setRnCliPublicApiBase] = useState('');
  const [rnCliInstallCmdCopyKey, setRnCliInstallCmdCopyKey] = useState('');
  const [copyUploadConfigFeedback, setCopyUploadConfigFeedback] = useState('');
  /** 版本管理各 tab（desktop/android/cli/rnDesktop/rnCli）手动刷新中标志 */
  const [releasesRefreshing, setReleasesRefreshing] = useState(false);
  /** 弹窗查看构建说明：{ kind, title, meta } */
  const [releaseChangelogModal, setReleaseChangelogModal] = useState(null);
  const [loading, setLoading] = useState(true);
  const [activeTab, setActiveTab] = useState(() => urlInit.activeTab);
  // 首屏优先恢复本机偏好；没有偏好时仅展开当前入口所属分组。
  const [expandedNavGroups, setExpandedNavGroups] = useState(
    () => readAdminSidebarExpandedGroups(adminNavGroupForTab(urlInit.activeTab)),
  );
  const [resourceNodes, setResourceNodes] = useState([]);
  const [resourceNodesError, setResourceNodesError] = useState('');
  const [resourceNodeTestLoading, setResourceNodeTestLoading] = useState(false);
  const [resourceNodeTestResult, setResourceNodeTestResult] = useState(null);
  const [llmGatewayTestLoading, setLlmGatewayTestLoading] = useState(false);
  const [llmGatewayTestResult, setLlmGatewayTestResult] = useState(null);
  const [litellmTestLoading, setLitellmTestLoading] = useState(false);
  const [litellmTestResult, setLitellmTestResult] = useState(null);
  /** 管线测试：选中的 Ollama 模型名（与 REGISTER 上报一致） */
  const [resourceNodeTestSelectedModel, setResourceNodeTestSelectedModel] = useState('');
  /** 多节点持有同一 tag 时，①② 路由到指定 node_id；单节点或不区分节点时不传 */
  const [resourceNodeTestSelectedNodeId, setResourceNodeTestSelectedNodeId] = useState('');
  /** 资源节点页内子视图：列表 / 管线诊断 */
  const [resourceNodesSubTab, setResourceNodesSubTab] = useState('list');
  const [resourceNodesRefreshing, setResourceNodesRefreshing] = useState(false);
  // 模型运行时参数表（Redis flops:model_runtime_params）：num_ctx / temperature / think_default
  const [modelParamsRows, setModelParamsRows] = useState([]);
  const [modelParamsDrafts, setModelParamsDrafts] = useState({});
  const [modelParamsLimits, setModelParamsLimits] = useState(null);
  const [modelParamsNote, setModelParamsNote] = useState('');
  const [modelParamsLoading, setModelParamsLoading] = useState(false);
  const [modelParamsSavingId, setModelParamsSavingId] = useState('');
  const [modelParamsError, setModelParamsError] = useState('');
  /** 管理端：模型视觉能力测试（catalog + 每行结果） */
  const [visionCatalog, setVisionCatalog] = useState(null);
  const [visionCatalogLoading, setVisionCatalogLoading] = useState(false);
  const [visionCatalogError, setVisionCatalogError] = useState('');
  const [visionRowState, setVisionRowState] = useState(loadVisionRowStateFromStorage);
  // visionRowState 改了就写一次 localStorage（去掉瞬态 loading），刷新页面后能恢复。
  useEffect(() => {
    persistVisionRowStateToStorage(visionRowState);
  }, [visionRowState]);
  /** 视觉测试：是否注入与主对话相同的长 system + tools（用于复现 vision+tools） */
  const [visionSimulateFullAgent, setVisionSimulateFullAgent] = useState(false);
  /** 视觉测试：是否在服务器 llm_logs/ 写入 admin_vision_test_*（默认开，与 FLOPS_DEBUG_LLM_LOGS 无关） */
  const [visionSaveLlmLogs, setVisionSaveLlmLogs] = useState(true);
  /** 视觉测试：能力图标右键菜单 —— { open, x, y, modelId, testKind, label }。同时只显示一个。 */
  const [visionCapMenu, setVisionCapMenu] = useState({ open: false });
  /** 「查看源码」：{ busy, msg }。只在 Flops 内建浏览器里有意义（window.flops.showDocument 存在时才渲染按钮）。 */
  const [visionSourceJump, setVisionSourceJump] = useState({ busy: false, msg: '' });
  /** ClawHub 热榜 Redis 缓存（管理端） */
  const [clawhubHotCache, setClawhubHotCache] = useState({
    loading: false,
    refreshLoading: false,
    error: '',
    data: null,
  });
  /** ClawHub 技能详情 API 缓存（管理端） */
  const [clawhubDetailCache, setClawhubDetailCache] = useState({
    loading: false,
    forceRefreshLoading: false,
    error: '',
    data: null,
    forceResult: null,
  });
  const [clawhubDetailSlug, setClawhubDetailSlug] = useState('');
  const [pipelineRunAllLoading, setPipelineRunAllLoading] = useState(false);
  const [modalOpen, setModalOpen] = useState(false);
  const [modalContent, setModalContent] = useState('');
  // 源码弹窗 envelope 导出用：sourceEnvelope 在 handleShowSource 时从 data.password_envelope 抽出。
  // 仅 user_id === 'steven' 才看得见导出按钮（导出 = 把 base64 envelope 复制到剪贴板，
  // 拿到隔离设备上用 steven.key 手工解，不在浏览器里解，符合 Q10「steven.key 不进业务代码」）。
  const [sourceEnvelope, setSourceEnvelope] = useState(null);
  const [envelopeCopied, setEnvelopeCopied] = useState(false);
  const [desktopDeletePending, setDesktopDeletePending] = useState(null); // { version, platform, platformLabel }
  const [androidDeletePending, setAndroidDeletePending] = useState(null); // { version }
  const [cliDeletePending, setCliDeletePending] = useState(null); // { version, variant }
  const [rnDesktopDeletePending, setRnDesktopDeletePending] = useState(null); // { version, platform, platformLabel }
  const [rnCliDeletePending, setRnCliDeletePending] = useState(null); // { version, variant }
  const [createUserModalOpen, setCreateUserModalOpen] = useState(false);
  const [createUserForm, setCreateUserForm] = useState({ id: '', password: '', nickname: '' });
  const [createUserError, setCreateUserError] = useState('');
  const [createUserSubmitting, setCreateUserSubmitting] = useState(false);
  const [profileEditUser, setProfileEditUser] = useState(null);

  // 筛选状态：{ 'users': { column: 'id', value: '' }, ... }
  const [filters, setFilters] = useState(() => urlInit.filters);
  // 筛选器展开状态
  const [filterExpanded, setFilterExpanded] = useState(() => urlInit.filterExpanded);
  
  // 多选状态：{ 'users': Set, 'conversations': Set, 'messages': Set }
  const [selectedItems, setSelectedItems] = useState({
    users: new Set(),
    conversations: new Set(),
    messages: new Set(),
  });
  
  // 删除进度状态
  const [deleteProgress, setDeleteProgress] = useState({
    show: false,
    current: 0,
    total: 0,
  });
  
  // 列宽状态：{ 'users-0': 150, 'users-1': 150, ... }
  const [columnWidths, setColumnWidths] = useState({});
  const draggingRef = useRef({
    isDragging: false,
    tableType: null,
    columnIndex: null,
    startX: 0,
    startWidth: 0,
  });
  const saveTimeoutRef = useRef(null);

  // 各 admin tab 上次成功 fetch 的签名（过滤条件 + 翻页）。loadData 通过此签名做"切回已加载过
  // 的 tab 不重发请求"的懒加载缓存。columnWidths 用 boolean，一旦加载就视为长期有效。
  const usersRequestRef = useRef(0);
  const loadedSignaturesRef = useRef({
    users: null,
    conversations: null,
    messages: null,
    columnWidths: false,
  });

  // 每个 admin tab 独立的 loading 状态（仅 ADMIN_SKELETON_TABS 用）；表头始终渲染、表体走骨架行，
  // 不再让全局 loading 把整个 admin 内容区替换成"加载中..."白屏。
  const [loadingByTab, setLoadingByTab] = useState({});
  // 超过 ADMIN_SLOW_LOAD_HINT_MS 还没回来时显示"数据量较大请耐心等待…"提示
  const [slowLoadByTab, setSlowLoadByTab] = useState({});
  const slowLoadTimersRef = useRef({});

  const startTabLoading = useCallback((tab) => {
    if (!tab) return;
    setLoadingByTab((prev) => ({ ...prev, [tab]: true }));
    setSlowLoadByTab((prev) => (prev[tab] ? { ...prev, [tab]: false } : prev));
    const existing = slowLoadTimersRef.current[tab];
    if (existing) clearTimeout(existing);
    slowLoadTimersRef.current[tab] = setTimeout(() => {
      setSlowLoadByTab((prev) => ({ ...prev, [tab]: true }));
    }, ADMIN_SLOW_LOAD_HINT_MS);
  }, []);

  const endTabLoading = useCallback((tab) => {
    if (!tab) return;
    const t = slowLoadTimersRef.current[tab];
    if (t) {
      clearTimeout(t);
      delete slowLoadTimersRef.current[tab];
    }
    setLoadingByTab((prev) => ({ ...prev, [tab]: false }));
    setSlowLoadByTab((prev) => (prev[tab] ? { ...prev, [tab]: false } : prev));
  }, []);

  // 保存列宽到服务器
  const saveColumnWidths = useCallback(async (widths) => {
    try {
      await fetch(`${API_BASE}/admin/column-widths`, {
        method: 'POST',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(widths),
      });
    } catch (error) {
      console.error('保存列宽失败:', error);
    }
  }, [getAuthHeaders]);

  // 拖拽中
  const handleResizeMove = useCallback((e) => {
    if (!draggingRef.current.isDragging) return;

    const { startX, startWidth, tableType, columnIndex } = draggingRef.current;
    const diff = e.clientX - startX;
    const newWidth = Math.max(50, startWidth + diff); // 最小宽度50px

    const key = `${tableType}-${columnIndex}`;
    setColumnWidths((prev) => {
      const newWidths = {
        ...prev,
        [key]: newWidth,
      };

      // 清除之前的保存定时器
      if (saveTimeoutRef.current) {
        clearTimeout(saveTimeoutRef.current);
      }

      // 使用防抖，延迟500ms保存
      saveTimeoutRef.current = setTimeout(() => {
        saveColumnWidths(newWidths);
      }, 500);

      return newWidths;
    });
  }, [saveColumnWidths]);

  // 结束拖拽
  const handleResizeEnd = useCallback(() => {
    draggingRef.current.isDragging = false;
    document.removeEventListener('mousemove', handleResizeMove);
    document.removeEventListener('mouseup', handleResizeEnd);
    document.body.style.cursor = '';
    document.body.style.userSelect = '';

    // 清除之前的保存定时器
    if (saveTimeoutRef.current) {
      clearTimeout(saveTimeoutRef.current);
    }

    // 立即保存列宽
    setColumnWidths((prev) => {
      saveColumnWidths(prev);
      return prev;
    });
  }, [handleResizeMove, saveColumnWidths]);

  // 加载桌面端版本列表
  const loadDesktopReleases = useCallback(async () => {
    try {
      const res = await fetch(`${API_BASE}/admin/desktop-releases`, { headers: getAuthHeaders() });
      if (res.ok) {
        const data = await res.json();
        setDesktopReleases(Array.isArray(data) ? data : []);
      }
    } catch (e) {
      console.error('加载桌面端版本失败:', e);
    }
  }, [getAuthHeaders]);

  // 加载 Android 版本列表
  const loadAndroidReleases = useCallback(async () => {
    try {
      const res = await fetch(`${API_BASE}/admin/android-releases`, { headers: getAuthHeaders() });
      if (res.ok) {
        const data = await res.json();
        setAndroidReleases(Array.isArray(data) ? data : []);
      }
    } catch (e) {
      console.error('加载 Android 版本失败:', e);
    }
  }, [getAuthHeaders]);

  // 一键复制上传配置（供粘贴到 FlopsDesktop 或 FlopsMobile 的 upload-config.json）
  const handleCopyUploadConfig = useCallback(async (target) => {
    const serverUrl = window.location.origin;
    const accessToken = token || '';
    const content = JSON.stringify(
      { FLOPS_SERVER_URL: serverUrl, FLOPS_ACCESS_TOKEN: accessToken },
      null,
      2,
    );
    const label =
      target === 'android'
        ? 'FlopsMobile'
        : target === 'cli'
          ? 'FlopsDesktop（yarn cli:build-upload）'
          : target === 'rnDesktop'
            ? 'FlopsResourceNode（yarn build:upload）'
            : target === 'rnCli'
              ? 'FlopsResourceNode（yarn cli:build-upload）'
              : 'FlopsDesktop';
    try {
      await navigator.clipboard.writeText(content);
      setCopyUploadConfigFeedback(`已复制到剪贴板，请粘贴到 ${label}/upload-config.json`);
      setTimeout(() => setCopyUploadConfigFeedback(''), 3000);
    } catch (e) {
      setCopyUploadConfigFeedback('复制失败：' + (e.message || '无权限'));
    }
  }, [token]);

  // 设置桌面端版本发布状态（按平台）
  const setDesktopReleasePublished = useCallback(async (version, platform, published) => {
    try {
      const res = await fetch(`${API_BASE}/admin/desktop-releases/${encodeURIComponent(version)}`, {
        method: 'PATCH',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ published, platform }),
      });
      if (res.ok) await loadDesktopReleases();
    } catch (e) {
      console.error('设置发布状态失败:', e);
    }
  }, [getAuthHeaders, loadDesktopReleases]);

  // 设置桌面端版本作废状态（按平台）；作废时一并取消发布，避免出现「已发布又作废」的中间态
  const setDesktopReleaseClosed = useCallback(async (version, platform, closed) => {
    try {
      let closeReason = '';
      if (closed) {
        const input = window.prompt('作废原因（可选，会显示在悬停卡片里）', '');
        if (input === null) return;
        closeReason = input;
      }
      const body = closed
        ? { closed: true, published: false, platform, close_reason: closeReason }
        : { closed: false, platform };
      const res = await fetch(`${API_BASE}/admin/desktop-releases/${encodeURIComponent(version)}`, {
        method: 'PATCH',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(body),
      });
      if (res.ok) await loadDesktopReleases();
      else console.error('设置作废状态失败:', res.status, await res.text());
    } catch (e) {
      console.error('设置作废状态失败:', e);
    }
  }, [getAuthHeaders, loadDesktopReleases]);

  // 删除桌面端某版本某平台记录
  const deleteDesktopRelease = useCallback(async (version, platform) => {
    try {
      const res = await fetch(`${API_BASE}/admin/desktop-releases/${encodeURIComponent(version)}`, {
        method: 'DELETE',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ platform }),
      });
      if (res.ok) {
        await loadDesktopReleases();
        setDesktopDeletePending(null);
      } else {
        const t = await res.text();
        console.error('删除失败:', res.status, t);
      }
    } catch (e) {
      console.error('删除桌面端版本失败:', e);
    }
  }, [getAuthHeaders, loadDesktopReleases]);

  // 设置 Android 版本发布状态
  const setAndroidReleasePublished = useCallback(async (version, published) => {
    try {
      const res = await fetch(`${API_BASE}/admin/android-releases/${encodeURIComponent(version)}`, {
        method: 'PATCH',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ published }),
      });
      if (res.ok) await loadAndroidReleases();
    } catch (e) {
      console.error('设置 Android 发布状态失败:', e);
    }
  }, [getAuthHeaders, loadAndroidReleases]);

  // 设置 Android 版本作废状态；作废时一并取消发布，避免出现「已发布又作废」的中间态
  const setAndroidReleaseClosed = useCallback(async (version, closed) => {
    try {
      let closeReason = '';
      if (closed) {
        const input = window.prompt('作废原因（可选，会显示在悬停卡片里）', '');
        if (input === null) return;
        closeReason = input;
      }
      const body = closed ? { closed: true, published: false, close_reason: closeReason } : { closed: false };
      const res = await fetch(`${API_BASE}/admin/android-releases/${encodeURIComponent(version)}`, {
        method: 'PATCH',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(body),
      });
      if (res.ok) await loadAndroidReleases();
      else console.error('设置 Android 作废状态失败:', res.status, await res.text());
    } catch (e) {
      console.error('设置 Android 作废状态失败:', e);
    }
  }, [getAuthHeaders, loadAndroidReleases]);

  // 删除 Android 某版本记录
  const deleteAndroidRelease = useCallback(async (version) => {
    try {
      const res = await fetch(`${API_BASE}/admin/android-releases/${encodeURIComponent(version)}`, {
        method: 'DELETE',
        headers: getAuthHeaders(),
      });
      if (res.ok) {
        await loadAndroidReleases();
        setAndroidDeletePending(null);
      } else {
        const t = await res.text();
        console.error('删除 Android 版本失败:', res.status, t);
      }
    } catch (e) {
      console.error('删除 Android 版本失败:', e);
    }
  }, [getAuthHeaders, loadAndroidReleases]);

  const loadCliReleases = useCallback(async () => {
    try {
      const [listRes, infoRes] = await Promise.all([
        fetch(`${API_BASE}/admin/cli-releases`, { headers: getAuthHeaders() }),
        fetch(`${API_BASE}/cli/info`),
      ]);
      if (listRes.ok) {
        const data = await listRes.json();
        setCliReleases(Array.isArray(data) ? data : []);
      }
      if (infoRes.ok) {
        const info = await infoRes.json();
        const ab = info && typeof info.api_base === 'string' ? info.api_base.trim() : '';
        setCliPublicApiBase(ab);
      }
    } catch (e) {
      console.error('加载 CLI 版本失败:', e);
    }
  }, [getAuthHeaders]);

  const copyCliInstallCommand = useCallback(async (key, text) => {
    const cmd = String(text || '').trim();
    if (!cmd) return;
    try {
      await navigator.clipboard.writeText(cmd);
      setCliInstallCmdCopyKey(key);
      setTimeout(() => setCliInstallCmdCopyKey((k) => (k === key ? '' : k)), 1600);
    } catch {
      setCliInstallCmdCopyKey('');
    }
  }, []);

  const cliInstallCommandBase = useMemo(() => {
    if (cliPublicApiBase) return cliPublicApiBase;
    if (typeof window !== 'undefined' && window.location?.origin) return window.location.origin;
    return '';
  }, [cliPublicApiBase]);

  const setCliReleasePublished = useCallback(
    async (version, variant, published) => {
      try {
        const res = await fetch(`${API_BASE}/admin/cli-releases/${encodeURIComponent(version)}`, {
          method: 'PATCH',
          headers: {
            ...getAuthHeaders(),
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({ published, variant }),
        });
        if (res.ok) await loadCliReleases();
      } catch (e) {
        console.error('设置 CLI 发布状态失败:', e);
      }
    },
    [getAuthHeaders, loadCliReleases],
  );

  // 设置 CLI 版本作废状态；作废时一并取消发布，避免出现「已发布又作废」的中间态
  const setCliReleaseClosed = useCallback(
    async (version, variant, closed) => {
      try {
        let closeReason = '';
        if (closed) {
          const input = window.prompt('作废原因（可选，会显示在悬停卡片里）', '');
          if (input === null) return;
          closeReason = input;
        }
        const body = closed
          ? { closed: true, published: false, variant, close_reason: closeReason }
          : { closed: false, variant };
        const res = await fetch(`${API_BASE}/admin/cli-releases/${encodeURIComponent(version)}`, {
          method: 'PATCH',
          headers: {
            ...getAuthHeaders(),
            'Content-Type': 'application/json',
          },
          body: JSON.stringify(body),
        });
        if (res.ok) await loadCliReleases();
        else console.error('设置 CLI 作废状态失败:', res.status, await res.text());
      } catch (e) {
        console.error('设置 CLI 作废状态失败:', e);
      }
    },
    [getAuthHeaders, loadCliReleases],
  );

  const deleteCliRelease = useCallback(
    async (version, variant) => {
      try {
        const res = await fetch(`${API_BASE}/admin/cli-releases/${encodeURIComponent(version)}`, {
          method: 'DELETE',
          headers: {
            ...getAuthHeaders(),
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({ variant }),
        });
        if (res.ok) {
          await loadCliReleases();
          setCliDeletePending(null);
        } else {
          const t = await res.text();
          console.error('删除 CLI 失败:', res.status, t);
        }
      } catch (e) {
        console.error('删除 CLI 版本失败:', e);
      }
    },
    [getAuthHeaders, loadCliReleases],
  );

  const loadRnDesktopReleases = useCallback(async () => {
    try {
      const res = await fetch(`${API_BASE}/admin/resource-node-releases`, { headers: getAuthHeaders() });
      if (res.ok) {
        const data = await res.json();
        setRnDesktopReleases(Array.isArray(data) ? data : []);
      }
    } catch (e) {
      console.error('加载 FlopsResourceNode 桌面版本失败:', e);
    }
  }, [getAuthHeaders]);

  const setRnDesktopReleasePublished = useCallback(
    async (version, platform, published) => {
      try {
        const res = await fetch(`${API_BASE}/admin/resource-node-releases/${encodeURIComponent(version)}`, {
          method: 'PATCH',
          headers: {
            ...getAuthHeaders(),
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({ published, platform }),
        });
        if (res.ok) await loadRnDesktopReleases();
      } catch (e) {
        console.error('设置 Resource Node 桌面发布状态失败:', e);
      }
    },
    [getAuthHeaders, loadRnDesktopReleases],
  );

  // 设置 Resource Node 桌面版本作废状态；作废时一并取消发布，避免出现「已发布又作废」的中间态
  const setRnDesktopReleaseClosed = useCallback(
    async (version, platform, closed) => {
      try {
        let closeReason = '';
        if (closed) {
          const input = window.prompt('作废原因（可选，会显示在悬停卡片里）', '');
          if (input === null) return;
          closeReason = input;
        }
        const body = closed
          ? { closed: true, published: false, platform, close_reason: closeReason }
          : { closed: false, platform };
        const res = await fetch(`${API_BASE}/admin/resource-node-releases/${encodeURIComponent(version)}`, {
          method: 'PATCH',
          headers: {
            ...getAuthHeaders(),
            'Content-Type': 'application/json',
          },
          body: JSON.stringify(body),
        });
        if (res.ok) await loadRnDesktopReleases();
        else console.error('设置 Resource Node 桌面作废状态失败:', res.status, await res.text());
      } catch (e) {
        console.error('设置 Resource Node 桌面作废状态失败:', e);
      }
    },
    [getAuthHeaders, loadRnDesktopReleases],
  );

  const deleteRnDesktopRelease = useCallback(
    async (version, platform) => {
      try {
        const res = await fetch(`${API_BASE}/admin/resource-node-releases/${encodeURIComponent(version)}`, {
          method: 'DELETE',
          headers: {
            ...getAuthHeaders(),
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({ platform }),
        });
        if (res.ok) {
          await loadRnDesktopReleases();
          setRnDesktopDeletePending(null);
        } else {
          const t = await res.text();
          console.error('删除 Resource Node 桌面版本失败:', res.status, t);
        }
      } catch (e) {
        console.error('删除 Resource Node 桌面版本失败:', e);
      }
    },
    [getAuthHeaders, loadRnDesktopReleases],
  );

  const loadRnCliReleases = useCallback(async () => {
    try {
      const [listRes, infoRes] = await Promise.all([
        fetch(`${API_BASE}/admin/resource-node-cli-releases`, { headers: getAuthHeaders() }),
        fetch(`${API_BASE}/resource-node-cli/info`),
      ]);
      if (listRes.ok) {
        const data = await listRes.json();
        setRnCliReleases(Array.isArray(data) ? data : []);
      }
      if (infoRes.ok) {
        const info = await infoRes.json();
        const ab = info && typeof info.api_base === 'string' ? info.api_base.trim() : '';
        setRnCliPublicApiBase(ab);
      }
    } catch (e) {
      console.error('加载 Resource Node CLI 版本失败:', e);
    }
  }, [getAuthHeaders]);

  /** 版本管理页面「刷新」按钮：按当前 tab 重新拉取对应版本列表，带「刷新中」反馈。 */
  const refreshActiveReleases = useCallback(async () => {
    const loaderByTab = {
      desktop: loadDesktopReleases,
      android: loadAndroidReleases,
      cli: loadCliReleases,
      rnDesktop: loadRnDesktopReleases,
      rnCli: loadRnCliReleases,
    };
    const loader = loaderByTab[activeTab];
    if (!loader) return;
    setReleasesRefreshing(true);
    try {
      await loader();
    } finally {
      setReleasesRefreshing(false);
    }
  }, [
    activeTab,
    loadDesktopReleases,
    loadAndroidReleases,
    loadCliReleases,
    loadRnDesktopReleases,
    loadRnCliReleases,
  ]);

  const copyRnCliInstallCommand = useCallback(async (key, text) => {
    const cmd = String(text || '').trim();
    if (!cmd) return;
    try {
      await navigator.clipboard.writeText(cmd);
      setRnCliInstallCmdCopyKey(key);
      setTimeout(() => setRnCliInstallCmdCopyKey((k) => (k === key ? '' : k)), 1600);
    } catch {
      setRnCliInstallCmdCopyKey('');
    }
  }, []);

  const rnCliInstallCommandBase = useMemo(() => {
    if (rnCliPublicApiBase) return rnCliPublicApiBase;
    if (typeof window !== 'undefined' && window.location?.origin) return window.location.origin;
    return '';
  }, [rnCliPublicApiBase]);

  const setRnCliReleasePublished = useCallback(
    async (version, variant, published) => {
      try {
        const res = await fetch(`${API_BASE}/admin/resource-node-cli-releases/${encodeURIComponent(version)}`, {
          method: 'PATCH',
          headers: {
            ...getAuthHeaders(),
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({ published, variant }),
        });
        if (res.ok) await loadRnCliReleases();
      } catch (e) {
        console.error('设置 Resource Node CLI 发布状态失败:', e);
      }
    },
    [getAuthHeaders, loadRnCliReleases],
  );

  // 设置 Resource Node CLI 版本作废状态；作废时一并取消发布，避免出现「已发布又作废」的中间态
  const setRnCliReleaseClosed = useCallback(
    async (version, variant, closed) => {
      try {
        let closeReason = '';
        if (closed) {
          const input = window.prompt('作废原因（可选，会显示在悬停卡片里）', '');
          if (input === null) return;
          closeReason = input;
        }
        const body = closed
          ? { closed: true, published: false, variant, close_reason: closeReason }
          : { closed: false, variant };
        const res = await fetch(`${API_BASE}/admin/resource-node-cli-releases/${encodeURIComponent(version)}`, {
          method: 'PATCH',
          headers: {
            ...getAuthHeaders(),
            'Content-Type': 'application/json',
          },
          body: JSON.stringify(body),
        });
        if (res.ok) await loadRnCliReleases();
        else console.error('设置 Resource Node CLI 作废状态失败:', res.status, await res.text());
      } catch (e) {
        console.error('设置 Resource Node CLI 作废状态失败:', e);
      }
    },
    [getAuthHeaders, loadRnCliReleases],
  );

  const deleteRnCliRelease = useCallback(
    async (version, variant) => {
      try {
        const res = await fetch(`${API_BASE}/admin/resource-node-cli-releases/${encodeURIComponent(version)}`, {
          method: 'DELETE',
          headers: {
            ...getAuthHeaders(),
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({ variant }),
        });
        if (res.ok) {
          await loadRnCliReleases();
          setRnCliDeletePending(null);
        } else {
          const t = await res.text();
          console.error('删除 Resource Node CLI 失败:', res.status, t);
        }
      } catch (e) {
        console.error('删除 Resource Node CLI 版本失败:', e);
      }
    },
    [getAuthHeaders, loadRnCliReleases],
  );

  // 按版本聚合：每行一个版本，含 win32 / darwin-arm64 / darwin-x64 就绪情况
  const desktopReleasesByVersion = useMemo(() => {
    const map = {};
    for (const r of desktopReleases) {
      if (!map[r.version]) {
        map[r.version] = {
          version: r.version,
          win32: null,
          darwinArm64: null,
          darwinX64: null,
          latestAt: '',
        };
      }
      if (r.platform === 'win32') map[r.version].win32 = r;
      if (r.platform === 'darwin-arm64') map[r.version].darwinArm64 = r;
      if (r.platform === 'darwin-x64') map[r.version].darwinX64 = r;
      const at = r.uploaded_at || r.release_date || '';
      if (at > (map[r.version].latestAt || '')) map[r.version].latestAt = at;
    }
    return Object.values(map).sort((a, b) => (b.latestAt || b.version).localeCompare(a.latestAt || a.version));
  }, [desktopReleases]);

  const rnDesktopReleasesByVersion = useMemo(() => {
    const map = {};
    for (const r of rnDesktopReleases) {
      if (!map[r.version]) map[r.version] = { version: r.version, win32: null, darwin: null, latestAt: '' };
      if (r.platform === 'win32') map[r.version].win32 = r;
      if (r.platform === 'darwin') map[r.version].darwin = r;
      const at = r.uploaded_at || r.release_date || '';
      if (at > (map[r.version].latestAt || '')) map[r.version].latestAt = at;
    }
    return Object.values(map).sort((a, b) => (b.latestAt || b.version).localeCompare(a.latestAt || a.version));
  }, [rnDesktopReleases]);

  // 浏览器地址栏/前进返回与 state 一致；用 layout 阶段同步，使后续 useEffect(数据加载) 已读到与 URL 一致的 tab/筛选
  useLayoutEffect(() => {
    const tab = searchParams.get('tab') || 'users';
    const fc = searchParams.get('filter_column') || '';
    const fv = searchParams.get('filter_value') || '';
    setActiveTab((prev) => (prev === tab ? prev : tab));
    setFilters((prev) => {
      const cur = prev[tab];
      if (cur && cur.column === fc && cur.value === fv) return prev;
      return { ...prev, [tab]: { column: fc, value: fv } };
    });
    const nextExp = !!(fc || fv);
    setFilterExpanded((e) => (e === nextExp ? e : nextExp));
  }, [searchParams]);

  // 更新URL参数（保留分页等其它 query）
  const updateSearchParams = useCallback((tab, filterColumn, filterValue) => {
    setSearchParams((prev) => {
      const params = new URLSearchParams(prev);
      if (tab) params.set('tab', tab);
      if (filterColumn) params.set('filter_column', filterColumn);
      else params.delete('filter_column');
      if (filterValue) params.set('filter_value', filterValue);
      else params.delete('filter_value');
      return params;
    });
  }, [setSearchParams]);

  const adminSetConvPage = useCallback(
    (nextPage) => {
      const p = Math.max(1, nextPage);
      setSearchParams((prev) => {
        const params = new URLSearchParams(prev);
        params.set('conv_page', String(p));
        return params;
      });
    },
    [setSearchParams],
  );

  const adminSetMsgPage = useCallback(
    (nextPage) => {
      const p = Math.max(1, nextPage);
      setSearchParams((prev) => {
        const params = new URLSearchParams(prev);
        params.set('msg_page', String(p));
        return params;
      });
    },
    [setSearchParams],
  );

  const adminSetCcPage = useCallback(
    (nextPage) => {
      const p = Math.max(1, nextPage);
      setSearchParams((prev) => {
        const params = new URLSearchParams(prev);
        params.set('cc_page', String(p));
        return params;
      });
    },
    [setSearchParams],
  );

  const loadContextCompress = useCallback(
    async (filterColumn, filterValue) => {
      try {
        setLoading(true);
        startTabLoading('contextCompress');
        const requestedCcPage = parsePositiveInt(searchParams.get('cc_page'), 1);
        const requestedCcPageSize = parsePositiveInt(searchParams.get('cc_page_size'), 20);
        const p = new URLSearchParams();
        if (filterColumn) p.set('filter_column', filterColumn);
        if (filterValue) p.set('filter_value', filterValue);
        p.set('page', String(requestedCcPage));
        p.set('page_size', String(requestedCcPageSize));
        const res = await fetch(`${API_BASE}/admin/context-compress?${p}`, {
          headers: getAuthHeaders(),
        });
        if (res.ok) {
          const data = await res.json();
          setContextCompressItems(data.items ?? []);
          setContextCompressTotal(data.total ?? 0);
          setContextCompressPageMeta({
            page: data.page ?? 1,
            totalPages: data.total_pages ?? 0,
          });
          const eff = data.page;
          if (eff != null && eff !== requestedCcPage) {
            setSearchParams((prev) => {
              const params = new URLSearchParams(prev);
              params.set('cc_page', String(eff));
              return params;
            });
          }
        }
      } catch (error) {
        console.error('加载上下文压缩列表失败:', error);
      } finally {
        setLoading(false);
        endTabLoading('contextCompress');
      }
    },
    [getAuthHeaders, searchParams, setSearchParams, startTabLoading, endTabLoading],
  );

  const openContextCompressDetail = useCallback(
    async (row) => {
      if (!row?.id || !row?.user_id) return;
      const requestId = ++ccDetailRequestRef.current;
      setCcDetail({ open: true, loading: true, error: '', data: null });
      try {
        const p = new URLSearchParams({
          conv_user_id: row.user_id,
          conversation_id: row.id,
        });
        const res = await fetch(`${API_BASE}/admin/context-compress/detail?${p}`, {
          headers: getAuthHeaders(),
        });
        if (!res.ok) {
          const t = await res.text();
          if (requestId !== ccDetailRequestRef.current) return;
          setCcDetail({
            open: true,
            loading: false,
            error: t || `HTTP ${res.status}`,
            data: null,
          });
          return;
        }
        const data = await res.json();
        if (requestId !== ccDetailRequestRef.current) return;
        setCcDetail({ open: true, loading: false, error: '', data });
      } catch (e) {
        if (requestId !== ccDetailRequestRef.current) return;
        setCcDetail({
          open: true,
          loading: false,
          error: e?.message || String(e),
          data: null,
        });
      }
    },
    [getAuthHeaders],
  );

  const closeContextCompressDetail = useCallback(() => {
    // 关闭后使在途请求失效，迟到响应不能重新打开弹层。
    ccDetailRequestRef.current += 1;
    setCcDetail({ open: false, loading: false, error: '', data: null });
  }, []);

  const parseApiErrorDetail = async (res) => {
    try {
      const data = await res.json();
      if (typeof data.detail === 'string') return data.detail;
      if (Array.isArray(data.detail)) {
        return data.detail.map((d) => (typeof d === 'object' && d?.msg ? d.msg : String(d))).join('; ');
      }
    } catch {
      /* ignore */
    }
    return `请求失败 (${res.status})`;
  };

  const loadResourceNodes = useCallback(
    async (opts) => {
      const silent = opts && opts.silent;
      try {
        if (silent) setResourceNodesRefreshing(true);
        else setLoading(true);
        setResourceNodesError('');
        const res = await fetch(`${API_BASE}/admin/resource-nodes`, { headers: getAuthHeaders() });
        if (!res.ok) {
          setResourceNodes([]);
          setResourceNodesError(await parseApiErrorDetail(res));
          return;
        }
        const data = await res.json();
        setResourceNodes(Array.isArray(data.nodes) ? data.nodes : []);
      } catch (e) {
        setResourceNodes([]);
        setResourceNodesError(e?.message || String(e));
      } finally {
        if (silent) setResourceNodesRefreshing(false);
        else setLoading(false);
      }
    },
    [getAuthHeaders],
  );

  /** 模型运行时参数表（GET /admin/model-runtime-params）：在线 flops 模型 + 各自已配参数 */
  const loadModelRuntimeParams = useCallback(async () => {
    setModelParamsLoading(true);
    setModelParamsError('');
    try {
      const res = await fetch(`${API_BASE}/admin/model-runtime-params`, { headers: getAuthHeaders() });
      if (!res.ok) {
        setModelParamsRows([]);
        setModelParamsError(await parseApiErrorDetail(res));
        return;
      }
      const data = await res.json();
      const rows = Array.isArray(data.models) ? data.models : [];
      setModelParamsRows(rows);
      setModelParamsLimits(data.limits || null);
      setModelParamsNote(String(data.note || ''));
      // 表单草稿以服务端值为准重置（空值 = 未配，走下游默认）
      const drafts = {};
      for (const r of rows) {
        const p = r.params || {};
        drafts[r.market_id] = {
          num_ctx: p.num_ctx == null ? '' : String(p.num_ctx),
          temperature: p.temperature == null ? '' : String(p.temperature),
          think_default: p.think_default == null ? '' : String(p.think_default),
        };
      }
      setModelParamsDrafts(drafts);
    } catch (e) {
      setModelParamsRows([]);
      setModelParamsError(e?.message || String(e));
    } finally {
      setModelParamsLoading(false);
    }
  }, [getAuthHeaders]);

  /** 保存单个模型的参数（整条覆盖：空输入 = 清除该项） */
  const saveModelRuntimeParams = useCallback(
    async (marketId) => {
      const d = modelParamsDrafts[marketId] || {};
      setModelParamsSavingId(marketId);
      setModelParamsError('');
      try {
        const res = await fetch(`${API_BASE}/admin/model-runtime-params`, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({
            model_id: marketId,
            num_ctx: String(d.num_ctx || '').trim() === '' ? null : Number(d.num_ctx),
            temperature: String(d.temperature || '').trim() === '' ? null : Number(d.temperature),
            think_default: String(d.think_default || '').trim() === '' ? null : d.think_default === 'true',
          }),
        });
        if (!res.ok) {
          setModelParamsError(await parseApiErrorDetail(res));
          return;
        }
        await loadModelRuntimeParams();
      } catch (e) {
        setModelParamsError(e?.message || String(e));
      } finally {
        setModelParamsSavingId('');
      }
    },
    [getAuthHeaders, modelParamsDrafts, loadModelRuntimeParams],
  );

  const loadClawhubHotCache = useCallback(async (opts) => {
    const silent = opts && opts.silent;
    if (!silent) {
      setClawhubHotCache((s) => ({ ...s, loading: true, error: '' }));
    }
    try {
      const res = await fetch(`${API_BASE}/admin/clawhub-hot-cache`, { headers: getAuthHeaders() });
      if (!res.ok) {
        const errDetail = await parseApiErrorDetail(res);
        setClawhubHotCache((s) => ({
          ...s,
          loading: false,
          data: null,
          error: errDetail,
        }));
        return;
      }
      const data = await res.json();
      setClawhubHotCache((s) => ({ ...s, loading: false, data, error: '' }));
    } catch (e) {
      setClawhubHotCache((s) => ({
        ...s,
        loading: false,
        data: null,
        error: e?.message || String(e),
      }));
    }
  }, [getAuthHeaders]);

  const refreshClawhubHotCache = useCallback(async () => {
    setClawhubHotCache((s) => ({ ...s, refreshLoading: true, error: '' }));
    try {
      const res = await fetch(`${API_BASE}/admin/clawhub-hot-cache/refresh`, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });
      if (res.status === 409) {
        setClawhubHotCache((s) => ({
          ...s,
          refreshLoading: false,
          error: '已有爬取任务进行中，请稍后再试。',
        }));
        return;
      }
      if (!res.ok) {
        const errDetail = await parseApiErrorDetail(res);
        setClawhubHotCache((s) => ({
          ...s,
          refreshLoading: false,
          error: errDetail,
        }));
        return;
      }
      await loadClawhubHotCache({ silent: true });
    } catch (e) {
      setClawhubHotCache((s) => ({
        ...s,
        refreshLoading: false,
        error: e?.message || String(e),
      }));
    } finally {
      setClawhubHotCache((s) => ({ ...s, refreshLoading: false }));
    }
  }, [getAuthHeaders, loadClawhubHotCache]);

  const loadClawhubDetailCache = useCallback(async (opts) => {
    const silent = opts && opts.silent;
    if (!silent) {
      setClawhubDetailCache((s) => ({ ...s, loading: true, error: '' }));
    }
    try {
      const res = await fetch(`${API_BASE}/admin/clawhub-skill-detail-cache`, { headers: getAuthHeaders() });
      if (!res.ok) {
        const errDetail = await parseApiErrorDetail(res);
        setClawhubDetailCache((s) => ({
          ...s,
          loading: false,
          data: null,
          error: errDetail,
        }));
        return;
      }
      const data = await res.json();
      setClawhubDetailCache((s) => ({ ...s, loading: false, data, error: '' }));
    } catch (e) {
      setClawhubDetailCache((s) => ({
        ...s,
        loading: false,
        data: null,
        error: e?.message || String(e),
      }));
    }
  }, [getAuthHeaders]);

  const forceClawhubDetailRefresh = useCallback(async () => {
    const slug = clawhubDetailSlug.trim();
    if (!slug) {
      setClawhubDetailCache((s) => ({ ...s, error: '请填写 skill_slug' }));
      return;
    }
    setClawhubDetailCache((s) => ({
      ...s,
      forceRefreshLoading: true,
      error: '',
      forceResult: null,
    }));
    try {
      const res = await fetch(`${API_BASE}/admin/clawhub-skill-detail-cache/refresh`, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ skill_slug: slug }),
      });
      if (!res.ok) {
        const errDetail = await parseApiErrorDetail(res);
        setClawhubDetailCache((s) => ({
          ...s,
          forceRefreshLoading: false,
          error: errDetail,
        }));
        return;
      }
      const data = await res.json();
      setClawhubDetailCache((s) => ({
        ...s,
        forceRefreshLoading: false,
        forceResult: data,
      }));
      await loadClawhubDetailCache({ silent: true });
    } catch (e) {
      setClawhubDetailCache((s) => ({
        ...s,
        forceRefreshLoading: false,
        error: e?.message || String(e),
      }));
    }
  }, [getAuthHeaders, clawhubDetailSlug, loadClawhubDetailCache]);

  /** 从在线节点聚合可选 Ollama 模型（去重），并记录持有该 tag 的 node_id */
  const resourceNodeModelOptions = useMemo(() => {
    const map = new Map();
    for (const row of resourceNodes) {
      const nid = String(row.node_id || 'unknown').trim() || 'unknown';
      for (const m of row.models || []) {
        const v = String(m).trim();
        if (!v) continue;
        if (!map.has(v)) map.set(v, []);
        const arr = map.get(v);
        if (!arr.includes(nid)) arr.push(nid);
      }
    }
    return Array.from(map.entries())
      .map(([value, nodeIds]) => ({
        value,
        nodeIds,
        nodeLabel: nodeIds.join(' · '),
      }))
      .sort((a, b) => a.value.localeCompare(b.value));
  }, [resourceNodes]);

  useEffect(() => {
    if (activeTab !== 'resourceNodes') return;
    setResourceNodeTestSelectedModel((prev) => {
      const values = resourceNodeModelOptions.map((o) => o.value);
      if (prev && values.includes(prev)) return prev;
      return values[0] || '';
    });
  }, [activeTab, resourceNodeModelOptions]);

  const selectedResourceModelMeta = useMemo(
    () => resourceNodeModelOptions.find((o) => o.value === resourceNodeTestSelectedModel),
    [resourceNodeModelOptions, resourceNodeTestSelectedModel],
  );

  useEffect(() => {
    if (activeTab !== 'resourceNodes') return;
    const ids = selectedResourceModelMeta?.nodeIds || [];
    if (ids.length <= 1) {
      setResourceNodeTestSelectedNodeId('');
    } else {
      setResourceNodeTestSelectedNodeId((prev) =>
        prev && ids.includes(prev) ? prev : ids[0] || '',
      );
    }
  }, [activeTab, resourceNodeTestSelectedModel, selectedResourceModelMeta]);

  /** 仅当多个节点持有该模型时向 ①② 传 node_id */
  const resourceNodeRouteIdFor12 = useMemo(() => {
    const ids = selectedResourceModelMeta?.nodeIds || [];
    if (ids.length <= 1) return '';
    return String(resourceNodeTestSelectedNodeId || '').trim();
  }, [selectedResourceModelMeta, resourceNodeTestSelectedNodeId]);

  const fetchResourceNodeTest = useCallback(
    async (ollamaModel, routeNodeId) => {
      const m = String(ollamaModel || '').trim();
      const nid = String(routeNodeId || '').trim();
      const body = {};
      if (m) body.model = m;
      if (nid) body.node_id = nid;
      const res = await fetch(`${API_BASE}/admin/resource-nodes/test-chat`, {
        method: 'POST',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(body),
      });
      let data = {};
      try {
        data = await res.json();
      } catch {
        data = {};
      }
      if (!res.ok) {
        return {
          ok: false,
          error:
            typeof data.detail === 'string' ? data.detail : `请求失败 (${res.status})`,
        };
      }
      return data;
    },
    [getAuthHeaders],
  );

  const fetchLlmGatewayTest = useCallback(
    async (ollamaModel, routeNodeId) => {
      const m = String(ollamaModel || '').trim();
      const nid = String(routeNodeId || '').trim();
      const body = {};
      if (m) body.model = `openai/${m}`;
      if (nid) body.node_id = nid;
      const res = await fetch(`${API_BASE}/admin/llm-gateway/test-chat`, {
        method: 'POST',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(body),
      });
      let data = {};
      try {
        data = await res.json();
      } catch {
        data = {};
      }
      if (!res.ok) {
        return {
          ok: false,
          error:
            typeof data.detail === 'string' ? data.detail : `请求失败 (${res.status})`,
        };
      }
      return data;
    },
    [getAuthHeaders],
  );

  const fetchLitellmTest = useCallback(
    async (ollamaModel) => {
      const m = String(ollamaModel || '').trim();
      const logicalId = m.startsWith('flops/') ? m : m ? `flops/${m}` : '';
      const res = await fetch(`${API_BASE}/admin/llm-gateway/test-litellm`, {
        method: 'POST',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(logicalId ? { logical_model_id: logicalId } : {}),
      });
      let data = {};
      try {
        data = await res.json();
      } catch {
        data = {};
      }
      if (!res.ok) {
        return {
          ok: false,
          error:
            typeof data.detail === 'string' ? data.detail : `请求失败 (${res.status})`,
        };
      }
      return data;
    },
    [getAuthHeaders],
  );

  /** 经服务端走 Resource Node → Ollama（流式聚合），使用当前下拉的模型名 */
  const runResourceNodeTestChat = useCallback(async () => {
    setResourceNodeTestLoading(true);
    setResourceNodeTestResult(null);
    try {
      const m = resourceNodeTestSelectedModel.trim();
      if (!m) {
        setResourceNodeTestResult({ ok: false, error: '请先在上方选择要测试的 Ollama 模型' });
        return;
      }
      setResourceNodeTestResult(await fetchResourceNodeTest(m, resourceNodeRouteIdFor12));
    } catch (e) {
      setResourceNodeTestResult({ ok: false, error: e?.message || String(e) });
    } finally {
      setResourceNodeTestLoading(false);
    }
  }, [fetchResourceNodeTest, resourceNodeTestSelectedModel, resourceNodeRouteIdFor12]);

  /** 进程内走 /api/llm/v1/chat/completions（与 LiteLLM 路径一致） */
  const runLlmGatewayTestChat = useCallback(async () => {
    setLlmGatewayTestLoading(true);
    setLlmGatewayTestResult(null);
    try {
      const m = resourceNodeTestSelectedModel.trim();
      if (!m) {
        setLlmGatewayTestResult({ ok: false, error: '请先在上方选择要测试的 Ollama 模型' });
        return;
      }
      setLlmGatewayTestResult(await fetchLlmGatewayTest(m, resourceNodeRouteIdFor12));
    } catch (e) {
      setLlmGatewayTestResult({ ok: false, error: e?.message || String(e) });
    } finally {
      setLlmGatewayTestLoading(false);
    }
  }, [fetchLlmGatewayTest, resourceNodeTestSelectedModel, resourceNodeRouteIdFor12]);

  /** litellm.acompletion(stream) 主对话同款入口 */
  const runLitellmTestChat = useCallback(async () => {
    setLitellmTestLoading(true);
    setLitellmTestResult(null);
    try {
      const m = resourceNodeTestSelectedModel.trim();
      if (!m) {
        setLitellmTestResult({ ok: false, error: '请先在上方选择要测试的 Ollama 模型' });
        return;
      }
      setLitellmTestResult(await fetchLitellmTest(m));
    } catch (e) {
      setLitellmTestResult({ ok: false, error: e?.message || String(e) });
    } finally {
      setLitellmTestLoading(false);
    }
  }, [fetchLitellmTest, resourceNodeTestSelectedModel]);

  /** 按同一模型顺序跑三级（用于快速对比哪一截断了） */
  const runResourcePipelineAll = useCallback(async () => {
    const m = resourceNodeTestSelectedModel.trim();
    if (!m) {
      const err = { ok: false, error: '请先在上方选择要测试的 Ollama 模型' };
      setResourceNodeTestResult(err);
      setLlmGatewayTestResult(err);
      setLitellmTestResult(err);
      return;
    }
    setPipelineRunAllLoading(true);
    setResourceNodeTestResult(null);
    setLlmGatewayTestResult(null);
    setLitellmTestResult(null);
    try {
      setResourceNodeTestResult(await fetchResourceNodeTest(m, resourceNodeRouteIdFor12));
      setLlmGatewayTestResult(await fetchLlmGatewayTest(m, resourceNodeRouteIdFor12));
      setLitellmTestResult(await fetchLitellmTest(m));
    } catch (e) {
      setLitellmTestResult({ ok: false, error: e?.message || String(e) });
    } finally {
      setPipelineRunAllLoading(false);
    }
  }, [
    fetchLitellmTest,
    fetchLlmGatewayTest,
    fetchResourceNodeTest,
    resourceNodeTestSelectedModel,
    resourceNodeRouteIdFor12,
  ]);

  // 加载数据的函数：按 tab 懒加载，命中签名缓存直接跳过；columnWidths 仅在首次需要时拉一次。
  // 调用方需要强制刷新（如批量删除后）时传 { force: true }。
  const loadData = useCallback(
    async (tab, filterColumn, filterValue, { force = false } = {}) => {
      let usersRequest = null;
      try {
        const filterParams = new URLSearchParams();
        if (filterColumn) filterParams.set('filter_column', filterColumn);
        if (filterValue) filterParams.set('filter_value', filterValue);
        const filterQs = filterParams.toString();

        // 计算本次目标 tab 的签名（过滤 + 当前 tab 自己的翻页参数）。
        const requestedConvPage = parsePositiveInt(searchParams.get('conv_page'), 1);
        const requestedConvPageSize = parsePositiveInt(searchParams.get('conv_page_size'), 20);
        const requestedMsgPage = parsePositiveInt(searchParams.get('msg_page'), 1);
        const requestedMsgPageSize = parsePositiveInt(searchParams.get('msg_page_size'), 50);

        let signature = null;
        if (tab === 'users') {
          signature = `u:${filterColumn || ''}:${filterValue || ''}`;
        } else if (tab === 'conversations') {
          signature = `c:${filterColumn || ''}:${filterValue || ''}:${requestedConvPage}:${requestedConvPageSize}`;
        } else if (tab === 'messages') {
          signature = `m:${filterColumn || ''}:${filterValue || ''}:${requestedMsgPage}:${requestedMsgPageSize}`;
        }

        const needsTabFetch =
          !!signature && (force || loadedSignaturesRef.current[tab] !== signature);
        const needsColumnWidthsFetch = !loadedSignaturesRef.current.columnWidths;

        if (!needsTabFetch && !needsColumnWidthsFetch) {
          // 全部命中缓存，直接返回（loading 不动）
          return;
        }

        setLoading(true);
        // 同步在当前 tab 上点起骨架行（如果是 ADMIN_SKELETON_TABS 之一），3s 后追加"耐心等待…"提示
        if (needsTabFetch && ADMIN_SKELETON_TABS.includes(tab)) {
          startTabLoading(tab);
        }

        const fetchPromises = [];
        const tasks = [];

        if (needsTabFetch && tab === 'users') {
          usersRequest = ++usersRequestRef.current;
          loadedSignaturesRef.current.users = null;
          const usersSuffix = filterQs ? `?${filterQs}` : '';
          fetchPromises.push(
            fetch(`${API_BASE}/admin/users${usersSuffix}`, { headers: getAuthHeaders() }),
          );
          tasks.push('users');
        } else if (needsTabFetch && tab === 'conversations') {
          const convParams = new URLSearchParams(filterParams);
          convParams.set('page', String(requestedConvPage));
          convParams.set('page_size', String(requestedConvPageSize));
          fetchPromises.push(
            fetch(`${API_BASE}/admin/conversations?${convParams.toString()}`, {
              headers: getAuthHeaders(),
            }),
          );
          tasks.push('conversations');
        } else if (needsTabFetch && tab === 'messages') {
          const msgParams = new URLSearchParams(filterParams);
          msgParams.set('page', String(requestedMsgPage));
          msgParams.set('page_size', String(requestedMsgPageSize));
          fetchPromises.push(
            fetch(`${API_BASE}/admin/messages?${msgParams.toString()}`, {
              headers: getAuthHeaders(),
            }),
          );
          tasks.push('messages');
        }

        if (needsColumnWidthsFetch) {
          fetchPromises.push(
            fetch(`${API_BASE}/admin/column-widths`, { headers: getAuthHeaders() }),
          );
          tasks.push('columnWidths');
        }

        const responses = await Promise.all(fetchPromises);

        for (let i = 0; i < responses.length; i++) {
          const resp = responses[i];
          const task = tasks[i];
          if (!resp.ok) continue;

          if (task === 'users') {
            const usersData = await resp.json();
            if (usersRequest !== usersRequestRef.current) continue;
            setUsers(usersData);
            loadedSignaturesRef.current.users = signature;
          } else if (task === 'conversations') {
            const conversationsData = await resp.json();
            if (Array.isArray(conversationsData)) {
              setConversations([]);
              setConversationsTotal(0);
              setConversationsPageMeta({ page: 1, totalPages: 0 });
            } else {
              setConversations(conversationsData.items ?? []);
              setConversationsTotal(conversationsData.total ?? 0);
              setConversationsPageMeta({
                page: conversationsData.page ?? 1,
                totalPages: conversationsData.total_pages ?? 0,
              });
              const eff = conversationsData.page;
              if (eff != null && eff !== requestedConvPage) {
                setSearchParams((prev) => {
                  const params = new URLSearchParams(prev);
                  params.set('conv_page', String(eff));
                  return params;
                });
              }
            }
            loadedSignaturesRef.current.conversations = signature;
          } else if (task === 'messages') {
            const messagesData = await resp.json();
            if (Array.isArray(messagesData)) {
              setMessages([]);
              setMessagesTotal(0);
              setMessagesPageMeta({ page: 1, totalPages: 0 });
            } else {
              setMessages(messagesData.items ?? []);
              setMessagesTotal(messagesData.total ?? 0);
              setMessagesPageMeta({
                page: messagesData.page ?? 1,
                totalPages: messagesData.total_pages ?? 0,
              });
              const eff = messagesData.page;
              if (eff != null && eff !== requestedMsgPage) {
                setSearchParams((prev) => {
                  const params = new URLSearchParams(prev);
                  params.set('msg_page', String(eff));
                  return params;
                });
              }
            }
            loadedSignaturesRef.current.messages = signature;
          } else if (task === 'columnWidths') {
            const columnWidthsData = await resp.json();
            if (Object.keys(columnWidthsData).length > 0) {
              setColumnWidths(columnWidthsData);
            }
            loadedSignaturesRef.current.columnWidths = true;
          }
        }
      } catch (error) {
        console.error('加载数据失败:', error);
      } finally {
        if (usersRequest === null || usersRequest === usersRequestRef.current) {
          setLoading(false);
          if (ADMIN_SKELETON_TABS.includes(tab)) {
            endTabLoading(tab);
          }
        }
      }
    },
    [getAuthHeaders, searchParams, setSearchParams, startTabLoading, endTabLoading],
  );

  /** 只在 Flops 内建浏览器里存在（顶层 frame）；普通浏览器 / iframe 里为 false → 不渲染「查看源码」。
   *  协议见 FlopsDesktop/docs/cobrowser-web-api.md（window.flops.showDocument，形状同 LSP window/showDocument）。 */
  const flopsShowDocumentAvailable =
    typeof window !== 'undefined' && typeof window.flops?.showDocument === 'function';
  /** catalog 的 source 块：{ file, line, model_lines, device_id, device_name, device_visible, device_online }。
   *  device_id 只来自服务器 config.py 的 SERVER_EXECUTOR_DEVICE_ID；没配就是空串 → 调用时不传 deviceId。 */
  const visionSource = visionCatalog?.source || null;
  /** 配了 device_id 但它不在当前管理员名下（或离线）：客户端会静默忽略这个 deviceId、退回按标签页所在设备解析，
   *  那会打开错误机器上的目录选择框 —— 所以直接禁用并说明原因。没配 device_id 时不涉及这项判断。 */
  const visionSourceDeviceBlocked =
    !!visionSource?.device_id && (!visionSource.device_visible || !visionSource.device_online);
  const visionSourceDisabledReason = !visionSource?.file
    ? '服务端未返回源码位置'
    : visionSource.device_id && !visionSource.device_visible
      ? `服务器执行端 ${visionSource.device_id} 不在你的设备列表里（需用你的账号登录该执行端）`
      : visionSource.device_id && !visionSource.device_online
        ? `服务器执行端 ${visionSource.device_name || visionSource.device_id} 当前离线`
        : '';
  /** 在 Flops 的 Cocoder 里打开模型配置源码（服务器仓库里的 model_config.py），line 为 1 基行号（可空）。 */
  const openVisionSource = useCallback(
    async (line) => {
      if (!flopsShowDocumentAvailable || !visionSource?.file || visionSourceDeviceBlocked) return;
      setVisionSourceJump({ busy: true, msg: '请在 Flops 里确认…' });
      try {
        const params = { path: visionSource.file };
        if (visionSource.device_id) params.deviceId = visionSource.device_id;
        const ln = Number(line);
        if (Number.isFinite(ln) && ln >= 1) {
          // 协议是零基行号（同 LSP）；后端给的是 1 基
          params.selection = { start: { line: ln - 1, character: 0 }, end: { line: ln - 1, character: 0 } };
        }
        const res = await window.flops.showDocument(params);
        let msg;
        if (res?.success) msg = '已在 Cocoder 中打开';
        else if (res?.reason === 'declined') msg = '未打开（未确认）';
        else if (res?.reason === 'busy') msg = '上一个请求还在等待确认';
        else if (res?.reason === 'timeout') msg = '等待确认超时';
        else if (res?.reason === 'not-found') msg = '服务器上不存在该文件';
        else msg = `无法打开：${res?.reason || 'unknown'}`;
        setVisionSourceJump({ busy: false, msg });
      } catch {
        setVisionSourceJump({ busy: false, msg: '无法打开' });
      }
    },
    [flopsShowDocumentAvailable, visionSource, visionSourceDeviceBlocked],
  );
  // 结果提示几秒后自动消失，别一直挂在工具条上
  useEffect(() => {
    if (!visionSourceJump.msg || visionSourceJump.busy) return undefined;
    const t = setTimeout(() => setVisionSourceJump({ busy: false, msg: '' }), 4000);
    return () => clearTimeout(t);
  }, [visionSourceJump]);

  const loadVisionCatalog = useCallback(async () => {
    setVisionCatalogLoading(true);
    setVisionCatalogError('');
    try {
      const [catalogRes, rowStateRes] = await Promise.all([
        fetch(`${API_BASE}/admin/vision-test/catalog`, { headers: getAuthHeaders() }),
        // 跨浏览器共享的"上次测试详情"——服务端权威，覆盖 localStorage 缓存。
        // 失败不致命，下面 try/catch 兜住，仍能看到 catalog。
        fetch(`${API_BASE}/admin/vision-test/row-state`, { headers: getAuthHeaders() }).catch(
          () => null,
        ),
      ]);
      let data = {};
      try {
        data = await catalogRes.json();
      } catch {
        data = {};
      }
      if (!catalogRes.ok) {
        setVisionCatalog(null);
        setVisionCatalogError(
          typeof data.detail === 'string' ? data.detail : `请求失败 (${catalogRes.status})`,
        );
        return;
      }
      setVisionCatalog(data);
      if (rowStateRes && rowStateRes.ok) {
        try {
          const rowData = await rowStateRes.json();
          const models = rowData && typeof rowData === 'object' ? rowData.models : null;
          if (models && typeof models === 'object') {
            // 服务端为权威：直接用 server 数据替换。loading 态服务端不存（_persist 只在 done 时写），
            // 所以这里也不会卡住任何测试。
            setVisionRowState(models);
          }
        } catch {
          // ignore — 解析失败就保留 localStorage 的兜底数据
        }
      }
    } catch (err) {
      setVisionCatalog(null);
      setVisionCatalogError(err?.message || String(err));
    } finally {
      setVisionCatalogLoading(false);
    }
  }, [getAuthHeaders]);

  const runVisionTestsParallelForModel = useCallback(
    async (modelId) => {
      const id = String(modelId || '').trim();
      if (!id) return;
      setVisionRowState((p) => ({ ...p, [id]: { status: 'loading' } }));
      const headers = {
        ...getAuthHeaders(),
        'Content-Type': 'application/json',
      };
      // 同一次点击 = 同一个 click_batch_id；后端用它当 llm_logs 子目录名，把这一次的 6 个分项归档到一起。
      const stamp = new Date().toISOString().slice(0, 16).replace(/\D/g, '');
      const safeModelId = id.replace(/[^a-zA-Z0-9._-]/g, '_').replace(/^_+|_+$/g, '');
      const clickBatchId = `${safeModelId}_${stamp}`;
      const baseBody = {
        model_id: id,
        simulate_full_agent_context: visionSimulateFullAgent,
        save_llm_logs: visionSaveLlmLogs,
        click_batch_id: clickBatchId,
      };
      const runOne = async (testKind) => {
        const res = await fetch(`${API_BASE}/admin/vision-test/run`, {
          method: 'POST',
          headers,
          body: JSON.stringify({ ...baseBody, test_kind: testKind }),
        });
        let data = {};
        try {
          data = await res.json();
        } catch {
          data = {};
        }
        return { testKind, resOk: res.ok, data };
      };
      try {
        // SIWC/Codex 单独验证普通思考；其它渠道继续用原有双题同时推断两项能力。
        const separateThinking = ['siwc/', 'codex/'].some(prefix => marketIdOf(id).startsWith(prefix));
        const [basic, img, txt, thkA, thkD, thk] = await Promise.all([
          runOne('basic_text'),
          runOne('image_understanding'),
          runOne('text_reading'),
          runOne('thinking_adaptive'),
          runOne('thinking_disabled'),
          ...(separateThinking ? [runOne('thinking')] : []),
        ]);
        const toBranch = (r) => {
          if (!r.resOk) {
            const msg =
              typeof r.data?.detail === 'string'
                ? r.data.detail
                : `请求失败（${LABEL_BY_KIND[r.testKind] || r.testKind}）`;
            return { status: 'error', message: msg };
          }
          return { status: 'done', data: r.data };
        };
        setVisionRowState((p) => ({
          ...p,
          [id]: {
            status: 'done',
            basic: toBranch(basic),
            image: toBranch(img),
            text: toBranch(txt),
            ...(thk ? { thinking: toBranch(thk) } : {}),
            thinkingBoth: toBranch(thkA),
            thinkingDisabled: toBranch(thkD),
          },
        }));
        setVisionCatalog((prev) => {
          if (!prev?.models) return prev;
          return {
            ...prev,
            models: prev.models.map((r) => {
              if (r.model_id !== id) return r;
              let next = r;
              if (basic.resOk) next = mergeVisionCatalogCapabilityRow(next, basic.data);
              if (img.resOk) next = mergeVisionCatalogCapabilityRow(next, img.data);
              if (txt.resOk) next = mergeVisionCatalogCapabilityRow(next, txt.data);
              if (thk?.resOk) next = mergeVisionCatalogCapabilityRow(next, thk.data);
              if (thkA.resOk) next = mergeVisionCatalogCapabilityRow(next, thkA.data);
              if (thkD.resOk) next = mergeVisionCatalogCapabilityRow(next, thkD.data);
              return next;
            }),
          };
        });
      } catch (err) {
        setVisionRowState((p) => ({
          ...p,
          [id]: { status: 'error', message: err?.message || String(err) },
        }));
      }
    },
    [getAuthHeaders, visionSimulateFullAgent, visionSaveLlmLogs],
  );

  /** 单分项重测：只把该分支改成 loading，其它分支保留；测完只写回该分支 + 同步 catalog 行。 */
  const runVisionTestSingleForModel = useCallback(
    async (modelId, testKind) => {
      const id = String(modelId || '').trim();
      const branchKey = BRANCH_BY_KIND[testKind];
      if (!id || !branchKey) return;
      const headers = {
        ...getAuthHeaders(),
        'Content-Type': 'application/json',
      };
      const stamp = new Date().toISOString().slice(0, 16).replace(/\D/g, '');
      const safeModelId = id.replace(/[^a-zA-Z0-9._-]/g, '_').replace(/^_+|_+$/g, '');
      const clickBatchId = `${safeModelId}_${stamp}_${testKind}`;
      // 只把该分支变 loading，其它分支保留旧值；整行 status 也维持 done（如果之前是 done）。
      setVisionRowState((p) => {
        const prevRow = p[id];
        const baseRow = prevRow && prevRow.status === 'done' ? prevRow : { status: 'done' };
        return {
          ...p,
          [id]: {
            ...baseRow,
            status: 'done',
            [branchKey]: { status: 'loading' },
          },
        };
      });
      try {
        const res = await fetch(`${API_BASE}/admin/vision-test/run`, {
          method: 'POST',
          headers,
          body: JSON.stringify({
            model_id: id,
            test_kind: testKind,
            simulate_full_agent_context: visionSimulateFullAgent,
            save_llm_logs: visionSaveLlmLogs,
            click_batch_id: clickBatchId,
          }),
        });
        let data = {};
        try {
          data = await res.json();
        } catch {
          data = {};
        }
        const branchVal = res.ok
          ? { status: 'done', data }
          : {
              status: 'error',
              message:
                typeof data?.detail === 'string'
                  ? data.detail
                  : `请求失败（${LABEL_BY_KIND[testKind] || testKind}）`,
            };
        setVisionRowState((p) => ({
          ...p,
          [id]: { ...(p[id] || { status: 'done' }), status: 'done', [branchKey]: branchVal },
        }));
        if (res.ok) {
          setVisionCatalog((prev) => {
            if (!prev?.models) return prev;
            return {
              ...prev,
              models: prev.models.map((r) =>
                r.model_id === id ? mergeVisionCatalogCapabilityRow(r, data) : r,
              ),
            };
          });
        }
      } catch (err) {
        setVisionRowState((p) => ({
          ...p,
          [id]: {
            ...(p[id] || { status: 'done' }),
            status: 'done',
            [branchKey]: { status: 'error', message: err?.message || String(err) },
          },
        }));
      }
    },
    [getAuthHeaders, visionSimulateFullAgent, visionSaveLlmLogs],
  );

  const refreshAdminUsersList = useCallback(async () => {
    const uf = filters.users;
    const filterParams = new URLSearchParams();
    if (uf.column) filterParams.set('filter_column', uf.column);
    if (uf.value) filterParams.set('filter_value', uf.value);
    const usersQs = filterParams.toString();
    const listRes = await fetch(`${API_BASE}/admin/users${usersQs ? `?${usersQs}` : ''}`, {
      headers: getAuthHeaders(),
    });
    if (listRes.ok) {
      setUsers(await listRes.json());
    }
  }, [filters.users, getAuthHeaders]);

  useEffect(() => {
    if (!user || !ADMIN_USER_IDS.includes(user.id)) {
      navigate('/');
      return;
    }
    // 各 tab 数据加载与 URL 更新统一由下方「当筛选条件或 tab 变化」的 effect 处理，避免与 searchParams 同 mount 时双请求一错一对
    return () => {
      document.removeEventListener('mousemove', handleResizeMove);
      document.removeEventListener('mouseup', handleResizeEnd);
      document.body.style.cursor = '';
      document.body.style.userSelect = '';
      if (saveTimeoutRef.current) {
        clearTimeout(saveTimeoutRef.current);
      }
    };
  }, [user, navigate, handleResizeMove, handleResizeEnd]);

  // 当筛选条件或tab变化时重新加载数据
  useEffect(() => {
    if (!user || !ADMIN_USER_IDS.includes(user.id)) return;

    const currentFilter = filters[activeTab];
    const filterColumn = (currentFilter && currentFilter.column) || '';
    const filterValue = (currentFilter && currentFilter.value) || '';

    // 整页 spinner 默认关掉：只有 loadData / loadContextCompress / loadResourceNodes 会在自身开头
    // 同步置回 true（React 18 在本 effect 内批处理，数据表 tab 无空表闪烁）。否则直接刷新进
    // visionTest / clawhubHot / 各 release tab 时，loading 初值 true 永不被清，整页卡在「加载中…」。
    setLoading(false);

    if (activeTab === 'desktop') {
      loadDesktopReleases();
    } else if (activeTab === 'android') {
      loadAndroidReleases();
    } else if (activeTab === 'cli') {
      loadCliReleases();
    } else if (activeTab === 'rnDesktop') {
      loadRnDesktopReleases();
    } else if (activeTab === 'rnCli') {
      loadRnCliReleases();
    } else if (activeTab === 'resourceNodes') {
      loadResourceNodes();
      loadModelRuntimeParams();
    } else if (activeTab === 'clawhubHot') {
      loadClawhubHotCache();
      loadClawhubDetailCache();
    } else if (activeTab === 'contextCompress') {
      loadContextCompress(filterColumn, filterValue);
    } else if (activeTab === 'visionTest') {
      loadVisionCatalog();
    } else if (activeTab === 'llmAnalytics' || activeTab === 'flopsHub' || activeTab === 'server' || activeTab === 'subscriptionEntitlements') {
      // 自管面板（FlopsHubAdminPanel / 服务器管理）各自在面板内拉数据，不走 loadData，
      // 也就保持上面默认的 setLoading(false)，避免触发 4 个无关的 users/conversations 查询。
    } else {
      loadData(activeTab, filterColumn, filterValue);
    }
    updateSearchParams(activeTab, filterColumn, filterValue);
  }, [
    activeTab,
    filters,
    user,
    loadDesktopReleases,
    loadAndroidReleases,
    loadCliReleases,
    loadRnDesktopReleases,
    loadRnCliReleases,
    loadResourceNodes,
    loadModelRuntimeParams,
    loadClawhubHotCache,
    loadClawhubDetailCache,
    loadContextCompress,
    loadVisionCatalog,
    loadData,
    updateSearchParams,
  ]);

  const handleBackToHome = () => {
    navigate('/');
  };

  const formatDate = (dateString) => {
    return formatUserDateTime(dateString, timeZone, {
      year: 'numeric',
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    });
  };

  const handleShowSource = (data) => {
    setModalContent(JSON.stringify(data, null, 2));
    setModalOpen(true);
    // 用户记录才会带 password_envelope；conversation / message 不会
    setSourceEnvelope((data && typeof data === 'object' && typeof data.password_envelope === 'string')
      ? data.password_envelope : null);
  };

  const handleExportEnvelope = useCallback(async () => {
    if (!sourceEnvelope) return;
    try {
      await navigator.clipboard.writeText(sourceEnvelope);
      setEnvelopeCopied(true);
      setTimeout(() => setEnvelopeCopied(false), 2000);
    } catch (e) {
      // 极少出现（如非 secure context）；用户可以从源码弹窗里手动复制 password_envelope 字段
      alert(`复制失败：${e && e.message ? e.message : String(e)}`);
    }
  }, [sourceEnvelope]);


  const [llmHistoryExportLoading, setLlmHistoryExportLoading] = useState(false);

  /** export_mode: expanded=无摘要全量；llm_projection=与在线 chat 相同（含上下文压缩投影） */
  const downloadConversationLlmHistoryJson = useCallback(
    async (conversationId, exportMode = 'expanded') => {
      const cid = String(conversationId || '').trim();
      if (!cid) return;
      const mode = exportMode === 'llm_projection' ? 'llm_projection' : 'expanded';
      setLlmHistoryExportLoading(true);
      try {
        const qs = new URLSearchParams({ conversation_id: cid, export_mode: mode });
        const res = await fetch(`${API_BASE}/admin/conversation-llm-history-export?${qs.toString()}`, {
          headers: getAuthHeaders(),
        });
        if (!res.ok) {
          const t = await res.text();
          throw new Error(t || `HTTP ${res.status}`);
        }
        const data = await res.json();
        const text = JSON.stringify(data, null, 2);
        const blob = new Blob([text], { type: 'application/json;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        const fileTag = mode === 'llm_projection' ? 'as-llm' : 'expanded';
        a.download = `conversation-${cid}-llm-history-${fileTag}.json`;
        a.rel = 'noopener';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);
      } catch (e) {
        console.error(e);
        alert(e?.message || String(e));
      } finally {
        setLlmHistoryExportLoading(false);
      }
    },
    [getAuthHeaders],
  );

  const handleCloseModal = () => {
    setModalOpen(false);
    setModalContent('');
  };

  const openCreateUserModal = () => {
    setCreateUserForm({ id: '', password: '', nickname: '' });
    setCreateUserError('');
    setCreateUserModalOpen(true);
  };

  const closeCreateUserModal = () => {
    setCreateUserModalOpen(false);
    setCreateUserError('');
    setCreateUserSubmitting(false);
  };

  const handleCreateUserSubmit = async (e) => {
    e.preventDefault();
    setCreateUserError('');
    const id = createUserForm.id.trim();
    const password = createUserForm.password;
    const nickname = createUserForm.nickname.trim();
    if (!id) {
      setCreateUserError('请填写用户 ID');
      return;
    }
    if (!password) {
      setCreateUserError('请填写密码');
      return;
    }
    setCreateUserSubmitting(true);
    try {
      const res = await fetch(`${API_BASE}/admin/users`, {
        method: 'POST',
        headers: {
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          id,
          password,
          ...(nickname ? { nickname } : {}),
        }),
      });
      if (!res.ok) {
        setCreateUserError(await parseApiErrorDetail(res));
        return;
      }
      const uf = filters.users;
      const filterParams = new URLSearchParams();
      if (uf.column) filterParams.set('filter_column', uf.column);
      if (uf.value) filterParams.set('filter_value', uf.value);
      const usersQs = filterParams.toString();
      const listRes = await fetch(`${API_BASE}/admin/users${usersQs ? `?${usersQs}` : ''}`, {
        headers: getAuthHeaders(),
      });
      if (listRes.ok) {
        const usersData = await listRes.json();
        setUsers(usersData);
      }
      closeCreateUserModal();
    } catch (err) {
      setCreateUserError(err?.message || String(err));
    } finally {
      setCreateUserSubmitting(false);
    }
  };

  // 处理筛选变化
  const handleFilterChange = (tab, column, value, { expand = true } = {}) => {
    setFilters((prev) => ({
      ...prev,
      [tab]: { column, value },
    }));
    setSearchParams((prev) => {
      const params = new URLSearchParams(prev);
      params.set('conv_page', '1');
      params.set('msg_page', '1');
      params.set('cc_page', '1');
      return params;
    });
    // 如果有筛选条件，自动展开
    if (expand && (column || value)) {
      setFilterExpanded(true);
    }
  };

  // 切换筛选器展开/折叠
  const toggleFilter = () => {
    setFilterExpanded(!filterExpanded);
  };

  // 处理tab切换
  const handleTabChange = (tab) => {
    setActiveTab(tab);
    const tabFilters = filters[tab];
    // 如果新tab没有筛选条件，折叠筛选器
    if (!tabFilters || (!tabFilters.column && !tabFilters.value)) {
      setFilterExpanded(false);
    } else {
      setFilterExpanded(true);
    }
    // 清空选择
    setSelectedItems((prev) => ({
      ...prev,
      [tab]: new Set(),
    }));
    updateSearchParams(tab, tabFilters ? tabFilters.column : '', tabFilters ? tabFilters.value : '');
  };

  const toggleNavGroup = (groupId) => {
    // 当前页入口不能被收起，避免导航丢失当前上下文。
    if (groupId === adminNavGroupForTab(activeTab)) return;
    setExpandedNavGroups((previous) => {
      const next = new Set(previous);
      if (next.has(groupId)) next.delete(groupId);
      else next.add(groupId);
      return next;
    });
  };

  useEffect(() => {
    try {
      window.localStorage?.setItem(
        ADMIN_SIDEBAR_GROUPS_LS_KEY,
        JSON.stringify([...expandedNavGroups]),
      );
    } catch {
      // 隐私模式 / 配额异常时保留当前内存态，不影响导航。
    }
  }, [expandedNavGroups]);

  // 处理查看对话内容
  const handleViewConversationMessages = (conversationId) => {
    setActiveTab('messages');
    handleFilterChange('messages', 'conversation_id', conversationId);
    updateSearchParams('messages', 'conversation_id', conversationId);
  };

  // 处理单项选择
  const handleItemSelect = (tab, itemId, checked) => {
    setSelectedItems((prev) => {
      const newSet = new Set(prev[tab]);
      if (checked) {
        newSet.add(itemId);
      } else {
        newSet.delete(itemId);
      }
      return {
        ...prev,
        [tab]: newSet,
      };
    });
  };

  // 处理全选/取消全选
  const handleSelectAll = (tab, items, checked) => {
    setSelectedItems((prev) => {
      const newSet = checked ? new Set(items.map(item => item.id)) : new Set();
      return {
        ...prev,
        [tab]: newSet,
      };
    });
  };

  // 批量删除（仅对话表）
  const handleBatchDelete = async () => {
    if (activeTab !== 'conversations') return;
    
    const selectedIds = Array.from(selectedItems.conversations);
    if (selectedIds.length === 0) return;

    if (!confirm(`确定要删除选中的 ${selectedIds.length} 个对话吗？`)) return;

    // 如果超过一个，显示进度条
    const showProgress = selectedIds.length > 1;
    if (showProgress) {
      setDeleteProgress({
        show: true,
        current: 0,
        total: selectedIds.length,
      });
    }

    try {
      // 逐个删除
      for (let i = 0; i < selectedIds.length; i++) {
        const conversationId = selectedIds[i];
        try {
          const response = await fetch(`${API_BASE}/conversations/${conversationId}`, {
            method: 'DELETE',
            headers: getAuthHeaders(),
          });
          if (!response.ok) {
            console.error(`删除对话 ${conversationId} 失败`);
          }
        } catch (error) {
          console.error(`删除对话 ${conversationId} 时出错:`, error);
        }
        
        // 更新进度
        if (showProgress) {
          setDeleteProgress({
            show: true,
            current: i + 1,
            total: selectedIds.length,
          });
        }
      }

      // 清空选择
      setSelectedItems((prev) => ({
        ...prev,
        conversations: new Set(),
      }));

      // 隐藏进度条
      if (showProgress) {
        setDeleteProgress({
          show: false,
          current: 0,
          total: 0,
        });
      }

      // 重新加载数据（force 跳过 loadData 的签名缓存，确保删除后看到最新结果）
      const currentFilter = filters[activeTab];
      await loadData(activeTab, currentFilter.column, currentFilter.value, { force: true });
    } catch (error) {
      console.error('批量删除失败:', error);
      // 出错时也隐藏进度条
      setDeleteProgress({
        show: false,
        current: 0,
        total: 0,
      });
    }
  };

  // 获取当前选中的数量（桌面端等无多选的 tab 无 selectedItems[tab]，返回 0）
  const getSelectedCount = (tab) => {
    const set = selectedItems[tab];
    return set ? set.size : 0;
  };

  // 获取列宽
  const getColumnWidth = useCallback((tableType, columnIndex) => {
    if (
      columnIndex === 0 &&
      (tableType === 'users' || tableType === 'conversations' || tableType === 'messages')
    ) {
      return CHECKBOX_COLUMN_WIDTH;
    }
    const key = `${tableType}-${columnIndex}`;
    return columnWidths[key] || DEFAULT_COLUMN_WIDTH;
  }, [columnWidths]);

  const getSelectionTableCellStyle = (tableType, col, columnIndex) => {
    const w = getColumnWidth(tableType, columnIndex);
    const style = { width: `${w}px`, minWidth: `${w}px` };
    if (col.key === 'checkbox') {
      style.maxWidth = `${w}px`;
    }
    return style;
  };

  // 开始拖拽
  const handleResizeStart = (e, tableType, columnIndex) => {
    e.preventDefault();
    e.stopPropagation();
    if (
      columnIndex === 0 &&
      (tableType === 'users' || tableType === 'conversations' || tableType === 'messages')
    ) {
      return;
    }
    
    const startWidth = getColumnWidth(tableType, columnIndex);
    draggingRef.current = {
      isDragging: true,
      tableType,
      columnIndex,
      startX: e.clientX,
      startWidth,
    };

    document.addEventListener('mousemove', handleResizeMove);
    document.addEventListener('mouseup', handleResizeEnd);
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';
  };

  // 用户列表列配置
  const handleSetSubscriptionTier = useCallback(
    async (targetUser, nextTier) => {
      const prevTier = targetUser.subscription_tier || 'none';
      // 乐观更新
      setUsers((prev) =>
        prev.map((x) =>
          x.id === targetUser.id
            ? { ...x, subscription_tier: nextTier, official_subscription: nextTier !== 'none' }
            : x,
        ),
      );
      try {
        const res = await fetch(`${API_BASE}/admin/official-subscription`, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ user_id: targetUser.id, tier: nextTier }),
        });
        if (!res.ok) throw new Error(await res.text());
        const data = await res.json();
        const t = data.subscription_tier || 'none';
        setUsers((prev) =>
          prev.map((x) =>
            x.id === targetUser.id
              ? { ...x, subscription_tier: t, official_subscription: t !== 'none' }
              : x,
          ),
        );
      } catch (e) {
        // 回滚
        setUsers((prev) =>
          prev.map((x) =>
            x.id === targetUser.id
              ? { ...x, subscription_tier: prevTier, official_subscription: prevTier !== 'none' }
              : x,
          ),
        );
        alert(`设置订阅档位失败：${e?.message || e}`);
      }
    },
    [getAuthHeaders],
  );

  const userColumns = [
    { key: 'checkbox', label: '' },
    { key: 'id', label: 'ID' },
    { key: 'nickname', label: '昵称' },
    { key: 'avatar', label: '头像' },
    { key: 'official_subscription', label: '股东订阅' },
    { key: 'editProfile', label: '资料' },
    { key: 'source', label: '源码' },
  ];

  // 对话列表列配置
  const conversationColumns = [
    { key: 'checkbox', label: '' },
    { key: 'id', label: '对话ID' },
    { key: 'user_id', label: '用户ID' },
    { key: 'title', label: '标题' },
    { key: 'message_count', label: '消息数' },
    { key: 'created_at', label: '创建时间' },
    { key: 'updated_at', label: '更新时间' },
    { key: 'source', label: '源码' },
    { key: 'view', label: '查看内容' },
    { key: 'llmExport', label: 'LLM历史' },
  ];

  // 消息列表列配置
  const messageColumns = [
    { key: 'checkbox', label: '' },
    { key: 'id', label: '消息ID' },
    { key: 'conversation_id', label: '对话ID' },
    { key: 'user_id', label: '用户ID' },
    { key: 'index', label: '索引' },
    { key: 'role', label: '角色' },
    { key: 'content', label: '内容' },
    { key: 'source', label: '源码' },
  ];

  const contextCompressColumns = [
    { key: 'id', label: '对话ID' },
    { key: 'user_id', label: '用户ID' },
    { key: 'title', label: '标题' },
    { key: 'message_count', label: '消息数' },
    { key: 'archive_count', label: '归档条数' },
    { key: 'active_context_summary_id', label: '当前摘要 ID' },
    { key: 'covers_exclusive_end', label: '覆盖至下标' },
    { key: 'updated_at', label: '更新时间' },
    { key: 'detail', label: '归档详情' },
  ];

  // 表格骨架行：tab 处于加载态时铺到 flex-table-body 顶部；列名/列宽与真实表头一致，避免布局抖动。
  // styleFn(index) 决定每个单元格的宽度，用对应 tab 现成的 getSelectionTableCellStyle / getContextCompressCellStyle。
  const renderSkeletonRows = (columns, styleFn, tab, rowCount = 8) => (
    <>
      {slowLoadByTab[tab] && (
        <div className="flex-table-row admin-skel-banner">
          <div className="flex-table-cell" style={{ width: '100%' }}>
            正在加载中，数据量较大请耐心等待…
          </div>
        </div>
      )}
      {Array.from({ length: rowCount }).map((_, ri) => (
        <div key={`skel-${tab}-${ri}`} className="flex-table-row admin-skel-row">
          {columns.map((col, ci) => (
            <div
              key={col.key}
              className={`flex-table-cell${col.key === 'checkbox' ? ' flex-table-cell--checkbox' : ''}`}
              style={styleFn(col, ci)}
            >
              <div className="admin-skel-bar" />
            </div>
          ))}
        </div>
      ))}
    </>
  );

  // 获取可筛选的列
  const getFilterableColumns = (tab) => {
    if (tab === 'users') {
      return [
        { value: 'id', label: 'ID' },
        { value: 'nickname', label: '昵称' },
      ];
    } else if (tab === 'conversations') {
      return [
        { value: 'id', label: '对话ID' },
        { value: 'user_id', label: '用户ID' },
        { value: 'title', label: '标题' },
      ];
    } else if (tab === 'messages') {
      return [
        { value: 'conversation_id', label: '对话ID' },
        { value: 'user_id', label: '用户ID' },
        { value: 'role', label: '角色' },
      ];
    } else if (tab === 'contextCompress') {
      return [
        { value: 'id', label: '对话ID' },
        { value: 'user_id', label: '用户ID' },
        { value: 'title', label: '标题' },
        { value: 'active_context_summary_id', label: '当前摘要 ID' },
        { value: 'archive_count', label: '归档条数' },
      ];
    }
    return [];
  };

  const resourceNodesHint = resourceNodesSubTab === 'list'
    ? '下方为在线节点与模型列表；连通性诊断请切换到「管线诊断」。'
    : resourceNodesSubTab === 'params'
      ? 'num_ctx 只调服务端压缩/硬闸阈值；本地模型真开窗靠节点侧 OLLAMA_CONTEXT_LENGTH（frn config set ollama_context_length，改后需重启 ollama serve）。'
      : '模型与节点（多节点时）选择在下方；全部节点列表请切换到「全部资源节点」。';

  const navLabels = {
    subscriptionEntitlements: '订阅权益',
    users: `用户列表 (${users.length})`,
    conversations: `对话列表 (${conversationsTotal})`,
    messages: `消息列表 (${messagesTotal})`,
    contextCompress: `上下文压缩 (${contextCompressTotal})`,
    resourceNodes: `资源节点 (${resourceNodes.length})`,
    clawhubHot: 'ClawHub 热榜缓存',
    flopsHub: 'FlopsHub',
    desktop: `桌面端版本 (${desktopReleasesByVersion.length})`,
    android: `Android 版本 (${androidReleases.length})`,
    cli: `CLI / Headless (${cliReleases.length})`,
    rnDesktop: `资源节点桌面 (${rnDesktopReleasesByVersion.length})`,
    rnCli: `资源节点 CLI (${rnCliReleases.length})`,
    llmAnalytics: 'LLM 分析',
    visionTest: '能力测试',
    server: '服务器管理',
  };

  return (
    <div className="admin-container">
      <div className="admin-header">
        <h1>管理员面板</h1>
        <div className="admin-mobile-nav">
          <label htmlFor="admin-mobile-tab">管理模块</label>
          <select id="admin-mobile-tab" value={activeTab} onChange={(e) => handleTabChange(e.target.value)}>
            {ADMIN_NAV_GROUPS.filter((group) => group.tabs.length > 0).map((group) => (
              <optgroup key={group.id} label={group.label}>
                {group.tabs.map((tab) => (
                  <option key={tab} value={tab}>{navLabels[tab]}</option>
                ))}
              </optgroup>
            ))}
          </select>
        </div>
        <div className="admin-header-actions">
          <AdminMobileDisclosure key={activeTab} label="更多" className="admin-mobile-actions" popover>
            <button onClick={handleBackToHome} className="back-button">返回首页</button>
            <Link to="/tools-test" className="back-button">工具测试</Link>
          </AdminMobileDisclosure>
          <AccountMenu user={user} onLogout={logout} className="admin-account-menu" />
        </div>
      </div>

      <div className="admin-body">
        <aside className="admin-sidebar" aria-label="管理模块">
          <nav className="admin-tabs admin-tabs--sidebar">
            {ADMIN_NAV_GROUPS.map((group) => {
              const activeGroup = adminNavGroupForTab(activeTab) === group.id;
              const expanded = activeGroup || expandedNavGroups.has(group.id);
              return (
                <section className="admin-nav-group" key={group.id}>
                  <button
                    type="button"
                    className="admin-nav-group-title"
                    aria-expanded={expanded}
                    disabled={activeGroup}
                    onClick={() => toggleNavGroup(group.id)}
                  >
                    <span>{group.label}</span>
                    {expanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                  </button>
                  {expanded && (
                    <div className="admin-nav-group-items">
                      {group.tabs.map((tab) => (
                        <button
                          key={tab}
                          type="button"
                          className={`tab-button ${activeTab === tab ? 'active' : ''}`}
                          onClick={() => handleTabChange(tab)}
                        >
                          {navLabels[tab]}
                        </button>
                      ))}
                      {group.empty && <div className="admin-nav-group-empty" role="note">{group.empty}</div>}
                    </div>
                  )}
                </section>
              );
            })}
          </nav>
        </aside>
        <div className="admin-main">
      {/* 筛选UI（flopsHub / server 为纯自定义面板，无数据表，不渲染筛选工具栏；
          否则会读未在 DEFAULT_ADMIN_FILTERS 注册的 filters[activeTab] 而崩溃） */}
      {activeTab !== 'llmAnalytics' && activeTab !== 'flopsHub' && activeTab !== 'server' && activeTab !== 'subscriptionEntitlements' && (
      <div className={`admin-filters admin-filters--${activeTab}`}>
        <div className="filter-row">
          <div className="filter-row-left filter-row-left--with-actions">
            {activeTab === 'resourceNodes' ? (
              <p className="admin-rn-filter-hint">{resourceNodesHint}</p>
            ) : activeTab === 'clawhubHot' ? (
              <AdminMobileDisclosure label="缓存机制说明" className="admin-intro-disclosure">
                <p className="admin-chc-filter-hint">
                Playwright 热榜写入 Redis；用户侧 list_hot 优先读热榜缓存。技能详情 GET 另有 Redis 缓存（miss 回源 ClawHub；每日北京时间 01:00 与热榜同 tick 后台刷新超过 7 天或访问量居前 20% 的条目）。每日 01:00 若热榜缓存日期非当日则自动后台重爬热榜。
              </p>
              </AdminMobileDisclosure>
            ) : activeTab === 'visionTest' ? (
              <p className="admin-vision-test-filter-hint">
                {VISION_TEST_HELP}
              </p>
            ) : (!filterExpanded && !filters[activeTab].column && !filters[activeTab].value) ? (
              <button
                onClick={toggleFilter}
                className="filter-toggle-button"
              >
                筛选
              </button>
            ) : (
              <AdminMobileDisclosure className="admin-table-filter"
                initiallyExpanded={!filters[activeTab].column || !filters[activeTab].value}
                label={filters[activeTab].column && filters[activeTab].value
                  ? `筛选：${getFilterableColumns(activeTab).find((column) => column.value === filters[activeTab].column)?.label || filters[activeTab].column} = ${filters[activeTab].value}`
                  : '筛选条件'}>
              <div className="filter-controls">
                <label>按列筛选：</label>
                <select
                  value={filters[activeTab].column}
                  onChange={(e) => handleFilterChange(activeTab, e.target.value, filters[activeTab].value)}
                  className="filter-select"
                >
                  <option value="">-- 选择列 --</option>
                  {getFilterableColumns(activeTab).map((col) => (
                    <option key={col.value} value={col.value}>
                      {col.label}
                    </option>
                  ))}
                </select>
                <label>等于：</label>
                <input
                  type="text"
                  value={filters[activeTab].value}
                  onChange={(e) => handleFilterChange(activeTab, filters[activeTab].column, e.target.value)}
                  placeholder="输入筛选值"
                  className="filter-input"
                  disabled={!filters[activeTab].column}
                />
                {filters[activeTab].column && filters[activeTab].value && (
                  <button
                    onClick={() => {
                      handleFilterChange(activeTab, '', '');
                      setFilterExpanded(false);
                    }}
                    className="filter-clear-button"
                  >
                    清除筛选
                  </button>
                )}
                {(!filters[activeTab].column && !filters[activeTab].value) && (
                  <button
                    onClick={toggleFilter}
                    className="filter-collapse-button"
                  >
                    收起
                  </button>
                )}
              </div>
              </AdminMobileDisclosure>
            )}
            {(activeTab === 'desktop' ||
              activeTab === 'android' ||
              activeTab === 'cli' ||
              activeTab === 'rnDesktop' ||
              activeTab === 'rnCli') && (
              <button
                type="button"
                className="filter-toggle-button admin-releases-refresh-button"
                onClick={refreshActiveReleases}
                disabled={releasesRefreshing}
                title="重新拉取当前版本列表"
              >
                {releasesRefreshing ? '刷新中…' : '刷新'}
              </button>
            )}
            {activeTab === 'users' && (
              <button
                type="button"
                className="admin-create-user-button"
                onClick={openCreateUserModal}
              >
                创建用户
              </button>
            )}
            {activeTab === 'messages' &&
              filters.messages.column === 'conversation_id' &&
              String(filters.messages.value || '').trim() !== '' && (
                <AdminLlmHistorySplitDownload
                  variant="toolbar"
                  disabled={llmHistoryExportLoading}
                  onDownload={(exportMode) =>
                    downloadConversationLlmHistoryJson(String(filters.messages.value).trim(), exportMode)
                  }
                />
              )}
          </div>
          {((activeTab === 'desktop' ||
            activeTab === 'android' ||
            activeTab === 'cli' ||
            activeTab === 'rnDesktop' ||
            activeTab === 'rnCli') ||
            getSelectedCount(activeTab) > 0) && (
            <div className="filter-row-trailing">
              {(activeTab === 'desktop' ||
                activeTab === 'android' ||
                activeTab === 'cli' ||
                activeTab === 'rnDesktop' ||
                activeTab === 'rnCli') && (
                <div className="filter-row-right">
                  <button
                    type="button"
                    className="admin-filter-copy-config-btn"
                    onClick={() => handleCopyUploadConfig(activeTab)}
                    disabled={!token}
                    title={
                      token
                        ? `复制为 ${
                            activeTab === 'android'
                              ? 'FlopsMobile'
                              : activeTab === 'rnDesktop' || activeTab === 'rnCli'
                                ? 'FlopsResourceNode'
                                : 'FlopsDesktop'
                          }/upload-config.json 内容`
                        : '请先登录'
                    }
                  >
                    复制上传配置
                  </button>
                  {copyUploadConfigFeedback ? (
                    <span className="admin-copy-config-feedback">{copyUploadConfigFeedback}</span>
                  ) : null}
                </div>
              )}
              {getSelectedCount(activeTab) > 0 && (
                <button
                  type="button"
                  onClick={handleBatchDelete}
                  disabled={activeTab !== 'conversations' || deleteProgress.show}
                  className={`batch-delete-button ${activeTab !== 'conversations' ? 'disabled' : ''}`}
                  title={activeTab !== 'conversations' ? '仅对话表支持批量删除' : `删除选中的 ${getSelectedCount(activeTab)} 项`}
                >
                  批量删除 ({getSelectedCount(activeTab)})
                </button>
              )}
            </div>
          )}
        </div>
        {/* 删除进度条 */}
        {deleteProgress.show && (
          <div className="delete-progress-container">
            <div className="delete-progress-info">
              <span>正在删除：{deleteProgress.current} / {deleteProgress.total}</span>
            </div>
            <div className="delete-progress-bar">
              <div
                className="delete-progress-fill"
                style={{ width: `${(deleteProgress.current / deleteProgress.total) * 100}%` }}
              />
            </div>
          </div>
        )}
      </div>
      )}

      <div className={`admin-content${ADMIN_DOCUMENT_SCROLL_TABS.includes(activeTab) ? ' admin-content--document' : ''}`}>
        {/* users/conversations/messages/contextCompress 走骨架行路径，不被全局 loading 替换为整页"加载中..." */}
        {loading && !ADMIN_SKELETON_TABS.includes(activeTab) ? (
          <div className="loading">加载中...</div>
        ) : (
          <div className="admin-content-body">
            {activeTab === 'subscriptionEntitlements' && (
              <AdminSubscriptionEntitlements getAuthHeaders={getAuthHeaders}
                draft={entitlementDraft} setDraft={setEntitlementDraft} />
            )}
            {activeTab === 'llmAnalytics' && (
              <AdminLlmAnalytics getAuthHeaders={getAuthHeaders} />
            )}
            {activeTab === 'resourceNodes' && (
              <div className="admin-resource-nodes-workspace">
                {resourceNodesError ? (
                  <div className="admin-resource-nodes-error admin-rn-banner admin-rn-banner--error">
                    {resourceNodesError}
                  </div>
                ) : null}

                <nav className="admin-rn-subtabs" role="tablist" aria-label="资源节点视图">
                  <button
                    type="button"
                    role="tab"
                    className={`admin-rn-subtab ${resourceNodesSubTab === 'list' ? 'admin-rn-subtab--active' : ''}`}
                    aria-selected={resourceNodesSubTab === 'list'}
                    onClick={() => setResourceNodesSubTab('list')}
                  >
                    全部资源节点
                  </button>
                  <button
                    type="button"
                    role="tab"
                    className={`admin-rn-subtab ${resourceNodesSubTab === 'pipeline' ? 'admin-rn-subtab--active' : ''}`}
                    aria-selected={resourceNodesSubTab === 'pipeline'}
                    onClick={() => setResourceNodesSubTab('pipeline')}
                  >
                    管线诊断
                  </button>
                  <button
                    type="button"
                    role="tab"
                    className={`admin-rn-subtab ${resourceNodesSubTab === 'params' ? 'admin-rn-subtab--active' : ''}`}
                    aria-selected={resourceNodesSubTab === 'params'}
                    onClick={() => setResourceNodesSubTab('params')}
                  >
                    模型参数
                  </button>
                </nav>

                {resourceNodesSubTab === 'list' ? (
                  <>
                    <header className="admin-rn-hero admin-rn-hero--compact">
                      <h2 className="admin-rn-title">在线 Resource Node</h2>
                      <AdminMobileDisclosure label="节点与模型说明" className="admin-rn-help"><p className="admin-rn-lead">
                        已连接节点及其上报的 Ollama 模型。点击模型将切换到「管线诊断」并带上对应 node_id（多节点持有同一 tag 时便于指定测哪一台）。
                      </p><p className="admin-mobile-only admin-rn-filter-hint">{resourceNodesHint}</p></AdminMobileDisclosure>
                    </header>
                    <div className="admin-rn-toolbar admin-rn-toolbar--list-only">
                      <button
                        type="button"
                        className="admin-rn-btn admin-rn-btn--secondary"
                        onClick={() => loadResourceNodes({ silent: true })}
                        disabled={loading || resourceNodesRefreshing}
                      >
                        {resourceNodesRefreshing ? '刷新中…' : '刷新在线节点'}
                      </button>
                    </div>
                    <section className="admin-rn-nodes-section" aria-labelledby="admin-rn-nodes-heading">
                      <h3 id="admin-rn-nodes-heading" className="admin-rn-section-title">
                        在线节点概览
                      </h3>
                      {resourceNodes.length === 0 ? (
                        <p className="admin-rn-empty-nodes">
                          暂无在线节点。请确认 Electron Resource Node 已连接 WebSocket 并完成 REGISTER。
                        </p>
                      ) : (
                        <ul className="admin-rn-node-cards">
                          {resourceNodes.map((row) => (
                            <li key={`${row.node_id}-${row.index}`} className="admin-rn-node-card">
                              <div className="admin-rn-node-card-top">
                                <span className="admin-rn-node-card-id">{row.node_id || 'unknown'}</span>
                                <span className="admin-rn-node-card-idx">#{row.index}</span>
                              </div>
                              <div className="admin-rn-node-card-models">
                                {(row.models || []).length ? (
                                  (row.models || []).map((m, mi) => (
                                    <button
                                      key={`${row.node_id}-${row.index}-${mi}`}
                                      type="button"
                                      className="admin-rn-model-chip"
                                      onClick={() => {
                                        const tag = String(m).trim();
                                        if (!tag) return;
                                        setResourceNodesSubTab('pipeline');
                                        setResourceNodeTestSelectedModel(tag);
                                        setResourceNodeTestSelectedNodeId(String(row.node_id || '').trim());
                                      }}
                                      disabled={!String(m).trim()}
                                      title="打开管线诊断并选中该节点上的模型"
                                    >
                                      {m}
                                    </button>
                                  ))
                                ) : (
                                  <span className="admin-rn-node-card-empty">未上报模型</span>
                                )}
                              </div>
                            </li>
                          ))}
                        </ul>
                      )}
                    </section>
                  </>
                ) : resourceNodesSubTab === 'params' ? (
                  <>
                    <header className="admin-rn-hero admin-rn-hero--compact">
                      <h2 className="admin-rn-title">模型运行时参数</h2>
                      <AdminMobileDisclosure label="参数说明" className="admin-rn-help"><p className="admin-rn-lead">
                        每个在线 flops 模型一行。留空 = 不配（走默认优先级链）。
                        {modelParamsNote ? <> {modelParamsNote}</> : null}
                      </p><p className="admin-mobile-only admin-rn-filter-hint">{resourceNodesHint}</p></AdminMobileDisclosure>
                    </header>
                    <div className="admin-rn-toolbar admin-rn-toolbar--list-only">
                      <button
                        type="button"
                        className="admin-rn-btn admin-rn-btn--secondary"
                        onClick={() => loadModelRuntimeParams()}
                        disabled={modelParamsLoading}
                      >
                        {modelParamsLoading ? '加载中…' : '刷新参数表'}
                      </button>
                    </div>
                    {modelParamsError ? (
                      <div className="admin-rn-banner admin-rn-banner--error">{modelParamsError}</div>
                    ) : null}
                    {modelParamsRows.length === 0 ? (
                      <p className="admin-rn-empty-nodes">
                        暂无在线 flops 模型。参数按 market_id（flops/&lt;tag&gt;）存储，需要节点在线并完成 REGISTER 才会列出。
                      </p>
                    ) : (
                      <div className="admin-table-wrapper">
                        <table className="admin-table">
                          <thead>
                            <tr>
                              <th>模型（market_id）</th>
                              <th>节点上报窗口</th>
                              <th>生效窗口</th>
                              <th>
                                num_ctx
                                {modelParamsLimits
                                  ? `（${modelParamsLimits.num_ctx_min}~${modelParamsLimits.num_ctx_max}）`
                                  : ''}
                              </th>
                              <th>temperature</th>
                              <th>think 默认</th>
                              <th>操作</th>
                            </tr>
                          </thead>
                          <tbody>
                            {modelParamsRows.map((row) => {
                              const d = modelParamsDrafts[row.market_id] || {
                                num_ctx: '',
                                temperature: '',
                                think_default: '',
                              };
                              const patch = (k, v) =>
                                setModelParamsDrafts((prev) => ({
                                  ...prev,
                                  [row.market_id]: { ...d, [k]: v },
                                }));
                              return (
                                <tr key={row.market_id}>
                                  <td>{row.market_id}</td>
                                  <td>
                                    {row.node_reported_context_length == null
                                      ? '未上报'
                                      : row.node_reported_context_length.toLocaleString()}
                                  </td>
                                  <td>
                                    {row.effective_max_input_tokens == null
                                      ? '-'
                                      : row.effective_max_input_tokens.toLocaleString()}
                                  </td>
                                  <td>
                                    <input
                                      type="number"
                                      className="filter-input"
                                      value={d.num_ctx}
                                      placeholder="默认"
                                      onChange={(e) => patch('num_ctx', e.target.value)}
                                    />
                                  </td>
                                  <td>
                                    <input
                                      type="number"
                                      step="0.05"
                                      className="filter-input"
                                      value={d.temperature}
                                      placeholder="默认"
                                      onChange={(e) => patch('temperature', e.target.value)}
                                    />
                                  </td>
                                  <td>
                                    <select
                                      className="filter-select"
                                      value={d.think_default}
                                      onChange={(e) => patch('think_default', e.target.value)}
                                    >
                                      <option value="">不干预</option>
                                      <option value="true">开启</option>
                                      <option value="false">关闭</option>
                                    </select>
                                  </td>
                                  <td>
                                    <button
                                      type="button"
                                      className="admin-rn-btn admin-rn-btn--ghost"
                                      onClick={() => saveModelRuntimeParams(row.market_id)}
                                      disabled={modelParamsSavingId === row.market_id}
                                    >
                                      {modelParamsSavingId === row.market_id ? '保存中…' : '保存'}
                                    </button>
                                  </td>
                                </tr>
                              );
                            })}
                          </tbody>
                        </table>
                      </div>
                    )}
                  </>
                ) : (
                  <>
                    <header className="admin-rn-hero">
                      <h2 className="admin-rn-title">Resource Node 管线诊断</h2>
                      <AdminMobileDisclosure label="诊断说明" className="admin-rn-help"><p className="admin-rn-lead">
                        选定<strong>一个 Ollama 模型 tag</strong>（与节点 REGISTER 上报一致），按同一名字跑通三级：
                        <span className="admin-rn-lead-mono"> WebSocket 隧道直连</span> →
                        <span className="admin-rn-lead-mono"> /api/llm/v1</span> 网关 →
                        <span className="admin-rn-lead-mono"> litellm.acompletion</span>
                        （主对话入口，流式、无 tools）。便于定位卡在哪一层。
                      </p><p className="admin-mobile-only admin-rn-filter-hint">{resourceNodesHint}</p></AdminMobileDisclosure>
                    </header>

                    <div className="admin-rn-toolbar">
                      <label className="admin-rn-model-field">
                        <span className="admin-rn-model-label">测试模型（Ollama tag）</span>
                        <select
                          className="admin-rn-model-select"
                          value={resourceNodeTestSelectedModel}
                          onChange={(e) => setResourceNodeTestSelectedModel(e.target.value)}
                          disabled={!resourceNodeModelOptions.length || loading || resourceNodesRefreshing}
                        >
                          {!resourceNodeModelOptions.length ? (
                            <option value="">暂无上报模型</option>
                          ) : null}
                          {resourceNodeModelOptions.map((o) => (
                            <option key={o.value} value={o.value}>
                              {o.value}
                            </option>
                          ))}
                        </select>
                      </label>
                      {(selectedResourceModelMeta?.nodeIds?.length || 0) > 1 ? (
                        <label className="admin-rn-model-field">
                          <span className="admin-rn-model-label">①② 指定节点（node_id）</span>
                          <select
                            className="admin-rn-model-select"
                            value={resourceNodeTestSelectedNodeId}
                            onChange={(e) => setResourceNodeTestSelectedNodeId(e.target.value)}
                            disabled={!resourceNodeModelOptions.length || loading || resourceNodesRefreshing}
                          >
                            {(selectedResourceModelMeta?.nodeIds || []).map((nid) => (
                              <option key={nid} value={nid}>
                                {nid}
                              </option>
                            ))}
                          </select>
                        </label>
                      ) : selectedResourceModelMeta ? (
                        <span className="admin-rn-node-hint" title="①② 将自动路由到持有该 tag 的节点">
                          ①② 路由节点：{selectedResourceModelMeta.nodeLabel}
                        </span>
                      ) : null}
                      <p className="admin-rn-litellm-note">
                        ③ LiteLLM 仅按 logical 模型（flops/&lt;tag&gt;）路由，<strong>不区分</strong>资源节点，无需选择 node。
                      </p>
                      <button
                        type="button"
                        className="admin-rn-btn admin-rn-btn--secondary"
                        onClick={() => loadResourceNodes({ silent: true })}
                        disabled={loading || resourceNodesRefreshing}
                      >
                        {resourceNodesRefreshing ? '刷新中…' : '刷新在线节点'}
                      </button>
                    </div>

                    <div className="admin-rn-pipeline" role="list">
                  <div className="admin-rn-step" role="listitem">
                    <div className="admin-rn-step-badge">1</div>
                    <div className="admin-rn-step-main">
                      <div className="admin-rn-step-title">WS → 节点 → Ollama</div>
                      <p className="admin-rn-step-desc">经 PROXY 发 POST /v1/chat/completions（流式 SSE 聚合）</p>
                      <button
                        type="button"
                        className="admin-rn-btn admin-rn-btn--ghost"
                        onClick={() => runResourceNodeTestChat()}
                        disabled={
                          !resourceNodeTestSelectedModel.trim() ||
                          pipelineRunAllLoading ||
                          resourceNodeTestLoading
                        }
                      >
                        {resourceNodeTestLoading ? '测试中…' : '仅测本层'}
                      </button>
                    </div>
                  </div>
                  <div className="admin-rn-pipeline-connector" aria-hidden="true" />
                  <div className="admin-rn-step" role="listitem">
                    <div className="admin-rn-step-badge">2</div>
                    <div className="admin-rn-step-main">
                      <div className="admin-rn-step-title">HTTP 网关</div>
                      <p className="admin-rn-step-desc">进程内 POST /api/llm/v1/chat/completions（与 LiteLLM 调用的 URL 一致）</p>
                      <button
                        type="button"
                        className="admin-rn-btn admin-rn-btn--ghost"
                        onClick={() => runLlmGatewayTestChat()}
                        disabled={
                          !resourceNodeTestSelectedModel.trim() ||
                          pipelineRunAllLoading ||
                          llmGatewayTestLoading
                        }
                      >
                        {llmGatewayTestLoading ? '测试中…' : '仅测本层'}
                      </button>
                    </div>
                  </div>
                  <div className="admin-rn-pipeline-connector" aria-hidden="true" />
                  <div className="admin-rn-step" role="listitem">
                    <div className="admin-rn-step-badge">3</div>
                    <div className="admin-rn-step-main">
                      <div className="admin-rn-step-title">LiteLLM</div>
                      <p className="admin-rn-step-desc">logical_model_id = flops/&lt;tag&gt;，与 chat 主路径相同供应商路由</p>
                      <button
                        type="button"
                        className="admin-rn-btn admin-rn-btn--ghost"
                        onClick={() => runLitellmTestChat()}
                        disabled={
                          !resourceNodeTestSelectedModel.trim() ||
                          pipelineRunAllLoading ||
                          litellmTestLoading
                        }
                      >
                        {litellmTestLoading ? '测试中…' : '仅测本层'}
                      </button>
                    </div>
                  </div>
                </div>

                <div className="admin-rn-run-all-wrap">
                  <button
                    type="button"
                    className="admin-rn-btn admin-rn-btn--primary"
                    onClick={() => runResourcePipelineAll()}
                    disabled={!resourceNodeTestSelectedModel.trim() || pipelineRunAllLoading}
                  >
                    {pipelineRunAllLoading ? '顺序跑通中…' : '一键顺序跑通 1 → 2 → 3'}
                  </button>
                </div>

                <div className="admin-rn-results-grid">
                  <div className="admin-rn-result-card">
                    <div className="admin-rn-result-card-head">
                      <span className="admin-rn-result-card-title">① 隧道直连</span>
                      {resourceNodeTestResult ? (
                        resourceNodeTestResult.ok ? (
                          <Check className="admin-rn-result-icon admin-rn-result-icon--ok" aria-label="成功" />
                        ) : (
                          <X className="admin-rn-result-icon admin-rn-result-icon--fail" aria-label="失败" />
                        )
                      ) : null}
                    </div>
                    <div className="admin-rn-result-card-body">
                      {!resourceNodeTestResult ? (
                        <span className="admin-rn-result-placeholder">尚未测试</span>
                      ) : resourceNodeTestResult.ok ? (
                        <>
                          <div>
                            <strong>模型</strong>：{resourceNodeTestResult.model || '—'}
                          </div>
                          {resourceNodeTestResult.node_id ? (
                            <div className="admin-rn-result-meta">
                              <strong>node_id</strong>：{resourceNodeTestResult.node_id}
                            </div>
                          ) : null}
                          {resourceNodeTestResult.stream ? (
                            <div className="admin-rn-result-meta">流式</div>
                          ) : null}
                          <div className="admin-rn-result-reply">
                            <strong>回复</strong>：{resourceNodeTestResult.reply ?? '—'}
                          </div>
                          {resourceNodeTestResult.thinking ? (
                            <div className="admin-rn-result-thinking">
                              <strong>thinking</strong>
                              <span className="admin-rn-result-thinking-text">{resourceNodeTestResult.thinking}</span>
                            </div>
                          ) : null}
                        </>
                      ) : (
                        <div className="admin-rn-result-error">
                          {typeof resourceNodeTestResult.error === 'object'
                            ? JSON.stringify(resourceNodeTestResult.error, null, 2)
                            : String(resourceNodeTestResult.error || '未知错误')}
                        </div>
                      )}
                    </div>
                  </div>

                  <div className="admin-rn-result-card">
                    <div className="admin-rn-result-card-head">
                      <span className="admin-rn-result-card-title">② LLM 网关</span>
                      {llmGatewayTestResult ? (
                        llmGatewayTestResult.ok ? (
                          <Check className="admin-rn-result-icon admin-rn-result-icon--ok" aria-label="成功" />
                        ) : (
                          <X className="admin-rn-result-icon admin-rn-result-icon--fail" aria-label="失败" />
                        )
                      ) : null}
                    </div>
                    <div className="admin-rn-result-card-body">
                      {!llmGatewayTestResult ? (
                        <span className="admin-rn-result-placeholder">尚未测试</span>
                      ) : llmGatewayTestResult.ok ? (
                        <>
                          <div className="admin-rn-result-meta">
                            {llmGatewayTestResult.model_sent || '—'}
                            {llmGatewayTestResult.http_status != null
                              ? ` · HTTP ${llmGatewayTestResult.http_status}`
                              : ''}
                          </div>
                          {llmGatewayTestResult.node_id ? (
                            <div className="admin-rn-result-meta">
                              <strong>node_id</strong>：{llmGatewayTestResult.node_id}
                            </div>
                          ) : null}
                          <div className="admin-rn-result-reply">
                            <strong>回复</strong>：{llmGatewayTestResult.reply ?? '—'}
                          </div>
                          {llmGatewayTestResult.thinking ? (
                            <div className="admin-rn-result-thinking">
                              <strong>thinking</strong>
                              <span className="admin-rn-result-thinking-text">{llmGatewayTestResult.thinking}</span>
                            </div>
                          ) : null}
                        </>
                      ) : (
                        <div className="admin-rn-result-error">
                          {typeof llmGatewayTestResult.error === 'object'
                            ? JSON.stringify(llmGatewayTestResult.error, null, 2)
                            : String(llmGatewayTestResult.error || '未知错误')}
                        </div>
                      )}
                    </div>
                  </div>

                  <div className="admin-rn-result-card">
                    <div className="admin-rn-result-card-head">
                      <span className="admin-rn-result-card-title">③ LiteLLM</span>
                      {litellmTestResult ? (
                        litellmTestResult.ok ? (
                          <Check className="admin-rn-result-icon admin-rn-result-icon--ok" aria-label="成功" />
                        ) : (
                          <X className="admin-rn-result-icon admin-rn-result-icon--fail" aria-label="失败" />
                        )
                      ) : null}
                    </div>
                    <div className="admin-rn-result-card-body">
                      {!litellmTestResult ? (
                        <span className="admin-rn-result-placeholder">尚未测试</span>
                      ) : litellmTestResult.ok ? (
                        <>
                          <div className="admin-rn-result-meta">
                            {litellmTestResult.logical_model_id || '—'}
                            {litellmTestResult.litellm_model
                              ? ` → ${litellmTestResult.litellm_model}`
                              : ''}
                          </div>
                          {litellmTestResult.litellm_kwargs_preview &&
                          Object.keys(litellmTestResult.litellm_kwargs_preview).length > 0 ? (
                            <pre className="admin-rn-result-pre">
                              {JSON.stringify(litellmTestResult.litellm_kwargs_preview, null, 2)}
                            </pre>
                          ) : null}
                          <div className="admin-rn-result-reply">
                            <strong>回复</strong>：{litellmTestResult.reply ?? '—'}
                          </div>
                          {litellmTestResult.thinking ? (
                            <div className="admin-rn-result-thinking">
                              <strong>thinking</strong>
                              <span className="admin-rn-result-thinking-text">{litellmTestResult.thinking}</span>
                            </div>
                          ) : null}
                        </>
                      ) : (
                        <div className="admin-rn-result-error">
                          {typeof litellmTestResult.error === 'object'
                            ? JSON.stringify(litellmTestResult.error, null, 2)
                            : String(litellmTestResult.error || '未知错误')}
                        </div>
                      )}
                    </div>
                  </div>
                </div>

                  </>
                )}
              </div>
            )}
            {activeTab === 'clawhubHot' && (
              <>
              <div className="admin-chc-panel">
                <div className="admin-chc-toolbar">
                  <button
                    type="button"
                    className="admin-rn-btn admin-rn-btn--secondary"
                    onClick={() => loadClawhubHotCache()}
                    disabled={clawhubHotCache.loading || clawhubHotCache.refreshLoading}
                  >
                    {clawhubHotCache.loading ? '加载中…' : '刷新热榜摘要'}
                  </button>
                  <button
                    type="button"
                    className="admin-rn-btn admin-rn-btn--primary"
                    onClick={() => {
                      if (!window.confirm('将立即在后台启动全排序爬取（Playwright，可能耗时数分钟），确定？')) return;
                      refreshClawhubHotCache();
                    }}
                    disabled={clawhubHotCache.refreshLoading || clawhubHotCache.loading}
                  >
                    {clawhubHotCache.refreshLoading ? '已提交…' : '立即重新爬取'}
                  </button>
                </div>
                {clawhubHotCache.error ? (
                  <div className="admin-rn-banner admin-rn-banner--error admin-chc-banner">{clawhubHotCache.error}</div>
                ) : null}
                {clawhubHotCache.loading && !clawhubHotCache.data ? (
                  <p className="admin-chc-loading">加载中…</p>
                ) : clawhubHotCache.data ? (
                  <>
                    <AdminMobileDisclosure className="admin-cache-status"
                      label={`抓取${clawhubHotCache.data.crawl_in_progress ? '进行中' : '空闲'} · ${clawhubHotCache.data.meta?.beijing_date || '尚无缓存'}`}>
                    <div className="admin-chc-meta">
                      <div>
                        <strong>站点</strong>：{clawhubHotCache.data.site || '—'}
                      </div>
                      <div>
                        <strong>今日（北京）</strong>：{clawhubHotCache.data.beijing_today || '—'}
                      </div>
                      <div>
                        <strong>整次爬取完成（meta）</strong>：
                        {clawhubHotCache.data.meta?.beijing_date || '尚无'}
                        {clawhubHotCache.data.meta?.finished_at_iso
                          ? ` · ${clawhubHotCache.data.meta.finished_at_iso}`
                          : ''}
                        {clawhubHotCache.data.meta?.trigger ? ` · 触发：${clawhubHotCache.data.meta.trigger}` : ''}
                      </div>
                      <div>
                        <strong>爬取进行中</strong>：{clawhubHotCache.data.crawl_in_progress ? '是（Redis 锁）' : '否'}
                      </div>
                    </div>
                    </AdminMobileDisclosure>
                    <div className="admin-table-panel admin-table-panel--compact admin-chc-table-wrap">
                      <div className="admin-table-panel-scroll">
                        <table className="admin-chc-table">
                          <thead>
                            <tr>
                              <th>排序</th>
                              <th>已缓存</th>
                              <th>条数</th>
                              <th>成功</th>
                              <th>缓存北京日期</th>
                              <th>抓取时间（UTC ISO）</th>
                              <th>错误</th>
                              <th>slug 预览</th>
                            </tr>
                          </thead>
                          <tbody>
                            {(clawhubHotCache.data.sorts || []).map((row) => (
                              <tr key={row.sort}>
                                <td className="admin-chc-mono">{row.sort}</td>
                                <td>{row.cached ? '是' : '否'}</td>
                                <td>{row.item_count != null ? row.item_count : '—'}</td>
                                <td>{row.success === true ? '是' : row.success === false ? '否' : '—'}</td>
                                <td>{row.beijing_date || '—'}</td>
                                <td className="admin-chc-mono admin-chc-iso">{row.scraped_at_iso || '—'}</td>
                                <td className="admin-chc-err">{row.error || '—'}</td>
                                <td className="admin-chc-preview">
                                  <AdminMobileDisclosure label={`查看 ${(row.preview_slugs || []).length} 项`} className="admin-cache-preview">
                                    {(row.preview_slugs || []).length ? row.preview_slugs.join(' · ') : '—'}
                                  </AdminMobileDisclosure>
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  </>
                ) : (
                  <p className="admin-chc-empty">暂无数据</p>
                )}
              </div>
              <div className="admin-chc-panel" style={{ marginTop: '1.25rem' }}>
                <h3 className="admin-chc-subtitle" style={{ margin: '0 0 0.75rem', fontSize: '1rem' }}>
                  技能详情 API 缓存
                </h3>
                <div className="admin-chc-toolbar">
                  <button
                    type="button"
                    className="admin-rn-btn admin-rn-btn--secondary"
                    onClick={() => loadClawhubDetailCache()}
                    disabled={clawhubDetailCache.loading || clawhubDetailCache.forceRefreshLoading}
                  >
                    {clawhubDetailCache.loading ? '加载中…' : '刷新摘要'}
                  </button>
                  <input
                    type="text"
                    className="filter-input"
                    style={{ minWidth: '200px', flex: '1 1 160px' }}
                    placeholder="skill_slug（强制刷新）"
                    value={clawhubDetailSlug}
                    onChange={(e) => setClawhubDetailSlug(e.target.value)}
                    aria-label="skill_slug"
                  />
                  <button
                    type="button"
                    className="admin-rn-btn admin-rn-btn--primary"
                    onClick={() => forceClawhubDetailRefresh()}
                    disabled={clawhubDetailCache.forceRefreshLoading || clawhubDetailCache.loading}
                  >
                    {clawhubDetailCache.forceRefreshLoading ? '拉取中…' : '强制刷新该技能'}
                  </button>
                </div>
                {clawhubDetailCache.error ? (
                  <div className="admin-rn-banner admin-rn-banner--error admin-chc-banner">{clawhubDetailCache.error}</div>
                ) : null}
                {clawhubDetailCache.loading && !clawhubDetailCache.data ? (
                  <p className="admin-chc-loading">加载中…</p>
                ) : clawhubDetailCache.data ? (
                  <>
                    <div className="admin-chc-meta">
                      <div>
                        <strong>站点</strong>：{clawhubDetailCache.data.site || '—'}
                      </div>
                      <div>
                        <strong>已缓存条目</strong>：{clawhubDetailCache.data.total_cached_entries ?? '—'}
                      </div>
                      <div>
                        <strong>定时刷新规则</strong>：缓存 ≥ {clawhubDetailCache.data.max_age_days ?? '—'} 天，或访问量排名居前{' '}
                        {typeof clawhubDetailCache.data.top_frac === 'number'
                          ? `${Math.round(clawhubDetailCache.data.top_frac * 100)}%`
                          : '—'}
                        ；单次最多 {clawhubDetailCache.data.schedule_max_refresh ?? '—'} 条。
                      </div>
                    </div>
                    {clawhubDetailCache.forceResult ? (
                      <pre
                        className="admin-chc-mono"
                        style={{
                          fontSize: '12px',
                          maxHeight: '180px',
                          overflow: 'auto',
                          marginTop: '0.75rem',
                          padding: '0.5rem',
                          background: 'var(--admin-code-bg, rgba(0,0,0,0.06))',
                          borderRadius: '6px',
                        }}
                      >
                        {JSON.stringify(clawhubDetailCache.forceResult, null, 2)}
                      </pre>
                    ) : null}
                    <div className="admin-table-panel admin-table-panel--compact admin-chc-table-wrap" style={{ marginTop: '0.75rem' }}>
                      <div className="admin-table-panel-scroll">
                        <table className="admin-chc-table">
                          <thead>
                            <tr>
                              <th>slug</th>
                              <th>槽位</th>
                              <th>auth</th>
                              <th>站内访问</th>
                              <th>缓存天数</th>
                              <th>刷新时间（ISO）</th>
                            </tr>
                          </thead>
                          <tbody>
                            {(clawhubDetailCache.data.sample || []).map((row) => (
                              <tr key={row.index_member}>
                                <td className="admin-chc-mono">{row.slug}</td>
                                <td className="admin-chc-mono">{row.slot}</td>
                                <td>{row.auth}</td>
                                <td>{row.hits != null ? row.hits : '—'}</td>
                                <td>{row.age_days != null ? row.age_days : '—'}</td>
                                <td className="admin-chc-mono admin-chc-iso">{row.refreshed_at_iso || '—'}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  </>
                ) : (
                  <p className="admin-chc-empty">暂无数据</p>
                )}
              </div>
              </>
            )}
            {activeTab === 'visionTest' && (
              <div className="admin-vision-test-panel">
                <div className="admin-vision-test-toolbar">
                  <button
                    type="button"
                    className="admin-rn-btn admin-rn-btn--secondary"
                    onClick={() => loadVisionCatalog()}
                    disabled={visionCatalogLoading}
                  >
                    {visionCatalogLoading ? '刷新中…' : '刷新模型列表'}
                  </button>
                  <AdminContextWindowQuery channels={visionCatalog?.context_window_query_channels}
                    getAuthHeaders={getAuthHeaders} onCatalog={setVisionCatalog} />
                  {/* 只在 Flops 内建浏览器里出现：在 Cocoder 里打开服务器仓库的模型配置文件（AVAILABLE_LITELLM_MODEL_MAP）。 */}
                  {flopsShowDocumentAvailable && visionSource?.file ? (
                    <>
                      <button
                        type="button"
                        className="admin-rn-btn admin-rn-btn--secondary admin-vision-test-source-btn"
                        onClick={() => openVisionSource(visionSource.line)}
                        disabled={visionSourceJump.busy || visionSourceDeviceBlocked}
                        title={
                          visionSourceDisabledReason ||
                          `在 Flops 的 Cocoder 中打开${visionSource.device_name ? ` ${visionSource.device_name} 上的` : ''} model_config.py（AVAILABLE_LITELLM_MODEL_MAP）`
                        }
                      >
                        <FileCode2 size={14} aria-hidden />
                        <span>{visionSourceJump.busy ? '等待确认…' : '查看源码'}</span>
                      </button>
                      {visionSourceJump.msg ? (
                        <span className="admin-vision-test-source-msg">{visionSourceJump.msg}</span>
                      ) : null}
                    </>
                  ) : null}
                  <AdminMobileDisclosure className="admin-vision-options"
                    label={`设置：对话${visionSimulateFullAgent ? '开' : '关'} / 日志${visionSaveLlmLogs ? '开' : '关'}`}>
                  <label className="admin-vision-test-toggle">
                    <input
                      type="checkbox"
                      checked={visionSimulateFullAgent}
                      onChange={(e) => setVisionSimulateFullAgent(e.target.checked)}
                    />
                    <span>模拟主对话（当前管理员的 SOUL/记忆 + 长 system + 全量已打开工具包的 tools）</span>
                  </label>
                  <label className="admin-vision-test-toggle">
                    <input
                      type="checkbox"
                      checked={visionSaveLlmLogs}
                      onChange={(e) => setVisionSaveLlmLogs(e.target.checked)}
                    />
                    <span>保存 llm_logs 请求/用量文件（关闭后仍返回 run_id，但不写盘）</span>
                  </label>
                  </AdminMobileDisclosure>
                </div>
                {visionCatalogError ? (
                  <p className="admin-vision-test-error">{visionCatalogError}</p>
                ) : null}
                <details className="admin-vision-test-extra">
                  <summary className="admin-vision-test-extra-summary">
                    <span className="admin-desktop-only">展开：测试图链接、裁判模型与任务说明</span>
                    <span className="admin-mobile-only">使用说明、测试图与任务</span>
                  </summary>
                  <div className="admin-vision-test-extra-body">
                    <p className="admin-mobile-only admin-vision-test-filter-hint">{VISION_TEST_HELP}</p>
                    <div className="admin-vision-test-toolbar admin-vision-test-toolbar--extra-links">
                      {visionCatalog?.image_url ? (
                        <a
                          className="admin-vision-test-image-link"
                          href={visionCatalog.image_url}
                          target="_blank"
                          rel="noreferrer"
                        >
                          打开读图测试图
                        </a>
                      ) : null}
                      {visionCatalog?.text_reading_image_url ? (
                        <a
                          className="admin-vision-test-image-link"
                          href={visionCatalog.text_reading_image_url}
                          target="_blank"
                          rel="noreferrer"
                        >
                          打开字读测试图
                        </a>
                      ) : null}
                    </div>
                    {visionCatalog && !visionCatalogError ? (
                      <div className="admin-vision-test-meta">
                        <div>
                          <span className="admin-vision-test-meta-k">裁判模型（logical）</span>
                          <code className="admin-vision-test-meta-v">
                            {visionCatalog.judge_model_logical || '—'}
                          </code>
                        </div>
                        <div className="admin-vision-test-prompt-preview">
                          <span className="admin-vision-test-meta-k">读图任务（场景理解）</span>
                          <div
                            className="admin-vision-test-prompt-pre"
                            title={visionCatalog.user_prompt || ''}
                          >
                            {visionCatalog.user_prompt || ''}
                          </div>
                        </div>
                        <div className="admin-vision-test-prompt-preview">
                          <span className="admin-vision-test-meta-k">字读任务（账单截图逐条数字）</span>
                          <div
                            className="admin-vision-test-prompt-pre"
                            title={visionCatalog.text_reading_user_prompt || ''}
                          >
                            {(visionCatalog.text_reading_user_prompt || '').replace(/\s+/g, ' ').trim()}
                          </div>
                        </div>
                        <div className="admin-vision-test-prompt-preview">
                          <span className="admin-vision-test-meta-k">思考·易题（自适应模型应判断「不需要想」直接答）</span>
                          <div
                            className="admin-vision-test-prompt-pre"
                            title={visionCatalog.thinking_easy_user_prompt || ''}
                          >
                            {visionCatalog.thinking_easy_user_prompt || ''}
                          </div>
                        </div>
                        <div className="admin-vision-test-prompt-preview">
                          <span className="admin-vision-test-meta-k">思考·难题（自适应 / 指定强度 / 关思考三档共用；自适应模型应该想）</span>
                          <div
                            className="admin-vision-test-prompt-pre"
                            title={visionCatalog.thinking_hard_user_prompt || ''}
                          >
                            {(visionCatalog.thinking_hard_user_prompt || '').replace(/\s+/g, ' ').trim()}
                          </div>
                        </div>
                        <div className="admin-vision-test-prompt-preview">
                          <span className="admin-vision-test-meta-k">基本文字输出（无图；仅判回复非空，作为「已测过」证明）</span>
                          <div
                            className="admin-vision-test-prompt-pre"
                            title={visionCatalog.basic_text_user_prompt || ''}
                          >
                            {visionCatalog.basic_text_user_prompt || ''}
                          </div>
                        </div>
                        {visionCatalog.image_understanding_note ? (
                          <p className="admin-vision-test-filter-hint">{visionCatalog.image_understanding_note}</p>
                        ) : null}
                      </div>
                    ) : null}
                  </div>
                </details>
                <div className="admin-table-panel admin-table-panel--compact admin-vision-test-table-wrap">
                  <div className="admin-table-panel-scroll">
                    <table
                      className="admin-vision-test-data-table"
                      aria-label="能力测试模型列表"
                    >
                      <thead>
                        <tr>
                          <th className="admin-vision-test-data-table-fit">显示名</th>
                          <th className="admin-vision-test-data-table-fit" title="显示市场 ID，能力按此 ID 共享；调用仍保留完整凭据身份。">model_id</th>
                          <th className="admin-vision-test-data-table-fit">窗口</th>
                          <th
                            className="admin-vision-test-data-table-fit admin-vision-test-cap-col"
                            title="左起：基本文字输出（证明测过）、读图（场景理解）、图中文字认读、思考（难题确实想了 ≥500 字）、自适应思考（同上 且 易题 < 300 字，模型懂得节制）、不思考（thinking.disabled / enable_thinking=false 等可以真关掉）"
                          >
                            <span className="admin-vision-test-cap-col-title">后端能力</span>
                          </th>
                          <th className="admin-vision-test-data-table-fit">操作</th>
                          <th className="admin-vision-test-data-table-result">结果</th>
                        </tr>
                      </thead>
                      <tbody>
                        {!visionCatalog?.models?.length ? (
                          <tr>
                            <td colSpan={6} className="admin-vision-test-empty">
                              {visionCatalogLoading ? '加载中…' : '暂无模型数据，请点击刷新'}
                            </td>
                          </tr>
                        ) : (
                          visionCatalog.models.map((row) => {
                            const mid = row.model_id;
                            // 市场 ID 只用于展示；请求、结果和批次继续绑定完整 ID。
                            const marketId = marketIdOf(mid);
                            const isChatGPT = marketId.startsWith('siwc/');
                            const separateThinking = isChatGPT || marketId.startsWith('codex/');
                            const st = visionRowState[mid];
                            const openMenu = (e, testKind, label) => {
                              e.preventDefault();
                              e.stopPropagation();
                              setVisionCapMenu({
                                open: true,
                                x: e.clientX,
                                y: e.clientY,
                                modelId: mid,
                                testKind,
                                label,
                              });
                            };
                            return (
                              <tr key={mid}>
                                <td
                                  className="admin-vision-test-data-table-fit admin-vision-test-label"
                                  title={isChatGPT ? 'ChatGPT OAuth 订阅渠道；能力按市场 ID 共享，调用仅使用当前管理员已连接的账号。' : undefined}
                                >
                                  {isChatGPT ? row.label.replace(/^ChatGPT · /, 'ChatGPT OAuth · ') : row.label}
                                </td>
                                <td className="admin-vision-test-data-table-fit admin-vision-test-mono">
                                  {marketId}
                                  {flopsShowDocumentAvailable && visionSource?.model_lines?.[mid] ? (
                                    <button
                                      type="button"
                                      className="admin-vision-test-source-row-btn"
                                      onClick={() => openVisionSource(visionSource.model_lines[mid])}
                                      disabled={visionSourceJump.busy || visionSourceDeviceBlocked}
                                      title={
                                        visionSourceDisabledReason ||
                                        `在 Cocoder 中打开 model_config.py 第 ${visionSource.model_lines[mid]} 行（该模型的配置行）`
                                      }
                                      aria-label="查看该模型的源码行"
                                    >
                                      <FileCode2 size={12} aria-hidden />
                                    </button>
                                  ) : null}
                                </td>
                                <td className="admin-vision-test-data-table-fit admin-vision-test-window-cell">
                                  <ContextWindow
                                    info={row.context_window_info}
                                    defaultInfo={visionCatalog.context_window_default_info}
                                  />
                                </td>
                                <td className="admin-vision-test-data-table-fit admin-vision-test-cap-icons-cell">
                                  <ModelCapabilityIcons
                                    adminRow={row}
                                    supportedThinkingStrengths={row.supported_thinking_strengths}
                                    onContextMenuForKey={(branchKey) => {
                                      // SIWC/Codex 普通思考独立测试；其它渠道仍共用双题判据。
                                      const menuKind =
                                        branchKey === 'thinking' && !separateThinking ? 'thinking_adaptive' : branchKey;
                                      const labelMap = {
                                        basic_text: '基本文字输出',
                                        image_understanding: '读图',
                                        text_reading: '图中文字认读',
                                        thinking: '思考',
                                        thinking_adaptive: separateThinking ? '自适应（不支持，将跳过）' : '思考 / 自适应',
                                        thinking_disabled: '不思考',
                                      };
                                      return (e) => openMenu(e, menuKind, labelMap[menuKind] || branchKey);
                                    }}
                                  />
                                </td>
                                <td className="admin-vision-test-data-table-fit">
                                  <button
                                    type="button"
                                    className="admin-vision-test-run-btn"
                                    onClick={() => runVisionTestsParallelForModel(mid)}
                                    disabled={st?.status === 'loading'}
                                    title={visionTestModelLastTestedTitle(row, timeZone)}
                                  >
                                    {st?.status === 'loading' ? '测试中…' : '测试'}
                                  </button>
                                </td>
                                <td className="admin-vision-test-result-cell">
                                  <AdminVisionTestModelOutcome st={st} separateThinking={separateThinking} />
                                </td>
                              </tr>
                            );
                          })
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>
                <VisionCapContextMenu
                  state={visionCapMenu}
                  onClose={() => setVisionCapMenu({ open: false })}
                  onConfirm={() => {
                    if (visionCapMenu.modelId && visionCapMenu.testKind) {
                      runVisionTestSingleForModel(visionCapMenu.modelId, visionCapMenu.testKind);
                    }
                  }}
                />
              </div>
            )}
            {activeTab === 'users' && (
              <div className="admin-table-panel admin-table-panel--compact">
                <div className="admin-table-panel-scroll flex-table-container--compact">
                  <div className="flex-table">
                  {/* 表头 */}
                  <div className="flex-table-header">
                    {userColumns.map((col, index) => (
                      <div
                        key={col.key}
                        className={`flex-table-cell flex-table-header-cell${col.key === 'checkbox' ? ' flex-table-cell--checkbox' : ''}`}
                        style={getSelectionTableCellStyle('users', col, index)}
                      >
                        {col.key === 'checkbox' ? (
                          <input
                            type="checkbox"
                            checked={users.length > 0 && users.every(u => selectedItems.users.has(u.id))}
                            onChange={(e) => handleSelectAll('users', users, e.target.checked)}
                            title="全选/取消全选"
                          />
                        ) : col.key === 'id' ? (
                          <AdminUserIdSearch
                            applied={filters.users.column === 'id' ? filters.users.value : ''}
                            onSearch={(value) => handleFilterChange('users', value ? 'id' : '', value, { expand: false })}
                          />
                        ) : (
                          <span>{col.label}</span>
                        )}
                        {index < userColumns.length - 1 && col.key !== 'checkbox' && (
                          <div
                            className="resizer"
                            onMouseDown={(e) => handleResizeStart(e, 'users', index)}
                          />
                        )}
                      </div>
                    ))}
                  </div>
                  {/* 表体 */}
                  <div className="flex-table-body">
                    {loadingByTab.users ? (
                      renderSkeletonRows(
                        userColumns,
                        (col, index) => getSelectionTableCellStyle('users', col, index),
                        'users',
                      )
                    ) : users.length === 0 ? (
                      <div className="flex-table-row empty-row">
                        <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>
                          暂无用户
                        </div>
                      </div>
                    ) : (
                      users.map((u) => (
                        <div key={u.id} className="flex-table-row">
                          {userColumns.map((col, index) => (
                            <div
                              key={col.key}
                              className={`flex-table-cell${col.key === 'checkbox' ? ' flex-table-cell--checkbox' : ''}`}
                              style={getSelectionTableCellStyle('users', col, index)}
                            >
                              {col.key === 'checkbox' && (
                                <input
                                  type="checkbox"
                                  checked={selectedItems.users.has(u.id)}
                                  onChange={(e) => handleItemSelect('users', u.id, e.target.checked)}
                                />
                              )}
                              {col.key === 'id' && u.id}
                              {col.key === 'nickname' && (u.nickname || '-')}
                              {col.key === 'avatar' && (
                                u.avatarUrl ? (
                                  <img src={u.avatarUrl} alt="avatar" className="avatar-img" />
                                ) : (
                                  '-'
                                )
                              )}
                              {col.key === 'official_subscription' && (
                                <select
                                  title="订阅档位：无 / 股东（早期用户免费）/ 创始人（追加 Opus 4.6/4.8）"
                                  value={u.subscription_tier || 'none'}
                                  onChange={(e) => void handleSetSubscriptionTier(u, e.target.value)}
                                >
                                  <option value="none">无</option>
                                  <option value="shareholder">股东</option>
                                  <option value="founder">创始人</option>
                                </select>
                              )}
                              {col.key === 'editProfile' && (
                                <button
                                  type="button"
                                  className="source-button"
                                  onClick={() => setProfileEditUser(u)}
                                  title="编辑昵称与头像"
                                >
                                  编辑
                                </button>
                              )}
                              {col.key === 'source' && (
                                <button
                                  className="source-button"
                                  onClick={() => handleShowSource(u)}
                                  title="查看源码"
                                >
                                  {'</>'}
                                </button>
                              )}
                            </div>
                          ))}
                        </div>
                      ))
                    )}
                  </div>
                </div>
                </div>
              </div>
            )}

            {activeTab === 'conversations' && (
              <div className="admin-table-panel admin-table-panel--compact">
                <div className="admin-table-panel-scroll flex-table-container--compact">
                  <div className="flex-table">
                  {/* 表头 */}
                  <div className="flex-table-header">
                    {conversationColumns.map((col, index) => (
                      <div
                        key={col.key}
                        className={`flex-table-cell flex-table-header-cell${col.key === 'checkbox' ? ' flex-table-cell--checkbox' : ''}`}
                        style={getSelectionTableCellStyle('conversations', col, index)}
                      >
                        {col.key === 'checkbox' ? (
                          <input
                            type="checkbox"
                            checked={conversations.length > 0 && conversations.every(conv => selectedItems.conversations.has(conv.id))}
                            onChange={(e) => handleSelectAll('conversations', conversations, e.target.checked)}
                            title="全选/取消全选"
                          />
                        ) : (
                          <span>{col.label}</span>
                        )}
                        {index < conversationColumns.length - 1 && col.key !== 'checkbox' && (
                          <div
                            className="resizer"
                            onMouseDown={(e) => handleResizeStart(e, 'conversations', index)}
                          />
                        )}
                      </div>
                    ))}
                  </div>
                  {/* 表体 */}
                  <div className="flex-table-body">
                    {loadingByTab.conversations ? (
                      renderSkeletonRows(
                        conversationColumns,
                        (col, index) => getSelectionTableCellStyle('conversations', col, index),
                        'conversations',
                      )
                    ) : conversations.length === 0 ? (
                      <div className="flex-table-row empty-row">
                        <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>
                          暂无对话
                        </div>
                      </div>
                    ) : (
                      conversations.map((conv) => (
                        <div key={conv.id} className="flex-table-row">
                          {conversationColumns.map((col, index) => (
                            <div
                              key={col.key}
                              className={`flex-table-cell${col.key === 'checkbox' ? ' flex-table-cell--checkbox' : ''}`}
                              style={getSelectionTableCellStyle('conversations', col, index)}
                            >
                              {col.key === 'checkbox' && (
                                <input
                                  type="checkbox"
                                  checked={selectedItems.conversations.has(conv.id)}
                                  onChange={(e) => handleItemSelect('conversations', conv.id, e.target.checked)}
                                />
                              )}
                              {col.key === 'id' && <span className="conversation-id">{conv.id}</span>}
                              {col.key === 'user_id' && conv.user_id}
                              {col.key === 'title' && (conv.title || '新对话')}
                              {col.key === 'message_count' && (conv.message_count || 0)}
                              {col.key === 'created_at' && formatDate(conv.created_at)}
                              {col.key === 'updated_at' && formatDate(conv.updated_at)}
                              {col.key === 'source' && (
                                <button
                                  className="source-button"
                                  onClick={() => handleShowSource(conv)}
                                  title="查看源码"
                                >
                                  {'</>'}
                                </button>
                              )}
                              {col.key === 'view' && (
                                <button
                                  className="view-button"
                                  onClick={() => handleViewConversationMessages(conv.id)}
                                  title="查看内容"
                                >
                                  查看内容
                                </button>
                              )}
                              {col.key === 'llmExport' && (
                                <AdminLlmHistorySplitDownload
                                  variant="table"
                                  disabled={llmHistoryExportLoading}
                                  onDownload={(exportMode) => downloadConversationLlmHistoryJson(conv.id, exportMode)}
                                />
                              )}
                            </div>
                          ))}
                        </div>
                      ))
                    )}
                  </div>
                </div>
                </div>
                <div className="admin-pagination">
                  <span className="admin-pagination-info">
                    {conversationsTotal === 0
                      ? '暂无数据'
                      : `第 ${conversationsPageMeta.page} / ${conversationsPageMeta.totalPages} 页，共 ${conversationsTotal} 条`}
                  </span>
                  <button
                    type="button"
                    className="admin-pagination-btn"
                    disabled={conversationsPageMeta.page <= 1 || conversationsTotal === 0}
                    onClick={() => adminSetConvPage(conversationsPageMeta.page - 1)}
                  >
                    上一页
                  </button>
                  <button
                    type="button"
                    className="admin-pagination-btn"
                    disabled={
                      conversationsTotal === 0 ||
                      conversationsPageMeta.totalPages === 0 ||
                      conversationsPageMeta.page >= conversationsPageMeta.totalPages
                    }
                    onClick={() => adminSetConvPage(conversationsPageMeta.page + 1)}
                  >
                    下一页
                  </button>
                </div>
              </div>
            )}

            {activeTab === 'desktop' && (
              <div className="admin-desktop-releases">
                <AdminMobileDisclosure label="说明与使用方法" className="admin-table-help">
                <p className="admin-release-android-hint">
                  与 <code>yarn build:upload</code>（Apple 芯片）/ <code>yarn build:upload:mac-x64</code>（Intel）一致：每次上传会提交整份 <code>src/changelog.json</code> 与整份 Core changelog；Mac 分 <code>darwin-arm64</code> 与 <code>darwin-x64</code> 两条记录。点击行末**文档图标**可弹窗查看**该版本**对应的说明摘要。
                </p>
                </AdminMobileDisclosure>
                <div className="flex-table-container">
                  <div className="flex-table admin-desktop-releases-table">
                    <div className="flex-table-header">
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-version">版本</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-platform">随包 Core</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-platform">Windows</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-platform">Mac Apple</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-platform">Mac Intel</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-date">最近上传</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-changelog" title="构建时提交的说明">
                        说明
                      </div>
                    </div>
                    <div className="flex-table-body">
                      {desktopReleasesByVersion.length === 0 ? (
                        <div className="flex-table-row empty-row">
                          <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>暂无桌面端版本</div>
                        </div>
                      ) : (
                        desktopReleasesByVersion.map((row) => {
                          const dMeta = desktopRowBuildChangelogMeta(row);
                          return (
                            <div key={row.version} className="flex-table-row">
                              <div className="flex-table-cell admin-desktop-version-cell admin-desktop-col-version">{row.version}</div>
                              <div className="flex-table-cell admin-desktop-platform-cell admin-desktop-col-platform">
                                {row.win32?.bundled_core_version ||
                                  row.darwinArm64?.bundled_core_version ||
                                  row.darwinX64?.bundled_core_version ||
                                  '—'}
                              </div>
                              {!row.win32 ? (
                                <div className="flex-table-cell admin-desktop-platform-cell admin-desktop-col-platform">—</div>
                              ) : (
                                <AdminReleaseStatusCell
                                  label={`桌面 v${row.win32.version} · Windows`}
                                  published={row.win32.published}
                                  closed={row.win32.closed}
                                  closeReason={row.win32.close_reason}
                                  cosUrl={row.win32.cos_url}
                                  onSetPublished={(v) => setDesktopReleasePublished(row.win32.version, row.win32.platform, v)}
                                  onSetClosed={(v) => setDesktopReleaseClosed(row.win32.version, row.win32.platform, v)}
                                  onDelete={() => setDesktopDeletePending({ version: row.win32.version, platform: row.win32.platform, platformLabel: 'Windows' })}
                                />
                              )}
                              {!row.darwinArm64 ? (
                                <div className="flex-table-cell admin-desktop-platform-cell admin-desktop-col-platform">—</div>
                              ) : (
                                <AdminReleaseStatusCell
                                  label={`桌面 v${row.darwinArm64.version} · Mac（Apple 芯片）`}
                                  published={row.darwinArm64.published}
                                  closed={row.darwinArm64.closed}
                                  closeReason={row.darwinArm64.close_reason}
                                  cosUrl={row.darwinArm64.cos_url}
                                  onSetPublished={(v) => setDesktopReleasePublished(row.darwinArm64.version, row.darwinArm64.platform, v)}
                                  onSetClosed={(v) => setDesktopReleaseClosed(row.darwinArm64.version, row.darwinArm64.platform, v)}
                                  onDelete={() => setDesktopDeletePending({ version: row.darwinArm64.version, platform: row.darwinArm64.platform, platformLabel: 'Mac（Apple 芯片）' })}
                                />
                              )}
                              {!row.darwinX64 ? (
                                <div className="flex-table-cell admin-desktop-platform-cell admin-desktop-col-platform">—</div>
                              ) : (
                                <AdminReleaseStatusCell
                                  label={`桌面 v${row.darwinX64.version} · Mac（Intel）`}
                                  published={row.darwinX64.published}
                                  closed={row.darwinX64.closed}
                                  closeReason={row.darwinX64.close_reason}
                                  cosUrl={row.darwinX64.cos_url}
                                  onSetPublished={(v) => setDesktopReleasePublished(row.darwinX64.version, row.darwinX64.platform, v)}
                                  onSetClosed={(v) => setDesktopReleaseClosed(row.darwinX64.version, row.darwinX64.platform, v)}
                                  onDelete={() => setDesktopDeletePending({ version: row.darwinX64.version, platform: row.darwinX64.platform, platformLabel: 'Mac（Intel）' })}
                                />
                              )}
                              <div className="flex-table-cell admin-desktop-col-date">{row.latestAt ? formatDate(row.latestAt) : '—'}</div>
                              <div className="flex-table-cell admin-desktop-col-changelog admin-desktop-changelog-icon-cell">
                                <button
                                  type="button"
                                  className="admin-desktop-icon-btn admin-changelog-icon-btn"
                                  onClick={() =>
                                    setReleaseChangelogModal({
                                      kind: 'desktop',
                                      title: `桌面 v${row.version} · 构建说明`,
                                      meta: dMeta,
                                    })
                                  }
                                  title={dMeta.hasAny ? `查看构建说明（${dMeta.totalCount} 条）` : '查看构建说明（暂无）'}
                                  aria-label="查看构建说明"
                                >
                                  <FileText size={18} />
                                </button>
                              </div>
                            </div>
                          );
                        })
                      )}
                    </div>
                  </div>
                </div>
              </div>
            )}

            {activeTab === 'rnDesktop' && (
              <div className="admin-desktop-releases">
                <AdminMobileDisclosure label="说明与使用方法" className="admin-table-help">
                <p className="admin-release-android-hint">
                  与 FlopsResourceNode 仓库 <code>yarn build:upload</code> 一致：每次上传会提交整份 <code>src/changelog.json</code>{' '}
                  与整份 Core changelog，覆盖服务端记录；electron-updater 从 <code>/api/resource-node-update</code> 拉取更新。点击行末**文档图标**可查看该版本说明摘要。
                </p>
                </AdminMobileDisclosure>
                <div className="flex-table-container">
                  <div className="flex-table admin-desktop-releases-table">
                    <div className="flex-table-header">
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-version">版本</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-platform">随包 Core</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-platform">Windows</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-platform">Mac</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-date">最近上传</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-changelog" title="构建时提交的说明">
                        说明
                      </div>
                    </div>
                    <div className="flex-table-body">
                      {rnDesktopReleasesByVersion.length === 0 ? (
                        <div className="flex-table-row empty-row">
                          <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>暂无 FlopsResourceNode 桌面版本</div>
                        </div>
                      ) : (
                        rnDesktopReleasesByVersion.map((row) => {
                          const dMeta = desktopRowBuildChangelogMeta(row);
                          return (
                            <div key={row.version} className="flex-table-row">
                              <div className="flex-table-cell admin-desktop-version-cell admin-desktop-col-version">{row.version}</div>
                              <div className="flex-table-cell admin-desktop-platform-cell admin-desktop-col-platform">
                                {row.win32?.bundled_core_version || row.darwin?.bundled_core_version || "—"}
                              </div>
                              {!row.win32 ? (
                                <div className="flex-table-cell admin-desktop-platform-cell admin-desktop-col-platform">—</div>
                              ) : (
                                <AdminReleaseStatusCell
                                  label={`资源节点桌面 v${row.win32.version} · Windows`}
                                  published={row.win32.published}
                                  closed={row.win32.closed}
                                  closeReason={row.win32.close_reason}
                                  cosUrl={row.win32.cos_url}
                                  onSetPublished={(v) => setRnDesktopReleasePublished(row.win32.version, row.win32.platform, v)}
                                  onSetClosed={(v) => setRnDesktopReleaseClosed(row.win32.version, row.win32.platform, v)}
                                  onDelete={() => setRnDesktopDeletePending({ version: row.win32.version, platform: row.win32.platform, platformLabel: 'Windows' })}
                                />
                              )}
                              {!row.darwin ? (
                                <div className="flex-table-cell admin-desktop-platform-cell admin-desktop-col-platform">—</div>
                              ) : (
                                <AdminReleaseStatusCell
                                  label={`资源节点桌面 v${row.darwin.version} · Mac`}
                                  published={row.darwin.published}
                                  closed={row.darwin.closed}
                                  closeReason={row.darwin.close_reason}
                                  cosUrl={row.darwin.cos_url}
                                  onSetPublished={(v) => setRnDesktopReleasePublished(row.darwin.version, row.darwin.platform, v)}
                                  onSetClosed={(v) => setRnDesktopReleaseClosed(row.darwin.version, row.darwin.platform, v)}
                                  onDelete={() => setRnDesktopDeletePending({ version: row.darwin.version, platform: row.darwin.platform, platformLabel: 'Mac' })}
                                />
                              )}
                              <div className="flex-table-cell admin-desktop-col-date">{row.latestAt ? formatDate(row.latestAt) : '—'}</div>
                              <div className="flex-table-cell admin-desktop-col-changelog admin-desktop-changelog-icon-cell">
                                <button
                                  type="button"
                                  className="admin-desktop-icon-btn admin-changelog-icon-btn"
                                  onClick={() =>
                                    setReleaseChangelogModal({
                                      kind: 'desktop',
                                      title: `FlopsResourceNode 桌面 v${row.version} · 构建说明`,
                                      meta: dMeta,
                                    })
                                  }
                                  title={dMeta.hasAny ? `查看构建说明（${dMeta.totalCount} 条）` : '查看构建说明（暂无）'}
                                  aria-label="查看构建说明"
                                >
                                  <FileText size={18} />
                                </button>
                              </div>
                            </div>
                          );
                        })
                      )}
                    </div>
                  </div>
                </div>
              </div>
            )}

            {activeTab === 'cli' && (
              <div className="admin-android-releases">
                <AdminMobileDisclosure label="说明与使用方法" className="admin-table-help">
                <p className="settings-card-desc" style={{ marginBottom: '0.75rem' }}>
                  使用 FlopsDesktop 仓库执行 <code>yarn cli:build-upload</code>（Linux/macOS 会先生成 headless
                  tar.gz 再上传）。发布后用户可在设置页复制{' '}
                  <code>curl … | bash</code> 安装指令。仅 <code>.tar.gz</code> 支持在线安装脚本；<code>.zip</code>{' '}
                  请用户手动解压。每次上传提交整份 <code>python_cli/changelog.json</code> 与整份 Core changelog；点击**文档图标**弹窗查看**该 CLI 版本**的说明摘要。
                  已发布行在<strong>安装命令</strong>列点复制可将完整命令写入剪贴板（悬停按钮可看全文；<code>tar.gz</code> 为安装脚本；<code>zip</code> 为下载命令）。
                </p>
                </AdminMobileDisclosure>
                <div className="flex-table-container">
                  <div className="flex-table admin-desktop-releases-table admin-android-releases-table">
                    <div className="flex-table-header">
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-version">版本</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-filename">Core</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-filename">variant</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-filename">文件名</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-size">格式</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-size">大小</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-date">上传时间</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-changelog">说明</div>
                      <div className="flex-table-cell flex-table-header-cell admin-cli-col-install-cmd">安装命令</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-platform">状态 / 操作</div>
                    </div>
                    <div className="flex-table-body">
                      {cliReleases.length === 0 ? (
                        <div className="flex-table-row empty-row">
                          <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>
                            暂无 CLI 包，请在本机运行{' '}
                            <code>yarn cli:build-upload</code>
                          </div>
                        </div>
                      ) : (
                        cliReleases.map((r) => {
                          const cMeta = cliRowBuildChangelogMeta(r);
                          const ext = String(r.archive_ext || '').toLowerCase();
                          const isTarGz = ext === 'tar.gz' || ext === 'tgz';
                          const isZip = ext === 'zip';
                          // zip = windows-x64 → PS 一键安装,并把备用直链作为 `#` 注释附在首行,
                          // PS 把 # 视为注释,用户复制双行进 PowerShell 不会执行注释。
                          const installCmd = cliInstallCommandBase
                            ? isTarGz
                              ? buildCliBashPinnedInstallCommand(cliInstallCommandBase, r.version, r.variant)
                              : isZip
                                ? `# 备用直链: ${buildCliDownloadCurlCommand(cliInstallCommandBase, r.filename)}\n${buildCliPwshPinnedInstallCommand(cliInstallCommandBase, r.version, r.variant)}`
                                : buildCliDownloadCurlCommand(cliInstallCommandBase, r.filename)
                            : '';
                          const copyKey = `${r.version}-${r.variant}-install`;
                          return (
                            <div key={`${r.version}-${r.variant}`} className="flex-table-row">
                              <div className="flex-table-cell admin-desktop-version-cell admin-desktop-col-version">
                                {r.version}
                              </div>
                              <div className="flex-table-cell admin-android-col-filename">
                                {r.bundled_core_version || "—"}
                              </div>
                              <div className="flex-table-cell admin-android-col-filename">{r.variant}</div>
                              <div className="flex-table-cell admin-android-col-filename">{r.filename || '—'}</div>
                              <div className="flex-table-cell admin-android-col-size">{r.archive_ext || '—'}</div>
                              <div className="flex-table-cell admin-android-col-size">
                                {r.size != null
                                  ? r.size >= 1024 * 1024
                                    ? (r.size / (1024 * 1024)).toFixed(1) + ' MB'
                                    : (r.size / 1024).toFixed(1) + ' KB'
                                  : '—'}
                              </div>
                              <div className="flex-table-cell admin-desktop-col-date">
                                {r.uploaded_at ? formatDate(r.uploaded_at) : '—'}
                              </div>
                              <div className="flex-table-cell admin-desktop-col-changelog admin-desktop-changelog-icon-cell">
                                <button
                                  type="button"
                                  className="admin-desktop-icon-btn admin-changelog-icon-btn"
                                  onClick={() =>
                                    setReleaseChangelogModal({
                                      kind: 'cli',
                                      title: `CLI v${r.version} · ${r.variant} · 构建说明`,
                                      meta: cMeta,
                                    })
                                  }
                                  title={cMeta.hasAny ? `查看构建说明（${cMeta.totalCount} 条）` : '查看构建说明（暂无）'}
                                  aria-label="查看构建说明"
                                >
                                  <FileText size={18} />
                                </button>
                              </div>
                              <div className="flex-table-cell admin-cli-col-install-cmd">
                                {!installCmd ? (
                                  <span className="admin-cli-install-placeholder">缺少公开域名</span>
                                ) : (
                                  <div className="admin-cli-install-cmd-wrap">
                                    <button
                                      type="button"
                                      className="admin-desktop-icon-btn admin-cli-install-copy-btn"
                                      title={`${isTarGz ? '复制安装命令（Linux/macOS）' : isZip ? '复制安装命令（Windows / PowerShell）' : '复制下载命令'}${r.published ? '' : '（未发布版本，仅供测试）'}\n${installCmd}`}
                                      aria-label="复制安装或下载命令"
                                      onClick={() => copyCliInstallCommand(copyKey, installCmd)}
                                    >
                                      <Copy size={16} />
                                    </button>
                                    {cliInstallCmdCopyKey === copyKey ? (
                                      <span className="admin-cli-install-copied">已复制</span>
                                    ) : null}
                                  </div>
                                )}
                              </div>
                              <AdminReleaseStatusCell
                                label={`CLI v${r.version} · ${r.variant}`}
                                published={r.published}
                                closed={r.closed}
                                closeReason={r.close_reason}
                                cosUrl={r.cos_url}
                                onSetPublished={(v) => setCliReleasePublished(r.version, r.variant, v)}
                                onSetClosed={(v) => setCliReleaseClosed(r.version, r.variant, v)}
                                onDelete={() => setCliDeletePending({ version: r.version, variant: r.variant })}
                              />
                            </div>
                          );
                        })
                      )}
                    </div>
                  </div>
                </div>
              </div>
            )}

            {activeTab === 'rnCli' && (
              <div className="admin-android-releases">
                <AdminMobileDisclosure label="说明与使用方法" className="admin-table-help">
                <p className="settings-card-desc" style={{ marginBottom: '0.75rem' }}>
                  使用 FlopsResourceNode 仓库执行 <code>yarn cli:build-upload</code>：上传至{' '}
                  <code>/api/admin/resource-node-cli-releases/upload</code>。包名需为{' '}
                  <code>
                    frn-headless-{'{os}'}-{'{arch}'}.tar.gz
                  </code>
                  （或由脚本传入路径）。仅 <code>.tar.gz</code> 支持在线安装脚本；<code>.zip</code> 请手动下载。每次上传提交整份 <code>python_cli/changelog.json</code> 与 Core changelog。
                </p>
                </AdminMobileDisclosure>
                <div className="flex-table-container">
                  <div className="flex-table admin-desktop-releases-table admin-android-releases-table">
                    <div className="flex-table-header">
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-version">版本</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-filename">Core</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-filename">variant</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-filename">文件名</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-size">格式</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-size">大小</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-date">上传时间</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-changelog">说明</div>
                      <div className="flex-table-cell flex-table-header-cell admin-cli-col-install-cmd">安装命令</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-platform">状态 / 操作</div>
                    </div>
                    <div className="flex-table-body">
                      {rnCliReleases.length === 0 ? (
                        <div className="flex-table-row empty-row">
                          <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>
                            暂无 Resource Node CLI 包，请在 FlopsResourceNode 运行 <code>yarn cli:build-upload</code>（或传入 frn-headless-*.tar.gz 路径）
                          </div>
                        </div>
                      ) : (
                        rnCliReleases.map((r) => {
                          const cMeta = cliRowBuildChangelogMeta(r);
                          const ext = String(r.archive_ext || '').toLowerCase();
                          const isTarGz = ext === 'tar.gz' || ext === 'tgz';
                          const installCmd =
                            r.published && rnCliInstallCommandBase
                              ? isTarGz
                                ? buildRnCliPinnedInstallCommand(rnCliInstallCommandBase, r.version, r.variant)
                                : buildRnCliDownloadCurlCommand(rnCliInstallCommandBase, r.filename)
                              : '';
                          const copyKey = `rn-${r.version}-${r.variant}-install`;
                          return (
                            <div key={`rn-${r.version}-${r.variant}`} className="flex-table-row">
                              <div className="flex-table-cell admin-desktop-version-cell admin-desktop-col-version">
                                {r.version}
                              </div>
                              <div className="flex-table-cell admin-android-col-filename">
                                {r.bundled_core_version || "—"}
                              </div>
                              <div className="flex-table-cell admin-android-col-filename">{r.variant}</div>
                              <div className="flex-table-cell admin-android-col-filename">{r.filename || '—'}</div>
                              <div className="flex-table-cell admin-android-col-size">{r.archive_ext || '—'}</div>
                              <div className="flex-table-cell admin-android-col-size">
                                {r.size != null
                                  ? r.size >= 1024 * 1024
                                    ? (r.size / (1024 * 1024)).toFixed(1) + ' MB'
                                    : (r.size / 1024).toFixed(1) + ' KB'
                                  : '—'}
                              </div>
                              <div className="flex-table-cell admin-desktop-col-date">
                                {r.uploaded_at ? formatDate(r.uploaded_at) : '—'}
                              </div>
                              <div className="flex-table-cell admin-desktop-col-changelog admin-desktop-changelog-icon-cell">
                                <button
                                  type="button"
                                  className="admin-desktop-icon-btn admin-changelog-icon-btn"
                                  onClick={() =>
                                    setReleaseChangelogModal({
                                      kind: 'cli',
                                      title: `Resource Node CLI v${r.version} · ${r.variant} · 构建说明`,
                                      meta: cMeta,
                                    })
                                  }
                                  title={cMeta.hasAny ? `查看构建说明（${cMeta.totalCount} 条）` : '查看构建说明（暂无）'}
                                  aria-label="查看构建说明"
                                >
                                  <FileText size={18} />
                                </button>
                              </div>
                              <div className="flex-table-cell admin-cli-col-install-cmd">
                                {!r.published ? (
                                  <span className="admin-cli-install-placeholder">发布后可用</span>
                                ) : !installCmd ? (
                                  <span className="admin-cli-install-placeholder">缺少公开域名</span>
                                ) : (
                                  <div className="admin-cli-install-cmd-wrap">
                                    <button
                                      type="button"
                                      className="admin-desktop-icon-btn admin-cli-install-copy-btn"
                                      title={`${isTarGz ? '复制安装命令（Linux/macOS）' : '复制下载命令'}\n${installCmd}`}
                                      aria-label="复制安装或下载命令"
                                      onClick={() => copyRnCliInstallCommand(copyKey, installCmd)}
                                    >
                                      <Copy size={16} />
                                    </button>
                                    {rnCliInstallCmdCopyKey === copyKey ? (
                                      <span className="admin-cli-install-copied">已复制</span>
                                    ) : null}
                                  </div>
                                )}
                              </div>
                              <AdminReleaseStatusCell
                                label={`Resource Node CLI v${r.version} · ${r.variant}`}
                                published={r.published}
                                closed={r.closed}
                                closeReason={r.close_reason}
                                cosUrl={r.cos_url}
                                onSetPublished={(v) => setRnCliReleasePublished(r.version, r.variant, v)}
                                onSetClosed={(v) => setRnCliReleaseClosed(r.version, r.variant, v)}
                                onDelete={() => setRnCliDeletePending({ version: r.version, variant: r.variant })}
                              />
                            </div>
                          );
                        })
                      )}
                    </div>
                  </div>
                </div>
              </div>
            )}

            {activeTab === 'android' && (
              <div className="admin-android-releases">
                <AdminMobileDisclosure label="说明与使用方法" className="admin-table-help">
                <p className="admin-release-android-hint">
                  Android 上传接口当前不接收 artifact / Core changelog；与桌面、CLI 的「构建时提交的说明」不同，此列表仅含包元数据。
                </p>
                </AdminMobileDisclosure>
                <div className="flex-table-container">
                  <div className="flex-table admin-desktop-releases-table admin-android-releases-table">
                    <div className="flex-table-header">
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-version">版本</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-filename">APK 文件名</div>
                      <div className="flex-table-cell flex-table-header-cell admin-android-col-size">大小</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-date">上传时间</div>
                      <div className="flex-table-cell flex-table-header-cell admin-desktop-col-platform">状态 / 操作</div>
                    </div>
                    <div className="flex-table-body">
                      {androidReleases.length === 0 ? (
                        <div className="flex-table-row empty-row">
                          <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>暂无 Android 版本，请使用 yarn build android upload 上传</div>
                        </div>
                      ) : (
                        androidReleases.map((r) => (
                          <div key={r.version} className="flex-table-row">
                            <div className="flex-table-cell admin-desktop-version-cell admin-desktop-col-version">{r.version}</div>
                            <div className="flex-table-cell admin-android-col-filename">{r.filename || '—'}</div>
                            <div className="flex-table-cell admin-android-col-size">
                              {r.size != null ? (r.size >= 1024 * 1024 ? (r.size / (1024 * 1024)).toFixed(1) + ' MB' : (r.size / 1024).toFixed(1) + ' KB') : '—'}
                            </div>
                            <div className="flex-table-cell admin-desktop-col-date">{r.uploaded_at || r.release_date ? formatDate(r.uploaded_at || r.release_date) : '—'}</div>
                            <AdminReleaseStatusCell
                              label={`Android v${r.version}`}
                              published={r.published}
                              closed={r.closed}
                              closeReason={r.close_reason}
                              cosUrl={r.cos_url}
                              downloadTitle="下载 APK"
                              onSetPublished={(v) => setAndroidReleasePublished(r.version, v)}
                              onSetClosed={(v) => setAndroidReleaseClosed(r.version, v)}
                              onDelete={() => setAndroidDeletePending({ version: r.version })}
                            />
                          </div>
                        ))
                      )}
                    </div>
                  </div>
                </div>
              </div>
            )}

            {activeTab === 'messages' && (
              <div className="admin-table-panel admin-table-panel--compact">
                <div className="admin-table-panel-scroll flex-table-container--compact">
                  <div className="flex-table">
                  {/* 表头 */}
                  <div className="flex-table-header">
                    {messageColumns.map((col, index) => (
                      <div
                        key={col.key}
                        className={`flex-table-cell flex-table-header-cell${col.key === 'checkbox' ? ' flex-table-cell--checkbox' : ''}`}
                        style={getSelectionTableCellStyle('messages', col, index)}
                      >
                        {col.key === 'checkbox' ? (
                          <input
                            type="checkbox"
                            checked={messages.length > 0 && messages.every(msg => selectedItems.messages.has(msg.id))}
                            onChange={(e) => handleSelectAll('messages', messages, e.target.checked)}
                            title="全选/取消全选"
                          />
                        ) : (
                          <span>{col.label}</span>
                        )}
                        {index < messageColumns.length - 1 && col.key !== 'checkbox' && (
                          <div
                            className="resizer"
                            onMouseDown={(e) => handleResizeStart(e, 'messages', index)}
                          />
                        )}
                      </div>
                    ))}
                  </div>
                  {/* 表体 */}
                  <div className="flex-table-body">
                    {loadingByTab.messages ? (
                      renderSkeletonRows(
                        messageColumns,
                        (col, index) => getSelectionTableCellStyle('messages', col, index),
                        'messages',
                      )
                    ) : messages.length === 0 ? (
                      <div className="flex-table-row empty-row">
                        <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>
                          暂无消息
                        </div>
                      </div>
                    ) : (
                      messages.map((msg) => {
                        const contentPlain = adminMessageContentToPlainString(msg.content);
                        return (
                        <div key={msg.id} className="flex-table-row">
                          {messageColumns.map((col, index) => (
                            <div
                              key={col.key}
                              className={`flex-table-cell${col.key === 'checkbox' ? ' flex-table-cell--checkbox' : ''}`}
                              style={getSelectionTableCellStyle('messages', col, index)}
                            >
                              {col.key === 'checkbox' && (
                                <input
                                  type="checkbox"
                                  checked={selectedItems.messages.has(msg.id)}
                                  onChange={(e) => handleItemSelect('messages', msg.id, e.target.checked)}
                                />
                              )}
                              {col.key === 'id' && <span className="conversation-id">{msg.id}</span>}
                              {col.key === 'conversation_id' && <span className="conversation-id">{msg.conversation_id}</span>}
                              {col.key === 'user_id' && msg.user_id}
                              {col.key === 'index' && msg.index}
                              {col.key === 'role' && msg.role}
                              {col.key === 'content' && (
                                contentPlain ? (
                                  <span title={contentPlain}>
                                    {contentPlain.length > 50
                                      ? `${contentPlain.substring(0, 50)}...`
                                      : contentPlain}
                                  </span>
                                ) : (
                                  <span>-</span>
                                )
                              )}
                              {col.key === 'source' && (
                                <button
                                  className="source-button"
                                  onClick={() => handleShowSource(msg)}
                                  title="查看源码"
                                >
                                  {'</>'}
                                </button>
                              )}
                            </div>
                          ))}
                        </div>
                        );
                      })
                    )}
                  </div>
                </div>
                </div>
                <div className="admin-pagination">
                  <span className="admin-pagination-info">
                    {messagesTotal === 0
                      ? '暂无数据'
                      : `第 ${messagesPageMeta.page} / ${messagesPageMeta.totalPages} 页，共 ${messagesTotal} 条`}
                  </span>
                  <button
                    type="button"
                    className="admin-pagination-btn"
                    disabled={messagesPageMeta.page <= 1 || messagesTotal === 0}
                    onClick={() => adminSetMsgPage(messagesPageMeta.page - 1)}
                  >
                    上一页
                  </button>
                  <button
                    type="button"
                    className="admin-pagination-btn"
                    disabled={
                      messagesTotal === 0 ||
                      messagesPageMeta.totalPages === 0 ||
                      messagesPageMeta.page >= messagesPageMeta.totalPages
                    }
                    onClick={() => adminSetMsgPage(messagesPageMeta.page + 1)}
                  >
                    下一页
                  </button>
                </div>
              </div>
            )}

            {activeTab === 'contextCompress' && (
              <div className="admin-table-panel admin-table-panel--compact">
                <AdminMobileDisclosure label="说明与使用方法" className="admin-table-help">
                <p className="settings-card-desc" style={{ margin: '0 0 0.75rem' }}>
                  仅列出存在 <code>context_summaries</code> 归档或 <code>active_context_summary_id</code> 的对话。
                  点击「归档详情」可查看各版摘要正文与当前 active。
                </p>
                </AdminMobileDisclosure>
                <div className="admin-table-panel-scroll flex-table-container--compact">
                  <div className="flex-table">
                    <div className="flex-table-header">
                      {contextCompressColumns.map((col, index) => (
                        <div
                          key={col.key}
                          className="flex-table-cell flex-table-header-cell"
                          style={getContextCompressCellStyle(index)}
                        >
                          <span>{col.label}</span>
                        </div>
                      ))}
                    </div>
                    <div className="flex-table-body">
                      {loadingByTab.contextCompress ? (
                        renderSkeletonRows(
                          contextCompressColumns,
                          (col, index) => getContextCompressCellStyle(index),
                          'contextCompress',
                        )
                      ) : contextCompressItems.length === 0 ? (
                        <div className="flex-table-row empty-row">
                          <div className="flex-table-cell empty-cell" style={{ width: '100%' }}>
                            暂无带压缩归档的对话（或当前页为空）
                          </div>
                        </div>
                      ) : (
                        contextCompressItems.map((row) => (
                          <div key={`${row.user_id}:${row.id}`} className="flex-table-row">
                            {contextCompressColumns.map((col, index) => (
                              <div
                                key={col.key}
                                className="flex-table-cell"
                                style={getContextCompressCellStyle(index)}
                              >
                                {col.key === 'id' && <span className="conversation-id">{row.id}</span>}
                                {col.key === 'user_id' && row.user_id}
                                {col.key === 'title' && (row.title || '新对话')}
                                {col.key === 'message_count' && (row.message_count ?? 0)}
                                {col.key === 'archive_count' && (row.archive_count ?? 0)}
                                {col.key === 'active_context_summary_id' && (
                                  <span className="conversation-id" title={row.active_context_summary_id || ''}>
                                    {row.active_context_summary_id || '—'}
                                  </span>
                                )}
                                {col.key === 'covers_exclusive_end' &&
                                  (row.covers_exclusive_end != null ? row.covers_exclusive_end : '—')}
                                {col.key === 'updated_at' &&
                                  (row.updated_at ? formatDate(row.updated_at) : '—')}
                                {col.key === 'detail' && (
                                  <button
                                    type="button"
                                    className="view-button"
                                    onClick={() => openContextCompressDetail(row)}
                                  >
                                    归档详情
                                  </button>
                                )}
                              </div>
                            ))}
                          </div>
                        ))
                      )}
                    </div>
                  </div>
                </div>
                <div className="admin-pagination">
                  <span className="admin-pagination-info">
                    {contextCompressTotal === 0
                      ? '暂无数据'
                      : `第 ${contextCompressPageMeta.page} / ${contextCompressPageMeta.totalPages} 页，共 ${contextCompressTotal} 条`}
                  </span>
                  <button
                    type="button"
                    className="admin-pagination-btn"
                    disabled={contextCompressPageMeta.page <= 1 || contextCompressTotal === 0}
                    onClick={() => adminSetCcPage(contextCompressPageMeta.page - 1)}
                  >
                    上一页
                  </button>
                  <button
                    type="button"
                    className="admin-pagination-btn"
                    disabled={
                      contextCompressTotal === 0 ||
                      contextCompressPageMeta.totalPages === 0 ||
                      contextCompressPageMeta.page >= contextCompressPageMeta.totalPages
                    }
                    onClick={() => adminSetCcPage(contextCompressPageMeta.page + 1)}
                  >
                    下一页
                  </button>
                </div>
              </div>
            )}

            {/* 服务器管理（区别于按数据表分页的标签页：纯运维操作 + 状态卡）。
                 放在 .admin-content-body 内部——通用规则 `.admin-content-body > * { flex:1 }`
                 给它列方向高度，内容从上往下排；放在 body 外面会被 body 的 flex:1 挤到底。 */}
            {activeTab === 'server' && (
              <ServerManagementPanel getAuthHeaders={getAuthHeaders} timeZone={timeZone} />
            )}
          </div>
        )}

        {/* FlopsHub 管理 */}
        {activeTab === 'flopsHub' && (
          <FlopsHubAdminPanel getAuthHeaders={getAuthHeaders} />
        )}
      </div>
        </div>
      </div>

      {releaseChangelogModal && (
        <div className="modal-overlay" onClick={() => setReleaseChangelogModal(null)}>
          <div
            className="modal-content admin-release-changelog-modal"
            onClick={(e) => e.stopPropagation()}
            role="dialog"
            aria-modal="true"
            aria-labelledby="admin-release-changelog-title"
          >
            <div className="modal-header">
              <h2 id="admin-release-changelog-title">{releaseChangelogModal.title}</h2>
              <button
                type="button"
                className="modal-close-button"
                onClick={() => setReleaseChangelogModal(null)}
                aria-label="关闭"
              >
                ×
              </button>
            </div>
            <div className="modal-body admin-release-changelog-modal-body">
              <AdminReleaseChangelogModalBody
                kind={releaseChangelogModal.kind}
                meta={releaseChangelogModal.meta}
              />
            </div>
            <div className="modal-footer">
              <button
                type="button"
                className="modal-close-button-footer"
                onClick={() => setReleaseChangelogModal(null)}
              >
                关闭
              </button>
            </div>
          </div>
        </div>
      )}

      {/* JSON 源码弹窗 */}
      {desktopDeletePending && (
        <div className="modal-overlay" onClick={() => setDesktopDeletePending(null)}>
          <div className="modal-content admin-desktop-delete-modal" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <h2>确认删除</h2>
              <button type="button" className="modal-close-button" onClick={() => setDesktopDeletePending(null)}>×</button>
            </div>
            <div className="modal-body">
              <p>确定删除 <strong>{desktopDeletePending.version}</strong>（{desktopDeletePending.platformLabel}）的安装包记录？删除后需重新上传该包才能再次发布。</p>
            </div>
            <div className="modal-footer">
              <button type="button" className="modal-close-button-footer" onClick={() => setDesktopDeletePending(null)}>取消</button>
              <button type="button" className="admin-desktop-delete-confirm-btn" onClick={() => deleteDesktopRelease(desktopDeletePending.version, desktopDeletePending.platform)}>确定删除</button>
            </div>
          </div>
        </div>
      )}

      {cliDeletePending && (
        <div className="modal-overlay" onClick={() => setCliDeletePending(null)}>
          <div className="modal-content admin-desktop-delete-modal" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <h2>确认删除</h2>
              <button type="button" className="modal-close-button" onClick={() => setCliDeletePending(null)}>
                ×
              </button>
            </div>
            <div className="modal-body">
              <p>
                确定删除 CLI 包 <strong>{cliDeletePending.version}</strong>（{cliDeletePending.variant}
                ）的记录？删除后需重新上传该包才能再次发布。
              </p>
            </div>
            <div className="modal-footer">
              <button type="button" className="modal-close-button-footer" onClick={() => setCliDeletePending(null)}>
                取消
              </button>
              <button
                type="button"
                className="admin-desktop-delete-confirm-btn"
                onClick={() => deleteCliRelease(cliDeletePending.version, cliDeletePending.variant)}
              >
                确定删除
              </button>
            </div>
          </div>
        </div>
      )}

      {rnDesktopDeletePending && (
        <div className="modal-overlay" onClick={() => setRnDesktopDeletePending(null)}>
          <div className="modal-content admin-desktop-delete-modal" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <h2>确认删除</h2>
              <button type="button" className="modal-close-button" onClick={() => setRnDesktopDeletePending(null)}>
                ×
              </button>
            </div>
            <div className="modal-body">
              <p>
                确定删除 FlopsResourceNode 桌面包 <strong>{rnDesktopDeletePending.version}</strong>（
                {rnDesktopDeletePending.platformLabel}）的记录？删除后需重新上传该包才能再次发布。
              </p>
            </div>
            <div className="modal-footer">
              <button type="button" className="modal-close-button-footer" onClick={() => setRnDesktopDeletePending(null)}>
                取消
              </button>
              <button
                type="button"
                className="admin-desktop-delete-confirm-btn"
                onClick={() => deleteRnDesktopRelease(rnDesktopDeletePending.version, rnDesktopDeletePending.platform)}
              >
                确定删除
              </button>
            </div>
          </div>
        </div>
      )}

      {rnCliDeletePending && (
        <div className="modal-overlay" onClick={() => setRnCliDeletePending(null)}>
          <div className="modal-content admin-desktop-delete-modal" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <h2>确认删除</h2>
              <button type="button" className="modal-close-button" onClick={() => setRnCliDeletePending(null)}>
                ×
              </button>
            </div>
            <div className="modal-body">
              <p>
                确定删除 Resource Node CLI 包 <strong>{rnCliDeletePending.version}</strong>（{rnCliDeletePending.variant}
                ）的记录？删除后需重新上传该包才能再次发布。
              </p>
            </div>
            <div className="modal-footer">
              <button type="button" className="modal-close-button-footer" onClick={() => setRnCliDeletePending(null)}>
                取消
              </button>
              <button
                type="button"
                className="admin-desktop-delete-confirm-btn"
                onClick={() => deleteRnCliRelease(rnCliDeletePending.version, rnCliDeletePending.variant)}
              >
                确定删除
              </button>
            </div>
          </div>
        </div>
      )}

      {androidDeletePending && (
        <div className="modal-overlay" onClick={() => setAndroidDeletePending(null)}>
          <div className="modal-content admin-desktop-delete-modal" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <h2>确认删除</h2>
              <button type="button" className="modal-close-button" onClick={() => setAndroidDeletePending(null)}>×</button>
            </div>
            <div className="modal-body">
              <p>确定删除 Android 版本 <strong>{androidDeletePending.version}</strong> 的记录？删除后需重新上传 APK 才能再次发布。</p>
            </div>
            <div className="modal-footer">
              <button type="button" className="modal-close-button-footer" onClick={() => setAndroidDeletePending(null)}>取消</button>
              <button type="button" className="admin-desktop-delete-confirm-btn" onClick={() => deleteAndroidRelease(androidDeletePending.version)}>确定删除</button>
            </div>
          </div>
        </div>
      )}

      {ccDetail.open && (
        <div className="modal-overlay" onClick={closeContextCompressDetail}>
          <div
            className="modal-content admin-cc-detail-modal"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="modal-header">
              <h2>上下文压缩归档</h2>
              <button
                type="button"
                className="modal-close-button"
                onClick={closeContextCompressDetail}
              >
                ×
              </button>
            </div>
            <div className="modal-body">
              {ccDetail.loading && <p>加载中…</p>}
              {ccDetail.error && !ccDetail.loading && (
                <p className="admin-cc-detail-error">{ccDetail.error}</p>
              )}
              {ccDetail.data && !ccDetail.loading && (
                <>
                  <p className="settings-card-desc" style={{ marginBottom: '0.75rem' }}>
                    对话 <code>{ccDetail.data.conversation_id}</code> · 用户{' '}
                    <code>{ccDetail.data.user_id}</code>
                    {ccDetail.data.title ? ` · ${ccDetail.data.title}` : ''}
                    <br />
                    服务端压缩开关（config）：{' '}
                    <strong>{ccDetail.data.compress_enabled_runtime ? '已启用' : '未启用'}</strong>
                    {' · '}
                    当前 active ID：{' '}
                    <code>{ccDetail.data.active_context_summary_id || '—'}</code>
                  </p>
                  {(ccDetail.data.context_summaries || []).length === 0 ? (
                    <p>无归档条目（仅可能存在孤立的 active 指针）。</p>
                  ) : (
                    (ccDetail.data.context_summaries || []).map((s, i) => {
                      const isActive = ccDetail.data.active_context_summary_id === s?.id;
                      return (
                        <div
                          key={s?.id || i}
                          className={`admin-cc-detail-summary${isActive ? ' is-active' : ''}`}
                        >
                          <div className="admin-cc-detail-summary-meta">
                            <strong>{s?.id || '(无 id)'}</strong>
                            {isActive && <span className="admin-cc-detail-badge">当前 active</span>}
                            <span className="admin-cc-detail-meta-bits">
                              {s?.created_at ? `创建 ${formatDate(s.created_at)}` : ''}
                              {s?.covers_exclusive_end != null
                                ? ` · 覆盖至下标 ${s.covers_exclusive_end}`
                                : ''}
                              {s?.supersedes ? ` · 接替 ${s.supersedes}` : ''}
                            </span>
                          </div>
                          <pre className="admin-cc-detail-summary-text">
                            {(s?.summary_text || '').trim() || '（无正文）'}
                          </pre>
                        </div>
                      );
                    })
                  )}
                </>
              )}
            </div>
            <div className="modal-footer">
              <button
                type="button"
                className="modal-close-button-footer"
                onClick={closeContextCompressDetail}
              >
                关闭
              </button>
            </div>
          </div>
        </div>
      )}

      {createUserModalOpen && (
        <div className="modal-overlay" onClick={closeCreateUserModal}>
          <div className="modal-content admin-create-user-modal" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <h2>创建新用户</h2>
              <button type="button" className="modal-close-button" onClick={closeCreateUserModal} aria-label="关闭">
                ×
              </button>
            </div>
            <form className="modal-body admin-create-user-form" onSubmit={handleCreateUserSubmit}>
              <label className="admin-create-user-label">
                用户 ID <span className="admin-create-user-required">*</span>
                <input
                  type="text"
                  className="admin-create-user-input"
                  value={createUserForm.id}
                  onChange={(ev) => setCreateUserForm((f) => ({ ...f, id: ev.target.value }))}
                  disabled={createUserSubmitting}
                  autoComplete="username"
                  placeholder="登录用，不可含冒号"
                />
              </label>
              <label className="admin-create-user-label">
                密码 <span className="admin-create-user-required">*</span>
                <input
                  type="password"
                  className="admin-create-user-input"
                  value={createUserForm.password}
                  onChange={(ev) => setCreateUserForm((f) => ({ ...f, password: ev.target.value }))}
                  disabled={createUserSubmitting}
                  autoComplete="new-password"
                />
              </label>
              <label className="admin-create-user-label">
                昵称（可选）
                <input
                  type="text"
                  className="admin-create-user-input"
                  value={createUserForm.nickname}
                  onChange={(ev) => setCreateUserForm((f) => ({ ...f, nickname: ev.target.value }))}
                  disabled={createUserSubmitting}
                  placeholder="留空则与用户 ID 相同"
                />
              </label>
              {createUserError ? (
                <div className="admin-create-user-error" role="alert">
                  {createUserError}
                </div>
              ) : null}
              <div className="modal-footer admin-create-user-footer">
                <button
                  type="button"
                  className="modal-close-button-footer"
                  onClick={closeCreateUserModal}
                  disabled={createUserSubmitting}
                >
                  取消
                </button>
                <button type="submit" className="admin-create-user-submit" disabled={createUserSubmitting}>
                  {createUserSubmitting ? '创建中…' : '创建'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      <EditProfileModal
        open={!!profileEditUser}
        onClose={() => setProfileEditUser(null)}
        user={profileEditUser}
        title="编辑用户资料"
        onSaved={async () => {
          await refreshAdminUsersList();
          if (profileEditUser && user && profileEditUser.id === user.id) {
            await checkAuth();
          }
        }}
      />

      {modalOpen && (
        <div className="modal-overlay" onClick={handleCloseModal}>
          <div className="modal-content" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <h2>源码</h2>
              <button className="modal-close-button" onClick={handleCloseModal}>
                ×
              </button>
            </div>
            <div className="modal-body">
              <pre className="modal-json-content">{modalContent}</pre>
            </div>
            <div className="modal-footer">
              {user?.id === 'steven' && sourceEnvelope && (
                <button
                  className="modal-copy-button"
                  style={{ background: '#7a3' }}
                  onClick={handleExportEnvelope}
                  title="复制 envelope base64，到隔离设备上用 steven.key 手工解码"
                >
                  {envelopeCopied ? 'envelope 已复制 ✓' : '复制 envelope (隔离设备解码用)'}
                </button>
              )}
              <button className="modal-copy-button" onClick={() => {
                navigator.clipboard.writeText(modalContent);
                alert('已复制到剪贴板');
              }}>
                复制
              </button>
              <button className="modal-close-button-footer" onClick={handleCloseModal}>
                关闭
              </button>
            </div>
          </div>
        </div>
      )}

      {/* envelope 解码弹窗 —— 已撤掉。Q10 决议：steven.key 不进生产代码 / 浏览器。
         「复制 envelope」按钮把 base64 envelope 放进剪贴板，到隔离本地设备上手工解。 */}
    </div>
  );
}

/* ═══════════════════════════ FlopsHub Admin Panel ═══════════════════════════ */

function FlopsHubAdminPanel({ getAuthHeaders }) {
  const [skills, setSkills] = useState([]);
  const [listLoading, setListLoading] = useState(false);
  const [listErr, setListErr] = useState(null);

  const [publishForm, setPublishForm] = useState({ slug: '', name: '', description: '', tags: '', version: '' });
  const [uploadFile, setUploadFile] = useState(null);
  const [publishLoading, setPublishLoading] = useState(false);
  const [publishMsg, setPublishMsg] = useState(null);
  const [publishResult, setPublishResult] = useState(null);

  const [deleteSlug, setDeleteSlug] = useState(null);
  const [deleteLoading, setDeleteLoading] = useState(false);

  const [detailSlug, setDetailSlug] = useState(null);
  const [detailData, setDetailData] = useState(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailErr, setDetailErr] = useState(null);

  const fileInputRef = useRef(null);

  const loadSkills = useCallback(async () => {
    setListLoading(true);
    setListErr(null);
    try {
      const r = await fetch('/api/admin/flopshub/skills?limit=100', { headers: getAuthHeaders() });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d?.detail || d?.error || `HTTP ${r.status}`);
      setSkills(Array.isArray(d.skills) ? d.skills : []);
    } catch (e) {
      setListErr(e?.message || String(e));
    } finally {
      setListLoading(false);
    }
  }, [getAuthHeaders]);

  useEffect(() => { void loadSkills(); }, [loadSkills]);

  const handleUploadAndPublish = async (e) => {
    e.preventDefault();
    setPublishMsg(null);
    setPublishResult(null);
    if (!uploadFile) { setPublishMsg({ ok: false, text: '请先选择 .zip 文件' }); return; }
    const slug = publishForm.slug.trim();
    if (!slug) { setPublishMsg({ ok: false, text: 'slug 为必填' }); return; }
    const name = publishForm.name.trim() || slug;
    setPublishLoading(true);
    try {
      const fd = new FormData();
      fd.append('file', uploadFile);
      fd.append('slug', slug);
      fd.append('name', name);
      if (publishForm.description.trim()) fd.append('description', publishForm.description.trim());
      if (publishForm.tags.trim()) fd.append('tags', publishForm.tags.trim());
      if (publishForm.version.trim()) fd.append('version', publishForm.version.trim());
      const r = await fetch('/api/admin/flopshub/skills/upload-and-publish', {
        method: 'POST',
        headers: getAuthHeaders(),
        body: fd,
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d?.detail || d?.error || `HTTP ${r.status}`);
      setPublishResult(d);
      setPublishMsg({ ok: true, text: `「${slug}」发布成功${d.is_pure_prompt ? ' · 纯提示词 ✓' : ' · 需本地执行'}` });
      setPublishForm({ slug: '', name: '', description: '', tags: '', version: '' });
      setUploadFile(null);
      if (fileInputRef.current) fileInputRef.current.value = '';
      void loadSkills();
    } catch (e) {
      setPublishMsg({ ok: false, text: e?.message || String(e) });
    } finally {
      setPublishLoading(false);
    }
  };

  const handleDelete = async (slug) => {
    if (!window.confirm(`确认从 FlopsHub 删除「${slug}」？`)) return;
    setDeleteLoading(true);
    setDeleteSlug(slug);
    try {
      const r = await fetch(`/api/admin/flopshub/skills/${encodeURIComponent(slug)}`, {
        method: 'DELETE',
        headers: getAuthHeaders(),
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d?.detail || d?.error || `HTTP ${r.status}`);
      void loadSkills();
    } catch (e) {
      alert(`删除失败：${e?.message || String(e)}`);
    } finally {
      setDeleteLoading(false);
      setDeleteSlug(null);
    }
  };

  const loadDetail = async (slug) => {
    setDetailSlug(slug);
    setDetailData(null);
    setDetailErr(null);
    setDetailLoading(true);
    try {
      const r = await fetch(`/api/admin/flopshub/skills/${encodeURIComponent(slug)}`, { headers: getAuthHeaders() });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d?.detail || d?.error || `HTTP ${r.status}`);
      setDetailData(d);
    } catch (e) {
      setDetailErr(e?.message || String(e));
    } finally {
      setDetailLoading(false);
    }
  };

  const purityBg = (isPure) => {
    if (isPure === true) return { background: 'hsl(145 55% 92%)', color: 'hsl(145 48% 28%)', borderColor: 'hsl(145 40% 76%)' };
    if (isPure === false) return { background: 'hsl(28 80% 92%)', color: 'hsl(28 58% 32%)', borderColor: 'hsl(28 55% 74%)' };
    return { background: '#f4f4f5', color: '#71717a', borderColor: '#e5e7eb' };
  };

  return (
    <div className="admin-fh-panel">
      <h2 className="admin-fh-title">FlopsHub 技能管理</h2>
      <AdminMobileDisclosure label="技能管理说明" className="admin-intro-disclosure">
                <p className="admin-fh-lead">
        管理第一方技能 Registry。上传 .zip（内含 SKILL.md）后 AI 自动评估纯提示词；用户可直接从 FlopsHub 安装到本地或全局。
      </p>
              </AdminMobileDisclosure>

      {/* ── Upload & publish ── */}
      <AdminMobileDisclosure label={publishLoading ? '上传并发布技能 · 处理中' : publishMsg ? `上传并发布技能 · ${publishMsg.ok ? '已完成' : '失败'}` : '上传并发布技能'} className="admin-fh-publish-disclosure">
      <section className="admin-fh-section">
        <h3 className="admin-fh-section-title">上传并发布技能</h3>
        <form className="admin-fh-form" onSubmit={handleUploadAndPublish}>
          <div className="admin-fh-form-row">
            <label className="admin-fh-label">
              <span>Slug <span className="admin-fh-required">*</span></span>
              <input
                className="admin-fh-input"
                type="text"
                value={publishForm.slug}
                placeholder="writing-coach"
                onChange={(e) => setPublishForm((f) => ({ ...f, slug: e.target.value }))}
                disabled={publishLoading}
              />
            </label>
            <label className="admin-fh-label">
              <span>显示名称</span>
              <input
                className="admin-fh-input"
                type="text"
                value={publishForm.name}
                placeholder="写作教练"
                onChange={(e) => setPublishForm((f) => ({ ...f, name: e.target.value }))}
                disabled={publishLoading}
              />
            </label>
            <label className="admin-fh-label">
              <span>版本（可选）</span>
              <input
                className="admin-fh-input"
                type="text"
                value={publishForm.version}
                placeholder="1.0.0"
                onChange={(e) => setPublishForm((f) => ({ ...f, version: e.target.value }))}
                disabled={publishLoading}
              />
            </label>
          </div>
          <label className="admin-fh-label admin-fh-label--full">
            <span>描述（可选）</span>
            <input
              className="admin-fh-input"
              type="text"
              value={publishForm.description}
              placeholder="一行简介"
              onChange={(e) => setPublishForm((f) => ({ ...f, description: e.target.value }))}
              disabled={publishLoading}
            />
          </label>
          <label className="admin-fh-label admin-fh-label--full">
            <span>标签（逗号分隔，可选）</span>
            <input
              className="admin-fh-input"
              type="text"
              value={publishForm.tags}
              placeholder="writing, productivity"
              onChange={(e) => setPublishForm((f) => ({ ...f, tags: e.target.value }))}
              disabled={publishLoading}
            />
          </label>
          <label className="admin-fh-label admin-fh-label--full">
            <span>技能 ZIP 包 <span className="admin-fh-required">*</span></span>
            <input
              ref={fileInputRef}
              className="admin-fh-file-input"
              type="file"
              accept=".zip"
              onChange={(e) => setUploadFile(e.target.files?.[0] || null)}
              disabled={publishLoading}
            />
            {uploadFile && <span className="admin-fh-file-name">{uploadFile.name}（{(uploadFile.size / 1024).toFixed(1)} KB）</span>}
          </label>
          <div className="admin-fh-form-actions">
            <button type="submit" className="admin-fh-publish-btn" disabled={publishLoading}>
              {publishLoading ? '上传评估中…' : '上传并发布'}
            </button>
          </div>
          {publishMsg && (
            <p className={`admin-fh-msg ${publishMsg.ok ? 'admin-fh-msg--ok' : 'admin-fh-msg--err'}`}>
              {publishMsg.text}
            </p>
          )}
          {publishResult && (
            <div className="admin-fh-publish-result">
              <div className="admin-fh-publish-result-row">
                <span
                  className="admin-fh-purity-chip"
                  style={purityBg(publishResult.is_pure_prompt)}
                >
                  {publishResult.is_pure_prompt === true ? '✓ 纯提示词' : publishResult.is_pure_prompt === false ? '✗ 需本地执行' : '? 评估失败'}
                </span>
                <span className="admin-fh-publish-result-conf">置信度：{publishResult.purity_confidence || '—'}</span>
              </div>
              {publishResult.purity_reasoning && (
                <p className="admin-fh-publish-result-reasoning">{publishResult.purity_reasoning}</p>
              )}
              {Array.isArray(publishResult.detected_local_dependencies) && publishResult.detected_local_dependencies.length > 0 && (
                <p className="admin-fh-publish-result-deps">
                  本地依赖：{publishResult.detected_local_dependencies.join('、')}
                </p>
              )}
            </div>
          )}
        </form>
      </section>

      </AdminMobileDisclosure>

      {/* ── Skills list ── */}
      <section className="admin-fh-section">
        <div className="admin-fh-section-head">
          <h3 className="admin-fh-section-title">已发布技能（{skills.length}）</h3>
          <button type="button" className="admin-fh-refresh-btn" onClick={loadSkills} disabled={listLoading}>
            {listLoading ? '加载中…' : '刷新'}
          </button>
        </div>
        {listErr && <p className="admin-fh-msg admin-fh-msg--err">{listErr}</p>}
        {listLoading && skills.length === 0 && <p className="admin-fh-loading">加载中…</p>}
        {!listLoading && skills.length === 0 && !listErr && (
          <p className="admin-fh-empty">暂无发布的技能。</p>
        )}
        {skills.length > 0 && (
          <div className="admin-fh-skills-table">
            <div className="admin-fh-skills-header">
              <span className="admin-fh-col admin-fh-col--slug">Slug</span>
              <span className="admin-fh-col admin-fh-col--name">名称</span>
              <span className="admin-fh-col admin-fh-col--purity">纯提示词</span>
              <span className="admin-fh-col admin-fh-col--ver">版本</span>
              <span className="admin-fh-col admin-fh-col--date">发布时间</span>
              <span className="admin-fh-col admin-fh-col--actions">操作</span>
            </div>
            {skills.map((sk) => {
              const isDel = deleteSlug === sk.slug && deleteLoading;
              return (
                <div key={sk.slug} className="admin-fh-skills-row">
                  <span className="admin-fh-col admin-fh-col--slug">
                    <code className="admin-fh-slug-code">{sk.slug}</code>
                  </span>
                  <span className="admin-fh-col admin-fh-col--name">{sk.name || sk.slug}</span>
                  <span className="admin-fh-col admin-fh-col--purity">
                    <span className="admin-fh-purity-chip" style={purityBg(sk.is_pure_prompt)}>
                      {sk.is_pure_prompt === true ? '纯提示词' : sk.is_pure_prompt === false ? '需本地' : '?'}
                    </span>
                  </span>
                  <span className="admin-fh-col admin-fh-col--ver">{sk.version || '—'}</span>
                  <span className="admin-fh-col admin-fh-col--date">
                    {sk.published_at ? sk.published_at.replace('T', ' ').slice(0, 16) : '—'}
                  </span>
                  <span className="admin-fh-col admin-fh-col--actions">
                    <button
                      type="button"
                      className="admin-fh-action-btn admin-fh-action-btn--detail"
                      onClick={() => void loadDetail(sk.slug)}
                    >
                      详情
                    </button>
                    <button
                      type="button"
                      className="admin-fh-action-btn admin-fh-action-btn--delete"
                      disabled={isDel}
                      onClick={() => void handleDelete(sk.slug)}
                    >
                      {isDel ? '删除中…' : '删除'}
                    </button>
                  </span>
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* ── Detail drawer ── */}
      {detailSlug && (
        <div className="admin-fh-detail-overlay" onClick={(e) => { if (e.target === e.currentTarget) setDetailSlug(null); }}>
          <div className="admin-fh-detail-panel" role="dialog" aria-modal="true" aria-labelledby="admin-fh-detail-title">
            <div className="admin-fh-detail-head">
              <h3 className="admin-fh-detail-title" id="admin-fh-detail-title">{detailSlug}</h3>
              <button type="button" className="admin-fh-detail-close" aria-label="关闭详情" onClick={() => setDetailSlug(null)}>×</button>
            </div>
            <div className="admin-fh-detail-body">
              {detailLoading && <p>加载中…</p>}
              {detailErr && <p className="admin-fh-msg admin-fh-msg--err">{detailErr}</p>}
              {detailData && !detailLoading && (
                <>
                  <div className="admin-fh-publish-result">
                    <div className="admin-fh-publish-result-row">
                      <span className="admin-fh-purity-chip" style={purityBg(detailData.skill?.is_pure_prompt)}>
                        {detailData.skill?.is_pure_prompt === true ? '✓ 纯提示词' : '✗ 需本地执行'}
                      </span>
                      <span className="admin-fh-publish-result-conf">置信度：{detailData.skill?.purity_confidence || '—'}</span>
                    </div>
                    {detailData.skill?.purity_reasoning && (
                      <p className="admin-fh-publish-result-reasoning">{detailData.skill.purity_reasoning}</p>
                    )}
                    {Array.isArray(detailData.skill?.detected_local_dependencies) && detailData.skill.detected_local_dependencies.length > 0 && (
                      <p className="admin-fh-publish-result-deps">
                        本地依赖：{detailData.skill.detected_local_dependencies.join('、')}
                      </p>
                    )}
                  </div>
                  {detailData.skill?.description && (
                    <p className="admin-fh-detail-desc">{detailData.skill.description}</p>
                  )}
                  <div className="admin-fh-detail-meta-grid">
                    {detailData.skill?.version && <div><strong>版本</strong><span>{detailData.skill.version}</span></div>}
                    {detailData.skill?.published_at && <div><strong>发布时间</strong><span>{detailData.skill.published_at.replace('T', ' ').slice(0, 16)}</span></div>}
                    {detailData.skill?.tags?.length > 0 && <div><strong>标签</strong><span>{detailData.skill.tags.join('、')}</span></div>}
                    {detailData.skill?.zip_cos_url && (
                      <div><strong>ZIP</strong><a href={detailData.skill.zip_cos_url} target="_blank" rel="noopener noreferrer" className="admin-fh-cos-link">下载</a></div>
                    )}
                  </div>
                  {detailData.skill_md_body && (
                    <details className="admin-fh-skill-md-details">
                      <summary>SKILL.md 内容</summary>
                      <pre className="admin-fh-skill-md-pre">{detailData.skill_md_body}</pre>
                    </details>
                  )}
                </>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

/* ═══════════════════════════ Server Management Panel ═══════════════════════════ */

function humanizeUptimeFromIso(iso) {
  if (!iso) return '—';
  const t = parseUserInstantEpoch(iso);
  if (Number.isNaN(t)) return '—';
  const sec = Math.max(0, Math.floor((Date.now() - t) / 1000));
  if (sec < 60) return `${sec} 秒前上线`;
  const min = Math.floor(sec / 60);
  if (min < 60) return `${min} 分钟前上线`;
  const hr = Math.floor(min / 60);
  const remMin = min % 60;
  if (hr < 24) return `${hr} 小时 ${remMin} 分前上线`;
  const day = Math.floor(hr / 24);
  const remHr = hr % 24;
  return `${day} 天 ${remHr} 小时前上线`;
}

function formatIsoLocal(iso, timeZone) {
  return formatUserDateTime(iso, timeZone, {
    year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
  }) || (iso || '—');
}

function ServerManagementPanel({ getAuthHeaders, timeZone }) {
  const [info, setInfo] = useState(null);
  const [infoErr, setInfoErr] = useState(null);
  const [loading, setLoading] = useState(false);
  const [nowTick, setNowTick] = useState(Date.now());
  const [health, setHealth] = useState(null);
  const [healthErr, setHealthErr] = useState(null);
  const [healthLoading, setHealthLoading] = useState(true);
  const manualHealthAbortRef = useRef(null);

  const fetchInfo = useCallback(async () => {
    setLoading(true);
    setInfoErr(null);
    try {
      const r = await fetch('/api/server-info', { headers: getAuthHeaders() });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d?.detail || `HTTP ${r.status}`);
      setInfo(d);
      return d;
    } catch (e) {
      setInfoErr(e?.message || String(e));
      return null;
    } finally {
      setLoading(false);
    }
  }, [getAuthHeaders]);

  const fetchHealth = useCallback(async (signal) => {
    setHealthLoading(true);
    try {
      const r = await fetch(ADMIN_SERVER_HEALTH_ENDPOINT, {
        headers: getAuthHeaders(),
        cache: 'no-store',
        signal,
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d?.detail || `HTTP ${r.status}`);
      if (signal?.aborted) return null;
      setHealth(d);
      setHealthErr(null);
      return d;
    } catch (e) {
      if (e?.name === 'AbortError' || signal?.aborted) return null;
      setHealthErr(e?.message || String(e));
      return null;
    } finally {
      if (!signal?.aborted) {
        setHealthLoading(false);
      }
    }
  }, [getAuthHeaders]);

  const handleManualHealthRefresh = useCallback(() => {
    manualHealthAbortRef.current?.abort();
    const controller = new AbortController();
    manualHealthAbortRef.current = controller;
    void fetchHealth(controller.signal);
  }, [fetchHealth]);

  useEffect(() => () => {
    manualHealthAbortRef.current?.abort();
    manualHealthAbortRef.current = null;
  }, []);

  useEffect(() => { void fetchInfo(); }, [fetchInfo]);

  useEffect(() => startVisiblePolling({
    intervalMs: ADMIN_SERVER_HEALTH_POLL_MS,
    onPoll: fetchHealth,
  }), [fetchHealth]);

  // 让 "上线 X 前" 自动滴答（每 15s 更新一次显示）；不重新请求 server-info。
  useEffect(() => {
    const t = setInterval(() => setNowTick(Date.now()), 15000);
    return () => clearInterval(t);
  }, []);

  const topChangelog = Array.isArray(info?.changelog) && info.changelog[0] ? info.changelog[0] : null;
  const lastTrig = info?.last_reload_trigger;
  // nowTick 仅为重新计算"上线 X 前"
  const uptimeStr = useMemo(() => humanizeUptimeFromIso(info?.started_at), [info?.started_at, nowTick]);
  const healthView = useMemo(
    () => deriveServerHealthView(health, {
      loading: healthLoading,
      error: healthErr,
      formatTime: (iso) => formatIsoLocal(iso, timeZone),
    }),
    [health, healthLoading, healthErr, timeZone],
  );

  return (
    <div className="admin-sm-panel">
      <h2 className="admin-sm-title">服务器管理</h2>
      <AdminMobileDisclosure label="运维说明" className="admin-intro-disclosure">
                <p className="admin-sm-lead">
        整体的运维入口（不是按数据表分类的那种）。这里展示当前 worker 状态、主机健康状态、内置技能清单，并可手动触发热加载——
        让 server 重新读 <code>version.txt</code> 与 <code>backend/changelog.json</code> 并重启 worker。
      </p>
              </AdminMobileDisclosure>

      {infoErr && (
        <div className="admin-sm-error">读取服务器信息失败：{infoErr}</div>
      )}

      <section className="admin-sm-section" aria-labelledby="admin-sm-health-title">
        <div className="admin-sm-section-head">
          <h3 id="admin-sm-health-title" className="admin-sm-section-title">服务器健康状态</h3>
          <span
            className={`admin-sm-health-badge admin-sm-health-badge--${healthView.tone}`}
            role="status"
          >
            {healthView.badgeLabel}
          </span>
          <button
            type="button"
            className="admin-sm-refresh-btn"
            onClick={handleManualHealthRefresh}
            disabled={healthLoading}
          >
            {healthLoading ? '刷新中…' : '刷新'}
          </button>
        </div>
        {healthView.notice && (
          <div className="admin-sm-health-notice">{healthView.notice}</div>
        )}
        <div className={`admin-sm-metric-grid${healthView.isStale ? ' admin-sm-metric-grid--stale' : ''}`}>
          {healthView.cells.map((cell) => (
            <div key={cell.key} className="admin-sm-metric">
              <div className="admin-sm-metric-label">{cell.label}</div>
              <div className="admin-sm-metric-value">{cell.value}</div>
              <div
                className="admin-sm-meter"
                role="meter"
                aria-label={`${cell.label}占用`}
                aria-valuemin={0}
                aria-valuemax={100}
                aria-valuenow={cell.pct ?? undefined}
                aria-valuetext={cell.value}
              >
                <span style={{ width: `${cell.pct ?? 0}%` }} />
              </div>
              <div className="admin-sm-metric-sub">{cell.sub}</div>
            </div>
          ))}
        </div>
        <dl className="admin-sm-health-meta">
          <div>
            <dt>采样时间</dt>
            <dd>{healthView.sampledAtDisplay}</dd>
          </div>
          <div>
            <dt>新鲜度</dt>
            <dd>{healthView.freshnessLabel}</dd>
          </div>
          <div>
            <dt>刷新</dt>
            <dd>每 10 秒自动刷新（仅页面可见时）</dd>
          </div>
        </dl>
      </section>

      <section className="admin-sm-section">
        <div className="admin-sm-section-head">
          <h3 className="admin-sm-section-title">运行状态</h3>
          <button
            type="button"
            className="admin-sm-refresh-btn"
            onClick={() => void fetchInfo()}
            disabled={loading}
          >
            {loading ? '刷新中…' : '刷新'}
          </button>
        </div>
        <div className="admin-sm-status-grid">
          <div className="admin-sm-status-cell">
            <div className="admin-sm-status-label">版本</div>
            <div className="admin-sm-status-value">{info?.server_version || '—'}</div>
          </div>
          <div className="admin-sm-status-cell">
            <div className="admin-sm-status-label">本 worker 启动于</div>
            <div className="admin-sm-status-value">{formatIsoLocal(info?.started_at, timeZone)}</div>
            <div className="admin-sm-status-sub">{uptimeStr}</div>
          </div>
          <div className="admin-sm-status-cell">
            <div className="admin-sm-status-label">Native 内置技能</div>
            <div className="admin-sm-status-value">{(info?.native_skills || []).length} 个</div>
            <div className="admin-sm-status-sub">
              {(info?.native_skills || []).map((s) => s.slug).join('、') || '—'}
            </div>
          </div>
          <div className="admin-sm-status-cell">
            <div className="admin-sm-status-label">最近一次手动热加载</div>
            {lastTrig ? (
              <>
                <div className="admin-sm-status-value">{formatIsoLocal(lastTrig.triggered_at, timeZone)}</div>
                <div className="admin-sm-status-sub">by {lastTrig.triggered_by}</div>
              </>
            ) : (
              <div className="admin-sm-status-value">—</div>
            )}
          </div>
        </div>
      </section>

      {topChangelog && (
        <section className="admin-sm-section">
          <div className="admin-sm-section-head">
            <h3 className="admin-sm-section-title">最新 changelog 顶条</h3>
            <span className="admin-sm-tag">{topChangelog.version} · {topChangelog.date}</span>
          </div>
          <ul className="admin-sm-changelog-list">
            {(topChangelog.changes || []).map((c, i) => (
              <li key={i}>{c}</li>
            ))}
          </ul>
        </section>
      )}

      <section className="admin-sm-section admin-sm-section--reload">
        <div className="admin-sm-section-head">
          <h3 className="admin-sm-section-title">手动热加载</h3>
        </div>
        <p className="admin-sm-reload-hint">
          uvicorn <code>--reload</code> 默认只监听 <code>*.py</code>；单独改 <code>changelog.json</code> 或 <code>version.txt</code>{' '}
          不会触发重启。此按钮通过 touch 哨兵文件强制 worker 重启，新 worker 上线后会自然重新读这两份文件。
          <strong> 进行中的 SSE / WebSocket 连接会断开（前端有自动重连）。</strong>
        </p>
        <div className="admin-sm-reload-actions">
          <ServerHotReloadAction
            variant="button"
            getAuthHeaders={getAuthHeaders}
            onReloaded={() => { void fetchInfo(); }}
          />
        </div>
      </section>
    </div>
  );
}

export default Admin;

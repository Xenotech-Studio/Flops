import { extractInjectionAttachments } from "../flops-chat-ui/userMessageMedia.js";
import { normalizeCocoderLayout, performanceTabDevice, performanceTabKey } from "../cocoder-ui-core/lib/cocoderIdentity.js";
import { mergeProviderActivity, decryptProviderDisplay } from '../utils/providerActivity.js';
import { resetSteeredAttempt } from '../utils/steerAttempt';
import {
  injectionBlocks,
  reconcileInjections,
  upsertInjection,
  upsertTaskEventBlock,
  upsertTriggerTaskEventMessage,
} from "../utils/injectionIdentity.mjs";
import { startInputPresentation, projectInputPresentation, reconcilePendingPresentation } from '../utils/inputPresentation.mjs';
import { cancelAndRefreshInput, cancellationOutcome, isPendingInput } from '../utils/queueCancellation.mjs';
import { retainInput, inputOutboxFor, requireDurableProtocol } from '../utils/durableInput';
import { mergePendingInputs, mergeDeliveredInput } from '../utils/inputOutbox.mjs';
import { createRegenerateRequest, regenerateRequestBody, findRegenerateTarget } from '../utils/regenerateRequest.mjs';
import UserMessageContent from '../flops-chat-ui/UserMessageContent.jsx';
import '../flops-chat-ui/conversationReferences.css';
import { ConversationReferencesProvider } from '../flops-chat-ui/ConversationReferences.jsx';
import { createConversationRefsApi } from '../utils/conversationRefsApi.js';
import { useComposerReferences, useConversationReferencePaste } from '../flops-chat-ui/useComposerReferences.js';
import { flopsRefsUnavailable, FLOPS_REFS_UNAVAILABLE_TEXT } from '../flops-chat-ui/flopsRefsState.js';
import { useState, useEffect, useLayoutEffect, useRef, useMemo, useCallback } from 'react';
import {
  formatContextComposerHoverDetail,
  formatConversationHeaderUsageDisplay,
  getComposerContextRingPercent,
  chooseContextUsageSnapshot,
  getConversationContextCompressMessagePercent,
} from '../utils/formatUsage.js';
import { flushSync } from 'react-dom';
import { useParams, useNavigate, useLocation, Link } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import {
  authStorage,
  getTransportPubkey,
} from '../userSystem/index.js';
import {
  mergeDocumentBlocks,
  createThinkingHeartbeatController,
  UsageHoverTooltip,
  USAGE_HINT_INLINE_ELLIPSIS_CLASS,
  resolveContextCompressDividerPlacement,
  RegenerateConfirmModal,
  BranchConfirmModal,
  FlowDocItemMetaProvider,
  ChatScrollRootContext,
  ConversationAttachmentsContext,
  ConversationAgentLabelContext,
  ConversationIdContext,
  ModelVisionContext,
  ToolCardDiagContext,
  TtsPlaybackContext,
  messageAudioController,
  resolveEffectiveSpeechRate,
  // 客户端消息加密层 —— 从 userSystem 搬出来后由 chat-ui 维护
  // (K_conv / K_agent 派生、缓存、消息字段解密、SSE encrypted_chunk 透传解密、
  //  以及拉对话后的 orchestration helper decryptIncomingConvIfNeeded)
  decryptIncomingConvIfNeeded,
  // S9 加密子对话：K_conv 不在自己身上，存在父对话 meta 的加密 map 里
  getParentConvMeta,
  primeChildKeysFromParent,
  // WP3 subagent 编排：档 B 授权解密桥 + eager-mint 的密钥编排
  buildAccessDecisionBody,
  buildTitlesDecisionBody,
  mintChildDirectBlob,
  wrapKConvForWire,
  decryptSseChunkLocal,
  setCachedKConv,
  getCachedKConv,
  clearCachedKConv,
  deriveKConvFromBlob,
  generateKConvAndBlob,
  wrapParentKConv,
  encryptTitleWithKConv,
  deriveKAgentFromBlob,
  generateKAgentAndBlob,
  wrapKAgentForWire,
  setCachedKAgent,
  getCachedKAgent,
  clearCachedKAgent,
  base64ToBytes,
  bytesToBase64,
  aesGcmEncrypt,
  // show_visual 图卡回注：事件名/上限/溯源前缀都取共享契约，别在宿主里各写一份
  WIDGET_ECHO_EVENT,
  WIDGET_ECHO_ACK_EVENT,
  WIDGET_ECHO_MAX_TEXT,
  WIDGET_ECHO_QUEUE_SOFT_MAX,
  formatWidgetEcho,
  // Coplanner 任务卡自动聚焦：对话级读/未读消费模型
  latestTaskJump,
  readCoplannerFocusWatermark,
  writeCoplannerFocusWatermark,
  // Cocoder 代码引用 pill（Web W1）：点 [[ref:...]] pill → 只读片段预览
  CocoderRefContext,
  CocoderWorkspaceContext,
  useTopBarWidgets,
  ComposerAutoOpenPackagesHint,
  resolvePendingAutoOpenPackages,
  applyToolPackageNavResultToOpened,
  MID_GEN_SEND_MODE_ENTER_INTERJECT,
  MID_GEN_SEND_MODE_BOTH_INTERJECT,
  midGenerationModifierLabel,
  resolveMidGenerationEnterAction,
  resolveMidGenerationPrimaryAction,
  DIRECT_SUBAGENT_SOURCE,
  DirectSubagentComposerBar,
  useDirectSubagentComposer,
  buildUnifiedSlashOptions,
  detectDirectSubagentCommand,
  isDirectSubagentQueueItem,
  buildSlashSkillCatalog,
  buildSlashSkillPayload,
  buildSlashSkillManageTarget,
  buildWebSkillManageUrl,
  createSlashCatalogLoader,
  formatSlashSkillManageLabel,
  SLASH_MENU_INITIAL_LIMIT,
  SLASH_MENU_PAGE_SIZE,
  computeSlashMenuVisibleSlice,
  getCachedSlashRecentUsage,
  nextSlashMenuActiveState,
  readSlashRecentUsage,
  recordSlashRecentUsage,
  subscribeSlashRecentUsage,
  useRealtimeCall,
  RealtimeCallPanel,
  RealtimeCallFloatingBar,
  SlideToLock,
  computeSlideTrackMax,
  createMicHoldDragController,
} from '../flops-chat-ui';
import {
  decryptConvListTitles,
  KCONV_CACHE_UPDATED_EVENT,
  notifyKConvCacheUpdated,
} from '../utils/convTitleDecrypt.js';
import {
  SUBAGENT_CHILD_SPAWNED_EVENT,
} from '../utils/subagentAccessEvents.js';
import { encodeDiagBlob } from '../utils/diagBlob.js';
import { VoiceDictationSession } from '../utils/voiceDictation.js';
import {
  fetchTtsVoicesState,
  isTtsSpeechRate,
  saveConversationTtsSpeechRate,
} from '../utils/ttsVoices.js';
import {
  VoiceAudioSubscriber,
  acquireVoiceMicGuard,
  releaseVoiceMicGuard,
} from '../utils/voiceSynthesis.js';
import { getVoiceDeviceId } from '../utils/ttsDevicePreference.js';
import VoiceToggleButton from '../components/VoiceToggleButton.jsx';
import ThemeToggleButton from '../components/ThemeToggleButton.jsx';
import '../flops-chat-ui/chat-ui.css';
import {
  rawMessagesToLocal,
  mapRawMessageIndexToLocalAssistantIndex,
  resolveLocalAssistantIndexFromRawUsageIndex,
} from '../utils/messageTransform.js';
import { mergeToolResultChunk } from '../flops-chat-ui/utils/toolResultPatch.js';
import {
  useChatImageAttachments,
  buildChatOutboundMessage,
  getReadyAttachmentsForSend,
} from '../utils/chatImageAttachments.js';
import ConversationList from '../components/ConversationList';
import FlowtaskProjectDetailPage from '../components/FlowtaskProjectDetailPage.jsx';
import ChatMessagesThread from '../components/ChatMessagesThread.jsx';
import { askCardSignature } from '../components/VirtualMessageList.jsx';
import { getAccessToken } from '../userSystem/app/utils.js';
// Cocoder 代码工作区（Web W2）：组件/工具都来自 cocoder-ui-core submodule（传输走 session HTTP）。
import CocoderPane from '../cocoder-ui-core/components/CocoderPane.jsx';
import CocoderFileTree from '../cocoder-ui-core/components/CocoderFileTree.jsx';
import CocoderAddRootModal from '../cocoder-ui-core/components/CocoderAddRootModal.jsx';
import {
  rootIdFor,
  parseRootId,
  rootFromId,
  pathBasename,
  isPathWithinRoot,
  cocoderStatFile,
} from '../cocoder-ui-core/lib/cocoderFs.js';
import {
  formatCocoderOpenErrorMessage,
  isUnknownStatToolError,
  mergePickModalDevices,
  normalizeRefLineRange,
  resolvePickedTargetPath,
  showDocReasonFromError,
  suggestRootDirForRef,
} from '../cocoder-ui-core/lib/cocoderRefWorkspacePick.js';
import { isGitTabKey, parseGitTabKey, gitTabKeyFor } from '../cocoder-ui-core/lib/cocoderGitTab.js';
import {
  isLensTabKey,
  parseLensTabKey,
  lensTabKeyFor,
  lensPendingTabKeyFor,
} from '../cocoder-ui-core/lib/cocoderLensTab.js';
import { useCocoderDeviceList } from '../cocoder-ui-core/lib/useCocoderDeviceList.js';
import {
  terminalKeyFor,
  parseTerminalKey,
  newTerminalId,
  killTerminalClient,
  terminalKeyWithName,
  splitTerminalKeysAndNames,
  isTerminalKey,
  pruneExitedTermKeys,
  pruneTermGoneInfo,
  reconcileTerminalLayoutSync,
} from '../cocoder-ui-core/lib/cocoderTerminal.js';
import ComposerContextRing from '../components/ComposerContextRing.jsx';
import ContextRingHoverCard from '../components/ContextRingHoverCard.jsx';
import AttachmentPreviewModal from '../flowdoc-editor-core/AttachmentPreviewModal.jsx';
import ComposerExecutorPill from '../components/ComposerExecutorPill.jsx';
import { settingsSectionHref } from '../constants/settingsNavigation.js';
import {
  createEmptyModelConfigSnapshot,
  deriveModelLandingState,
  mergeSelectModelConfigSnapshot,
  modelConfigSnapshotFromApiData,
  resolveLandingLanguage,
} from '../utils/modelLandingState.js';
import { Paperclip, ListTree, Monitor, Settings } from 'lucide-react';
import MiniSlateComposer from '../components/MiniSlateComposer.jsx';
import CowriterDocPane from '../components/CowriterDocPane.jsx';
import CowriterFlowDocTreeSidebar from '../components/CowriterFlowDocTreeSidebar.jsx';
import CoplannerPane from '../components/CoplannerPane.jsx';
import CoplannerProjectTreeSidebar from '../components/CoplannerProjectTreeSidebar.jsx';
import FlowtaskCreateProjectModal from '../components/FlowtaskCreateProjectModal.jsx';
import SidebarModeSwitcher from '../components/SidebarModeSwitcher.jsx';
import { SIDEBAR_MODES } from '../components/sidebarModes.js';
import './coplanner.css';
import { DocTreeManager } from '../tree/DocTreeManager.js';
import { peekFlowdocTxItemName } from '../flowdoc/txItemSharedFetch.js';
import { withClientInstanceHeader } from '../utils/clientInstance.js';
import {
  MANUAL_COMPACTION_UNKNOWN_MESSAGE,
  manualCompactionStatusForUi,
  resolveManualCompactionPost,
} from '../utils/manualCompactionStatus.js';
import { marketIdOf, modelSupportsVision } from '../utils/models.js';
import ConversationInfoModal from '../components/ConversationInfoModal';
import SubagentViewModal from '../components/SubagentViewModal.jsx';
import MessageDetailsModal from '../components/MessageDetailsModal.jsx';
import ConversationDiagModal from '../components/ConversationDiagModal';
import {
  buildConversationGetUrlWithOptions,
  shouldUseMarkReadFalseForRefetch,
  applyInboxUnreadToWebHold,
  applyInboxSnapshotToWebHold,
} from '../utils/manualUnreadHold.js';
import ConversationHeaderMenu from '../components/ConversationHeaderMenu';
import EditableTitle from '../components/EditableTitle.jsx';
import AccountMenu from '../components/AccountMenu';
import ModelPicker from '../components/ModelPicker';
import ThinkingStrengthPicker from '../components/ThinkingStrengthPicker';
import { useThinkingStrength } from '../hooks/useThinkingStrength.js';
import { useSpeedPreference } from '../hooks/useSpeedPreference.js';
import {
  buildWebArchiveAccountKey,
  useConversationArchives,
} from '../hooks/useConversationArchives.js';
import { readSidebarSnapshot } from '../utils/sidebarSnapshotCache.js';
import AgentPicker from '../components/AgentPicker';
import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import { ADMIN_USER_IDS, FLOPS_MODELS_CONFIG_REFRESH_EVENT } from '../constants.js';
import { serverFocusBodyFromOptions, focusOptionsFromServerFocus } from '../utils/cowriterServerLayout.js';
import {
  defaultCowriterPaneWidthPx,
  clampCowriterPaneWidthPx,
  effectiveCowriterPaneWidthPx,
  readCowriterDocPaneWidthFromStorage,
  persistCowriterDocPaneWidthPx,
  readCowriterFlowbasePaneWidthFromStorage,
  persistCowriterFlowbasePaneWidthPx,
  defaultCowriterFlowbasePaneWidthPx,
  readCocoderPaneWidthFromStorage,
  persistCocoderPaneWidthPx,
  defaultCocoderPaneWidthPx,
  readCowriterChatContentMaxWidthFromStorage,
  persistCowriterChatContentMaxWidthPx,
  clampCowriterChatContentMaxWidthPx,
  maxCowriterChatContentWidthForMainPx,
  cowriterChatMainOuterWidthPx,
  COWRITER_CHAT_CONTENT_MAX_DEFAULT_PX,
  COWRITER_WEB_CHAT_INLINE_PAD_PX,
} from '../utils/cowriterPaneMetrics.js';
import {
  makeCowriterCreateDraftDocId,
  extractCreateDocFromMdStreamFields,
  cowriterLayoutDocIdsForServer,
  isCowriterCreateDraftDocId,
} from '../utils/cowriterCreateDocDraft.js';
import {
  resolveCowriterActivationTarget,
  resolveCowriterLayoutFromServerIds,
  dispatchCowriterAnchorSubdocsRefreshForToolResult,
  dispatchDocTitleUpdatedForToolResult,
} from '../utils/cowriterSubdocActivation.js';
import {
  COWRITER_CHROME_TEXT_PRESET_STORAGE_KEY,
  readCowriterChromeTextPreset,
} from '../utils/cowriterEditorChromePreset.js';
import './Chat.css';

// 宽模式下外置文档树的宽度（px）存储 key
const COWRITER_EXTERNAL_TREE_WIDTH_STORAGE_KEY = 'flopsCowriterExternalTreeWidth';
const COWRITER_EXTERNAL_TREE_DEFAULT_WIDTH_PX = 240;
// 宽模式下，右侧空白比左侧最多多出的宽度差（px）。设为 0 则左右严格居中（1:1）。
// 当富余空间 < 3 * diff 时，左右按 1:2 分配；富余空间 >= 3 * diff 时，右侧比左侧固定多出 diff。
const COWRITER_EXTERNAL_TREE_OFFSET_MAX_DIFF_PX = 100;

const API_BASE = '/api';

/**
 * FlowDoc Web 前端域名：与 CowriterDocPane 同款，决定「聊天框粘贴 → 文档 pill」的来源识别白名单。
 * 自定义部署可通过 VITE_FLOWDOC_WEB_ORIGIN 指定；不配则默认主站。
 */
const FLOWDOC_WEB_ORIGIN =
  typeof import.meta !== 'undefined' && import.meta.env?.VITE_FLOWDOC_WEB_ORIGIN
    ? String(import.meta.env.VITE_FLOWDOC_WEB_ORIGIN).replace(/\/$/, '')
    : 'https://doc.xenotech.studio';

/**
 * 解析 FlowDoc 访问链接为 docId。
 * 支持 `<origin>/<id>`、`<origin>/r_<root>`、`<origin>/r_<root>/<id>` 三种 App.jsx 在用的 URL 形态；
 * id 必须是 12 位 hex（与 flowdoc-server uuid4().hex[:12] 对齐），origin 必须等于 FLOWDOC_WEB_ORIGIN。
 * 不命中（含跨域、子路径、查询串）返回 null，让 Slate 走默认贴文本流。
 */
function parseFlowDocUrl(raw) {
  const s = String(raw || '').trim();
  if (!s) return null;
  let u;
  try {
    u = new URL(s);
  } catch {
    return null;
  }
  if (`${u.protocol}//${u.host}`.toLowerCase() !== FLOWDOC_WEB_ORIGIN.toLowerCase()) return null;
  if (u.search || u.hash) return null;
  const parts = u.pathname.replace(/^\/+/, '').replace(/\/+$/, '').split('/');
  if (parts.length === 0) return null;
  const HEX12 = /^[0-9a-f]{12}$/i;
  if (parts.length === 1) {
    const p = parts[0];
    if (HEX12.test(p)) return p.toLowerCase();
    if (p.startsWith('r_') && HEX12.test(p.slice(2))) return p.slice(2).toLowerCase();
    return null;
  }
  if (parts.length === 2 && parts[0].startsWith('r_') && HEX12.test(parts[0].slice(2)) && HEX12.test(parts[1])) {
    // r_<root>/<itemId>：当前实际查看的是 itemId，与 App.jsx getItemIdFromUrl 的 currentItemId 一致
    return parts[1].toLowerCase();
  }
  return null;
}

/**
 * 首屏消息窗口：只拉尾部一小段（够铺满一屏 + 一点余量），其余上滚按需加载。
 * 400 条会让 fetch+解密+解析明显变慢，对首屏没必要 → 收窄到 60。
 */
const CHAT_MESSAGES_INITIAL_LIMIT = 60;
/** 上滚加载更早消息时每批条数（GET …/messages/before 的 limit） */
const CHAT_MESSAGES_LOAD_OLDER = 200;

/** 资源引用 mention 标题的最大「视觉宽度」上限：CJK 字符记 2，其它记 1。约 8 个汉字或 16 个 ASCII */
const MENTION_TITLE_MAX_VISUAL_WIDTH = 16;

/**
 * 标题截断成短 mention 标签：超过视觉宽度上限则末尾加 …。
 * 仅作 pill 显示与 mention_text 之用；后端拿到的 metadata.title 仍是完整标题。
 */
function truncateMentionTitle(title, maxVisualWidth = MENTION_TITLE_MAX_VISUAL_WIDTH) {
  const s = String(title || '').trim();
  if (!s) return s;
  let width = 0;
  let endIdx = s.length;
  for (let i = 0; i < s.length; i++) {
    const code = s.charCodeAt(i);
    /* 简化的 CJK 判定：覆盖中日韩常用区段；非精确 East Asian Width，但 pill 标签场景够用 */
    const isCjk =
      (code >= 0x2e80 && code <= 0x9fff) ||
      (code >= 0x3000 && code <= 0x303f) ||
      (code >= 0xff00 && code <= 0xffef) ||
      (code >= 0xac00 && code <= 0xd7a3);
    const w = isCjk ? 2 : 1;
    if (width + w > maxVisualWidth) {
      endIdx = i;
      break;
    }
    width += w;
  }
  return endIdx < s.length ? `${s.slice(0, endIdx)}…` : s;
}

/**
 * 把 lineStart/lineEnd 拼成行号后缀。同一行 → "(12)"；跨行 → "(12-34)"；缺失 → ""。
 * 与 Cursor 的 `filename (12-34)` 风格一致。
 */
function formatMentionLineRange(lineStart, lineEnd) {
  const a = Number.isInteger(lineStart) && lineStart > 0 ? lineStart : null;
  const b = Number.isInteger(lineEnd) && lineEnd > 0 ? lineEnd : null;
  if (a == null && b == null) return '';
  if (a != null && b != null && a !== b) return `(${a}-${b})`;
  return `(${a ?? b})`;
}

/* ---- P2 待发队列：条目 content 既可能是纯文本，也可能是多模态数组（text + image_url）。
 *      下面两个纯函数是「数组 content」在展示/去重/重发各路径上的唯一口径（与 Desktop 同款）。---- */

/** content（string | OpenAI 式数组）→ 纯文本。数组只取 text 段拼接，用于列表展示与按文本去重。 */
function extractQueueText(content) {
  if (typeof content === 'string') return content;
  if (Array.isArray(content)) {
    return content
      .filter((p) => p && p.type === 'text' && typeof p.text === 'string')
      .map((p) => p.text)
      .join('');
  }
  return '';
}

/** content 原样透传给消息/穿插块（string 与数组下游渲染器都识别），其余类型收敛成 ''。 */
function normalizeQueueContent(content) {
  if (typeof content === 'string') return content;
  if (Array.isArray(content)) return content;
  return '';
}

function buildConversationGetUrl(conversationIdStr, options) {
  return buildConversationGetUrlWithOptions(API_BASE, conversationIdStr, CHAT_MESSAGES_INITIAL_LIMIT, options);
}

/** 只读会话级 meta（不含 messages）的轻量端点，用于只需 active_chat_v2_run_id 等顶层字段的探查。 */
function buildConversationMetaUrl(conversationIdStr) {
  const id = encodeURIComponent(String(conversationIdStr || '').trim());
  return `${API_BASE}/conversations/${id}/meta`;
}

/**
 * 构建期把挂起的敏感确认（GET 附带的 pending_safety_review）折进本地消息：按 tool_call_id 命中的 tool
 * block 直接生成为 awaiting_confirmation（带 review_id/review/command/cwd），让块「出生即待确认」。这样
 * 每一次消息重建（初始 loadConversation / 加密子对话取父钥后的 refetch / canonical 重拉）都自带确认态，
 * 消除「先建 completed 块、再靠 useEffect 事后翻转」的时序竞态——冷开挂起（子）对话时确认按钮不会时有时无。
 * 字段与 useEffect(psr) 兜底一致；无命中则原样返回。
 */
function applyPendingSafetyReviewToLocal(localMsgs, psr, conversationId) {
  if (!Array.isArray(localMsgs)) return localMsgs;
  if (!psr?.review_id || !psr?.tool_call_id) return localMsgs;
  const tcid = String(psr.tool_call_id);
  let anyChanged = false;
  const next = localMsgs.map((msg) => {
    if (!Array.isArray(msg?.blocks)) return msg;
    let changed = false;
    const blocks = msg.blocks.map((b) => {
      if (b?.type === 'tool' && String(b.tool_call_id || '') === tcid && b.status !== 'awaiting_confirmation') {
        changed = true;
        return {
          ...b,
          status: 'awaiting_confirmation',
          review_id: psr.review_id,
          conversation_id: conversationId,
          review: psr.review,
          command: psr.command ?? b.command,
          cwd: psr.cwd ?? b.cwd,
        };
      }
      return b;
    });
    if (changed) {
      anyChanged = true;
      return { ...msg, blocks };
    }
    return msg;
  });
  return anyChanged ? next : localMsgs;
}

function applyMessageWindowFromApiPayload(setter, data) {
  const mw = data && data.messages_window;
  if (mw && typeof mw.total === 'number') {
    setter({
      total: mw.total,
      viewStart: mw.returned_start,
      hasOlder: !!mw.has_older,
      // raw[0..viewStart-1] 中非 isMeta user 条数：把 windowed 局部序号转成 server 端全局序号。
      // 老 server 没这字段时 fallback 到 viewStart（保守上界）会偏大；缺省 0 比偏大更安全（顶多再触发 409 让 server 告诉真值）。
      userCountBefore: typeof mw.user_count_before === 'number' ? mw.user_count_before : 0,
    });
  } else {
    setter(null);
  }
}

/** safety_confirmation_required 携带的 local_delete 预检，合并进 block.result 供工具卡展示 */
function mergeToolBlockResultForSafetyEvent(prevResult, eventPayload) {
  const dp = eventPayload?.delete_pending;
  if (!dp || typeof dp !== 'object') return prevResult;
  const base =
    prevResult && typeof prevResult === 'object' && !Array.isArray(prevResult) ? prevResult : {};
  const next = {
    ...base,
    requires_double_check: true,
    delete_target: dp.delete_target != null ? dp.delete_target : base.delete_target,
    preflight_stats: dp.preflight_stats != null ? dp.preflight_stats : base.preflight_stats,
    description: dp.description != null ? dp.description : base.description,
  };
  const cwd = String(eventPayload?.cwd || '').trim();
  if (cwd) next.cwd = cwd;
  return next;
}

/** tool_authorization_required（批量标题解密 / 档B对话访问）：把授权请求挂到触发它的那条工具 block 上，
 *  按 data.index 命中（回退按 tool_name），置 status=awaiting_authorization + auth_request。就地改
 *  localAssistantBlocks，调用方随后 syncBlocks()。与 safety_confirmation_required 同款锚定。 */
function attachAuthorizationToBlocks(localAssistantBlocks, data, findLastToolByIndex) {
  const authReq = {
    kind: data.authorization_kind === 'access' ? 'access' : 'titles',
    // action=send（subagent_continue 向无钥加密对话发消息）vs read（读取）——仅切卡片文案，
    // 加解密/决策路径与 access 完全一致（走 buildAccessDecisionBody + /access/decision）。
    // use_agent = subagent_start 指定了本对话没有密钥的加密 agent，只要 agent 钥、没有目标对话
    action: ['send', 'use_agent'].includes(data.authorization_action)
      ? data.authorization_action
      : 'read',
    request_id: String(data.request_id || ''),
    requester_conversation_id: String(data.requester_conversation_id || ''),
    count: Number(data.count || 0),
    target_ids: Array.isArray(data.target_ids) ? data.target_ids.map(String) : [],
    target_conversation_id: String(data.target_conversation_id || ''),
    reason: String(data.reason || ''),
    // 这次要解/上送哪几把钥（服务端追加字段；老服务端不发 → 按"只要 conv 钥"的历史语义）
    need_conv_key: data.need_conv_key !== false,
    need_agent_key: data.need_agent_key === true,
    target_agent_id: String(data.target_agent_id || ''),
  };
  if (!authReq.request_id) return;
  let attachedIdx = -1;
  if (typeof data.index === 'number') {
    const ix = findLastToolByIndex(data.index);
    if (ix >= 0 && localAssistantBlocks[ix].type === 'tool') attachedIdx = ix;
  }
  if (attachedIdx < 0) {
    for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
      const b = localAssistantBlocks[i];
      if (
        b.type === 'tool' &&
        b.tool_name === data.tool_name &&
        (b.status === 'running' || b.status === 'waiting' || b.status === 'pending')
      ) {
        attachedIdx = i;
        break;
      }
    }
  }
  if (attachedIdx >= 0) {
    localAssistantBlocks[attachedIdx] = {
      ...localAssistantBlocks[attachedIdx],
      status: 'awaiting_authorization',
      auth_request: authReq,
      authorization_error: '',
    };
  }
}

/* server reload 实测：3s shutdown 优雅期 + ~1-3s startup hooks + recovery sweep dispatch ≈ 5-8s。
   20 × 500ms = 10s 兜底覆盖该窗口；2.4s 太短会让 reload 期间所有重连都耗尽。 */
const CHAT_V2_RECONNECT_MAX = 20;
const CHAT_V2_RECONNECT_DELAY_MS = 500;

const CHAT_LAYOUT_STORAGE_KEY = 'flops-web-conversation-layout-v1';

function readChatLayoutMap() {
  try {
    const raw = localStorage.getItem(CHAT_LAYOUT_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
  } catch {
    return {};
  }
}

/** 从 localStorage 条目解析 Cowriter 多文档（兼容仅 cowriterDocId 的旧数据） */
function normalizeCowriterLayoutFromSaved(saved) {
  if (!saved || saved.layoutMode !== 'cowriter') return null;
  if (Array.isArray(saved.cowriterDocIds) && saved.cowriterDocIds.length > 0) {
    const ids = [
      ...new Set(
        saved.cowriterDocIds.map((x) => String(x || '').trim()).filter(Boolean),
      ),
    ];
    if (!ids.length) return null;
    let active = String(saved.cowriterActiveDocId || saved.cowriterDocId || ids[0] || '').trim();
    if (!ids.includes(active)) active = ids[0];
    return { ids, active };
  }
  const one = String(saved.cowriterDocId || '').trim();
  return one ? { ids: [one], active: one } : null;
}

/** 左侧会话列表宽度（px），默认与 ConversationList.css 原 280px 一致 */
const CONVERSATION_SIDEBAR_WIDTH_STORAGE_KEY = 'flopsConversationSidebarWidth';
const CONVERSATION_SIDEBAR_DEFAULT_PX = 280;

function maxConversationSidebarWidthPx() {
  if (typeof window === 'undefined') return 520;
  return Math.min(520, Math.floor(window.innerWidth * 0.45));
}

function clampConversationSidebarWidthPx(w) {
  const min = 200;
  const max = maxConversationSidebarWidthPx();
  return Math.max(min, Math.min(max, Math.round(Number(w))));
}

function readStoredConversationSidebarWidth() {
  try {
    const raw = localStorage.getItem(CONVERSATION_SIDEBAR_WIDTH_STORAGE_KEY);
    if (!raw) return null;
    const n = parseInt(raw, 10);
    return Number.isFinite(n) ? n : null;
  } catch {
    return null;
  }
}

function formatAgentDisplayLabel(agentId) {
  const s = String(agentId || '').trim();
  if (!s || s === 'default') return 'FLOPS';
  return s;
}

/**
 * chat_v2 发送 / regenerate / restore 三路统一拿 K_agent 的姿势：
 *   1. 先走缓存（getCachedKAgent(agentId)）
 *   2. miss → 从 conversation.agent_profile.k_agent_blob + localStorage K_user 派生 + 写缓存
 *   3. 仍拿不到 → 返回 null（明文 agent / 没 K_user / 没 k_agent_blob 都正常落到这）
 *
 * 关键：chat_v2 给加密 agent 不带 k_agent_wire 时 server 会 400；同时即便绕过 server 校验，
 * 内层 memstew tool 也会在 _refuse_if_encrypted_no_kagent 上拒绝读写 —— 避免发生
 * "memory_read_file 看到空 → memory_apply_edit 用 old_string='' 首次写入覆盖真实加密 memory"
 * 的数据破坏链。参 [[feedback-encryption-field-read-audit]]。
 */
function _resolveKAgentForSend(conversation, agentId) {
  const aid = String(agentId || '').trim();
  if (!aid) return null;
  const cached = getCachedKAgent(aid);
  if (cached) return cached;
  const blob = String(conversation?.agent_profile?.k_agent_blob || '').trim();
  if (!blob) return null;
  let kUserBytes = null;
  try {
    const kUserStr = window.localStorage?.getItem('flops_kUser');
    if (kUserStr) kUserBytes = base64ToBytes(kUserStr);
  } catch { /* noop */ }
  if (!kUserBytes) return null;
  try {
    const kAgent = deriveKAgentFromBlob(blob, kUserBytes);
    setCachedKAgent(aid, kAgent);
    return kAgent;
  } catch (e) {
    console.warn('[chat_v2] K_agent 派生失败:', e?.message || e);
    return null;
  }
}

/** v2 刷新恢复：去掉「最后一条 user 之后」的未完成回复，避免与 buffer 回放重复展示 */
function truncateMessagesAfterLastUser(messages, activeRunId) {
  let lastUserIdx = -1;
  for (let i = 0; i < messages.length; i++) {
    // task_event（后台任务完成灰条）不是未完成回复，按边界保留，避免刷新时被截掉
    if (messages[i].role === 'user' || messages[i].role === 'task_event') lastUserIdx = i;
  }
  if (lastUserIdx < 0) return messages;
  const head = messages.slice(0, lastUserIdx + 1);
  const tail = messages.slice(lastUserIdx + 1);
  // run 边界（治本）：只砍「最后 user 之后、且属于当前 active run」的消息——它们是 active run 的未完成
  // 输出，会被 SSE replay 从头重填。其它 run 的已落库内容（典型：挂起轮的 assistant A，run_id≠active）
  // 必须保留——它不在 active run 的 replay buffer 里，砍了要等整轮结束 reload 才回来（这正是续起后
  // 刷新只剩续起段、点确认后本轮消息消失的根因）。无 run_id 的尾部消息视为 active run 的 partial 一并砍。
  // activeRunId 缺失时退化为旧的「最后 user 之后全砍」一刀切（向后兼容老逻辑/老消息）。
  if (!activeRunId) return head;
  const keptTail = tail.filter((m) => {
    const rid = m && m.run_id != null ? String(m.run_id) : null;
    // 只砍明确属于 active run 的（其未完成输出会被 SSE replay 从头重填）；无 run_id 或属于其它 run 的
    // 一律保留——宁可保留也不误砍（重复显示比内容丢失轻得多，且治本后 active 的 partial 都会带 run_id）。
    return rid !== String(activeRunId);
  });
  return [...head, ...keptTail];
}

/**
 * Bug2（resume 提问卡显示为未选择态）：把本端记下的 ask 答案（按问题内容签名归档）覆盖回 messages 里对应
 * ask 卡的 result。server 落库的 ask result 只有 {status:'answered'}、没有结构化 answers 数组，hydrate 重建
 * 出的卡读不到 result.answers[qi].answer → 还原不出选中态；据签名补成 {status:'answered', answers}。
 * 已带非空 answers 的卡不动；无匹配则原样返回（引用不变，供调用方/effect 判定 no-op 跳过 re-render）。
 * @param {Array} messages
 * @param {Map<string, Array>} answeredMap signature -> answers[]
 * @returns {Array}
 */
function applyAnsweredAskAnswers(messages, answeredMap) {
  if (!Array.isArray(messages) || !answeredMap || answeredMap.size === 0) return messages;
  let touched = false;
  const next = messages.map((msg) => {
    if (!Array.isArray(msg?.blocks)) return msg;
    let changed = false;
    const blocks = msg.blocks.map((b) => {
      if (b?.type !== 'tool' || String(b.tool_name || '') !== 'ask_user_question') return b;
      const sig = askCardSignature(b);
      if (!sig || !answeredMap.has(sig)) return b;
      const existing =
        b.result && typeof b.result === 'object' && Array.isArray(b.result.answers)
          ? b.result.answers
          : null;
      if (existing && existing.length) return b; // 已有结构化 answers（理论上不会，防御）
      changed = true;
      return {
        ...b,
        result: {
          ...(b.result && typeof b.result === 'object' ? b.result : {}),
          status: 'answered',
          answers: answeredMap.get(sig),
        },
      };
    });
    if (!changed) return msg;
    touched = true;
    return { ...msg, blocks };
  });
  return touched ? next : messages;
}

/** 与 FlopsDesktop `.chat-area-scroll` 一致：滚动容器为 `.chat-messages`（消息在 `.chat-messages-inner` 内） */
function getChatMessagesScrollEl(messagesEndRef) {
  const el = messagesEndRef.current;
  if (!el) return null;
  return el.closest('.chat-messages');
}

function scrollThreadIfNearBottom(messagesEndRef, behavior) {
  const list = getChatMessagesScrollEl(messagesEndRef);
  if (!list) return;
  const threshold = 100;
  const isNearBottom = list.scrollHeight - list.scrollTop - list.clientHeight < threshold;
  if (isNearBottom) list.scrollTo({ top: list.scrollHeight, behavior });
}

/**
 * 贴到对话区最底。优先用虚拟列表的 scrollToIndex(end)（与 getMaxScrollOffset 对齐）；
 * 加载中无列表时回退为直接改 scrollTop。
 */
function snapChatThreadToEnd(messagesEndRef, virtualMessageListRef) {
  if (virtualMessageListRef?.current?.scrollToEnd) {
    virtualMessageListRef.current.scrollToEnd();
    return;
  }
  const list = getChatMessagesScrollEl(messagesEndRef);
  if (!list) return;
  const apply = () => {
    list.scrollTop = Math.max(0, list.scrollHeight - list.clientHeight);
  };
  apply();
  requestAnimationFrame(() => {
    apply();
    requestAnimationFrame(apply);
  });
}

/**
 * 平滑滚到对话区最底（双击 ↓ 回底专用，对齐 Desktop 的 smooth 动画）：
 * 1) native smooth 滚到底——虚拟列表在滚动过程中随 scroll 事件按需渲染行、overscan 兜白屏，长对话也不白；
 * 2) 动画结束（scrollend / 超时兜底）后用 scrollToEnd 瞬时校正到虚拟列表真正末行——
 *    因容器 scrollHeight = 虚拟列表估算总高，估高≠实高时 native smooth 会停在末行中间（差 <100px 也会
 *    让黏底判定不成立→不恢复跟随）。校正后落真底 → near-bottom 成立 → 下一拍流式自然恢复跟随（黏底模型不变）。
 * 加载中无滚动容器时退回瞬时 snapChatThreadToEnd。
 */
function smoothSnapChatThreadToEnd(messagesEndRef, virtualMessageListRef) {
  const list = getChatMessagesScrollEl(messagesEndRef);
  if (!list) {
    snapChatThreadToEnd(messagesEndRef, virtualMessageListRef);
    return;
  }
  list.scrollTo({ top: list.scrollHeight, behavior: 'smooth' });
  let settled = false;
  const correct = () => {
    if (settled) return;
    settled = true;
    list.removeEventListener('scrollend', correct);
    if (virtualMessageListRef?.current?.scrollToEnd) {
      virtualMessageListRef.current.scrollToEnd();
    } else {
      list.scrollTop = Math.max(0, list.scrollHeight - list.clientHeight);
    }
  };
  // scrollend（现代浏览器）优先，老浏览器 / 已在底部无滚动不触发时用超时兜底；先到者为准（settled 去重）
  list.addEventListener('scrollend', correct);
  setTimeout(correct, 700);
}

/** 将 `[data-flops-context-compress-anchor]` 滚到对话区垂直方向大致居中 */
function scrollChatToContextCompressCentered(messagesEndRef) {
  const container = getChatMessagesScrollEl(messagesEndRef);
  if (!container) return;
  const anchor = container.querySelector("[data-flops-context-compress-anchor]");
  if (!anchor) return;
  const cr = container.getBoundingClientRect();
  const er = anchor.getBoundingClientRect();
  const anchorTopInContent = container.scrollTop + (er.top - cr.top);
  const target = anchorTopInContent - container.clientHeight / 2 + er.height / 2;
  const maxScroll = Math.max(0, container.scrollHeight - container.clientHeight);
  container.scrollTo({ top: Math.min(maxScroll, Math.max(0, target)), behavior: "smooth" });
}

/**
 * Cocoder 左区顶栏 LeadControls（Web W2，照 Desktop LeftPaneLeadControls 同款）：
 * 「模式切换下拉 + 分隔 + 文件树开关」的组合胶囊。CocoderPane 注入此组件到内联树头部。
 *   · 左：LeftPaneModeMenu —— 四模态互切下拉（当前态高亮），与顶部 SidebarModeSwitcher 两处都能切
 *   · 右：树图标按钮 —— 开合内联文件树抽屉（onToggleTree）；不传 LeadControls 则抽屉无开关打不开
 * mode/onSelectMode/activeModes 由 CocoderPane 透传（= Web 的 chatLayoutMode / switchLeftPaneMode /
 * activeLeftPaneModes）。
 */
/**
 * 左区 pane 宽度桶判定（照 Desktop isFlowbaseWidthKind）：flowbase(宽版桶 cowriterFlowbasePaneWidth)
 * vs 普通(窄桶 cowriterPaneWidth)。render 侧(leftPaneDocKind)与拖拽侧(onCowriterPaneResizeStart 的 fb)
 * **必须共用本函数**——否则改的桶和显示的桶不一致，分隔条怎么拖都不动。
 *   · coplanner → 宽
 *   · cowriter → 仅 flowbase 文档宽
 *   · cocoder → **仅 git 窗口 / 磁盘透镜宽**（git graph、treemap 都需横向空间，走 flowbase 宽桶）；
 *     普通文件树/文件走窄桶，但用 cocoder **专用** 窄桶 cocoderPaneWidth（独立 storage + 固定默认），
 *     不与 cowriter 散文共享，避免继承散文的窄持久化值导致首开特别窄。
 */
function isFlowbaseWidthKind({ chatLayoutMode, cowriterDocKind, cocoderActiveGitTab, cocoderActiveLensTab }) {
  if (chatLayoutMode === 'coplanner') return true;
  if (chatLayoutMode === 'cowriter') return cowriterDocKind === 'flowbase';
  if (chatLayoutMode === 'cocoder') return !!cocoderActiveGitTab || !!cocoderActiveLensTab;
  return false;
}

function CocoderTreeLeadControls({
  mode,
  onSelectMode,
  activeModes,
  onToggleTree,
  treeOpen = false,
  treeAriaControls,
}) {
  const hasVisibleModes = !Array.isArray(activeModes)
    || SIDEBAR_MODES.some((m) => activeModes.includes(m.key));
  return (
    <div className="cowriter-doc-catalog-in-track cowriter-doc-catalog-in-track--combo cowriter-doc-catalog-in-track--capsule">
      <SidebarModeSwitcher mode={mode} onSelectMode={onSelectMode} activeModes={activeModes} labels="none" />
      {hasVisibleModes ? <span className="cowriter-doc-lead-divider" aria-hidden /> : null}
      <button
        type="button"
        className="cowriter-doc-catalog-inline-btn"
        onClick={onToggleTree}
        title="文件树"
        aria-label="打开或关闭文件树"
        aria-expanded={treeOpen}
        aria-controls={treeAriaControls}
      >
        <ListTree size={14} strokeWidth={2} aria-hidden />
      </button>
    </div>
  );
}

export default function Chat({ routeConversationId, routeFlowtaskProjectId }) {
  const params = useParams();
  /** 与 App 中 pathless layout 配合：Chat 挂在父级时 useParams 拿不到 c/:id，需由父传入 */
  const conversationId =
    routeConversationId !== undefined ? routeConversationId : params.conversationId;
  const navigate = useNavigate();
  const location = useLocation();
  const handleOpenDeviceListInSettings = useCallback(() => {
    navigate(settingsSectionHref('devices'));
  }, [navigate]);
  const handleOpenModelSettings = useCallback(
    (action = 'models') => {
      const base = settingsSectionHref('models');
      if (action === 'add-provider' || action === 'siwc' || action === 'codex') {
        navigate(`${base}?action=${encodeURIComponent(action)}`);
        return;
      }
      navigate(base);
    },
    [navigate],
  );
  const { user, token, authenticated, getAuthHeaders, logout } = useAuthContext();
  const {
    showTokenUsageInChat,
    usageCurrencyDisplay,
    ttsAutoplay,
    setTtsAutoplay,
    midGenerationSendMode,
  } = useDisplaySettings();
  /** 始终为当前路由对话 id，供流式回调判断「是否仍应对该会话更新 UI」 */
  const conversationIdRef = useRef(conversationId);
  conversationIdRef.current = conversationId;
  const getAuthHeadersRef = useRef(getAuthHeaders);
  getAuthHeadersRef.current = getAuthHeaders;
  /** 用户主动发送/重答 的 chat_v2 fetch：切换对话时中止，避免旧流污染新会话 state */
  const outboundStreamAbortRef = useRef(null);
  /** 刷新后恢复 chat_v2 订阅流的 AbortController，供「停止」与切会话共用 */
  const resumeStreamAbortRef = useRef(null);
  /** 用户点击「停止」：与路由切换中止区分，避免错误提示或错误收尾 */
  const manualStopRef = useRef(false);
  /** 首页「发首条消息新建对话」 navigate 后，下一帧不要 setStreaming(false)，否则刚拉起的 outbound 流会被抹掉 */
  const skipOutboundStreamResetOnRouteRef = useRef(false);
  /**
   * POST 创建会话后立即 navigate 到 /c/:id 时，若立刻 GET /conversations/:id，会与同进程的 chat_v2 SSE 争用事件循环而长时间挂起，
   * UI 会卡在「加载对话…」全屏遮罩。此时会话与首条 user 消息已在 sendMessage 里写入 state，应跳过阻塞式 GET，直到 outbound 流结束再靠 done 回调拉取。
   * 值为 conversation_id 字符串时表示对该 id 跳过 loadConversation。
   */
  const deferConversationGetUntilStreamDoneRef = useRef(null);
  /** 已经 GET 加载完成的会话 id；用于跳过同一会话的重复全量拉取（如 effect 因别的依赖抖动 re-fire） */
  const loadedConversationIdRef = useRef(null);
  /** 由 handleNewChat({ flowtaskProjectId, flowtaskFolderId }) 设置；落地页发送首条消息时随 POST /api/conversations 一并提交后清空 */
  const pendingNewChatFlowtaskProjectIdRef = useRef(null);
  const pendingNewChatFlowtaskFolderIdRef = useRef(null);
  /** 由 handleNewChat({ encrypted: true }) 设置；POST /api/conversations 时一并提交 encrypted+k_conv_blob */
  const pendingNewChatEncryptedRef = useRef(false);
  const [conversation, setConversation] = useState(null);
  const [backgroundTasksByConversation, setBackgroundTasksByConversation] = useState({});
  // 同步镜像，供 inbox SSE 回调等无依赖闭包里读最新值
  const conversationRef = useRef(null);
  conversationRef.current = conversation;

  const getRealtimeFetchInit = useCallback((baseInit = {}) => ({
    ...baseInit,
    headers: getAuthHeadersRef.current ? getAuthHeadersRef.current() : { 'Content-Type': 'application/json' },
    credentials: 'include',
  }), []);

  const resolveRealtimeCallKeys = useCallback(async ({
    conversationId: targetCid,
    encrypted: isEnc,
    boundAgentId,
  }) => {
    if (!isEnc && !boundAgentId) return null;
    const pub = await getTransportPubkey();
    let kConvBytes = null;
    let kConvWire = null;
    let kAgentWire = null;
    if (isEnc) {
      kConvBytes = getCachedKConv(targetCid);
      if (!kConvBytes) {
        const err = new Error('Encrypted conversation key K_conv is not unlocked');
        err.code = 'k_conv_required_or_invalid';
        throw err;
      }
      kConvWire = wrapKConvForWire(kConvBytes, pub);
    }
    if (boundAgentId) {
      const convForAgent =
        conversationRef.current && String(conversationRef.current.id) === String(targetCid)
          ? conversationRef.current
          : null;
      let agentProfile = convForAgent?.agent_profile || null;
      if (!agentProfile || typeof agentProfile.encrypted !== 'boolean') {
        try {
          const authHdrs = getAuthHeadersRef.current ? getAuthHeadersRef.current() : {};
          const res = await fetch(
            `${API_BASE}/agent/profile?agent_id=${encodeURIComponent(boundAgentId)}`,
            { headers: authHdrs, credentials: 'include' },
          );
          if (!res.ok) {
            const err = new Error('Failed to verify bound agent encryption status');
            err.code = 'k_agent_required_or_invalid';
            throw err;
          }
          const fetched = await res.json();
          if (!fetched || typeof fetched !== 'object') {
            const err = new Error('Invalid bound agent profile response');
            err.code = 'k_agent_required_or_invalid';
            throw err;
          }
          agentProfile = fetched;
        } catch (profileErr) {
          if (profileErr?.code) throw profileErr;
          const err = new Error('Unable to verify bound agent encryption status');
          err.code = 'k_agent_required_or_invalid';
          err.cause = profileErr;
          throw err;
        }
      }
      const hasEncryptedBoundAgent = Boolean(
        convForAgent?.agent_encrypted ||
        agentProfile?.encrypted ||
        agentProfile?.k_agent_blob,
      );
      if (hasEncryptedBoundAgent) {
        const convWithProfile = convForAgent
          ? { ...convForAgent, agent_profile: agentProfile }
          : { id: targetCid, agent_profile: agentProfile };
        const kAgent = _resolveKAgentForSend(convWithProfile, boundAgentId);
        if (!kAgent) {
          const err = new Error('Encrypted bound agent key K_agent is not unlocked');
          err.code = 'k_agent_required_or_invalid';
          throw err;
        }
        kAgentWire = wrapKAgentForWire(kAgent, pub);
      }
    }
    return { kConvBytes, kConvWire, kAgentWire };
  }, []);

  /** 目录价与当前选用模型（含 provider_key_status），提前声明供实时通话就绪预检复用 */
  const [modelConfigSnapshot, setModelConfigSnapshot] = useState(() => createEmptyModelConfigSnapshot());
  const [modelConfigStatus, setModelConfigStatus] = useState('idle');
  const [modelConfigError, setModelConfigError] = useState('');
  const modelConfigRequestSeqRef = useRef(0);
  const liveProviderKeyStatus =
    modelConfigStatus === 'loaded' ? (modelConfigSnapshot?.provider_key_status || null) : null;

  const handleRealtimeReloadConversation = useCallback(async (targetCid) => {
    const cid = String(targetCid || '').trim();
    if (!cid) return;
    if (String(conversationIdRef.current || '') === cid) {
      const refetch = refetchConversationCanonicalRef.current;
      if (typeof refetch === 'function') {
        await refetch(cid);
      }
    } else if (loadedConversationIdRef.current === cid) {
      loadedConversationIdRef.current = null;
    }
  }, []);

  const handleRealtimeNavigateConversation = useCallback((targetCid) => {
    const cid = String(targetCid || '').trim();
    if (!cid) return;
    navigate(`/c/${encodeURIComponent(cid)}`);
  }, [navigate]);

  const realtimeCall = useRealtimeCall({
    authenticated: Boolean(authenticated),
    userId: user?.id || user?.user_id || '',
    viewingConversationId: conversationId || null,
    viewingConversation: conversation,
    apiBase: API_BASE,
    getFetchInit: getRealtimeFetchInit,
    resolveCallKeys: resolveRealtimeCallKeys,
    acquireMicGuard: acquireVoiceMicGuard,
    releaseMicGuard: releaseVoiceMicGuard,
    providerKeyStatus: liveProviderKeyStatus,
    onReloadConversation: handleRealtimeReloadConversation,
    onNavigateToConversation: handleRealtimeNavigateConversation,
  });
  /**
   * 上下文环真投影缓存（E2E 会话）：server 只读 GET 无 K_conv 解不开密文，返回
   * {plaintext_available:false}；唯独 chat_stream（有 K_conv，在真明文上算）经 SSE 下发真值。
   * 缓存它，并在每轮结束 reload GET 拿到「不可用」投影时回填，避免环退回「按条数」兜底。切会话清空。
   */
  const lastGoodProjectionRef = useRef(null);
  const contextUsageRef = useRef(null);
  const [messages, setMessages] = useState([]); // 本地格式：role, content, blocks?, metadata?
  /** 同步镜像，供无依赖闭包（如 ask 回答处理）读最新 messages，避免 stale closure */
  const messagesRef = useRef(messages);
  messagesRef.current = messages;
  /** Bug2(resume 提问卡显示未选择态)：本端提交过的 ask 答案按「问题内容签名」归档；hydrate 重建 messages
   *  （server 落库 result 只有 {status:'answered'}）后据此覆盖回选中态。切会话时清空。 */
  const answeredAskAnswersRef = useRef(new Map());
  /** 同时仅允许一条用户消息处于编辑态：值为该条的 afterUserIndex（0-based），null 表示无 */
  const [editingUserAfterIndex, setEditingUserAfterIndex] = useState(null);
  /**
   * Composer 真相源：Slate 编辑器（MiniSlateComposer）。
   * 这里只保留一个 snapshot 用于驱动 UI 谓词：
   *   - text 已经包含 /slug 前缀和 @mention，可直接发送
   *   - skillSlug：首段第一个 skill-pill 的 slug（无则 null）
   *   - refKeys：当前所有 ref-pill 的 key（按文档顺序）
   *   - isMultiline / isEmpty：用于 stacked 布局与 send 按钮 disabled
   */
  const composerRef = useRef(null);
  const [composerSnapshot, setComposerSnapshot] = useState({
    text: '',
    skillSlug: null,
    refKeys: [],
    isMultiline: false,
    isEmpty: true,
  });
  /**
   * ref-pill 仅在编辑器节点里持有 refKey + mention + title；完整 RefData
   * （含 content_md / char_count / source / kind 等）由这个 Map 在 parent 端保管。
   * 发送时按 composerSnapshot.refKeys 的顺序去 Map 取整条记录组装 flops_refs。
   */
  const refDataByKeyRef = useRef(new Map());
  /** 发送前预览：当前草稿里的结构化引用在发送后将自动激活哪些尚未打开的工具包（纯只读预告，不改变状态）。 */
  const pendingAutoOpenPackages = useMemo(() => {
    const keys = Array.isArray(composerSnapshot.refKeys) ? composerSnapshot.refKeys : [];
    if (keys.length === 0 && !composerSnapshot.pendingRefCount) return [];
    const refs = keys
      .map((k) => refDataByKeyRef.current.get(k))
      .filter((r) => r && typeof r === 'object');
    return resolvePendingAutoOpenPackages(refs, {
      openedPackages: conversation?.opened_tool_packages,
      overlayPackages: conversation?.skill_tool_package_overlay,
    });
  }, [
    composerSnapshot.refKeys,
    composerSnapshot.pendingRefCount,
    conversation?.opened_tool_packages,
    conversation?.skill_tool_package_overlay,
  ]);
  const syncOpenedToolPackagesFromToolResult = useCallback((toolName, result) => {
    if (toolName !== 'open_tool_packages' && toolName !== 'close_tool_packages') return;
    setConversation((prev) => {
      if (!prev) return prev;
      const next = applyToolPackageNavResultToOpened(prev.opened_tool_packages, toolName, result);
      return next === prev.opened_tool_packages ? prev : { ...prev, opened_tool_packages: next };
    });
  }, []);
  /** 编辑历史用户消息时，Cowriter/附件菜单插入的引用目标改为该条消息内的 composer */
  const editComposerBridgeRef = useRef(null);
  const onEditComposerBridgeReady = useCallback((bridge) => {
    editComposerBridgeRef.current = bridge;
  }, []);
  const onEditComposerBridgeClear = useCallback(() => {
    editComposerBridgeRef.current = null;
  }, []);

  const [loading, setLoading] = useState(false);
  /** 切换侧边栏会话时拉取 GET /conversations/:id 的过渡态，避免先高亮侧栏仍显示上一会话内容 */
  const [conversationFetchLoading, setConversationFetchLoading] = useState(false);
  /**
   * 加密对话本机无法解密时的状态机：null=正常；'no_kuser'=本机没 K_user 需重登；
   * 'derive_failed'=K_user 存在但派 K_conv 失败（密文坏 / K_user 不匹配）；
   * 'no_kconv_blob'=server 没回 k_conv_blob（数据异常）；
   * 'need_parent'=S9 加密子对话，K_conv 存在父对话 meta 里而父对话本次会话还没打开过
   * （下面 recoverChildKeyFromParent 会自动去捞一次，捞不到才真弹这个态）。
   */
  const [encryptedConvLockedReason, setEncryptedConvLockedReason] = useState(null);
  const composerScope = authenticated && user?.id
    ? JSON.stringify([user.id, conversationId || ''])
    : null;
  const [composerMetaScope, setComposerMetaScope] = useState(null);
  const [composerHistoryScope, setComposerHistoryScope] = useState(null);
  const [conversationLoadFailure, setConversationLoadFailure] = useState(null);
  const [conversationRetry, retryConversationLoad] = useState(0);
  const historyAccessible = Boolean(composerScope &&
    (!conversationId || composerHistoryScope === composerScope ||
      deferConversationGetUntilStreamDoneRef.current === conversationId));
  const composerCanAct = historyAccessible && !conversationFetchLoading && !encryptedConvLockedReason;
  const composerCanEdit = Boolean(composerScope && !encryptedConvLockedReason &&
    (historyAccessible || composerMetaScope === composerScope));
  const composerAccessRef = useRef(null);
  composerAccessRef.current = { scope: composerScope, canAct: composerCanAct };

  /**
   * 档 B 对话访问 / 批量标题解密授权：授权按钮已内嵌进触发它的工具卡（见 handleAuthorizationDecision +
   * ToolCardFrame awaiting_authorization），不再用独立卡 / 单独 pending 状态。
   */
  /** 上滚分页：全量条数、当前视窗首条在全量 messages 中的下标、是否还有更早 */
  const [messageWindowMeta, setMessageWindowMeta] = useState(null);
  const [loadingOlderMessages, setLoadingOlderMessages] = useState(false);
  const olderScrollRestoreRef = useRef(null);
  /** 上滚加载更早消息 prepend 那一次：抑制随后的自动滚底 effect，保住锚点恢复位置 */
  const suppressAutoScrollOnceRef = useRef(false);
  /** 同步加载闸：防并发/重复触发上滚分页（loadingOlderMessages 状态异步来不及挡） */
  const loadingOlderRef = useRef(false);
  const [streaming, setStreaming] = useState(false);
  const streamingRef = useRef(false);
  // B 挂起恢复：确认/回答后接续起 run 的轮询器（真正赋值在 refetchConversationCanonical 定义之后，避免 TDZ）
  const pollResumeRunRef = useRef(null);
  streamingRef.current = streaming;

  /* —— 服务端驱动 TTS：纯订阅者（见 utils/voiceSynthesis.js + backend/subsystems/tts_system/audio_broker.py）——
   * 本机独立开关（DisplaySettings 存浏览器 localStorage，不跨设备同步，默认关闭）。
   * 开=连 WS（带本机 device_id，进入智能选声机制）；关/切会话/卸载=断 WS。全程静默容错。 */
  const audioSubRef = useRef(null);
  const [voiceSuppressed, setVoiceSuppressed] = useState(false);
  const [voiceSuppressedBy, setVoiceSuppressedBy] = useState('');
  const [voiceConnState, setVoiceConnState] = useState('idle');
  const [liveVoicePlayback, setLiveVoicePlayback] = useState({ playing: false, paused: false, conversationId: '', runId: null });
  const [globalTtsSpeechRate, setGlobalTtsSpeechRate] = useState(0);
  const [convTtsSpeechRateOverride, setConvTtsSpeechRateOverride] = useState(null);
  const effectiveTtsSpeechRate = useMemo(
    () => resolveEffectiveSpeechRate(convTtsSpeechRateOverride, globalTtsSpeechRate),
    [convTtsSpeechRateOverride, globalTtsSpeechRate],
  );
  // 拉取账号级全局默认语速（不干扰设置页现有体验）
  useEffect(() => {
    if (!token) return undefined;
    let cancelled = false;
    void fetchTtsVoicesState({ headers: getAuthHeaders() })
      .then((state) => {
        if (!cancelled && isTtsSpeechRate(state?.speechRate)) {
          setGlobalTtsSpeechRate(state.speechRate);
        }
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [token]);
  // 切换或刷新对话时同步对话级语速覆盖（未设置则为 null → 继承全局默认）
  useEffect(() => {
    const raw = conversation?.tts_speech_rate;
    setConvTtsSpeechRateOverride(isTtsSpeechRate(raw) ? raw : null);
  }, [conversationId, conversation?.tts_speech_rate]);
  // 将生效语速即时同步到全局播放控制器与实时订阅者
  useEffect(() => {
    messageAudioController.setTargetSpeechRate(effectiveTtsSpeechRate);
    audioSubRef.current?.setSpeechRate(effectiveTtsSpeechRate);
  }, [effectiveTtsSpeechRate]);
  const handleSetConversationSpeechRate = useCallback(
    async (nextRate) => {
      if (!isTtsSpeechRate(nextRate)) return;
      setConvTtsSpeechRateOverride(nextRate);
      messageAudioController.setTargetSpeechRate(nextRate);
      audioSubRef.current?.setSpeechRate(nextRate);
      const cid = String(conversationId || '').trim();
      if (!cid) return;
      setConversation((prev) =>
        prev && String(prev.id || '') === cid ? { ...prev, tts_speech_rate: nextRate } : prev,
      );
      try {
        await saveConversationTtsSpeechRate(cid, nextRate, { headers: getAuthHeaders() });
      } catch (e) {
        console.warn('[tts speech rate] persist failed:', e?.message || e);
      }
    },
    [conversationId],
  );
  const handleStopLiveVoice = useCallback(() => {
    audioSubRef.current?.stop();
    messageAudioController.clearLiveStreaming();
    setLiveVoicePlayback({ playing: false, paused: false, conversationId: '', runId: null });
  }, []);
  const toggleTtsAutoplay = useCallback(() => {
    setTtsAutoplay(!ttsAutoplay); // 本机即时生效并持久化；下方 effect 据此连/断
  }, [ttsAutoplay, setTtsAutoplay]);
  // 切换对话时停止旧对话的历史回放/选区朗读/暂停态并清理高亮
  useEffect(() => {
    return () => {
      if (conversationId) messageAudioController.stopForConversation(conversationId);
    };
  }, [conversationId]);
  // 本地互斥与实时流控制桥接（支持真暂停/继续/结束/热切速）
  useEffect(() => {
    const unregStopper = messageAudioController.registerLiveStopper(() => {
      audioSubRef.current?.stopIfPlaying();
    });
    const unregControls = messageAudioController.registerLiveControls({
      pause: () => audioSubRef.current?.pause() ?? false,
      resume: () => audioSubRef.current?.resume() ?? false,
      stop: () => audioSubRef.current?.stopIfPlaying(),
      setSpeechRate: (rate) => audioSubRef.current?.setSpeechRate(rate),
    });
    return () => {
      unregStopper();
      unregControls();
    };
  }, []);
  // 连/断由 [ttsAutoplay, conversationId, token] 驱动：开启即订阅本对话音频，切会话带新 id 重连。
  // connect() 在开关点击引发的 effect 内运行，仍处用户手势的 sticky activation 窗口内，AudioContext 可 resume。
  useEffect(() => {
    if (audioSubRef.current) { audioSubRef.current.disconnect(); audioSubRef.current = null; }
    setVoiceSuppressed(false);
    setVoiceSuppressedBy('');
    setVoiceConnState('idle');
    setLiveVoicePlayback({ playing: false, conversationId: '', runId: null });
    messageAudioController.clearLiveStreaming();
    if (ttsAutoplay && conversationId && token) {
      try {
        const sub = new VoiceAudioSubscriber({
          token,
          conversationId,
          deviceId: getVoiceDeviceId(),
          speechRate: messageAudioController.getTargetSpeechRate(),
          onStateChange: (nextState) => setVoiceConnState(nextState),
          onStatusChange: ({ suppressed, suppressedBy }) => {
            setVoiceSuppressed(Boolean(suppressed));
            setVoiceSuppressedBy(suppressedBy || '');
          },
          onPlaybackChange: (snap) => {
            setLiveVoicePlayback(snap || { playing: false, paused: false, conversationId: '', runId: null });
          },
          onLiveSync: (sync) => {
            if (sync?.playing || sync?.paused) {
              messageAudioController.updateLiveStreaming(sync);
            } else {
              messageAudioController.clearLiveStreaming();
            }
          },
          // 音频落库完成推送：给该 run 的 assistant 消息即时注入 metadata.audio → 播放按钮立刻出现，
          // 不用等下次刷新（persist 是异步的，晚于流结束的 done-refetch）。
          onAudioSaved: (runId, audio) => {
            if (!audio || !Array.isArray(audio.segments) || audio.segments.length === 0) return;
            setMessages((prev) => prev.map((m) => (
              m && m.role === 'assistant' && String(m.run_id ?? '') === String(runId)
                ? { ...m, metadata: { ...(m.metadata || {}), audio } }
                : m
            )));
          },
        });
        audioSubRef.current = sub;
        sub.connect();
      } catch (e) {
        console.warn('[tts audio] connect failed:', e?.message || e);
      }
    }
    return () => {
      if (audioSubRef.current) { audioSubRef.current.disconnect(); audioSubRef.current = null; }
      messageAudioController.clearLiveStreaming();
    };
  }, [ttsAutoplay, conversationId, token]);
  useEffect(() => {
    if (!ttsAutoplay) return undefined;
    const onActive = () => {
      if (document.visibilityState === 'visible') {
        audioSubRef.current?.notifyActive();
      }
    };
    window.addEventListener('focus', onActive);
    document.addEventListener('visibilitychange', onActive);
    return () => {
      window.removeEventListener('focus', onActive);
      document.removeEventListener('visibilitychange', onActive);
    };
  }, [ttsAutoplay]);

  /** P2 待发队列：agent 跑时发的消息排这里（服务端存），本段结束后自动作触发发；每条可「立刻穿插」。
   *  每项 { id, text, pending? }。 */
  const [sendQueue, setSendQueue] = useState([]);
  const [directInputs, setDirectInputs] = useState([]);
  const inputPresentation = projectInputPresentation(messages, sendQueue, directInputs, conversationId);
  useEffect(() => {
    const deliveredIds = new Set(messages.map(message => message.metadata?.client_msg_id).filter(Boolean));
    if (deliveredIds.size) setDirectInputs(current => current.filter(item =>
      item.conversation_id !== (conversationId || '') || !deliveredIds.has(item.id)));
  }, [messages, conversationId]);

  /** sendQueue 的最新镜像：injectQueueItem 要同步取被点项的文本（不能靠 setSendQueue updater 副作用，
   *  那是异步的，会导致乐观钉拿不到文本而不显示）。 */
  const sendQueueRef = useRef([]);
  sendQueueRef.current = sendQueue;
  /** done 带 send_queue_pending>0（本 run 收尾窗口里又入队、没被服务端自动续发的）时置位，
   *  由 streaming 落定后的 effect 兜底起新 run 消费队首。仅"干净收尾"的 done 会置位（取消/挂起不置）。 */
  const pendingAutoFireQueueRef = useRef(false);
  /** 兜底续发进行中守卫，避免多个 reader / effect 重入并发起多条。 */
  const autoFiringQueueRef = useRef(false);
  /** P2 点「立刻穿插」后，乐观钉在当前流式消息末尾的消息；持久化版到达 messages 后移除。每项 { id, text }。 */
  const [liveInjections, setLiveInjections] = useState([]);
  const liveInjectionsRef = useRef([]);
  liveInjectionsRef.current = liveInjections;
  const [recallingInjectionIds, setRecallingInjectionIds] = useState(() => new Set());
  const recallingInjectionIdsRef = useRef(new Set());
  const injectingIdsRef = useRef(new Set());
  const isGeneratingRef = useRef(false);
  isGeneratingRef.current = Boolean(streaming || loading);
  /** 当前为「继续生成」请求：将 SSE 并到最后一条助手气泡，不另起 FLOPS(状态) 抬头 */
  const [streamingContinuesLastAssistant, setStreamingContinuesLastAssistant] = useState(false);
  /** 当前流式是否来自「恢复未完成 chat_v2」（刷新/重连 subscribe_only），用于占位与角标 copy */
  const [streamingFromResume, setStreamingFromResume] = useState(false);
  /** 重新回复非最新 user 命中 server 409 安全闸时，弹出确认对话框；null = 关闭。
   *  shape: { detail: {...}, request, optimisticState: { messages, messageWindowMeta } } */
  const [regenConfirmRequest, setRegenConfirmRequest] = useState(null);
  /** 分支续聊前的二次确认；null = 关闭。shape: { convOverride, title, messageCount } */
  const [branchConfirmRequest, setBranchConfirmRequest] = useState(null);
  /** server SIGTERM 期间 push 的 v2_reload_pending 事件触发：消息流末尾显示「服务器热更新中」banner，
   *  reconnect fetch 200 OK 后自动清除。 */
  const [reloadPending, setReloadPending] = useState(false);
  const [currentAssistantBlocks, setCurrentAssistantBlocks] = useState([]);
  const [thinkingStatus, setThinkingStatus] = useState('');
  const [trailingThinkingText, setTrailingThinkingText] = useState(null);
  const [toolCardViewMode, setToolCardViewMode] = useState({});
  const [landingLang, setLandingLang] = useState(() => resolveLandingLanguage());
  const [modelMenuOpen, setModelMenuOpen] = useState(false);
  const modelMenuRef = useRef(null);
  const [agentIds, setAgentIds] = useState([]);
  /** 对话信息弹窗：null 关闭；有值时展示该摘要并联拉记忆 */
  const [conversationInfoSummary, setConversationInfoSummary] = useState(null);
  /** 消息详情弹窗：null 关闭；右键「显示消息详情」时置为该本地消息对象（含 llmCalls） */
  const [messageDetailsTarget, setMessageDetailsTarget] = useState(null);
  /** 查看子 agent 子对话弹窗：由工具卡的「点开查看子对话内容」触发 */
  const [subagentViewOpen, setSubagentViewOpen] = useState(false);
  const [subagentViewTarget, setSubagentViewTarget] = useState(null);
  const [subagentViewTitle, setSubagentViewTitle] = useState('');
  const [subagentViewAgentType, setSubagentViewAgentType] = useState('flops');
  const [subagentViewDeviceId, setSubagentViewDeviceId] = useState('');
  const [subagentViewCwd, setSubagentViewCwd] = useState('');
  const handleOpenSubagentView = useCallback(
    ({ sessionId, title, agentType, deviceId, cwd } = {}) => {
      if (!sessionId) return;
      setSubagentViewTarget(sessionId);
      setSubagentViewTitle(title || '');
      setSubagentViewAgentType(agentType || 'flops');
      setSubagentViewDeviceId(deviceId || '');
      setSubagentViewCwd(cwd || '');
      setSubagentViewOpen(true);
    },
    [],
  );
  /** 「打开原对话」（flops 子对话）：Web 在新浏览器标签页打开该对话路由 /c/{id}。 */
  const handleOpenConversation = useCallback((cid) => {
    const id = String(cid || '').trim();
    if (!id) return;
    try {
      window.open(`/c/${encodeURIComponent(id)}`, '_blank', 'noopener,noreferrer');
    } catch {
      /* ignore */
    }
  }, []);
  /**
   * 为指定对话（此处传父/当前对话 id）生成 k_conv_wire：取本机缓存的该对话 K_conv，
   * 用 transport.pub 包成 wire（与改名 / 续聊 / access decision 完全同一套原语）。
   * 明文对话无 K_conv → 返回 null（子对话若加密会回 needs_authorization）。
   */
  const makeKConvWire = useCallback(async (convId) => {
    const id = String(convId || '').trim();
    if (!id) return null;
    const kc = getCachedKConv(id);
    if (!kc) return null;
    const pub = await getTransportPubkey();
    return wrapKConvForWire(kc, pub);
  }, []);
  const handleShowMessageDetails = useCallback((msg) => {
    if (msg) setMessageDetailsTarget(msg);
  }, []);

  const ttsPlaybackContextValue = useMemo(
    () => ({
      conversationId: conversationId || '',
      synthesizeMessage: async ({ conversationId: cid, msgId, runId, force = false }) => {
        const targetCid = String(cid || conversationId || '').trim();
        const body = {
          conversation_id: targetCid,
          ...(msgId ? { msg_id: String(msgId) } : {}),
          ...(runId ? { run_id: String(runId) } : {}),
          ...(force ? { force: true } : {}),
        };
        if (conversation?.encrypted) {
          const wire = await makeKConvWire(targetCid);
          if (!wire) throw new Error('加密对话尚未解锁，请刷新或解锁后再朗读');
          body.k_conv_wire = wire;
        }
        const resp = await fetch(`${API_BASE}/tts/messages/synthesize`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
          body: JSON.stringify(body),
        });
        if (!resp.ok) {
          let detail = `语音合成失败（HTTP ${resp.status}）`;
          try {
            const errJson = await resp.json();
            if (errJson?.detail) detail = String(errJson.detail);
          } catch { /* ignore */ }
          throw new Error(detail);
        }
        return resp.json();
      },
      synthesizeMessageStream: async ({ conversationId: cid, msgId, runId, force = false, signal }) => {
        const targetCid = String(cid || conversationId || '').trim();
        const body = {
          conversation_id: targetCid,
          ...(msgId ? { msg_id: String(msgId) } : {}),
          ...(runId ? { run_id: String(runId) } : {}),
          ...(force ? { force: true } : {}),
        };
        if (conversation?.encrypted) {
          const wire = await makeKConvWire(targetCid);
          if (!wire) throw new Error('加密对话尚未解锁，请刷新或解锁后再朗读');
          body.k_conv_wire = wire;
        }
        const resp = await fetch(`${API_BASE}/tts/messages/synthesize/stream`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
          body: JSON.stringify(body),
          signal,
        });
        if (!resp.ok) {
          let detail = `语音合成失败（HTTP ${resp.status}）`;
          try {
            const errJson = await resp.json();
            if (errJson?.detail) detail = String(errJson.detail);
          } catch { /* ignore */ }
          throw new Error(detail);
        }
        return resp;
      },
      synthesizeSelection: async ({ conversationId: cid, text }) => {
        const targetCid = String(cid || conversationId || '').trim();
        const resp = await fetch(`${API_BASE}/tts/selection/synthesize`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
          body: JSON.stringify({
            text: String(text || ''),
            ...(targetCid ? { conversation_id: targetCid } : {}),
          }),
        });
        if (!resp.ok) {
          let detail = `选区朗读失败（HTTP ${resp.status}）`;
          try {
            const errJson = await resp.json();
            if (errJson?.detail) detail = String(errJson.detail);
          } catch { /* ignore */ }
          throw new Error(detail);
        }
        return resp.json();
      },
      synthesizeSelectionStream: async ({ conversationId: cid, text, signal }) => {
        const targetCid = String(cid || conversationId || '').trim();
        const resp = await fetch(`${API_BASE}/tts/selection/synthesize/stream`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
          body: JSON.stringify({
            text: String(text || ''),
            ...(targetCid ? { conversation_id: targetCid } : {}),
          }),
          signal,
        });
        if (!resp.ok) {
          let detail = `选区朗读失败（HTTP ${resp.status}）`;
          try {
            const errJson = await resp.json();
            if (errJson?.detail) detail = String(errJson.detail);
          } catch { /* ignore */ }
          throw new Error(detail);
        }
        return resp;
      },
      fetchBlob: async (url) => {
        const resp = await fetch(`${API_BASE}/tts/blob?url=${encodeURIComponent(url)}`, {
          headers: getAuthHeaders(),
        });
        if (!resp.ok) throw new Error(`音频代理拉取失败（HTTP ${resp.status}）`);
        return new Uint8Array(await resp.arrayBuffer());
      },
      onAudioCached: ({ msgId, runId, audio }) => {
        if (!audio || !Array.isArray(audio.segments) || audio.segments.length === 0) return;
        setMessages((prev) =>
          prev.map((m) => {
            if (!m || m.role !== 'assistant') return m;
            const matchById = msgId && String(m._msg_id ?? '') === String(msgId);
            const matchByRun = runId && String(m.run_id ?? '') === String(runId);
            return matchById || matchByRun
              ? { ...m, metadata: { ...(m.metadata || {}), audio } }
              : m;
          }),
        );
      },
      onQuoteSelection: (refPayload) => {
        if (refPayload) insertRefIntoComposer(refPayload);
      },
      effectiveSpeechRate: effectiveTtsSpeechRate,
      conversationSpeechRate: convTtsSpeechRateOverride,
      globalSpeechRate: globalTtsSpeechRate,
      onSetConversationSpeechRate: handleSetConversationSpeechRate,
    }),
    [
      conversationId,
      conversation?.encrypted,
      makeKConvWire,
      insertRefIntoComposer,
      effectiveTtsSpeechRate,
      convTtsSpeechRateOverride,
      globalTtsSpeechRate,
      handleSetConversationSpeechRate,
    ],
  );
  /** 复制诊断资料弹窗（K_conv [+ K_agent] → flops-diag:v1 blob → clipboard） */
  const [diagModalOpen, setDiagModalOpen] = useState(false);
  const [attachmentsPreviewOpen, setAttachmentsPreviewOpen] = useState(false);
  const [draftAgentId, setDraftAgentId] = useState(null);
  const [draftAgentProfile, setDraftAgentProfile] = useState({ display_name: '', call_name: '' });
  const [agentMenuOpen, setAgentMenuOpen] = useState(false);
  const agentMenuRef = useRef(null);
  const messagesEndRef = useRef(null);
  /** VirtualMessageList  imperative：scrollToIndex(end) 贴底 */
  const virtualMessageListRef = useRef(null);
  /** 主聊天滚动容器（.chat-messages），供消息列表虚拟化 */
  const chatMessagesScrollRef = useRef(null);
  const messagesScrollBeforeComposerLayoutRef = useRef(null);
  /** sendMessage 一次性信号：下次 layout effect 强制 snap 到底，跳过 near-bottom 判定 */
  const pendingSnapToEndRef = useRef(false);

  /**
   * Stacked（多行）布局：基于编辑器内容是否多行决定。沿用旧的「粘滞」语义——一旦多行，
   * 在内容非空前保持 stacked，避免回到单行时布局来回跳。
   */
  const [composerStacked, setComposerStacked] = useState(false);
  const composerStickyMultilineRef = useRef(false);
  useLayoutEffect(() => {
    if (composerSnapshot.isEmpty) {
      composerStickyMultilineRef.current = false;
    } else if (composerSnapshot.isMultiline) {
      composerStickyMultilineRef.current = true;
    }
    const next = !composerSnapshot.isEmpty && composerStickyMultilineRef.current;
    setComposerStacked((prev) => (prev !== next ? next : prev));
  }, [composerSnapshot.isEmpty, composerSnapshot.isMultiline]);

  /* ── slash 技能快捷菜单 ── */
  const [slashMenuOpen, setSlashMenuOpen] = useState(false);
  const [slashQuery, setSlashQuery] = useState('');
  const [slashMenuActiveIdx, setSlashMenuActiveIdx] = useState(0);
  const [slashMenuVisibleLimit, setSlashMenuVisibleLimit] = useState(SLASH_MENU_INITIAL_LIMIT);
  const slashMenuVisibleLimitRef = useRef(slashMenuVisibleLimit);
  slashMenuVisibleLimitRef.current = slashMenuVisibleLimit;
  const [slashGlobalData, setSlashGlobalData] = useState(null);
  const [slashDevices, setSlashDevices] = useState([]);
  const [slashRecentUsage, setSlashRecentUsage] = useState(() =>
    getCachedSlashRecentUsage(API_BASE),
  );
  const [slashCloudLoading, setSlashCloudLoading] = useState(false);
  const [slashDevicesLoading, setSlashDevicesLoading] = useState(false);
  const [slashCloudError, setSlashCloudError] = useState('');
  const [slashDevicesError, setSlashDevicesError] = useState('');
  const slashMenuLoading = slashCloudLoading || slashDevicesLoading;
  const slashMenuListRef = useRef(null);
  const slashLoaderAuthRef = useRef(getAuthHeaders);
  slashLoaderAuthRef.current = getAuthHeaders;
  const slashLoaderRef = useRef(null);

  if (!slashLoaderRef.current) {
    slashLoaderRef.current = createSlashCatalogLoader({
      fetchCloud: async ({ signal }) => {
        const headers = slashLoaderAuthRef.current();
        const r = await fetch('/api/global-skills', { headers, signal });
        if (!r.ok) {
          const err = new Error(`HTTP ${r.status}`);
          err.status = r.status;
          throw err;
        }
        return r.json();
      },
      fetchDevices: async ({ signal }) => {
        const headers = slashLoaderAuthRef.current();
        const r = await fetch(`${API_BASE}/local_executor/devices`, { headers, signal });
        if (!r.ok) {
          const err = new Error(`HTTP ${r.status}`);
          err.status = r.status;
          throw err;
        }
        const d = await r.json();
        return Array.isArray(d?.devices) ? d.devices : [];
      },
      fetchRecentUsage: async () =>
        readSlashRecentUsage({
          apiBase: '',
          getAuthHeaders: slashLoaderAuthRef.current,
          scope: API_BASE,
        }),
      onStateChange: (next) => {
        setSlashGlobalData(next.cloudData);
        setSlashDevices(next.devices);
        if (next.recentUsage) setSlashRecentUsage(next.recentUsage);
        setSlashCloudLoading(next.cloudLoading);
        setSlashDevicesLoading(next.devicesLoading);
        setSlashCloudError(next.cloudError);
        setSlashDevicesError(next.devicesError);
      },
    });
  }

  useEffect(() => () => {
    slashLoaderRef.current?.dispose?.();
  }, []);

  useEffect(() => {
    setSlashRecentUsage(getCachedSlashRecentUsage(API_BASE));
    return subscribeSlashRecentUsage(setSlashRecentUsage, API_BASE);
  }, []);

  /** 加号：先展开「本地上传 / FlowDoc」菜单，不直接打开文件选择 */
  const [composerAttachMenuOpen, setComposerAttachMenuOpen] = useState(false);
  const [composerFlowdocPickOpen, setComposerFlowdocPickOpen] = useState(false);
  const composerAttachMenuRef = useRef(null);

  /**
   * 把一条 RefData 转成 inline pill 在编辑器里插入。同时把完整记录登记到 refDataByKeyRef，
   * 供发送时按 refKeys 顺序回填 flops_refs。已存在同 key 的记录会被覆盖（mention 文本可能不同）。
   *
   * mention_text 约定：caller 显式提供时优先；否则 fallback 为 `@{title}`。
   * 显示标签与 mention 解耦：pill 文字 = mention 去掉 @ 前缀，更紧凑（`xx (12-34)` 风格）。
   */
  const { beginRef: beginComposerRef, insertRef: insertRefIntoComposer } = useComposerReferences({
    composerRef, recordsRef: refDataByKeyRef, scope: conversationId, formatTitle: truncateMentionTitle,
  });
  /** Cocoder 代码区 Cmd+L：选中片段 → local_file_lines 引用（excerpt，直接嵌内容）插入 composer。 */
  const insertCocoderSelectionRef = useCallback(
    ({ text, lineStart, lineEnd, path, name, deviceId } = {}) => {
      const p = String(path || "").trim();
      const t = typeof text === "string" ? text : "";
      if (!p || !t) return;
      const dev = String(deviceId || "").trim();
      const fname = String(name || p.split(/[\\/]/).pop() || "文件");
      insertRefIntoComposer({
        key: `local_file_lines:${dev}:${p}:${lineStart}-${lineEnd}`,
        kind: "local_file_lines",
        title: `${fname}:${lineStart}-${lineEnd}`,
        mention_text: `@${fname}:${lineStart}-${lineEnd}`,
        content_md: t, // 非空 → excerpt 模式，直接嵌片段
        char_count: t.length,
        source: { path: p, device_id: dev || undefined, line_start: lineStart, line_end: lineEnd },
      });
      requestAnimationFrame(() => composerRef.current?.focus?.());
    },
    [insertRefIntoComposer],
  );
  /** Cocoder 文件树：目录节点「引用给 AI」→ local_dir 引用（pointer 模式，content_md 空；
   *  后端投影成列目录/按需读提示，agent 自取）。mention 尾部加「/」明示是目录。 */
  const insertCocoderDirRef = useCallback(
    ({ path, name, deviceId } = {}) => {
      const p = String(path || "").trim();
      if (!p) return;
      const dev = String(deviceId || "").trim();
      const fname = String(name || p.split(/[\\/]/).pop() || "文件夹");
      insertRefIntoComposer({
        key: `local_dir:${dev}:${p}`,
        kind: "local_dir",
        title: fname,
        mention_text: `@${fname}/`,
        content_md: "", // 空 → pointer 模式，不炸上下文；agent 按 hint 列目录/取文件
        char_count: 0,
        source: { path: p, device_id: dev || undefined },
      });
      requestAnimationFrame(() => composerRef.current?.focus?.());
    },
    [insertRefIntoComposer],
  );
  /** Cocoder 文件树：文件节点「引用给 AI」→ local_file_full 引用（同样 pointer 模式，content_md 空，
   *  agent 按 hint 自取全文）。与 insertCocoderDirRef 唯一的差别是 kind 与 mention 后缀（目录带 /）——
   *  形状对齐左区拖拽入口（insertLocalPathRefsFromEntries）里文件那一支，两个入口产出同一种 ref。
   *  注意与 insertCocoderSelectionRef 的分工：那个是选中片段（local_file_lines，直接嵌正文）。 */
  const insertCocoderFileRef = useCallback(
    ({ path, name, deviceId } = {}) => {
      const p = String(path || "").trim();
      if (!p) return;
      const dev = String(deviceId || "").trim();
      const fname = String(name || p.split(/[\\/]/).pop() || "文件");
      insertRefIntoComposer({
        key: `local_file_full:${dev}:${p}`,
        kind: "local_file_full",
        title: fname,
        mention_text: `@${fname}`,
        content_md: "", // 空 → pointer 模式，不炸上下文；agent 按 hint 自取
        char_count: 0,
        source: { path: p, device_id: dev || undefined },
      });
      requestAnimationFrame(() => composerRef.current?.focus?.());
    },
    [insertRefIntoComposer],
  );
  /** **已经拼好的 flops_ref 直插 composer**（不限 Cocoder：git 窗口右键「引用给 AI」、终端选区/
   *  会话引用、cobrowser 标签页引用都走这条）。
   *  与 insertCocoderSelectionRef / insertCocoderDirRef 的分工：那两个由本文件按参数拼 ref
   *  （文件/目录两种固定形状）；其余 ref 形状多、正文可能要现取（diff / scrollback），拼装留在
   *  各自的适配层（cocoderGitHostBridge / CocoderTerminal / CobrowserPane），这里只负责落进
   *  composer 并回焦。 */
  const insertReadyRef = useCallback(
    (ref) => {
      insertRefIntoComposer(ref);
      requestAnimationFrame(() => composerRef.current?.focus?.());
    },
    [insertRefIntoComposer],
  );


  /**
   * 待发送附件：图片走 image_url；非图片上传 COS 后以 flops_attachment 传 URL（与 Desktop 一致）。
   * 项：{ id, file, name, kind, mimeType, previewUrl?, cosUrl, status, error? }
   */
  const {
    pendingAttachments,
    attachmentInputRef,
    handleAttachmentSelected,
    handleAttachmentFiles,
    handleRemoveAttachment,
    clearPendingAttachments,
    removePendingAttachmentsByIds,
  } = useChatImageAttachments({
    getServerBaseUrl: useCallback(() => '', []),
    getUploadHeaders: useCallback(() => {
      const auth = getAuthHeaders();
      const headers = {};
      if (auth.Authorization) headers.Authorization = auth.Authorization;
      return headers;
    }, [getAuthHeaders]),
  });

  useLayoutEffect(() => {
    clearPendingAttachments();
  }, [composerScope, clearPendingAttachments]);

  /**
   * 整个 chat-main 接受拖拽文件落下（不止 + 号）。dragenter/leave 会冒泡到嵌套子树，
   * 用 depth 计数避免子元素切换时 overlay 闪烁。只对真正包含 Files 的拖拽做响应，
   * 浏览器内拖图链接等只携带 text/uri-list 的不弹 overlay。
   */
  const fileDragDepthRef = useRef(0);
  const [isFileDragging, setIsFileDragging] = useState(false);
  const dragHasFiles = (e) => {
    const types = e?.dataTransfer?.types;
    if (!types) return false;
    for (let i = 0; i < types.length; i += 1) {
      const t = typeof types.item === 'function' ? types.item(i) : types[i];
      if (t === 'Files') return true;
    }
    return false;
  };
  const onChatPageDragEnter = useCallback(
    (e) => {
      if (routeFlowtaskProjectId) return;
      if (!dragHasFiles(e)) return;
      e.preventDefault();
      fileDragDepthRef.current += 1;
      setIsFileDragging(true);
    },
    [routeFlowtaskProjectId],
  );
  const onChatPageDragOver = useCallback(
    (e) => {
      if (routeFlowtaskProjectId) return;
      if (!dragHasFiles(e)) return;
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
    },
    [routeFlowtaskProjectId],
  );
  const onChatPageDragLeave = useCallback(
    (e) => {
      if (routeFlowtaskProjectId) return;
      if (!dragHasFiles(e)) return;
      fileDragDepthRef.current = Math.max(0, fileDragDepthRef.current - 1);
      if (fileDragDepthRef.current === 0) setIsFileDragging(false);
    },
    [routeFlowtaskProjectId],
  );
  const onChatPageDrop = useCallback(
    (e) => {
      if (routeFlowtaskProjectId) return;
      if (!dragHasFiles(e)) return;
      e.preventDefault();
      fileDragDepthRef.current = 0;
      setIsFileDragging(false);
      if (!composerAccessRef.current.canAct) return;
      const dropped = e.dataTransfer?.files;
      if (dropped && dropped.length > 0) handleAttachmentFiles(dropped);
    },
    [routeFlowtaskProjectId, handleAttachmentFiles],
  );
  /*
   * 粘贴图片 / 文件作为附件：Slate 自己的 onPaste 跑在 target 上（先），我们挂在
   * chat-main 上是 bubble 阶段。剪贴板里只有 Files（截图、Copy Image）时阻止默认，
   * 防止 Slate 把空 fragment 塞进去；混合（图片 + 文本/HTML）则放行让 Slate 处理文字。
   */
  const onChatPagePaste = useCallback(
    (e) => {
      if (routeFlowtaskProjectId) return;
      const cd = e.clipboardData;
      if (!cd) return;
      const files = cd.files;
      if (!files || files.length === 0) return;
      if (!composerAccessRef.current.canAct) {
        e.preventDefault();
        return;
      }
      const hasText = (cd.getData?.('text/plain') || '').length > 0;
      const hasHtml = (cd.getData?.('text/html') || '').length > 0;
      if (!hasText && !hasHtml) e.preventDefault();
      handleAttachmentFiles(files);
    },
    [routeFlowtaskProjectId, handleAttachmentFiles],
  );
  /* 离开窗口 / 拖拽中断时也清掉 overlay，避免 dragleave 计数残留导致遮罩卡住 */
  useEffect(() => {
    if (!isFileDragging) return undefined;
    const reset = () => {
      fileDragDepthRef.current = 0;
      setIsFileDragging(false);
    };
    window.addEventListener('blur', reset);
    window.addEventListener('dragend', reset);
    return () => {
      window.removeEventListener('blur', reset);
      window.removeEventListener('dragend', reset);
    };
  }, [isFileDragging]);

  /**
   * 输入区增高/换行时 .chat-messages 可视高度会变；接近底部时浏览器会钳制 scrollTop，表现为「打字/空格消息列表会跳」。
   * 只在 clientHeight 真的变了（composer 撑高/缩矮）才介入：贴底时 pin 到新底，否则不动。
   * 不能拿 prev.scrollTop 无脑回写——两次按键之间用户/流式 effect 都可能改过 scrollTop，
   * 用 stale 快照覆盖会把人弹到上次 effect 收尾时的位置。
   */
  useLayoutEffect(() => {
    const list = getChatMessagesScrollEl(messagesEndRef);
    if (!list) return;
    const prev = messagesScrollBeforeComposerLayoutRef.current;
    if (prev && prev.clientHeight !== list.clientHeight) {
      const wasAtExactBottom =
        prev.scrollHeight - prev.scrollTop - prev.clientHeight < 4;
      if (wasAtExactBottom) {
        list.scrollTop = list.scrollHeight - list.clientHeight;
      }
    }
    messagesScrollBeforeComposerLayoutRef.current = {
      scrollTop: list.scrollTop,
      clientHeight: list.clientHeight,
      scrollHeight: list.scrollHeight,
    };
  }, [composerSnapshot.text, composerStacked, pendingAttachments.length]);

  const setToolCardMode = useCallback((k, m) => {
    setToolCardViewMode((prev) => {
      if (prev[k] === m) return prev;
      return { ...prev, [k]: m };
    });
  }, []);

  const [submittingSafetyReviewId, setSubmittingSafetyReviewId] = useState('');

  /** 按 review_id 在 currentAssistantBlocks 与 messages 中同步打补丁，避免点完按钮要等命令跑完才有反馈 */
  const patchToolBlocksByReviewId = useCallback((reviewId, patch) => {
    if (!reviewId) return;
    setCurrentAssistantBlocks((prev) =>
      prev.map((b) => (b?.type === 'tool' && b.review_id === reviewId ? { ...b, ...patch } : b)),
    );
    setMessages((prev) =>
      prev.map((msg) => {
        if (!msg?.blocks || !Array.isArray(msg.blocks)) return msg;
        return {
          ...msg,
          blocks: msg.blocks.map((b) =>
            b?.type === 'tool' && b.review_id === reviewId ? { ...b, ...patch } : b,
          ),
        };
      }),
    );
  }, []);

  const handleSafetyDecision = useCallback(
    async (payload) => {
      const reviewId = String(payload?.review_id || '').trim();
      const decision = String(payload?.decision || '').trim().toLowerCase();
      const cid = String(payload?.conversation_id || conversationIdRef.current || '').trim();
      if (!reviewId || (decision !== 'approve' && decision !== 'reject') || !cid) return;
      const optimisticStatus = decision === 'approve' ? 'confirming' : 'rejected_by_user';
      try {
        setSubmittingSafetyReviewId(reviewId);
        patchToolBlocksByReviewId(reviewId, { status: optimisticStatus });
        // 挂起/恢复：加密对话重发 k_conv_wire，供服务端续起 run 解密对话续跑（零知识，不持久持钥）。
        const _safetyBody = { review_id: reviewId, decision };
        const _kcSafety = getCachedKConv(cid);
        // 加密 bound agent：续起 run 在 server 端入口(15759-15787)要求 k_agent_wire，缺则 400 被 spawner 吞、续起永不执行。与发消息同款重发。
        const _boundAgentIdSafety = String(conversation?.bound_agent_id || '').trim();
        const _kaSafety = _boundAgentIdSafety ? _resolveKAgentForSend(conversation, _boundAgentIdSafety) : null;
        if (_kcSafety || _kaSafety) {
          try {
            const _pubSafety = await getTransportPubkey();
            if (_kcSafety) _safetyBody.k_conv_wire = wrapKConvForWire(_kcSafety, _pubSafety);
            if (_kaSafety) _safetyBody.k_agent_wire = wrapKAgentForWire(_kaSafety, _pubSafety);
          }
          catch (e) { console.warn('[safety/decision] wrap K_conv/K_agent failed:', e?.message || e); }
        }
        const res = await fetch(`${API_BASE}/conversations/${encodeURIComponent(cid)}/safety/decision`, {
          method: 'POST',
          headers: {
            ...getAuthHeaders(),
            'Content-Type': 'application/json',
          },
          body: JSON.stringify(_safetyBody),
        });
        if (!res.ok) {
          let detail = res.statusText;
          try {
            const j = await res.json();
            if (j?.detail) detail = typeof j.detail === 'string' ? j.detail : JSON.stringify(j.detail);
          } catch (_) {
            try {
              detail = await res.text();
            } catch (_) {
              /* ignore */
            }
          }
          throw new Error(detail || `HTTP ${res.status}`);
        }
        // B 挂起恢复：确认成功，续起是新 run，主动把续跑结果接回来
        pollResumeRunRef.current?.(cid);
      } catch (e) {
        console.error('[safety/decision]', e);
        // 回滚乐观更新，让安全卡片再出现一次让用户重试
        patchToolBlocksByReviewId(reviewId, { status: 'awaiting_confirmation' });
      } finally {
        setSubmittingSafetyReviewId('');
      }
    },
    [getAuthHeaders, patchToolBlocksByReviewId, conversation],
  );

  // ── 工具授权（批量标题解密 / 档B对话访问）：按钮内嵌进 list_conversations / request_conversation_access
  //    工具卡（ToolCardFrame 的 awaiting_authorization 分支）。点后按 request_id 同步打补丁 + POST 决策 + 续起。
  const [submittingAuthorizationId, setSubmittingAuthorizationId] = useState('');
  const patchToolBlocksByAuthRequestId = useCallback((requestId, patch) => {
    if (!requestId) return;
    setCurrentAssistantBlocks((prev) =>
      prev.map((b) => (b?.type === 'tool' && b.auth_request?.request_id === requestId ? { ...b, ...patch } : b)),
    );
    setMessages((prev) =>
      prev.map((msg) => {
        if (!msg?.blocks || !Array.isArray(msg.blocks)) return msg;
        return {
          ...msg,
          blocks: msg.blocks.map((b) =>
            b?.type === 'tool' && b.auth_request?.request_id === requestId ? { ...b, ...patch } : b,
          ),
        };
      }),
    );
  }, []);

  /** 续起完成信号：apply_resume 注入挂起工具结果后发的 tool_result 带 resumed+tool_call_id。据此把「那条
   *  挂起/提交中的工具卡」（安全审核 / ask / 批量标题 / 档B访问 通用）精确置 completed —— 不再只能等
   *  history_revision 全量重取（慢且会卡在「提交中」）。只动仍处挂起/乐观态的那条，避免误改已完成卡。 */
  const completeSuspendedBlockByToolCallId = useCallback((toolCallId, result) => {
    const id = String(toolCallId || '');
    if (!id) return;
    const patchBlock = (b) => {
      if (b?.type !== 'tool' || String(b.tool_call_id || '') !== id) return b;
      const isSuspendedStatus =
        b.status === 'awaiting_authorization' ||
        b.status === 'awaiting_confirmation' ||
        b.status === 'confirming';
      const isAskResumed = String(b.tool_name || '') === 'ask_user_question' && result !== undefined;
      if (isSuspendedStatus || isAskResumed) {
        return { ...b, status: 'completed', result: result !== undefined ? result : b.result, auth_request: undefined };
      }
      return b;
    };
    setCurrentAssistantBlocks((prev) => prev.map(patchBlock));
    setMessages((prev) =>
      prev.map((msg) => (Array.isArray(msg?.blocks) ? { ...msg, blocks: msg.blocks.map(patchBlock) } : msg)),
    );
  }, []);

  /** 本机 K_user 字节（localStorage）；没有/坏了返回 null。加密相关回调统一走它。
   *  **定义必须在 handleAuthorizationDecision 之前**：否则其 useCallback 依赖数组在渲染时读到
   *  尚未初始化的它 → TDZ「Cannot access 'X' before initialization」渲染期崩溃。 */
  const getKUserBytesLocal = useCallback(() => {
    const kUserStr = window.localStorage?.getItem('flops_kUser');
    if (!kUserStr) return null;
    try { return base64ToBytes(kUserStr); } catch { return null; }
  }, []);

  /** 取对话顶层 meta（加密解密辅助用）。同上，须在授权回调之前定义避免 TDZ。 */
  const fetchConvMetaForCrypto = useCallback(async (cid) => {
    const id = String(cid || '').trim();
    if (!id || !authenticated) return null;
    const res = await fetch(buildConversationMetaUrl(id), { headers: getAuthHeaders() });
    if (!res.ok) return null;
    return res.json();
  }, [authenticated, getAuthHeaders]);

  const conversationRefsApi = useMemo(() => createConversationRefsApi({
    getAuthHeaders, getKUserBytes: getKUserBytesLocal, getTransportPubkey,
    getCurrentId: () => conversationIdRef.current,
    isNewEncrypted: () => pendingNewChatEncryptedRef.current,
    open: id => handleOpenSubagentView({ sessionId: id, agentType: 'flops' }),
  }), [getAuthHeaders, getKUserBytesLocal, handleOpenSubagentView]);

  /** 按 agent_id 拉 agent profile（只为拿 k_agent_blob 现场派生目标 K_agent）。
   *  同 fetchConvMetaForCrypto，须在授权回调之前定义以避开 useCallback 依赖数组的 TDZ。 */
  const fetchAgentProfileForCrypto = useCallback(async (agentId) => {
    const aid = String(agentId || '').trim();
    if (!aid || !authenticated) return null;
    const res = await fetch(
      `${API_BASE}/agent/profile?agent_id=${encodeURIComponent(aid)}`,
      { headers: getAuthHeaders() },
    );
    if (!res.ok) return null;
    return res.json();
  }, [authenticated, getAuthHeaders]);

  const handleAuthorizationDecision = useCallback(
    async (payload) => {
      const kind = payload?.kind === 'access' ? 'access' : 'titles';
      const requestId = String(payload?.request_id || '').trim();
      const decision = String(payload?.decision || '').trim().toLowerCase();
      const requester = String(payload?.requester_conversation_id || conversationIdRef.current || '').trim();
      if (!requestId || (decision !== 'approve' && decision !== 'reject') || !requester) return;
      if (submittingAuthorizationId) return;
      // 乐观态**在 await 之前**就置好（与 safety 同款）：右上角 badge 立刻从「待授权」变「提交中」/「已拒绝」，
      // 按钮离开 awaiting_authorization 分支消失，不再出现「按钮提交中 + badge 待授权」并存。
      const optimisticStatus = decision === 'approve' ? 'confirming' : 'rejected_by_user';
      try {
        setSubmittingAuthorizationId(requestId);
        patchToolBlocksByAuthRequestId(requestId, { status: optimisticStatus, authorization_error: '' });
        let body;
        let url;
        if (kind === 'access') {
          body = await buildAccessDecisionBody({
            requestId,
            decision,
            requesterConversationId: requester,
            targetConversationId: String(payload?.target_conversation_id || ''),
            fetchConvMeta: fetchConvMetaForCrypto,
            getKUserBytes: getKUserBytesLocal,
            getTransportPubkey,
            // 本次要哪几把钥（缺字段 → 老语义：只要目标 K_conv）
            needConvKey: payload?.need_conv_key !== false,
            needAgentKey: payload?.need_agent_key === true,
            targetAgentId: String(payload?.target_agent_id || ''),
            // 目标 agent 的 K_agent 本机没解锁过时，按 agent_id 拉 profile 拿 k_agent_blob 现场派生
            fetchAgentProfile: fetchAgentProfileForCrypto,
          });
          url = `${API_BASE}/conversations/${encodeURIComponent(requester)}/access/decision`;
        } else {
          body = await buildTitlesDecisionBody({
            requestId,
            decision,
            targetIds: Array.isArray(payload?.target_ids) ? payload.target_ids : [],
            fetchConvMeta: fetchConvMetaForCrypto,
            getKUserBytes: getKUserBytesLocal,
            requesterConversationId: requester,
            getTransportPubkey,
            // 批量下发：一次取回全部隐藏对话密文，本地批量解密（避免逐条 fetch meta 的 50 次往返）。
            fetchTitlesTargets: async (rid) => {
              const r = await fetch(
                `${API_BASE}/conversations/${encodeURIComponent(requester)}/access/titles_request_targets?request_id=${encodeURIComponent(rid)}`,
                { headers: getAuthHeaders() },
              );
              if (!r.ok) return null;
              return r.json();
            },
          });
          url = `${API_BASE}/conversations/${encodeURIComponent(requester)}/access/titles_decision`;
        }
        const res = await fetch(url, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        if (!res.ok) {
          const j = await res.json().catch(() => ({}));
          throw new Error(
            j && j.detail ? (typeof j.detail === 'string' ? j.detail : JSON.stringify(j.detail)) : `HTTP ${res.status}`,
          );
        }
        // 成功：乐观态已置（confirming/rejected），本卡离开 awaiting_authorization；续起是新 run，主动接回。
        pollResumeRunRef.current?.(requester);
      } catch (e) {
        console.error('[authorization/decision]', e);
        // 失败回滚：让授权卡重新出现供重试（与 safety 回滚到 awaiting_confirmation 同款）。
        patchToolBlocksByAuthRequestId(requestId, { status: 'awaiting_authorization', authorization_error: e?.message || String(e) });
      } finally {
        setSubmittingAuthorizationId('');
      }
    },
    [submittingAuthorizationId, patchToolBlocksByAuthRequestId, getAuthHeaders, fetchConvMetaForCrypto, fetchAgentProfileForCrypto, getKUserBytesLocal],
  );

  /** 每会话布局：default 居中单列；cowriter 左侧文档区 + 右侧聊天 */
  const [chatLayoutMode, setChatLayoutMode] = useState('default');
  const [cowriterOpenDocIds, setCowriterOpenDocIds] = useState([]);
  const [cowriterActiveDocId, setCowriterActiveDocId] = useState(null);
  const [cowriterDocKind, setCowriterDocKind] = useState('');
  const [cowriterDraftMarkdownByDocId, setCowriterDraftMarkdownByDocId] = useState({});
  const [cowriterDraftTabTitleByDocId, setCowriterDraftTabTitleByDocId] = useState({});
  const createDocFromMdSettledRef = useRef(new Set());
  const deleteDocCowriterSettledRef = useRef(new Set());
  const [cowriterFocusAnchor, setCowriterFocusAnchor] = useState(null);
  /** 打开锚点后切换到内嵌 subdoc tab（仅 paper 等由 CowriterDocPane 消费） */
  const [cowriterPendingSubdocTab, setCowriterPendingSubdocTab] = useState(null);
  const cowriterFocusAnchorSeqRef = useRef(0);
  const cowriterLayoutSeqRef = useRef(0);
  /** 非 hydrate 的 SSE 布局异步应用：用于丢弃过期的 in-flight 解析结果 */
  const cowriterLayoutApplyGenRef = useRef(0);

  /* ───────── Coplanner（任务规划）左栏：与 cowriter 共用同一分栏外壳 + cowriter_layout 端点 ───────── */
  /** 已打开的 FlowTask 项目 id 列表（多项目 tab）+ 当前 active 项目 */
  const [coplannerOpenProjectIds, setCoplannerOpenProjectIds] = useState([]);
  const [coplannerActiveProjectId, setCoplannerActiveProjectId] = useState(null);
  /** Coplanner 聚焦请求 {requestId,taskId,projectId}：点任务工具卡标题时下发给 CoplannerPane→图面板 */
  const [coplannerFocusTask, setCoplannerFocusTask] = useState(null);
  const coplannerFocusTaskSeqRef = useRef(0);
  /** 聚焦结果 promise 登记表：taskId → { resolve, timer }；FlowChart 经 onFocusResult 回报命中/放弃 */
  const coplannerFocusResolversRef = useRef(new Map());
  /** coplanner 区底部聚焦失败 toast（黑底白字，2s 自动消失） */
  const [coplannerFocusToast, setCoplannerFocusToast] = useState(null);
  const coplannerFocusToastTimerRef = useRef(null);
  /** 输入区「任务规划」选项目弹窗 */
  const [composerCoplannerPickOpen, setComposerCoplannerPickOpen] = useState(false);

  /* ═══════════════════ Cocoder（代码工作区，Web W2）state ═══════════════════ */
  // 只读浏览最小态：打开的根 + 文件 tab + 预览 + 树展开 + 加根弹窗。终端/git/引用/safe-mode 留后续。
  const [cocoderOpenProjectIds, setCocoderOpenProjectIds] = useState([]);
  const [cocoderActiveProjectId, setCocoderActiveProjectId] = useState(null);
  const [cocoderOpenFileKeys, setCocoderOpenFileKeys] = useState([]);
  const [cocoderActiveFileKey, setCocoderActiveFileKey] = useState(null);
  const [cocoderPreviewFileKey, setCocoderPreviewFileKey] = useState(null);
  const [cocoderExpandedKeys, setCocoderExpandedKeys] = useState([]);
  const [cocoderAddOpen, setCocoderAddOpen] = useState(false);
  const topBarWidgets = useTopBarWidgets();
  const [cocoderWorkspacePick, setCocoderWorkspacePick] = useState(null);
  const cocoderRefPickNonceRef = useRef(0);
  const [cocoderOpenAfterRoot, setCocoderOpenAfterRoot] = useState(null);
  const cocoderOpenAfterRootTokenRef = useRef(0);
  const cocoderOpenAfterRootTimerRef = useRef(null);
  const [cocoderRevealTarget, setCocoderRevealTarget] = useState(null);
  const cocoderRevealNonceRef = useRef(0);
  const [cocoderRefToast, setCocoderRefToast] = useState(null);
  const cocoderRefToastTimerRef = useRef(null);
  const showCocoderRefToast = useCallback((msg) => {
    const text = String(msg || '').trim();
    if (!text) return;
    setCocoderRefToast(text);
    if (cocoderRefToastTimerRef.current) clearTimeout(cocoderRefToastTimerRef.current);
    cocoderRefToastTimerRef.current = setTimeout(() => setCocoderRefToast(null), 3200);
  }, []);
  useEffect(() => {
    cocoderRefPickNonceRef.current += 1;
    setCocoderWorkspacePick(null);
    setCocoderOpenAfterRoot(null);
    setCocoderRefToast(null);
    if (cocoderOpenAfterRootTimerRef.current) {
      clearTimeout(cocoderOpenAfterRootTimerRef.current);
      cocoderOpenAfterRootTimerRef.current = null;
    }
    if (cocoderRefToastTimerRef.current) {
      clearTimeout(cocoderRefToastTimerRef.current);
      cocoderRefToastTimerRef.current = null;
    }
  }, [conversationId]);
  useEffect(
    () => () => {
      cocoderRefPickNonceRef.current += 1;
      if (cocoderOpenAfterRootTimerRef.current) clearTimeout(cocoderOpenAfterRootTimerRef.current);
      if (cocoderRefToastTimerRef.current) clearTimeout(cocoderRefToastTimerRef.current);
    },
    [],
  );
  const [cocoderDeviceWorkspaceRoots, setCocoderDeviceWorkspaceRoots] = useState({});
  // 保护模式（Safe Mode，W3）：默认关。开启后 CocoderFileView 停自动保存（手动 Cmd+S 仍可存），
  // 防误覆盖执行端文件。随工作区持久化到 cocoder 桶（对齐 Desktop）。
  const [cocoderSafeMode, setCocoderSafeMode] = useState(false);
  // ── 底部终端面板（W5）：VS Code 风格，与文件 tab 系统分开。key = term:{deviceId}:{termId}。──
  const [cocoderTermKeys, setCocoderTermKeys] = useState([]);
  const [cocoderActiveTermKey, setCocoderActiveTermKey] = useState(null);
  const [cocoderTermNames, setCocoderTermNames] = useState({}); // 裸 key → 名字（「终端 N」/改名）
  const [cocoderExitedTermKeys, setCocoderExitedTermKeys] = useState([]); // 会话没了的 tab（置灰）；不持久化
  const [cocoderTermGoneInfo, setCocoderTermGoneInfo] = useState({}); // key → { cwdStatus, lastCwd, reason }（瞬态，绝不入云端布局）
  const cocoderTermCreatableRef = useRef(new Set()); // 亲手新建的 termId：只有它们允许 create，其余 attach_only
  const cocoderTermReactivateRef = useRef({}); // termId → { reopenFrom, requireCwd }（瞬态）
  const cocoderTermPendingReactivateRef = useRef({}); // nextKey → { oldKey, oldTermId, oldName, nextTermId }（验证前不落库）
  const cocoderTermCwdRef = useRef({}); // termId → 初始 cwd（瞬态，仅新建首连带给执行端 spawn）
  // 实时快照 ref（handler 里 setState 后立刻读当前值；直接在渲染期赋值，同 Desktop cocoder 口径）。
  const cocoderOpenProjectIdsRef = useRef([]);
  const cocoderActiveProjectIdRef = useRef(null);
  const cocoderOpenFileKeysRef = useRef([]);
  const cocoderActiveFileKeyRef = useRef(null);
  const cocoderPreviewFileKeyRef = useRef(null);
  const cocoderExpandedKeysRef = useRef([]);
  const cocoderSafeModeRef = useRef(false);
  const cocoderTermKeysRef = useRef([]);
  const cocoderActiveTermKeyRef = useRef(null);
  const cocoderTermNamesRef = useRef({});
  cocoderOpenProjectIdsRef.current = cocoderOpenProjectIds;
  cocoderActiveProjectIdRef.current = cocoderActiveProjectId;
  cocoderOpenFileKeysRef.current = cocoderOpenFileKeys;
  cocoderActiveFileKeyRef.current = cocoderActiveFileKey;
  cocoderPreviewFileKeyRef.current = cocoderPreviewFileKey;
  cocoderExpandedKeysRef.current = cocoderExpandedKeys;
  cocoderSafeModeRef.current = cocoderSafeMode;
  cocoderTermKeysRef.current = cocoderTermKeys;
  cocoderActiveTermKeyRef.current = cocoderActiveTermKey;
  cocoderTermNamesRef.current = cocoderTermNames;
  // 当前激活的 git tab { deviceId, path } | null（W6）：active tab 是 git key 时派生，驱动 CocoderPane git 视图
  // + pane 宽度桶判定（git→宽/file→窄）。声明须在 onCowriterPaneResizeStart(其 deps 引用它)之前，避免渲染期 TDZ。
  const cocoderActiveGitTab = useMemo(
    () => (cocoderActiveFileKey && isGitTabKey(cocoderActiveFileKey) ? parseGitTabKey(cocoderActiveFileKey) : null),
    [cocoderActiveFileKey],
  );
  // 当前激活的磁盘透镜 tab { deviceId, path } | null：同 cocoderActiveGitTab 套路，驱动 CocoderPane
  // 的磁盘透镜视图 + pane 宽度桶判定（治理走同一个 isFlowbaseWidthKind）。
  const cocoderActiveLensTab = useMemo(
    () => (cocoderActiveFileKey && isLensTabKey(cocoderActiveFileKey) ? parseLensTabKey(cocoderActiveFileKey) : null),
    [cocoderActiveFileKey],
  );
  const [cowriterChromeTextPreset, setCowriterChromeTextPreset] = useState(() => readCowriterChromeTextPreset());
  const [cowriterPaneWidth, setCowriterPaneWidth] = useState(() => {
    const preset = readCowriterChromeTextPreset();
    const stored = readCowriterDocPaneWidthFromStorage();
    if (stored != null) {
      return clampCowriterPaneWidthPx(stored, undefined, preset);
    }
    return clampCowriterPaneWidthPx(defaultCowriterPaneWidthPx(preset), undefined, preset);
  });
  /** flowbase / coplanner 文档区宽度：与普通文档宽度分离，默认铺到宽版上限，可独立拖拽/记忆 */
  const [cowriterFlowbasePaneWidth, setCowriterFlowbasePaneWidth] = useState(() => {
    const preset = readCowriterChromeTextPreset();
    const stored = readCowriterFlowbasePaneWidthFromStorage();
    if (stored != null) {
      return clampCowriterPaneWidthPx(stored, undefined, preset, 'flowbase');
    }
    return clampCowriterPaneWidthPx(defaultCowriterFlowbasePaneWidthPx(preset), undefined, preset, 'flowbase');
  });
  const cowriterFlowbasePaneWidthRef = useRef(cowriterFlowbasePaneWidth);
  /** cocoder 普通文件视图宽度：cocoder 专用窄桶，独立持久化（不与 cowriter 散文共享），
   *  默认固定 defaultCocoderPaneWidthPx（对齐 Desktop、不随窗口比例缩水）。git 视图仍走 flowbase 宽桶。 */
  const [cocoderPaneWidth, setCocoderPaneWidth] = useState(() => {
    const preset = readCowriterChromeTextPreset();
    const stored = readCocoderPaneWidthFromStorage();
    if (stored != null) {
      return clampCowriterPaneWidthPx(stored, undefined, preset);
    }
    return clampCowriterPaneWidthPx(defaultCocoderPaneWidthPx(preset), undefined, preset);
  });
  const cocoderPaneWidthRef = useRef(cocoderPaneWidth);
  const [cowriterPaneResizing, setCowriterPaneResizing] = useState(false);
  const cowriterPaneResizingRef = useRef(false);
  const cowriterPaneResizeStartX = useRef(0);
  const cowriterPaneResizeStartWidth = useRef(0);
  /** 本次拖拽的目标是否为 flowbase 宽度（拖拽开始时定格，避免拖拽中 docKind 变化影响） */
  const cowriterResizeTargetIsFlowbaseRef = useRef(false);
  /** 本次拖拽的目标是否为 cocoder 专用窄桶（非 flowbase 且当前是 cocoder 文件视图，拖拽开始定格） */
  const cowriterResizeTargetIsCocoderRef = useRef(false);
  const cowriterPaneWidthRef = useRef(cowriterPaneWidth);
  const chatBodyRef = useRef(null);
  const [chatBodyRowWidthPx, setChatBodyRowWidthPx] = useState(0);
  const chatBodyRowWidthRef = useRef(0);
  const chatBodyMainRef = useRef(null);
  const [chatBodyMainWidthPx, setChatBodyMainWidthPx] = useState(0);
  const chatBodyMainWidthRef = useRef(0);
  const cowriterWasVisibleRef = useRef(false);
  /** true：已读过本地持久化宽度，或本次会话用户拖过文档区分隔条；为 false 时行宽变化按默认比例重算 */
  const cowriterPanePinnedRef = useRef(readCowriterDocPaneWidthFromStorage() != null);
  const cowriterLayoutSyncRef = useRef(false);

  const [cowriterChatContentUserPx, setCowriterChatContentUserPx] = useState(() => {
    const s = readCowriterChatContentMaxWidthFromStorage();
    if (s != null) {
      return clampCowriterChatContentMaxWidthPx(s, 0, COWRITER_WEB_CHAT_INLINE_PAD_PX);
    }
    return COWRITER_CHAT_CONTENT_MAX_DEFAULT_PX;
  });
  const [cowriterChatContentResizing, setCowriterChatContentResizing] = useState(false);
  const cowriterChatContentResizingRef = useRef(false);
  const cowriterChatResizeStartX = useRef(0);
  const cowriterChatResizeStartUserPx = useRef(0);
  const cowriterChatContentUserPxRef = useRef(cowriterChatContentUserPx);

  const [cowriterExternalTreeWidth, setCowriterExternalTreeWidth] = useState(() => {
    try {
      const saved = localStorage.getItem(COWRITER_EXTERNAL_TREE_WIDTH_STORAGE_KEY);
      if (saved) {
        const n = parseInt(saved, 10);
        if (Number.isFinite(n) && n >= 120 && n <= 600) return n;
      }
    } catch {
      /* ignore */
    }
    return COWRITER_EXTERNAL_TREE_DEFAULT_WIDTH_PX;
  });
  const [cowriterExternalTreeResizing, setCowriterExternalTreeResizing] = useState(false);
  const cowriterExternalTreeResizingRef = useRef(false);
  const cowriterExternalTreeResizeStartX = useRef(0);
  const cowriterExternalTreeResizeStartWidth = useRef(0);
  const cowriterExternalTreeWidthRef = useRef(cowriterExternalTreeWidth);

  useEffect(() => {
    cowriterExternalTreeWidthRef.current = cowriterExternalTreeWidth;
  }, [cowriterExternalTreeWidth]);

  useEffect(() => {
    cowriterExternalTreeResizingRef.current = cowriterExternalTreeResizing;
  }, [cowriterExternalTreeResizing]);

  useEffect(() => {
    if (!cowriterExternalTreeResizing) return;
    const handleMouseMove = (e) => {
      const deltaX = e.clientX - cowriterExternalTreeResizeStartX.current;
      const next = Math.max(120, Math.min(600, cowriterExternalTreeResizeStartWidth.current + deltaX));
      setCowriterExternalTreeWidth(next);
    };
    const handleMouseUp = () => {
      setCowriterExternalTreeResizing(false);
      try {
        localStorage.setItem(COWRITER_EXTERNAL_TREE_WIDTH_STORAGE_KEY, String(cowriterExternalTreeWidthRef.current));
      } catch {
        /* ignore */
      }
      document.body.style.userSelect = '';
      document.body.style.cursor = '';
    };
    document.addEventListener('mousemove', handleMouseMove);
    document.addEventListener('mouseup', handleMouseUp);
    document.body.style.userSelect = 'none';
    document.body.style.cursor = 'col-resize';
    return () => {
      document.removeEventListener('mousemove', handleMouseMove);
      document.removeEventListener('mouseup', handleMouseUp);
      document.body.style.userSelect = '';
      document.body.style.cursor = '';
    };
  }, [cowriterExternalTreeResizing]);

  const onCowriterExternalTreeResizeStart = useCallback((e) => {
    e.preventDefault();
    e.stopPropagation();
    cowriterExternalTreeResizeStartX.current = e.clientX;
    cowriterExternalTreeResizeStartWidth.current = cowriterExternalTreeWidthRef.current;
    setCowriterExternalTreeResizing(true);
  }, []);

  useEffect(() => {
    cowriterPaneWidthRef.current = cowriterPaneWidth;
  }, [cowriterPaneWidth]);

  useEffect(() => {
    cowriterFlowbasePaneWidthRef.current = cowriterFlowbasePaneWidth;
  }, [cowriterFlowbasePaneWidth]);

  useEffect(() => {
    cocoderPaneWidthRef.current = cocoderPaneWidth;
  }, [cocoderPaneWidth]);

  useEffect(() => {
    chatBodyRowWidthRef.current = chatBodyRowWidthPx;
  }, [chatBodyRowWidthPx]);

  useEffect(() => {
    chatBodyMainWidthRef.current = chatBodyMainWidthPx;
  }, [chatBodyMainWidthPx]);

  useEffect(() => {
    cowriterChatContentUserPxRef.current = cowriterChatContentUserPx;
  }, [cowriterChatContentUserPx]);

  useEffect(() => {
    cowriterChatContentResizingRef.current = cowriterChatContentResizing;
  }, [cowriterChatContentResizing]);

  useEffect(() => {
    cowriterPaneResizingRef.current = cowriterPaneResizing;
  }, [cowriterPaneResizing]);

  useEffect(() => {
    try {
      window.localStorage.setItem(COWRITER_CHROME_TEXT_PRESET_STORAGE_KEY, cowriterChromeTextPreset);
    } catch {
      /* ignore */
    }
  }, [cowriterChromeTextPreset]);

  useEffect(() => {
    cowriterWasVisibleRef.current = false;
  }, [conversationId]);

  useEffect(() => {
    setEditingUserAfterIndex(null);
  }, [conversationId]);

  useEffect(() => {
    setStreamingContinuesLastAssistant(false);
  }, [conversationId]);

  // 换 conv 时把"本机无 K_user / 加密锁定"状态清掉，避免遗留到下一条对话
  useEffect(() => {
    setEncryptedConvLockedReason(null);
  }, [conversationId]);

  useEffect(() => {
    if (!conversationId) return;
    const prev = document.title;
    const title = String(conversation?.title || '').trim();
    document.title = title ? `${title} · flops` : 'flops';
    return () => {
      document.title = prev;
    };
  }, [conversationId, conversation?.title]);

  useEffect(() => {
    cowriterLayoutSyncRef.current =
      chatLayoutMode === 'cowriter' && cowriterOpenDocIds.length > 0;
  }, [chatLayoutMode, cowriterOpenDocIds.length]);

  useEffect(() => {
    const vis = chatLayoutMode === 'cowriter' && cowriterOpenDocIds.length > 0;
    if (vis && !cowriterWasVisibleRef.current) {
      const row = chatBodyRowWidthRef.current > 0 ? chatBodyRowWidthRef.current : undefined;
      if (!cowriterPanePinnedRef.current) {
        setCowriterPaneWidth(
          clampCowriterPaneWidthPx(defaultCowriterPaneWidthPx(cowriterChromeTextPreset), row, cowriterChromeTextPreset),
        );
      } else {
        setCowriterPaneWidth((w) => clampCowriterPaneWidthPx(w, row, cowriterChromeTextPreset));
      }
    }
    cowriterWasVisibleRef.current = vis;
  }, [chatLayoutMode, cowriterOpenDocIds.length, cowriterChromeTextPreset]);

  useEffect(() => {
    if (!cowriterLayoutSyncRef.current) return;
    if (cowriterPaneResizingRef.current) return;
    if (chatBodyRowWidthPx <= 0) return;
    if (!cowriterPanePinnedRef.current) {
      setCowriterPaneWidth(
        clampCowriterPaneWidthPx(
          defaultCowriterPaneWidthPx(cowriterChromeTextPreset),
          chatBodyRowWidthPx,
          cowriterChromeTextPreset,
        ),
      );
    } else {
      setCowriterPaneWidth((w) => clampCowriterPaneWidthPx(w, chatBodyRowWidthPx, cowriterChromeTextPreset));
    }
  }, [chatBodyRowWidthPx, cowriterChromeTextPreset]);

  useLayoutEffect(() => {
    const el = chatBodyRef.current;
    if (!el) return;
    const w = Math.round(el.getBoundingClientRect().width);
    if (w > 0) setChatBodyRowWidthPx(w);
  }, [conversationId]);

  useEffect(() => {
    const el = chatBodyRef.current;
    if (!el) return;
    const ro = new ResizeObserver((entries) => {
      const cr = entries[0]?.contentRect?.width;
      if (typeof cr === 'number' && Number.isFinite(cr)) {
        setChatBodyRowWidthPx(Math.round(cr));
      }
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [conversationId]);

  useLayoutEffect(() => {
    const el = chatBodyMainRef.current;
    if (!el) return;
    const w = Math.round(el.getBoundingClientRect().width);
    if (w > 0) setChatBodyMainWidthPx(w);
  }, [conversationId, chatLayoutMode, cowriterOpenDocIds.length]);

  useEffect(() => {
    const el = chatBodyMainRef.current;
    if (!el) return;
    const ro = new ResizeObserver((entries) => {
      const cr = entries[0]?.contentRect?.width;
      if (typeof cr === 'number' && Number.isFinite(cr)) {
        setChatBodyMainWidthPx(Math.round(cr));
      }
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [conversationId]);

  useEffect(() => {
    if (!cowriterPaneResizing) return;

    const handleMouseMove = (e) => {
      const deltaX = e.clientX - cowriterPaneResizeStartX.current;
      const row = chatBodyRowWidthRef.current > 0 ? chatBodyRowWidthRef.current : undefined;
      const fb = cowriterResizeTargetIsFlowbaseRef.current;
      const cc = cowriterResizeTargetIsCocoderRef.current;
      const next = clampCowriterPaneWidthPx(
        cowriterPaneResizeStartWidth.current + deltaX,
        row,
        cowriterChromeTextPreset,
        fb ? 'flowbase' : '',
      );
      if (fb) setCowriterFlowbasePaneWidth(next);
      else if (cc) setCocoderPaneWidth(next);
      else setCowriterPaneWidth(next);
    };

    const handleMouseUp = () => {
      setCowriterPaneResizing(false);
      cowriterPanePinnedRef.current = true;
      if (cowriterResizeTargetIsFlowbaseRef.current) {
        persistCowriterFlowbasePaneWidthPx(cowriterFlowbasePaneWidthRef.current);
      } else if (cowriterResizeTargetIsCocoderRef.current) {
        persistCocoderPaneWidthPx(cocoderPaneWidthRef.current);
      } else {
        persistCowriterDocPaneWidthPx(cowriterPaneWidthRef.current);
      }
      document.body.style.userSelect = '';
      document.body.style.cursor = '';
    };

    document.addEventListener('mousemove', handleMouseMove);
    document.addEventListener('mouseup', handleMouseUp);
    document.body.style.userSelect = 'none';
    document.body.style.cursor = 'col-resize';

    return () => {
      document.removeEventListener('mousemove', handleMouseMove);
      document.removeEventListener('mouseup', handleMouseUp);
      document.body.style.userSelect = '';
      document.body.style.cursor = '';
    };
  }, [cowriterPaneResizing, cowriterChromeTextPreset]);

  useEffect(() => {
    if (!cowriterChatContentResizing) return;

    const handleMouseMove = (e) => {
      const deltaX = e.clientX - cowriterChatResizeStartX.current;
      const mainW = chatBodyMainWidthRef.current;
      const next = clampCowriterChatContentMaxWidthPx(
        cowriterChatResizeStartUserPx.current + deltaX,
        mainW > 0 ? mainW : undefined,
        COWRITER_WEB_CHAT_INLINE_PAD_PX,
      );
      setCowriterChatContentUserPx(next);
    };

    const handleMouseUp = () => {
      setCowriterChatContentResizing(false);
      persistCowriterChatContentMaxWidthPx(cowriterChatContentUserPxRef.current);
      document.body.style.userSelect = '';
      document.body.style.cursor = '';
    };

    document.addEventListener('mousemove', handleMouseMove);
    document.addEventListener('mouseup', handleMouseUp);
    document.body.style.userSelect = 'none';
    document.body.style.cursor = 'col-resize';

    return () => {
      document.removeEventListener('mousemove', handleMouseMove);
      document.removeEventListener('mouseup', handleMouseUp);
      document.body.style.userSelect = '';
      document.body.style.cursor = '';
    };
  }, [cowriterChatContentResizing]);

  const onCowriterPaneResizeStart = useCallback((e) => {
    e.preventDefault();
    e.stopPropagation();
    // 拖拽目标定桶与渲染侧(leftPaneDocKind)共用 isFlowbaseWidthKind，避免改的桶≠显示的桶导致拖不动。
    // cocoder：git tab 走 flowbase 宽桶、普通文件走 cocoder 专用窄桶（独立持久化，对齐 Desktop）。
    const fb = isFlowbaseWidthKind({ chatLayoutMode, cowriterDocKind, cocoderActiveGitTab, cocoderActiveLensTab });
    const cc = !fb && chatLayoutMode === 'cocoder';
    cowriterResizeTargetIsFlowbaseRef.current = fb;
    cowriterResizeTargetIsCocoderRef.current = cc;
    cowriterPaneResizeStartX.current = e.clientX;
    cowriterPaneResizeStartWidth.current = fb
      ? cowriterFlowbasePaneWidthRef.current
      : cc
        ? cocoderPaneWidthRef.current
        : cowriterPaneWidthRef.current;
    setCowriterPaneResizing(true);
  }, [chatLayoutMode, cowriterDocKind, cocoderActiveGitTab, cocoderActiveLensTab]);

  const onCowriterChatContentResizeStart = useCallback((e) => {
    e.preventDefault();
    e.stopPropagation();
    cowriterChatResizeStartX.current = e.clientX;
    cowriterChatResizeStartUserPx.current = cowriterChatContentUserPxRef.current;
    setCowriterChatContentResizing(true);
  }, []);

  const [conversationSidebarWidth, setConversationSidebarWidth] = useState(() => {
    const saved = readStoredConversationSidebarWidth();
    if (saved != null) return clampConversationSidebarWidthPx(saved);
    return clampConversationSidebarWidthPx(CONVERSATION_SIDEBAR_DEFAULT_PX);
  });
  const [conversationSidebarResizing, setConversationSidebarResizing] = useState(false);
  const archiveAccountKey = buildWebArchiveAccountKey({ authenticated, userId: user?.id });
  const seededOwnedConvIds = useMemo(() => {
    if (!authenticated || !user?.id) return new Set();
    const snap = readSidebarSnapshot(String(user.id));
    const list = Array.isArray(snap?.conversations) ? snap.conversations : [];
    const out = new Set();
    for (let i = 0; i < list.length; i += 1) {
      const cid = String(list[i]?.id ?? '').trim();
      if (cid) out.add(cid);
    }
    return out;
  }, [authenticated, user?.id]);
  const [ownedConvIdsBucket, setOwnedConvIdsBucket] = useState(() => ({
    accountKey: archiveAccountKey,
    ids: seededOwnedConvIds,
  }));
  const handleOwnedConversationIdsChange = useCallback((key, ids) => {
    setOwnedConvIdsBucket({ accountKey: key, ids });
  }, []);
  const [kConvCacheTick, setKConvCacheTick] = useState(0);
  useEffect(() => {
    const onCacheUpdated = () => setKConvCacheTick((t) => t + 1);
    window.addEventListener(KCONV_CACHE_UPDATED_EVENT, onCacheUpdated);
    return () => window.removeEventListener(KCONV_CACHE_UPDATED_EVENT, onCacheUpdated);
  }, []);
  const conversationTitleById = useMemo(() => {
    const map = new Map();
    if (authenticated && user?.id) {
      const snap = readSidebarSnapshot(String(user.id));
      const rawList = Array.isArray(snap?.conversations) ? snap.conversations : [];
      // 快照存的是服务端密文形态（title_ciphertext + k_conv_blob），需经既有
      // decryptConvListTitles 用本机已解锁的 K_user / K_conv 缓存静默解密（不弹窗、不触发批量授权）
      const list = decryptConvListTitles(rawList);
      for (let i = 0; i < list.length; i += 1) {
        const item = list[i];
        if (item?.locked_reason) continue;
        const cid = String(item?.id ?? '').trim();
        const title = typeof item?.title === 'string' ? item.title.trim() : '';
        if (cid && title) map.set(cid, title);
      }
    }
    const loadedId = conversation?.id != null ? String(conversation.id).trim() : '';
    const loadedTitle = typeof conversation?.title === 'string' ? conversation.title.trim() : '';
    if (loadedId && loadedTitle && !conversation?.locked_reason) map.set(loadedId, loadedTitle);
    return map;
  }, [authenticated, user?.id, ownedConvIdsBucket, kConvCacheTick, conversation?.id, conversation?.title, conversation?.locked_reason]);

  const ownedConversationIds = useMemo(() => {
    if (!archiveAccountKey) return new Set();
    const base =
      ownedConvIdsBucket.accountKey === archiveAccountKey
        ? ownedConvIdsBucket.ids
        : seededOwnedConvIds;
    const loadedId = conversation?.id != null ? String(conversation.id).trim() : '';
    const loadedOwner = conversation?.user_id != null ? String(conversation.user_id).trim() : '';
    const canIncludeLoaded =
      Boolean(loadedId) &&
      (!loadedOwner || loadedOwner === String(user?.id ?? '').trim());
    if (!canIncludeLoaded || base.has(loadedId)) return base;
    const merged = new Set(base);
    merged.add(loadedId);
    return merged;
  }, [archiveAccountKey, ownedConvIdsBucket, seededOwnedConvIds, conversation?.id, conversation?.user_id, user?.id]);
  const {
    archivedIds: archivedConversationIds,
    syncedArchivedIds: syncedArchivedConversationIds,
    legacyPendingIds: legacyPendingArchiveIds,
    unconfirmedArchiveIds,
    archiveSupported,
    canArchive,
    canOpenArchivedView,
    archiveError,
    clearArchiveError,
    setConversationArchived,
    syncLegacyArchiveToServer,
    dismissLegacyArchive,
    syncAllLegacyArchivesToServer,
    dismissAllLegacyArchives,
    refreshArchives,
    applyArchiveFrame,
    checkUnknownArchiveOp,
    dismissUnknownArchiveOp,
    clearDeletedConversationArchive,
  } = useConversationArchives({
    authenticated,
    userId: user?.id,
    getAuthHeaders,
    ownedConversationIds,
  });
  /**
   * 底栏账户菜单「已归档的对话」一次性请求（绑定账号身份）：
   * 消费后立即清除，切换账号/登出时同步作废，避免 canOpenArchivedView 从 false→true 时重放旧请求。
   */
  const [expandArchivedRequest, setExpandArchivedRequest] = useState(null);
  const expandArchivedReqSeqRef = useRef(0);
  const activeExpandArchivedRequest =
    expandArchivedRequest &&
    archiveAccountKey &&
    expandArchivedRequest.accountKey === archiveAccountKey
      ? expandArchivedRequest
      : null;
  const requestOpenArchivedConversations = useCallback(() => {
    if (!archiveAccountKey || !canOpenArchivedView) return;
    setExpandArchivedRequest({
      id: ++expandArchivedReqSeqRef.current,
      accountKey: archiveAccountKey,
    });
  }, [archiveAccountKey, canOpenArchivedView]);
  const consumeExpandArchivedRequest = useCallback((reqId) => {
    setExpandArchivedRequest((prev) => (prev && prev.id === reqId ? null : prev));
  }, []);
  const conversationSidebarResizeStartX = useRef(0);
  const conversationSidebarResizeStartWidth = useRef(0);
  const conversationSidebarWidthRef = useRef(conversationSidebarWidth);

  useEffect(() => {
    conversationSidebarWidthRef.current = conversationSidebarWidth;
  }, [conversationSidebarWidth]);

  useEffect(() => {
    const onResize = () => {
      setConversationSidebarWidth((w) => {
        const next = clampConversationSidebarWidthPx(w);
        if (next !== w) {
          try {
            localStorage.setItem(CONVERSATION_SIDEBAR_WIDTH_STORAGE_KEY, String(next));
          } catch {
            /* ignore */
          }
        }
        return next;
      });
    };
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);

  useEffect(() => {
    if (!conversationSidebarResizing) return;

    const handleMouseMove = (e) => {
      const deltaX = e.clientX - conversationSidebarResizeStartX.current;
      const next = clampConversationSidebarWidthPx(
        conversationSidebarResizeStartWidth.current + deltaX,
      );
      setConversationSidebarWidth(next);
    };

    const handleMouseUp = () => {
      setConversationSidebarResizing(false);
      try {
        localStorage.setItem(
          CONVERSATION_SIDEBAR_WIDTH_STORAGE_KEY,
          String(conversationSidebarWidthRef.current),
        );
      } catch {
        /* ignore */
      }
      document.body.style.userSelect = '';
      document.body.style.cursor = '';
    };

    document.addEventListener('mousemove', handleMouseMove);
    document.addEventListener('mouseup', handleMouseUp);
    document.body.style.userSelect = 'none';
    document.body.style.cursor = 'col-resize';

    return () => {
      document.removeEventListener('mousemove', handleMouseMove);
      document.removeEventListener('mouseup', handleMouseUp);
      document.body.style.userSelect = '';
      document.body.style.cursor = '';
    };
  }, [conversationSidebarResizing]);

  const onConversationSidebarResizeStart = useCallback((e) => {
    e.preventDefault();
    e.stopPropagation();
    conversationSidebarResizeStartX.current = e.clientX;
    conversationSidebarResizeStartWidth.current = conversationSidebarWidthRef.current;
    setConversationSidebarResizing(true);
  }, []);

  const applyCowriterLayoutFromServerPayload = useCallback((payload, opts = {}) => {
    const hydrate = Boolean(opts.hydrate);
    const hydrateDone = () => (hydrate ? Promise.resolve() : undefined);

    const seq = Math.floor(Number(payload?.seq));
    if (!hydrate && (!Number.isFinite(seq) || seq <= cowriterLayoutSeqRef.current)) return hydrateDone();
    const layout = normalizeCocoderLayout(payload?.layout);
    if (!layout || typeof layout !== 'object') return hydrateDone();
    // 服务端 cowriter_layout 已改 per-mode 分桶（无 layout_mode 字段，各 mode 一个子对象）：
    //   - 单槽 delta（带 layout_mode，如工具驱动 SSE）：只更新该 mode，不动其它 mode 的本地态。
    //   - 分桶快照（无 layout_mode，如 hydrate）：全部 mode 权威，据 active_mode + 各桶是否有内容归一可见 mode。
    const rawLayoutMode = typeof layout.layout_mode === 'string' ? layout.layout_mode.trim() : '';
    let mode;
    let cwDocIds;
    let cwActiveDocId;
    let cwFocus;
    let hasCw = false;
    if (rawLayoutMode) {
      mode = rawLayoutMode;
      // 单槽 coplanner delta：同步铺 coplanner 态 + 切模式；不碰 cowriter 态。
      if (mode === 'coplanner') {
        const provIds = [
          ...new Set(
            (Array.isArray(layout.project_ids) ? layout.project_ids : [])
              .map((x) => String(x || '').trim())
              .filter(Boolean),
          ),
        ];
        cowriterLayoutApplyGenRef.current += 1;
        if (Number.isFinite(seq)) cowriterLayoutSeqRef.current = seq;
        if (provIds.length === 0) {
          setChatLayoutMode('default');
          setCoplannerOpenProjectIds([]);
          setCoplannerActiveProjectId(null);
          return hydrateDone();
        }
        const activeRaw = String(layout.active_project_id || '').trim();
        const provActive = activeRaw && provIds.includes(activeRaw) ? activeRaw : provIds[0];
        setChatLayoutMode('coplanner');
        setCoplannerOpenProjectIds(provIds);
        setCoplannerActiveProjectId(provActive);
        return hydrateDone();
      }
      // 单槽 cocoder delta：铺 cocoder 态（roots + files + preview + expanded）+ 切模式；不碰别的 mode。
      if (mode === 'cocoder') {
        cowriterLayoutApplyGenRef.current += 1;
        if (Number.isFinite(seq)) cowriterLayoutSeqRef.current = seq;
        const provIds = [
          ...new Set(
            (Array.isArray(layout.project_ids) ? layout.project_ids : [])
              .map((x) => String(x || '').trim())
              .filter(Boolean),
          ),
        ];
        if (provIds.length === 0) {
          setChatLayoutMode('default');
          for (const meta of Object.values(cocoderTermPendingReactivateRef.current)) {
            if (meta?.nextTermId) {
              cocoderTermCreatableRef.current.delete(meta.nextTermId);
              delete cocoderTermReactivateRef.current[meta.nextTermId];
              delete cocoderTermCwdRef.current[meta.nextTermId];
              killTerminalClient(meta.nextTermId);
            }
          }
          cocoderTermPendingReactivateRef.current = {};
          cocoderTermReactivateRef.current = {};
          setCocoderOpenProjectIds([]);
          setCocoderActiveProjectId(null);
          setCocoderOpenFileKeys([]);
          setCocoderActiveFileKey(null);
          setCocoderPreviewFileKey(null);
          cocoderPreviewFileKeyRef.current = null;
          setCocoderExpandedKeys([]);
          cocoderExpandedKeysRef.current = [];
          setCocoderTermKeys([]);
          cocoderTermKeysRef.current = [];
          setCocoderTermNames({});
          cocoderTermNamesRef.current = {};
          setCocoderActiveTermKey(null);
          cocoderActiveTermKeyRef.current = null;
          setCocoderExitedTermKeys([]);
          setCocoderTermGoneInfo({});
          return hydrateDone();
        }
        const activeRaw = String(layout.active_project_id || '').trim();
        const provActive = activeRaw && provIds.includes(activeRaw) ? activeRaw : provIds[0];
        setChatLayoutMode('cocoder');
        setCocoderOpenProjectIds(provIds);
        setCocoderActiveProjectId(provActive);
        const all = [
          ...new Set(
            (Array.isArray(layout.open_files) ? layout.open_files : [])
              .map((x) => String(x || '').trim())
              .filter(Boolean),
          ),
        ];
        // open_files 按 term: 前缀拆文件 tab / 终端面板两份（终端 key 可带 ||name 后缀，拆回名字表）。
        const files = all.filter((k) => !isTerminalKey(k));
        const termSplit = splitTerminalKeysAndNames(all.filter(isTerminalKey));
        const terms = termSplit.keys;
        const afRaw = String(layout.active_file || '').trim();
        setCocoderOpenFileKeys(files);
        setCocoderActiveFileKey(files.length ? (afRaw && files.includes(afRaw) ? afRaw : files[0]) : null);
        const atRaw = String(layout.active_term || '').trim();
        const reconciled = reconcileTerminalLayoutSync({
          incomingTerms: terms,
          incomingNames: termSplit.names,
          incomingActiveTerm: atRaw,
          currentNames: cocoderTermNamesRef.current,
          pendingReactivates: cocoderTermPendingReactivateRef.current,
        });
        cocoderTermPendingReactivateRef.current = reconciled.nextPending;
        for (const meta of reconciled.droppedPending) {
          if (meta?.nextTermId) {
            cocoderTermCreatableRef.current.delete(meta.nextTermId);
            delete cocoderTermReactivateRef.current[meta.nextTermId];
            delete cocoderTermCwdRef.current[meta.nextTermId];
            killTerminalClient(meta.nextTermId);
          }
        }
        const resolvedTerms = reconciled.resolvedTerms;
        const resolvedNames = reconciled.resolvedNames;
        const activeTerm = reconciled.resolvedActiveTerm;
        setCocoderTermKeys(resolvedTerms);
        cocoderTermKeysRef.current = resolvedTerms;
        setCocoderTermNames(resolvedNames);
        cocoderTermNamesRef.current = resolvedNames;
        setCocoderActiveTermKey(activeTerm);
        cocoderActiveTermKeyRef.current = activeTerm;
        setCocoderExitedTermKeys((prev) => pruneExitedTermKeys(prev, resolvedTerms));
        setCocoderTermGoneInfo((prev) => pruneTermGoneInfo(prev, resolvedTerms));
        const pvRaw = String(layout.preview_file || '').trim();
        const pv = pvRaw && files.includes(pvRaw) ? pvRaw : null;
        setCocoderPreviewFileKey(pv);
        cocoderPreviewFileKeyRef.current = pv;
        const eKeys = [
          ...new Set(
            (Array.isArray(layout.expanded_keys) ? layout.expanded_keys : []).map((x) => String(x || '')).filter(Boolean),
          ),
        ];
        setCocoderExpandedKeys(eKeys);
        cocoderExpandedKeysRef.current = eKeys;
        const sm = layout.safe_mode === true;
        setCocoderSafeMode(sm);
        cocoderSafeModeRef.current = sm;
        return hydrateDone();
      }
      cwDocIds = layout.doc_ids;
      cwActiveDocId = layout.active_doc_id;
      cwFocus = layout.focus;
    } else {
      const cw = layout.cowriter && typeof layout.cowriter === 'object' ? layout.cowriter : null;
      hasCw = Boolean(cw && Array.isArray(cw.doc_ids) && cw.doc_ids.length > 0);
      const cp = layout.coplanner && typeof layout.coplanner === 'object' ? layout.coplanner : null;
      const hasCp = Boolean(cp && Array.isArray(cp.project_ids) && cp.project_ids.length > 0);
      const cc = layout.cocoder && typeof layout.cocoder === 'object' ? layout.cocoder : null;
      const hasCc = Boolean(cc && Array.isArray(cc.project_ids) && cc.project_ids.length > 0);
      const activeMode = String(layout.active_mode || '').trim();
      // 归一可见 mode：active_mode 命中且该桶有内容优先；否则挑有内容的桶（cowriter 优先）；都空 → default。
      if (activeMode === 'cowriter' && hasCw) mode = 'cowriter';
      else if (activeMode === 'coplanner' && hasCp) mode = 'coplanner';
      else if (activeMode === 'cocoder' && hasCc) mode = 'cocoder';
      else if (hasCw) mode = 'cowriter';
      else if (hasCp) mode = 'coplanner';
      else if (hasCc) mode = 'cocoder';
      else mode = 'default';
      cwDocIds = cw?.doc_ids;
      cwActiveDocId = cw?.active_doc_id;
      cwFocus = cw?.focus;
      // 分桶权威：先同步铺 coplanner 态（open ids + active），使两 mode 可共存 + 模式切换器可用。
      const cpIds = [
        ...new Set(
          (Array.isArray(cp?.project_ids) ? cp.project_ids : [])
            .map((x) => String(x || '').trim())
            .filter(Boolean),
        ),
      ];
      const cpActiveRaw = String(cp?.active_project_id || '').trim();
      const cpActive = cpActiveRaw && cpIds.includes(cpActiveRaw) ? cpActiveRaw : cpIds[0] || null;
      setCoplannerOpenProjectIds(cpIds);
      setCoplannerActiveProjectId(cpActive);
      // 分桶铺 cocoder 态（roots + files + preview + expanded）：模式切换器可用 + 切回即恢复。
      const ccIds = [
        ...new Set(
          (Array.isArray(cc?.project_ids) ? cc.project_ids : []).map((x) => String(x || '').trim()).filter(Boolean),
        ),
      ];
      setCocoderOpenProjectIds(ccIds);
      const ccActiveRaw = String(cc?.active_project_id || '').trim();
      setCocoderActiveProjectId(ccActiveRaw && ccIds.includes(ccActiveRaw) ? ccActiveRaw : ccIds[0] || null);
      const ccAll = ccIds.length
        ? [...new Set((Array.isArray(cc?.open_files) ? cc.open_files : []).map((x) => String(x || '').trim()).filter(Boolean))]
        : [];
      const ccFiles = ccAll.filter((k) => !isTerminalKey(k));
      const ccTermSplit = splitTerminalKeysAndNames(ccAll.filter(isTerminalKey));
      const ccTerms = ccTermSplit.keys;
      setCocoderOpenFileKeys(ccFiles);
      const ccAf = String(cc?.active_file || '').trim();
      setCocoderActiveFileKey(ccFiles.length ? (ccAf && ccFiles.includes(ccAf) ? ccAf : ccFiles[0]) : null);
      const ccActiveTermRaw = String(cc?.active_term || '').trim();
      const reconciledCc = reconcileTerminalLayoutSync({
        incomingTerms: ccTerms,
        incomingNames: ccTermSplit.names,
        incomingActiveTerm: ccActiveTermRaw,
        currentNames: cocoderTermNamesRef.current,
        pendingReactivates: cocoderTermPendingReactivateRef.current,
      });
      cocoderTermPendingReactivateRef.current = reconciledCc.nextPending;
      for (const meta of reconciledCc.droppedPending) {
        if (meta?.nextTermId) {
          cocoderTermCreatableRef.current.delete(meta.nextTermId);
          delete cocoderTermReactivateRef.current[meta.nextTermId];
          delete cocoderTermCwdRef.current[meta.nextTermId];
          killTerminalClient(meta.nextTermId);
        }
      }
      const resolvedCcTerms = reconciledCc.resolvedTerms;
      const resolvedCcNames = reconciledCc.resolvedNames;
      const ccActiveTerm = reconciledCc.resolvedActiveTerm;
      setCocoderTermKeys(resolvedCcTerms);
      cocoderTermKeysRef.current = resolvedCcTerms;
      setCocoderTermNames(resolvedCcNames);
      cocoderTermNamesRef.current = resolvedCcNames;
      setCocoderActiveTermKey(ccActiveTerm);
      cocoderActiveTermKeyRef.current = ccActiveTerm;
      setCocoderExitedTermKeys((prev) => pruneExitedTermKeys(prev, resolvedCcTerms));
      setCocoderTermGoneInfo((prev) => pruneTermGoneInfo(prev, resolvedCcTerms));
      const ccPvRaw = String(cc?.preview_file || '').trim();
      const ccPv = ccPvRaw && ccFiles.includes(ccPvRaw) ? ccPvRaw : null;
      setCocoderPreviewFileKey(ccPv);
      cocoderPreviewFileKeyRef.current = ccPv;
      const ccExpanded = ccIds.length
        ? [...new Set((Array.isArray(cc?.expanded_keys) ? cc.expanded_keys : []).map((x) => String(x || '')).filter(Boolean))]
        : [];
      setCocoderExpandedKeys(ccExpanded);
      cocoderExpandedKeysRef.current = ccExpanded;
      const ccSm = cc?.safe_mode === true;
      setCocoderSafeMode(ccSm);
      cocoderSafeModeRef.current = ccSm;
    }
    if (mode === 'default') {
      cowriterLayoutApplyGenRef.current += 1;
      if (Number.isFinite(seq)) cowriterLayoutSeqRef.current = seq;
      setChatLayoutMode('default');
      setCowriterOpenDocIds([]);
      setCowriterActiveDocId(null);
      setCowriterFocusAnchor(null);
      setCowriterPendingSubdocTab(null);
      return hydrateDone();
    }

    // coplanner 为分桶快照的可见 mode：coplanner 态已在上面铺好。若快照不含 cowriter 桶则清 cowriter 态并结束；
    // 若含 cowriter 桶（hasCw）则继续走下方 resolve 把文档载入态（供切回 cowriter），但可见 mode 保持 coplanner。
    if (mode === 'coplanner' && !hasCw) {
      cowriterLayoutApplyGenRef.current += 1;
      if (Number.isFinite(seq)) cowriterLayoutSeqRef.current = seq;
      setChatLayoutMode('coplanner');
      setCowriterOpenDocIds([]);
      setCowriterActiveDocId(null);
      setCowriterFocusAnchor(null);
      setCowriterPendingSubdocTab(null);
      return hydrateDone();
    }

    // cocoder 为分桶快照可见 mode：cocoder 态已在上面铺好；无 cowriter 桶则清 cowriter 态并结束。
    if (mode === 'cocoder' && !hasCw) {
      cowriterLayoutApplyGenRef.current += 1;
      if (Number.isFinite(seq)) cowriterLayoutSeqRef.current = seq;
      setChatLayoutMode('cocoder');
      setCowriterOpenDocIds([]);
      setCowriterActiveDocId(null);
      setCowriterFocusAnchor(null);
      setCowriterPendingSubdocTab(null);
      return hydrateDone();
    }

    // 可见 mode：'cowriter' 或 'coplanner'(带 cowriter 桶)。resolve 把 cowriter 文档载入态，
    // chatLayoutMode 落到 targetVisibleMode（coplanner 时文档只入态不显示）。
    const targetVisibleMode = mode;
    const myGen = ++cowriterLayoutApplyGenRef.current;
    const run = async () => {
      const rawIds = Array.isArray(cwDocIds) ? cwDocIds : [];
      const activeRaw = String(cwActiveDocId || '').trim();
      const cid = String(conversationIdRef.current || '').trim();

      // 先用 raw doc_ids 同步铺出文档区骨架：拿到会话 meta 就知道左边要显示 cowriter、几个文档，
      // 立刻把文档区（宽度/tab 数）渲染出来，内容再加载，避免「聊天先居中、文档区后弹」的布局跳动。
      // 下面 resolve 仅在含内嵌 subdoc 时精修锚点/active，常见情况 raw ids 即锚点、结果一致。
      if (hydrate) {
        const provIds = [...new Set(rawIds.map((x) => String(x || '').trim()).filter(Boolean))];
        if (provIds.length) {
          const provActive = activeRaw && provIds.includes(activeRaw) ? activeRaw : provIds[0];
          setChatLayoutMode(targetVisibleMode);
          setCowriterOpenDocIds((prev) =>
            prev.length === provIds.length && prev.every((v, i) => v === provIds[i]) ? prev : provIds,
          );
          setCowriterActiveDocId((prev) => prev || provActive);
        }
      }

      const resolved = await resolveCowriterLayoutFromServerIds(rawIds, activeRaw, {
        getAuthHeaders: () => getAuthHeadersRef.current(),
        conversationId: cid,
        serverBaseUrl: '',
      });

      if (!resolved || !resolved.openDocIds.length) return;
      if (!hydrate && myGen !== cowriterLayoutApplyGenRef.current) return;
      if (!hydrate && Number.isFinite(seq) && seq <= cowriterLayoutSeqRef.current) return;

      if (Number.isFinite(seq)) cowriterLayoutSeqRef.current = seq;

      const { openDocIds, activeDocId, embeddedSubdocId, focusDocId } = resolved;
      setChatLayoutMode(targetVisibleMode);
      setCowriterOpenDocIds(openDocIds);
      setCowriterActiveDocId(activeDocId);
      if (embeddedSubdocId) {
        setCowriterPendingSubdocTab({ anchorId: activeDocId, subdocId: embeddedSubdocId });
        window.dispatchEvent(
          new CustomEvent('flowdocAnchorSubdocsRefresh', { detail: { anchorDocId: activeDocId } }),
        );
      } else {
        setCowriterPendingSubdocTab(null);
      }
      const fo = focusOptionsFromServerFocus(cwFocus);
      const fd = String(focusDocId || activeDocId || '').trim();
      if (fo && fd) {
        cowriterFocusAnchorSeqRef.current += 1;
        setCowriterFocusAnchor({
          requestId: cowriterFocusAnchorSeqRef.current,
          docId: fd,
          ...fo,
        });
      } else {
        setCowriterFocusAnchor(null);
      }
    };

    if (hydrate) return run();
    void run();
    return undefined;
  }, []);

  const pushCowriterLayoutToServer = useCallback(
    async (body) => {
      const cid = String(conversationIdRef.current || '').trim();
      if (!cid || !authenticated) return;
      try {
        await fetch(`${API_BASE}/conversations/${encodeURIComponent(cid)}/cowriter_layout`, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
      } catch (e) {
        console.warn('[cowriter_layout]', e);
      }
    },
    [authenticated, getAuthHeaders],
  );

  /* ═══════════════════ Coplanner（任务规划）逻辑 ═══════════════════ */
  const coplannerOpenProjectIdsRef = useRef([]);
  const coplannerActiveProjectIdRef = useRef(null);
  useEffect(() => {
    coplannerOpenProjectIdsRef.current = coplannerOpenProjectIds;
  }, [coplannerOpenProjectIds]);
  useEffect(() => {
    coplannerActiveProjectIdRef.current = coplannerActiveProjectId;
  }, [coplannerActiveProjectId]);

  /** Coplanner 多项目落库：复用 cowriter_layout 端点（单槽 delta：layout_mode + project_ids +
   *  active_project_id）。服务端按 mode 分桶存储，coplanner 桶与 cowriter 桶互不覆盖。
   *  空列表 = 退回 default（服务端清当前活跃桶 + active_mode 归位到剩余 mode）。落库失败仅告警。 */
  const persistLeftPaneMultiProject = useCallback(
    (mode, projectIds, activeProjectId) => {
      const ids = [
        ...new Set(
          (Array.isArray(projectIds) ? projectIds : [])
            .map((x) => String(x || '').trim())
            .filter(Boolean),
        ),
      ];
      if (ids.length === 0) {
        void pushCowriterLayoutToServer({ layout_mode: 'default' });
        return;
      }
      const rawActive = String(activeProjectId || '').trim();
      const active = rawActive && ids.includes(rawActive) ? rawActive : ids[0];
      void pushCowriterLayoutToServer({
        layout_mode: mode,
        project_ids: ids,
        active_project_id: active,
      });
    },
    [pushCowriterLayoutToServer],
  );

  /** Coplanner 落库当前 active 项目：写会话的 flowtask_project_id（服务端反向索引 + 单项回退恢复用）。
   *  传 null = 解绑。多项目完整列表另由 persistLeftPaneMultiProject 走 cowriter_layout 落库。 */
  const persistActiveCoplannerProject = useCallback(
    (pid) => {
      const next = pid != null && String(pid).trim() ? String(pid).trim() : null;
      const cid = String(conversationIdRef.current || '').trim();
      if (!cid || !authenticated) return;
      fetch(`${API_BASE}/conversations/${encodeURIComponent(cid)}/flowtask_project`, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ flowtask_project_id: next }),
      }).catch((e) => console.warn('[coplanner] persist flowtask_project_id failed', e));
    },
    [authenticated, getAuthHeaders],
  );

  /** 会话绑定的 FlowTask 项目回填：读 getConversation 的 flowtask_project_id，仅当尚未打开任何项目时
   *  才回填（避免覆盖用户手动打开/切换的多项目态）。刷新后完整多项目列表由 cowriter_layout hydrate 覆盖。 */
  const captureConversationBoundProject = useCallback((conv) => {
    const raw = conv?.flowtask_project_id;
    const pid = raw != null && String(raw).trim() ? String(raw).trim() : null;
    if (!pid) return;
    setCoplannerOpenProjectIds((prev) => (prev.length === 0 ? [pid] : prev));
    setCoplannerActiveProjectId((prev) => (prev == null ? pid : prev));
  }, []);

  /** 打开/激活项目：已打开则直接激活，否则加入打开列表并激活；落库多项目列表 + active。
   *  项目 tab 切换也走这里（onSelectProject），故打开/切换共用同一落库路径。 */
  const openCoplannerProject = useCallback(
    (pid) => {
      const next = pid != null && String(pid).trim() ? String(pid).trim() : null;
      if (!next) return;
      setCoplannerOpenProjectIds((prev) => {
        const list = prev.includes(next) ? prev : [...prev, next];
        persistLeftPaneMultiProject('coplanner', list, next);
        return list;
      });
      setCoplannerActiveProjectId(next);
      persistActiveCoplannerProject(next);
    },
    [persistActiveCoplannerProject, persistLeftPaneMultiProject],
  );

  /** 项目侧栏「新建项目」弹窗：创建成功后自动打开新项目 + 广播 flowtask-projects-changed
   *  让侧栏（及其它订阅该事件的项目视图）重拉列表。 */
  const [coplannerCreateProjectOpen, setCoplannerCreateProjectOpen] = useState(false);
  const openCoplannerCreateProject = useCallback(() => setCoplannerCreateProjectOpen(true), []);
  const closeCoplannerCreateProject = useCallback(() => setCoplannerCreateProjectOpen(false), []);
  const handleCoplannerProjectCreated = useCallback(
    (proj) => {
      const pid = proj?.id != null ? String(proj.id) : '';
      if (!pid) return;
      window.dispatchEvent(new Event('flowtask-projects-changed'));
      openCoplannerProject(pid);
    },
    [openCoplannerProject],
  );

  /** 退出 coplanner 模式：回退到有打开项的其它 mode（Web 仅 cowriter），否则 default；清空 coplanner 桶。
   *  落库 {layout_mode:'default'}：服务端清当前活跃(coplanner)桶，active_mode 归位到剩余 mode（cowriter 或 default）。 */
  const exitCoplannerMode = useCallback(() => {
    const fallback = cowriterOpenDocIds.length > 0 ? 'cowriter' : 'default';
    setChatLayoutMode(fallback);
    setCoplannerOpenProjectIds([]);
    setCoplannerActiveProjectId(null);
    void pushCowriterLayoutToServer({ layout_mode: 'default' });
  }, [cowriterOpenDocIds.length, pushCowriterLayoutToServer]);

  /** 关某项目：关最后一个 = 退出 coplanner；关 active = 切到下一个；落库多项目列表 + active。 */
  const closeCoplannerProject = useCallback(
    (pid) => {
      const id = String(pid || '').trim();
      if (!id) return;
      const prev = coplannerOpenProjectIdsRef.current;
      const next = prev.filter((x) => x !== id);
      if (next.length === 0) {
        exitCoplannerMode();
        return;
      }
      setCoplannerOpenProjectIds(next);
      const cur = coplannerActiveProjectIdRef.current;
      const na = cur === id ? next[0] : cur;
      const active = na && next.includes(na) ? na : next[0];
      setCoplannerActiveProjectId(active);
      persistLeftPaneMultiProject('coplanner', next, active);
      if (active !== cur) persistActiveCoplannerProject(active);
    },
    [exitCoplannerMode, persistLeftPaneMultiProject, persistActiveCoplannerProject],
  );

  /** Coplanner pane 右上角 X：只关当前 active 项目（复用 closeCoplannerProject 的出队 + persist）。 */
  const closeCoplannerActiveProject = useCallback(() => {
    const active =
      String(coplannerActiveProjectIdRef.current || '').trim() ||
      (coplannerOpenProjectIdsRef.current[0] ? String(coplannerOpenProjectIdsRef.current[0]) : '');
    if (active) {
      closeCoplannerProject(active);
      return;
    }
    exitCoplannerMode();
  }, [closeCoplannerProject, exitCoplannerMode]);

  /** 左栏模式切换（文档 ↔ 项目）：只切 active_mode（mode_only），不动各 mode 桶内容。 */
  const switchLeftPaneMode = useCallback(
    (next) => {
      const m = String(next || '').trim();
      if (m !== 'cowriter' && m !== 'coplanner' && m !== 'cocoder') return;
      setChatLayoutMode(m);
      void pushCowriterLayoutToServer({ layout_mode: m, mode_only: true });
    },
    [pushCowriterLayoutToServer],
  );

  /** 有打开项的 mode 列表（驱动 SidebarModeSwitcher 只显示可切换目标）。 */
  const activeLeftPaneModes = useMemo(() => {
    const modes = [];
    if (cowriterOpenDocIds.length > 0) modes.push('cowriter');
    if (coplannerOpenProjectIds.length > 0) modes.push('coplanner');
    if (cocoderOpenProjectIds.length > 0) modes.push('cocoder');
    return modes;
  }, [cowriterOpenDocIds.length, coplannerOpenProjectIds.length, cocoderOpenProjectIds.length]);

  /** 输入区「任务规划」选中项目：进 coplanner 模式 + 打开该项目（不插消息 pill）。 */
  const handleOpenCoplannerFromComposer = useCallback(
    (pid) => {
      setChatLayoutMode('coplanner');
      openCoplannerProject(pid);
    },
    [openCoplannerProject],
  );

  /* ═══════════════════ Cocoder（代码工作区，Web W2）逻辑 ═══════════════════ */
  // session：同源 + Bearer（W1 已确认 Web 惯例）。传给 CocoderPane / 文件树 / 查看器 / 设备轮询。
  // server_base_url 用 origin（绝对）而非 ''：终端 WS 走 new WebSocket(`${base}/api/ws/terminal`)，
  // base 为空会被 `if (!base) return` 挡死永不连；origin 经 http→ws 替换成 wss://origin，HTTP 仍同源可用。
  const cocoderSession = useMemo(
    () => ({ server_base_url: window.location.origin, access_token: getAccessToken() }),
    [authenticated],
  );
  const {
    devices: cocoderDevices,
    devicesLoaded: cocoderDevicesLoaded,
    refresh: refreshCocoderDevices,
  } = useCocoderDeviceList({
    session: cocoderSession,
    active: chatLayoutMode === 'cocoder' || cocoderAddOpen || !!cocoderWorkspacePick,
  });

  // 派生（喂 CocoderPane props）：根 / 打开文件 / 激活文件 / 设备标签 / 离线集合（同 Desktop 口径）。
  const cocoderRoots = useMemo(
    () => cocoderOpenProjectIds.filter((id) => id !== 'cocoder' && String(id).includes(':')).map(rootFromId),
    [cocoderOpenProjectIds],
  );
  const cocoderRootsRef = useRef(cocoderRoots);
  cocoderRootsRef.current = cocoderRoots;
  const cocoderActiveFile = useMemo(
    () =>
      cocoderActiveFileKey && !isGitTabKey(cocoderActiveFileKey) && !isLensTabKey(cocoderActiveFileKey) && !performanceTabDevice(cocoderActiveFileKey)
        ? parseRootId(cocoderActiveFileKey)
        : null,
    [cocoderActiveFileKey],
  );
  const cocoderOpenFiles = useMemo(
    () =>
      cocoderOpenFileKeys
        .filter((k) => String(k).includes(':'))
        .map((k) => {
          const performanceDevice = performanceTabDevice(k);
          if (performanceDevice) return { key: k, kind: "performance", deviceId: performanceDevice, path: "", name: "性能监控" };
          if (isGitTabKey(k)) {
            const g = parseGitTabKey(k) || { deviceId: '', path: '' };
            return { key: k, kind: 'git', deviceId: g.deviceId, path: g.path, name: pathBasename(g.path) || g.path || 'Git' };
          }
          if (isLensTabKey(k)) {
            const l = parseLensTabKey(k) || { deviceId: '', path: '' };
            return { key: k, kind: 'lens', deviceId: l.deviceId, path: l.path, name: pathBasename(l.path) || l.path || '磁盘透镜' };
          }
          const { deviceId, path } = parseRootId(k);
          return { key: k, kind: 'file', deviceId, path, name: pathBasename(path) || path };
        }),
    [cocoderOpenFileKeys],
  );
  // 终端面板 tab 数据（供 CocoderPane 底部面板渲染）：{ key, deviceId, termId, name, exited, cwdStatus, lastCwd }。
  const cocoderTerminals = useMemo(
    () =>
      cocoderTermKeys.map((k, i) => {
        const t = parseTerminalKey(k);
        const gone = cocoderTermGoneInfo[k];
        return {
          key: k,
          deviceId: t?.deviceId || '',
          termId: t?.termId || '',
          name: cocoderTermNames[k] || (i > 0 ? `终端 ${i + 1}` : '终端'),
          exited: cocoderExitedTermKeys.includes(k),
          cwdStatus: gone?.cwdStatus || '',
          lastCwd: gone?.lastCwd || '',
        };
      }),
    [cocoderTermKeys, cocoderTermNames, cocoderExitedTermKeys, cocoderTermGoneInfo],
  );
  const cocoderDeviceLabels = useMemo(() => {
    const m = {};
    for (const d of cocoderDevices) m[d.deviceId] = d.name;
    return m;
  }, [cocoderDevices]);
  const cocoderOfflineDeviceIds = useMemo(() => {
    const set = new Set();
    if (!cocoderDevicesLoaded) return set;
    const online = new Map();
    for (const d of cocoderDevices) online.set(d.deviceId, d.online !== false);
    const consider = (deviceId) => {
      if (!deviceId) return;
      if (online.has(deviceId)) { if (!online.get(deviceId)) set.add(deviceId); }
      else set.add(deviceId);
    };
    for (const r of cocoderRoots) consider(r.deviceId);
    for (const f of cocoderOpenFiles) consider(f.deviceId);
    for (const t of cocoderTerminals) consider(t.deviceId);
    return set;
  }, [cocoderDevicesLoaded, cocoderDevices, cocoderRoots, cocoderOpenFiles, cocoderTerminals]);

  // 落库：复用 cowriter_layout 端点写 cocoder 桶（W2 无终端，open_files 只含文件；safe_mode/active_term 略）。
  const persistCocoderLayout = useCallback(
    (projectIds, activeProjectId, fileKeys, activeFileKey) => {
      const ids = [...new Set((Array.isArray(projectIds) ? projectIds : []).map((x) => String(x || '').trim()).filter(Boolean))];
      if (ids.length === 0) { void pushCowriterLayoutToServer({ layout_mode: 'default' }); return; }
      const rawActive = String(activeProjectId || '').trim();
      const active = rawActive && ids.includes(rawActive) ? rawActive : ids[0];
      const files = [...new Set((Array.isArray(fileKeys) ? fileKeys : []).map((x) => String(x || '').trim()).filter(Boolean))];
      const af = String(activeFileKey || '').trim();
      const activeFile = af && files.includes(af) ? af : files[0] || null;
      const pv = String(cocoderPreviewFileKeyRef.current || '').trim();
      // 终端面板 term key 并入 open_files（term: 前缀 + ||name 编码，hydrate 侧拆回）；active_term 落裸 key。
      // 未通过 term_ready 验证的 pending 激活项在序列化时映射回 oldKey，避免未生效的 termId 泄漏到云端 layout。
      const pendingMap = cocoderTermPendingReactivateRef.current;
      const persistedTermKeys = cocoderTermKeysRef.current.map((k) => pendingMap[k]?.oldKey || k);
      const atRaw = String(cocoderActiveTermKeyRef.current || '').trim();
      const atMapped = (atRaw && pendingMap[atRaw]?.oldKey) || atRaw;
      const activeTerm = atMapped && persistedTermKeys.includes(atMapped) ? atMapped : null;
      void pushCowriterLayoutToServer({
        layout_mode: 'cocoder',
        project_ids: ids,
        active_project_id: active,
        open_files: [
          ...files,
          ...cocoderTermKeysRef.current.map((k) => {
            const p = pendingMap[k];
            const persistedKey = p?.oldKey || k;
            const persistedName = cocoderTermNamesRef.current[k] || p?.oldName;
            return terminalKeyWithName(persistedKey, persistedName);
          }),
        ],
        active_file: activeFile,
        active_term: activeTerm,
        preview_file: pv && files.includes(pv) ? pv : null,
        safe_mode: cocoderSafeModeRef.current,
        expanded_keys: [...cocoderExpandedKeysRef.current],
      });
    },
    [pushCowriterLayoutToServer],
  );

  // 切换保护模式（W3）：翻转 + 同步 ref（供 CocoderFileView 保存闭包读新值）+ 落库 cocoder 桶。
  const toggleCocoderSafeMode = useCallback(() => {
    const next = !cocoderSafeModeRef.current;
    cocoderSafeModeRef.current = next;
    setCocoderSafeMode(next);
    persistCocoderLayout(
      cocoderOpenProjectIdsRef.current,
      cocoderActiveProjectIdRef.current,
      cocoderOpenFileKeysRef.current,
      cocoderActiveFileKeyRef.current,
    );
  }, [persistCocoderLayout]);

  const openCocoderFile = useCallback(
    ({ deviceId, path } = {}, { preview = false } = {}) => {
      const dev = String(deviceId || '').trim();
      const p = String(path || '').trim();
      if (!dev || !p) return;
      const key = rootIdFor(dev, p);
      if (!key.includes(':')) return;
      const prev = cocoderOpenFileKeysRef.current;
      const prevPreview = cocoderPreviewFileKeyRef.current;
      let list = prev;
      let nextPreview = prevPreview;
      if (prev.includes(key)) {
        if (!preview && key === prevPreview) nextPreview = null;
      } else if (preview && prevPreview && prev.includes(prevPreview)) {
        list = prev.map((x) => (x === prevPreview ? key : x));
        nextPreview = key;
      } else {
        list = [...prev, key];
        if (preview) nextPreview = key;
      }
      cocoderPreviewFileKeyRef.current = nextPreview;
      setCocoderPreviewFileKey(nextPreview);
      setCocoderOpenFileKeys(list);
      setCocoderActiveFileKey(key);
      persistCocoderLayout(cocoderOpenProjectIdsRef.current, cocoderActiveProjectIdRef.current, list, key);
    },
    [persistCocoderLayout],
  );
  const promoteCocoderPreview = useCallback(
    (key) => {
      const k = String(key || '').trim();
      if (!k || cocoderPreviewFileKeyRef.current !== k) return;
      cocoderPreviewFileKeyRef.current = null;
      setCocoderPreviewFileKey(null);
      persistCocoderLayout(cocoderOpenProjectIdsRef.current, cocoderActiveProjectIdRef.current, cocoderOpenFileKeysRef.current, cocoderActiveFileKeyRef.current);
    },
    [persistCocoderLayout],
  );
  const selectCocoderFile = useCallback(
    (key) => {
      const k = String(key || '').trim();
      if (!k || !cocoderOpenFileKeysRef.current.includes(k)) return;
      setCocoderActiveFileKey(k);
      persistCocoderLayout(cocoderOpenProjectIdsRef.current, cocoderActiveProjectIdRef.current, cocoderOpenFileKeysRef.current, k);
    },
    [persistCocoderLayout],
  );
  const closeCocoderFile = useCallback(
    (key) => {
      const k = String(key || '').trim();
      if (!k) return;
      const prev = cocoderOpenFileKeysRef.current;
      const idx = prev.indexOf(k);
      if (idx < 0) return;
      const list = prev.filter((x) => x !== k);
      let nextActive = cocoderActiveFileKeyRef.current;
      if (nextActive === k) nextActive = list[idx] || list[idx - 1] || list[0] || null;
      if (cocoderPreviewFileKeyRef.current === k) {
        cocoderPreviewFileKeyRef.current = null;
        setCocoderPreviewFileKey(null);
      }
      setCocoderOpenFileKeys(list);
      setCocoderActiveFileKey(nextActive);
      persistCocoderLayout(cocoderOpenProjectIdsRef.current, cocoderActiveProjectIdRef.current, list, nextActive);
    },
    [persistCocoderLayout],
  );
  const closeCocoderFiles = useCallback(
    (keys) => {
      const drop = new Set((Array.isArray(keys) ? keys : []).map((k) => String(k || '').trim()).filter(Boolean));
      if (drop.size === 0) return;
      const prev = cocoderOpenFileKeysRef.current;
      const list = prev.filter((x) => !drop.has(x));
      if (list.length === prev.length) return;
      let nextActive = cocoderActiveFileKeyRef.current;
      if (nextActive && !list.includes(nextActive)) {
        const idx = prev.indexOf(nextActive);
        nextActive = prev.slice(idx + 1).find((x) => !drop.has(x)) || prev.slice(0, Math.max(idx, 0)).reverse().find((x) => !drop.has(x)) || null;
      }
      if (drop.has(cocoderPreviewFileKeyRef.current)) {
        cocoderPreviewFileKeyRef.current = null;
        setCocoderPreviewFileKey(null);
      }
      setCocoderOpenFileKeys(list);
      setCocoderActiveFileKey(nextActive);
      persistCocoderLayout(cocoderOpenProjectIdsRef.current, cocoderActiveProjectIdRef.current, list, nextActive);
    },
    [persistCocoderLayout],
  );

  /* ───────── Git 面板 handlers（W6，照 Desktop）───────── */
  // 文件树根菜单「Git Graph」→ 以一条普通 tab 打开 git-util-ui-core 面板（key=git:{deviceId}:{absPath}）。
  // 同仓库已开则复用切换；否则追加激活。git tab 与文件 tab 同住 cocoderOpenFileKeys、随 open_files 落库。
  const openCocoderGitGraph = useCallback(
    (deviceId, path) => {
      const dev = String(deviceId || '').trim();
      const p = String(path || '').trim();
      if (!dev || !p) return;
      const key = gitTabKeyFor(dev, p);
      const prev = cocoderOpenFileKeysRef.current;
      const list = prev.includes(key) ? prev : [...prev, key];
      setCocoderOpenFileKeys(list);
      setCocoderActiveFileKey(key);
      persistCocoderLayout(cocoderOpenProjectIdsRef.current, cocoderActiveProjectIdRef.current, list, key);
    },
    [persistCocoderLayout],
  );
  // git 视图头部关闭按钮：关的就是当前激活的 git tab（走文件 tab 同款关闭）。
  const closeCocoderGitGraph = useCallback(() => {
    const k = String(cocoderActiveFileKeyRef.current || '').trim();
    if (k && isGitTabKey(k)) closeCocoderFile(k);
  }, [closeCocoderFile]);

  /* ───────── 磁盘透镜 handlers（M1，照 openCocoderGitGraph 同一套；新开 vs 恢复两态对齐
     Desktop ChatConversationPanel.jsx）───────── */
  // 文件树目录菜单「磁盘透镜」→ 以一条普通 tab 打开 treemap 面板。新开（右键的目录此前没有
  // 对应 tab）一律走待确认态 key（lensp:{deviceId}:{absPath}）——CocoderDiskLensView 挂载即
  // 自动弹「选择扫描目标」弹窗，而非直接续扫；用户确认后 confirmCocoderDiskLensTarget 把 tab
  // key 换成已确认态。已开的 tab（待确认或已确认，两种态都要认）直接复用切换、不重新弹窗/
  // 不建重复 tab——这是「关闭 tab 再重开」与「同一 tab 内再次右键同目录」的分野：前者 key
  // 已经随关闭被清出列表，故下面两个 includes 都会落空，走「新开」分支重新弹窗。
  const openCocoderPerformance = useCallback((deviceId) => {
    if (!deviceId) return;
    const key = performanceTabKey(deviceId);
    const previous = cocoderOpenFileKeysRef.current;
    const open = previous.includes(key) ? previous : [...previous, key];
    setCocoderOpenFileKeys(open);
    setCocoderActiveFileKey(key);
    persistCocoderLayout(cocoderOpenProjectIdsRef.current, cocoderActiveProjectIdRef.current, open, key);
  }, [persistCocoderLayout]);

  const openCocoderDiskLens = useCallback(
    (deviceId, path) => {
      const dev = String(deviceId || '').trim();
      const p = String(path || '').trim();
      if (!dev || !p) return;
      const confirmedKey = lensTabKeyFor(dev, p);
      const pendingKey = lensPendingTabKeyFor(dev, p);
      const prev = cocoderOpenFileKeysRef.current;
      const key = prev.includes(confirmedKey) ? confirmedKey : prev.includes(pendingKey) ? pendingKey : pendingKey;
      const list = prev.includes(key) ? prev : [...prev, key];
      setCocoderOpenFileKeys(list);
      setCocoderActiveFileKey(key);
      persistCocoderLayout(cocoderOpenProjectIdsRef.current, cocoderActiveProjectIdRef.current, list, key);
    },
    [persistCocoderLayout],
  );
  const closeCocoderDiskLens = useCallback(() => {
    const k = String(cocoderActiveFileKeyRef.current || '').trim();
    if (k && isLensTabKey(k)) closeCocoderFile(k);
  }, [closeCocoderFile]);
  /** 「选择扫描目标」弹窗确认（首次开 tab 自动弹出 / 顶栏「重新选择根目录」主动重开）：把
   *  oldKey（待确认态或已确认态，都可能）换成 confirmedKey = lens:{dev}:{absPath}——确认的
   *  目标未必等于右键原路径（用户可在弹窗里改），所以不能简单去掉 lensp: 前缀了事，必须整个
   *  重算。换成的 confirmedKey 若与列表里另一条已存在的 tab 撞了（重选到了一个已经开着的
   *  目录），丢弃这条（避免同目标开两条 tab），直接切到已存在那条。落库后下次刷新，这条 tab
   *  会恢复成已确认态、直接续扫，不再弹窗。 */
  const confirmCocoderDiskLensTarget = useCallback(
    (oldKey, deviceId, path) => {
      const ok = String(oldKey || '').trim();
      const dev = String(deviceId || '').trim();
      const p = String(path || '').trim();
      if (!ok || !dev || !p) return;
      const prev = cocoderOpenFileKeysRef.current;
      if (!prev.includes(ok)) return; // 确认送达前这条 tab 已被关闭（竞态）：忽略
      const confirmedKey = lensTabKeyFor(dev, p);
      const collides = confirmedKey !== ok && prev.includes(confirmedKey);
      const list = collides ? prev.filter((k) => k !== ok) : prev.map((k) => (k === ok ? confirmedKey : k));
      setCocoderOpenFileKeys(list);
      setCocoderActiveFileKey(confirmedKey);
      persistCocoderLayout(cocoderOpenProjectIdsRef.current, cocoderActiveProjectIdRef.current, list, confirmedKey);
    },
    [persistCocoderLayout],
  );

  /* ───────── 终端面板 handlers（W5，照 Desktop）───────── */
  const forgetCocoderTerminalCreatable = useCallback((termId) => {
    const t = String(termId || '').trim();
    if (!t) return;
    cocoderTermCreatableRef.current.delete(t);
    delete cocoderTermReactivateRef.current[t];
    const establishedKeys = cocoderTermKeysRef.current.filter((k) => parseTerminalKey(k)?.termId === t);
    if (establishedKeys.length) {
      const estSet = new Set(establishedKeys);
      setCocoderExitedTermKeys((prev) => {
        const next = prev.filter((x) => !estSet.has(x));
        return next.length === prev.length ? prev : next;
      });
      setCocoderTermGoneInfo((prev) => {
        let changed = false;
        const next = { ...prev };
        for (const ek of establishedKeys) {
          if (ek in next) {
            delete next[ek];
            changed = true;
          }
        }
        return changed ? next : prev;
      });
    }
    const pendingEntries = Object.entries(cocoderTermPendingReactivateRef.current);
    for (const [pendingKey, meta] of pendingEntries) {
      if (meta?.nextTermId !== t) continue;
      delete cocoderTermPendingReactivateRef.current[pendingKey];
      if (cocoderTermKeysRef.current.includes(pendingKey)) {
        persistCocoderLayout(
          cocoderOpenProjectIdsRef.current,
          cocoderActiveProjectIdRef.current,
          cocoderOpenFileKeysRef.current,
          cocoderActiveFileKeyRef.current,
        );
      } else {
        killTerminalClient(t);
      }
    }
  }, [persistCocoderLayout]);
  const markCocoderTerminalExited = useCallback((key, info = null) => {
    const k = String(key || '').trim();
    // 忽略陈旧/已关闭/已被替换的终端事件，避免污染新 terminal 或残留已结束键。
    if (!k || !cocoderTermKeysRef.current.includes(k)) return;
    delete cocoderTermPendingReactivateRef.current[k];
    setCocoderExitedTermKeys((prev) => (prev.includes(k) ? prev : [...prev, k]));
    if (info && typeof info === 'object') {
      setCocoderTermGoneInfo((prev) => ({
        ...prev,
        [k]: {
          cwdStatus: String(info.cwdStatus || ''),
          lastCwd: String(info.lastCwd || ''),
          reason: String(info.reason || ''),
        },
      }));
    }
  }, []);
  const handleCocoderTerminalCwdRequired = useCallback((key, info = null) => {
    const k = String(key || '').trim();
    if (!k) return null;
    const tid = parseTerminalKey(k)?.termId;
    if (tid) {
      cocoderTermCreatableRef.current.delete(tid);
      delete cocoderTermReactivateRef.current[tid];
      delete cocoderTermCwdRef.current[tid];
    }
    const pending = cocoderTermPendingReactivateRef.current[k];
    if (pending) {
      delete cocoderTermPendingReactivateRef.current[k];
      const oldKey = pending.oldKey;
      const curKeys = cocoderTermKeysRef.current;
      const nextKeys = curKeys.includes(k)
        ? curKeys.map((x) => (x === k ? oldKey : x))
        : curKeys;
      const { [k]: currentName, ...restNames } = cocoderTermNamesRef.current;
      const restoredName = currentName || pending.oldName || '';
      const nextNames = { ...restNames };
      if (restoredName) nextNames[oldKey] = restoredName;
      cocoderTermKeysRef.current = nextKeys;
      setCocoderTermKeys(nextKeys);
      cocoderTermNamesRef.current = nextNames;
      setCocoderTermNames(nextNames);
      if (cocoderActiveTermKeyRef.current === k) {
        cocoderActiveTermKeyRef.current = oldKey;
        setCocoderActiveTermKey(oldKey);
      }
      setCocoderExitedTermKeys((prev) => {
        const cleaned = prev.filter((x) => x !== k);
        return cleaned.includes(oldKey) ? cleaned : [...cleaned, oldKey];
      });
      setCocoderTermGoneInfo((prev) => {
        const next = { ...prev };
        delete next[k];
        next[oldKey] = {
          cwdStatus: String(info?.cwdStatus || 'missing'),
          lastCwd: String(info?.lastCwd || ''),
          reason: 'cwd_required',
        };
        return next;
      });
      const oldParsed = parseTerminalKey(oldKey);
      return {
        key: oldKey,
        deviceId: oldParsed?.deviceId || '',
        termId: pending.oldTermId || oldParsed?.termId || '',
        name: restoredName || '终端',
      };
    }
    setCocoderExitedTermKeys((prev) => (prev.includes(k) ? prev : [...prev, k]));
    setCocoderTermGoneInfo((prev) => ({
      ...prev,
      [k]: {
        cwdStatus: String(info?.cwdStatus || 'missing'),
        lastCwd: String(info?.lastCwd || ''),
        reason: 'cwd_required',
      },
    }));
    return null;
  }, []);
  const handleCocoderTerminalAlreadyReactivated = useCallback((key, info = null) => {
    const k = String(key || '').trim();
    const activeTermId = String(info?.activeTermId || '').trim();
    if (!k) return;
    const parsed = parseTerminalKey(k);
    const tid = parsed?.termId;
    if (tid) {
      cocoderTermCreatableRef.current.delete(tid);
      delete cocoderTermReactivateRef.current[tid];
      delete cocoderTermCwdRef.current[tid];
    }
    const pending = cocoderTermPendingReactivateRef.current[k];
    delete cocoderTermPendingReactivateRef.current[k];
    if (!parsed?.deviceId || !activeTermId) return;
    const winnerKey = terminalKeyFor(parsed.deviceId, activeTermId);
    const curKeys = cocoderTermKeysRef.current;
    let nextKeys;
    if (curKeys.includes(winnerKey)) {
      nextKeys = curKeys.filter((x) => x !== k);
    } else if (curKeys.includes(k)) {
      nextKeys = curKeys.map((x) => (x === k ? winnerKey : x));
    } else {
      return;
    }
    const { [k]: currentName, ...restNames } = cocoderTermNamesRef.current;
    const nextNames = { ...restNames };
    const preservedName = nextNames[winnerKey] || currentName || pending?.oldName || '';
    if (preservedName) nextNames[winnerKey] = preservedName;
    cocoderTermKeysRef.current = nextKeys;
    setCocoderTermKeys(nextKeys);
    cocoderTermNamesRef.current = nextNames;
    setCocoderTermNames(nextNames);
    setCocoderExitedTermKeys((prev) => prev.filter((x) => x !== k && x !== winnerKey && x !== pending?.oldKey));
    setCocoderTermGoneInfo((prev) => {
      if (!(k in prev) && !(winnerKey in prev) && !(pending?.oldKey && pending.oldKey in prev)) return prev;
      const next = { ...prev };
      delete next[k];
      delete next[winnerKey];
      if (pending?.oldKey) delete next[pending.oldKey];
      return next;
    });
    if (cocoderActiveTermKeyRef.current === k) {
      cocoderActiveTermKeyRef.current = winnerKey;
      setCocoderActiveTermKey(winnerKey);
    }
  }, []);
  // 新开终端：deviceId 缺省时回退（激活终端设备→激活文件设备→首个 root 设备）；亲手新建发创建通行证。
  const openCocoderTerminal = useCallback(
    (deviceId, cwd) => {
      let dev = String(deviceId || '');
      if (!dev) {
        const activeTerm = String(cocoderActiveTermKeyRef.current || '').trim();
        if (activeTerm) dev = parseTerminalKey(activeTerm)?.deviceId || '';
      }
      if (!dev) {
        const activeKey = String(cocoderActiveFileKeyRef.current || '').trim();
        if (activeKey)
          dev =
            performanceTabDevice(activeKey) || (isGitTabKey(activeKey)
              ? parseGitTabKey(activeKey)?.deviceId
              : isLensTabKey(activeKey)
                ? parseLensTabKey(activeKey)?.deviceId
                : parseRootId(activeKey).deviceId) || '';
      }
      if (!dev) {
        const firstRoot = (cocoderOpenProjectIdsRef.current || []).find(
          (id) => id !== 'cocoder' && String(id).includes(':'),
        );
        if (firstRoot) dev = parseRootId(firstRoot).deviceId;
      }
      if (!dev) return;
      const termId = newTerminalId();
      const initialCwd = String(cwd || '').trim();
      if (initialCwd) cocoderTermCwdRef.current[termId] = initialCwd;
      cocoderTermCreatableRef.current.add(termId);
      const key = terminalKeyFor(dev, termId);
      let maxN = 0;
      cocoderTermKeysRef.current.forEach((k2, i) => {
        const nm = cocoderTermNamesRef.current[k2] || (i > 0 ? `终端 ${i + 1}` : '终端');
        const m = /^终端(?:\s*(\d+))?$/.exec(nm);
        if (m) maxN = Math.max(maxN, m[1] ? parseInt(m[1], 10) : 1);
      });
      const nextNames = { ...cocoderTermNamesRef.current, [key]: `终端 ${maxN + 1}` };
      const list = [...cocoderTermKeysRef.current, key];
      cocoderTermKeysRef.current = list;
      setCocoderTermKeys(list);
      cocoderTermNamesRef.current = nextNames;
      setCocoderTermNames(nextNames);
      cocoderActiveTermKeyRef.current = key;
      setCocoderActiveTermKey(key);
      persistCocoderLayout(
        cocoderOpenProjectIdsRef.current,
        cocoderActiveProjectIdRef.current,
        cocoderOpenFileKeysRef.current,
        cocoderActiveFileKeyRef.current,
      );
    },
    [persistCocoderLayout],
  );
  const selectCocoderTerminal = useCallback(
    (key) => {
      const k = String(key || '').trim();
      if (!k || !cocoderTermKeysRef.current.includes(k)) return;
      if (cocoderActiveTermKeyRef.current === k) return;
      cocoderActiveTermKeyRef.current = k;
      setCocoderActiveTermKey(k);
      persistCocoderLayout(
        cocoderOpenProjectIdsRef.current,
        cocoderActiveProjectIdRef.current,
        cocoderOpenFileKeysRef.current,
        cocoderActiveFileKeyRef.current,
      );
    },
    [persistCocoderLayout],
  );
  const renameCocoderTerminal = useCallback(
    (key, rawName) => {
      const k = String(key || '').trim();
      if (!k || !cocoderTermKeysRef.current.includes(k)) return;
      const name = String(rawName || '').trim().slice(0, 64);
      if (!name || cocoderTermNamesRef.current[k] === name) return;
      const nextNames = { ...cocoderTermNamesRef.current, [k]: name };
      cocoderTermNamesRef.current = nextNames;
      setCocoderTermNames(nextNames);
      persistCocoderLayout(
        cocoderOpenProjectIdsRef.current,
        cocoderActiveProjectIdRef.current,
        cocoderOpenFileKeysRef.current,
        cocoderActiveFileKeyRef.current,
      );
    },
    [persistCocoderLayout],
  );
  // 关终端 tab = 明确销毁 shell（先 term_kill 再摘 tab）；关激活项 → 切相邻。
  const closeCocoderTerminal = useCallback(
    (key) => {
      const k = String(key || '').trim();
      const prev = cocoderTermKeysRef.current;
      const idx = prev.indexOf(k);
      if (idx < 0) return;
      killTerminalClient(parseTerminalKey(k)?.termId);
      delete cocoderTermPendingReactivateRef.current[k];
      const list = prev.filter((x) => x !== k);
      cocoderTermKeysRef.current = list;
      setCocoderTermKeys(list);
      setCocoderExitedTermKeys((s) => s.filter((x) => x !== k));
      setCocoderTermGoneInfo((prevInfo) => {
        if (!(k in prevInfo)) return prevInfo;
        const next = { ...prevInfo };
        delete next[k];
        return next;
      });
      if (k in cocoderTermNamesRef.current) {
        const { [k]: _dropped, ...restNames } = cocoderTermNamesRef.current;
        cocoderTermNamesRef.current = restNames;
        setCocoderTermNames(restNames);
      }
      if (cocoderActiveTermKeyRef.current === k) {
        const na = list[idx] || list[idx - 1] || list[0] || null;
        cocoderActiveTermKeyRef.current = na;
        setCocoderActiveTermKey(na);
      }
      persistCocoderLayout(
        cocoderOpenProjectIdsRef.current,
        cocoderActiveProjectIdRef.current,
        cocoderOpenFileKeysRef.current,
        cocoderActiveFileKeyRef.current,
      );
    },
    [persistCocoderLayout],
  );
  // 「已结束，重新激活」：原位换新 termId，保留位置/名字/设备，携带 reopenFrom/requireCwd 或显式选定目录。
  const restartCocoderTerminal = useCallback(
    (key, opts = {}) => {
      const k = String(key || '').trim();
      const parsed = parseTerminalKey(k);
      const prev = cocoderTermKeysRef.current;
      const idx = prev.indexOf(k);
      if (!parsed?.deviceId || idx < 0) return;
      if (cocoderTermPendingReactivateRef.current[k]) return;
      const nextTermId = newTerminalId();
      const nextKey = terminalKeyFor(parsed.deviceId, nextTermId);
      const chosenCwd = String(opts?.cwd || '').trim();
      if (chosenCwd) cocoderTermCwdRef.current[nextTermId] = chosenCwd;
      else delete cocoderTermCwdRef.current[nextTermId];
      cocoderTermReactivateRef.current[nextTermId] = {
        reopenFrom: String(opts?.reopenFrom || parsed.termId || '').trim(),
        requireCwd: opts?.requireCwd !== false,
      };
      cocoderTermCreatableRef.current.add(nextTermId);
      const list = prev.map((x) => (x === k ? nextKey : x));
      const { [k]: oldName, ...restNames } = cocoderTermNamesRef.current;
      const nextNames = { ...restNames };
      if (oldName) nextNames[nextKey] = oldName;
      cocoderTermPendingReactivateRef.current[nextKey] = {
        oldKey: k,
        oldTermId: parsed.termId,
        oldName: oldName || '',
        nextTermId,
      };
      cocoderTermKeysRef.current = list;
      setCocoderTermKeys(list);
      cocoderTermNamesRef.current = nextNames;
      setCocoderTermNames(nextNames);
      setCocoderExitedTermKeys((s) => s.filter((x) => x !== k));
      setCocoderTermGoneInfo((prevInfo) => {
        if (!(k in prevInfo)) return prevInfo;
        const next = { ...prevInfo };
        delete next[k];
        return next;
      });
      if (cocoderActiveTermKeyRef.current === k || !cocoderActiveTermKeyRef.current) {
        cocoderActiveTermKeyRef.current = nextKey;
        setCocoderActiveTermKey(nextKey);
      }
      // 先等待执行端 term_ready 验证目录与启动成功，再在 forgetCocoderTerminalCreatable 中持久化云端 layout。
    },
    [],
  );

  const handleCocoderExpandedChange = useCallback(
    (keys) => {
      const list = Array.from(new Set((Array.isArray(keys) ? keys : []).filter((k) => typeof k === 'string' && k)));
      const prevSet = new Set(cocoderExpandedKeysRef.current);
      if (prevSet.size === list.length && list.every((k) => prevSet.has(k))) return;
      cocoderExpandedKeysRef.current = list;
      setCocoderExpandedKeys(list);
      persistCocoderLayout(cocoderOpenProjectIdsRef.current, cocoderActiveProjectIdRef.current, cocoderOpenFileKeysRef.current, cocoderActiveFileKeyRef.current);
    },
    [persistCocoderLayout],
  );
  const registerCocoderWorkspaceRoot = useCallback((deviceId, wsRoot) => {
    const d = String(deviceId || '').trim();
    const w = String(wsRoot || '').trim();
    if (!d || !w) return;
    setCocoderDeviceWorkspaceRoots((m) => (m[d] === w ? m : { ...m, [d]: w }));
  }, []);
  const closeCocoderMode = useCallback(() => {
    const fallback = cowriterOpenDocIds.length > 0
      ? 'cowriter'
      : coplannerOpenProjectIdsRef.current.length > 0
        ? 'coplanner'
        : 'default';
    setChatLayoutMode(fallback);
    setCocoderOpenProjectIds([]);
    setCocoderActiveProjectId(null);
    setCocoderOpenFileKeys([]);
    setCocoderActiveFileKey(null);
    setCocoderPreviewFileKey(null);
    cocoderPreviewFileKeyRef.current = null;
    setCocoderExpandedKeys([]);
    cocoderExpandedKeysRef.current = [];
    // 终端面板一并清空（不 kill：与关窗同语义，只 detach，shell 由执行端 TTL 兜底）。
    setCocoderTermKeys([]);
    cocoderTermKeysRef.current = [];
    setCocoderTermNames({});
    cocoderTermNamesRef.current = {};
    setCocoderActiveTermKey(null);
    cocoderActiveTermKeyRef.current = null;
    setCocoderExitedTermKeys([]);
    setCocoderTermGoneInfo({});
    cocoderTermReactivateRef.current = {};
    cocoderTermPendingReactivateRef.current = {};
    setCocoderAddOpen(false);
    // layout_mode=cocoder 不带 project_ids → 服务端 pop cocoder 桶（不用 default，避免误清别的 mode）。
    void pushCowriterLayoutToServer({ layout_mode: 'cocoder' });
  }, [cowriterOpenDocIds.length, pushCowriterLayoutToServer]);
  const addCocoderRoot = useCallback(
    (deviceId, path, workspaceRoot) => {
      const id = rootIdFor(deviceId, path);
      if (!deviceId || !path || !id.includes(':')) return;
      const wr = String(workspaceRoot || '').trim();
      if (wr) setCocoderDeviceWorkspaceRoots((m) => (m[deviceId] === wr ? m : { ...m, [deviceId]: wr }));
      setCocoderOpenProjectIds((prev) => {
        const list = prev.includes(id) ? prev : [...prev, id];
        persistCocoderLayout(list, id, cocoderOpenFileKeysRef.current, cocoderActiveFileKeyRef.current);
        return list;
      });
      setCocoderActiveProjectId(id);
      setCocoderAddOpen(false);
    },
    [persistCocoderLayout],
  );
  const removeCocoderRoot = useCallback(
    (id) => {
      const remaining = cocoderOpenProjectIdsRef.current.filter((x) => x !== id && x !== 'cocoder' && String(x).includes(':'));
      if (remaining.length === 0) { closeCocoderMode(); return; }
      const { deviceId: rmDev, path: rmPath } = parseRootId(id);
      const underRemoved = (fileKey) => {
        if (performanceTabDevice(fileKey)) return false;
        const parsed = isGitTabKey(fileKey)
          ? parseGitTabKey(fileKey)
          : isLensTabKey(fileKey)
            ? parseLensTabKey(fileKey)
            : parseRootId(fileKey);
        if (!parsed) return false;
        return parsed.deviceId === rmDev && String(parsed.path).startsWith(rmPath);
      };
      const prunedFiles = cocoderOpenFileKeysRef.current.filter((k) => !underRemoved(k));
      const prevActive = cocoderActiveFileKeyRef.current;
      const nextActiveFile = prevActive && prunedFiles.includes(prevActive) ? prevActive : prunedFiles[0] || null;
      const prevPreview = cocoderPreviewFileKeyRef.current;
      if (prevPreview && !prunedFiles.includes(prevPreview)) {
        cocoderPreviewFileKeyRef.current = null;
        setCocoderPreviewFileKey(null);
      }
      const prunedExpanded = cocoderExpandedKeysRef.current.filter((k) => {
        const nb = k.indexOf('\u0000');
        if (nb < 0) return true;
        return !(k.slice(0, nb) === rmDev && String(k.slice(nb + 1)).startsWith(rmPath));
      });
      cocoderExpandedKeysRef.current = prunedExpanded;
      setCocoderExpandedKeys(prunedExpanded);
      setCocoderOpenProjectIds((prev) => {
        const list = prev.filter((x) => x !== id);
        persistCocoderLayout(list, list[list.length - 1] || null, prunedFiles, nextActiveFile);
        return list;
      });
      setCocoderOpenFileKeys(prunedFiles);
      setCocoderActiveFileKey(nextActiveFile);
    },
    [closeCocoderMode, persistCocoderLayout],
  );
  // Composer 加号 → 代码：进 cocoder 模式 + 立即弹「添加根目录」（唯一入口，同 Desktop handleOpenCocoderFromComposer）。
  const handleOpenCocoderFromComposer = useCallback(() => {
    setChatLayoutMode('cocoder');
    setCocoderAddOpen(true);
  }, []);

  /* 聚焦结果 toast 计时器卸载清理 */
  useEffect(
    () => () => {
      if (coplannerFocusToastTimerRef.current) clearTimeout(coplannerFocusToastTimerRef.current);
    },
    [],
  );

  /** FlowChart 回报聚焦结果：失败（任务已删/被过滤）→ coplanner 区底部飘 toast；并 resolve 登记的 promise。 */
  const handleCoplannerFocusResult = useCallback((taskId, success) => {
    const key = taskId != null ? String(taskId).trim() : '';
    if (!success) {
      const shortId = key.length > 8 ? key.slice(0, 8) : key;
      setCoplannerFocusToast(`任务 ${shortId} 不存在或已被删除，无法聚焦`);
      if (coplannerFocusToastTimerRef.current) clearTimeout(coplannerFocusToastTimerRef.current);
      coplannerFocusToastTimerRef.current = setTimeout(() => setCoplannerFocusToast(null), 2000);
    }
    const entry = coplannerFocusResolversRef.current.get(key);
    if (!entry) return;
    clearTimeout(entry.timer);
    coplannerFocusResolversRef.current.delete(key);
    entry.resolve(!!success);
  }, []);

  /** 任务工具卡（create/update/delete）标题点击：进 coplanner + 打开对应项目 + 下发聚焦请求。
   *  返回 Promise（命中→true / 放弃→false），供卡片 fire-and-forget；失败提示由本组件飘 toast。 */
  const onFocusCoplannerTask = useCallback(
    (taskId, projectId) => {
      const tid = taskId != null ? String(taskId).trim() : '';
      if (!tid) return Promise.resolve(true);
      const pid = projectId != null ? String(projectId).trim() : '';
      setChatLayoutMode('coplanner');
      if (pid) openCoplannerProject(pid);
      coplannerFocusTaskSeqRef.current += 1;
      setCoplannerFocusTask({
        requestId: coplannerFocusTaskSeqRef.current,
        taskId: tid,
        projectId: pid || null,
      });
      return new Promise((resolve) => {
        const map = coplannerFocusResolversRef.current;
        const prev = map.get(tid);
        if (prev) {
          clearTimeout(prev.timer);
          prev.resolve(true);
        }
        const timer = setTimeout(() => {
          if (map.get(tid)?.resolve === resolve) map.delete(tid);
          resolve(true);
        }, 12000);
        map.set(tid, { resolve, timer });
      });
    },
    [openCoplannerProject],
  );

  // ── Coplanner 任务卡「完成即自动聚焦」——对话级读/未读消费模型 ──
  // 取对话里「顺序最新」的一条跳转需求：对话正文(messages 各 assistant 消息的 blocks) + 实时流式尾块
  // (currentAssistantBlocks，恒在最新末尾)。committed 段只随 messages 变化重算、live 段只随流式块变化重算，
  // 避免每个流式 token 全量扫历史。按 conversation 持久化已消费水位(tool_call_id)：仅当最新需求的
  // tool_call_id 与水位不同才聚焦并推进水位——即实时新完成一条、或打开含未消费历史时触发；重开已消费完的
  // 对话不跳。effect 由数据驱动，手动点标题不会让它重跑，故不会在手动聚焦后又被自动跳转打扰。
  const committedLatestTaskJump = useMemo(() => {
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      const m = messages[i];
      if (m && Array.isArray(m.blocks)) {
        const req = latestTaskJump(m.blocks);
        if (req) return req;
      }
    }
    return null;
  }, [messages]);
  const liveLatestTaskJump = useMemo(
    () => latestTaskJump(currentAssistantBlocks),
    [currentAssistantBlocks],
  );
  useEffect(() => {
    if (!conversationId) return;
    // 流式尾块恒新于正文，故优先取实时段的最新需求。
    const latest = liveLatestTaskJump || committedLatestTaskJump;
    if (!latest || !latest.toolCallId) return;
    if (latest.toolCallId === readCoplannerFocusWatermark(conversationId)) return;
    writeCoplannerFocusWatermark(conversationId, latest.toolCallId);
    onFocusCoplannerTask(latest.taskId, latest.projectId);
  }, [conversationId, liveLatestTaskJump, committedLatestTaskJump, onFocusCoplannerTask]);

  /** Coplanner 任务节点「引用给 AI」：
   *  mode='task'    → flowtask_task 引用（pointer 模式，content_md 空；后端投影成"用 show_task_tree_in_project
   *                   定位该任务"提示，agent 按需自取实时状态）。
   *  mode='subtree' → flowtask_subtree 引用（excerpt 模式；插入时先拉「该任务 + 全部后代」文本子树内嵌 content_md，
   *                   让 agent 发送时即拿到完整前置依赖链，无需逐个 fetch）。 */
  const insertFlowtaskTaskRef = useCallback(
    async ({ taskId, projectId, title, mode = 'task' } = {}) => {
      const tid = String(taskId || '').trim();
      const pid = String(projectId || '').trim();
      if (!tid || !pid) return;
      const name = String(title || '').trim() || '任务';
      const subtree = mode === 'subtree';
      const preview = {
        key: `${subtree ? 'flowtask_subtree' : 'flowtask_task'}:${pid}:${tid}`,
        kind: subtree ? 'flowtask_subtree' : 'flowtask_task',
        title: subtree ? `${name} +子树` : name,
        mention_text: `@${truncateMentionTitle(name)}${subtree ? ' +子树' : ''}`,
        content_md: '', source: { task_id: tid, project_id: pid },
      };
      const editBridge = editComposerBridgeRef.current;
      const begin = editBridge?.beginRef || beginComposerRef;
      const ticket = begin(preview);
      if (!ticket) return;
      if (!subtree) { ticket.resolve(preview); return; }
      try {
        const res = await fetch(`${API_BASE}/flowtask/task_subtree?project_id=${encodeURIComponent(pid)}&task_id=${encodeURIComponent(tid)}`, { headers: getAuthHeaders() });
        if (!res.ok) throw new Error('无法读取任务子树');
        const data = await res.json();
        if (typeof data?.tree !== 'string' || !data.tree.trim()) throw new Error('任务子树为空');
        ticket.resolve({ ...preview, content_md: data.tree, char_count: data.tree.length,
          source: { ...preview.source, task_count: data.task_count || 0 } });
      } catch (error) { ticket.reject(error); }
    },
    [beginComposerRef, getAuthHeaders],
  );

  /** active 项目落在打开列表外（如关掉当前 active）时纠正到首个。 */
  useEffect(() => {
    if (chatLayoutMode !== 'coplanner' || coplannerOpenProjectIds.length === 0) return;
    if (coplannerActiveProjectId && coplannerOpenProjectIds.includes(coplannerActiveProjectId)) return;
    setCoplannerActiveProjectId(coplannerOpenProjectIds[0]);
  }, [chatLayoutMode, coplannerOpenProjectIds, coplannerActiveProjectId]);

  useEffect(() => {
    const cid = String(conversationId || '').trim();
    if (!cid) {
      cowriterLayoutSeqRef.current = 0;
      setChatLayoutMode('default');
      setCowriterOpenDocIds([]);
      setCowriterActiveDocId(null);
      setCocoderOpenProjectIds([]);
      setCocoderActiveProjectId(null);
      setCocoderOpenFileKeys([]);
      setCocoderActiveFileKey(null);
      setCocoderTermKeys([]);
      cocoderTermKeysRef.current = [];
      setCocoderTermNames({});
      cocoderTermNamesRef.current = {};
      setCocoderActiveTermKey(null);
      cocoderActiveTermKeyRef.current = null;
      setCocoderExitedTermKeys([]);
      setCocoderTermGoneInfo({});
      cocoderTermReactivateRef.current = {};
      cocoderTermPendingReactivateRef.current = {};
      setCowriterFocusAnchor(null);
      setCowriterPendingSubdocTab(null);
      createDocFromMdSettledRef.current = new Set();
      deleteDocCowriterSettledRef.current = new Set();
      setCowriterDraftMarkdownByDocId({});
      setCowriterDraftTabTitleByDocId({});
      return;
    }
    cowriterLayoutSeqRef.current = 0;
    setChatLayoutMode('default');
    setCowriterOpenDocIds([]);
    setCowriterActiveDocId(null);
    setCocoderOpenProjectIds([]);
    setCocoderActiveProjectId(null);
    setCocoderOpenFileKeys([]);
    setCocoderActiveFileKey(null);
    setCocoderTermKeys([]);
    cocoderTermKeysRef.current = [];
    setCocoderTermNames({});
    cocoderTermNamesRef.current = {};
    setCocoderActiveTermKey(null);
    cocoderActiveTermKeyRef.current = null;
    setCocoderExitedTermKeys([]);
    setCocoderTermGoneInfo({});
    cocoderTermReactivateRef.current = {};
    cocoderTermPendingReactivateRef.current = {};
    setCowriterFocusAnchor(null);
    setCowriterPendingSubdocTab(null);
    createDocFromMdSettledRef.current = new Set();
    deleteDocCowriterSettledRef.current = new Set();
    setCowriterDraftMarkdownByDocId({});
    setCowriterDraftTabTitleByDocId({});
    const norm = normalizeCowriterLayoutFromSaved(readChatLayoutMap()[cid]);
    if (norm) {
      setChatLayoutMode('cowriter');
      setCowriterOpenDocIds(norm.ids);
      setCowriterActiveDocId(norm.active);
    }
  }, [conversationId]);

  useEffect(() => {
    const cid = String(conversationId || '').trim();
    if (!cid) return;
    let latest = null;
    for (let i = currentAssistantBlocks.length - 1; i >= 0; i--) {
      const b = currentAssistantBlocks[i];
      if (b.type !== 'tool' || b.tool_name !== 'doc_create_from_md') continue;
      if (b.status === 'completed') continue;
      const idx = typeof b.index === 'number' ? b.index : 0;
      const pendingId = makeCowriterCreateDraftDocId(cid, idx);
      const { title, initialMd } = extractCreateDocFromMdStreamFields(b.arguments || '');
      latest = { pendingId, title, initialMd };
      break;
    }
    if (!latest) return;
    const label = (latest.title && latest.title.trim()) || '新建文档…';
    setChatLayoutMode('cowriter');
    setCowriterOpenDocIds((prev) => (prev.includes(latest.pendingId) ? prev : [...prev, latest.pendingId]));
    setCowriterActiveDocId(latest.pendingId);
    setCowriterDraftMarkdownByDocId((prev) =>
      prev[latest.pendingId] === latest.initialMd ? prev : { ...prev, [latest.pendingId]: latest.initialMd },
    );
    setCowriterDraftTabTitleByDocId((prev) =>
      prev[latest.pendingId] === label ? prev : { ...prev, [latest.pendingId]: label },
    );
  }, [currentAssistantBlocks, conversationId]);

  useEffect(() => {
    if (
      chatLayoutMode !== 'cowriter' ||
      cowriterOpenDocIds.length === 0 ||
      (cowriterActiveDocId && cowriterOpenDocIds.includes(cowriterActiveDocId))
    ) {
      return;
    }
    setCowriterActiveDocId(cowriterOpenDocIds[0]);
  }, [chatLayoutMode, cowriterOpenDocIds, cowriterActiveDocId]);

  const onCowriterFocusAnchorHandled = useCallback((requestId) => {
    setCowriterFocusAnchor((prev) => (prev && prev.requestId === requestId ? null : prev));
  }, []);

  const onConsumeCowriterPendingSubdocTab = useCallback(() => {
    setCowriterPendingSubdocTab(null);
  }, []);

  const onActivateCowriterFromDoc = useCallback(
    (docId, options = {}) => {
      void (async () => {
        const d0 = String(docId || '').trim();
        if (!d0) return;
        const { anchorDocId, embeddedSubdocId } = await resolveCowriterActivationTarget(d0, {
          getAuthHeaders,
          conversationId,
          serverBaseUrl: '',
        });
        const d = String(anchorDocId || '').trim() || d0;
        setChatLayoutMode('cowriter');
        setCowriterOpenDocIds((prev) => {
          const withoutSubTab = d0 !== d ? prev.filter((x) => String(x) !== d0) : prev;
          const next = withoutSubTab.includes(d) ? withoutSubTab : [...withoutSubTab, d];
          const foc = serverFocusBodyFromOptions(options);
          const serverIds = cowriterLayoutDocIdsForServer(next);
          void pushCowriterLayoutToServer({
            layout_mode: 'cowriter',
            doc_ids: serverIds.length > 0 ? serverIds : [d],
            active_doc_id: d,
            ...(foc ? { focus: foc } : {}),
          });
          return next;
        });
        setCowriterActiveDocId(d);
        if (embeddedSubdocId) {
          setCowriterPendingSubdocTab({ anchorId: d, subdocId: embeddedSubdocId });
        } else {
          setCowriterPendingSubdocTab(null);
        }
        const anchorText =
          options && typeof options.anchorText === 'string' ? options.anchorText.trim() : '';
        const anchorOldString =
          options && typeof options.anchorOldString === 'string' ? options.anchorOldString : '';
        const anchorNewString =
          options && typeof options.anchorNewString === 'string' ? options.anchorNewString : '';
        const affectedBlockIds =
          options && Array.isArray(options.affectedBlockIds)
            ? options.affectedBlockIds.map((x) => String(x || '').trim()).filter(Boolean)
            : [];
        const affectedTopLevelIndices =
          options && Array.isArray(options.affectedTopLevelIndices)
            ? [
                ...new Set(
                  options.affectedTopLevelIndices
                    .map((x) => Math.floor(Number(x)))
                    .filter((n) => Number.isFinite(n) && n >= 0),
                ),
              ].sort((a, b) => a - b)
            : [];
        const hasFocus =
          Boolean(anchorText) ||
          Boolean(anchorOldString.trim()) ||
          Boolean(anchorNewString.trim()) ||
          affectedBlockIds.length > 0 ||
          affectedTopLevelIndices.length > 0;
        if (hasFocus) {
          cowriterFocusAnchorSeqRef.current += 1;
          setCowriterFocusAnchor({
            requestId: cowriterFocusAnchorSeqRef.current,
            docId: d0,
            anchorText,
            anchorOldString,
            anchorNewString,
            ...(affectedBlockIds.length > 0 ? { affectedBlockIds } : {}),
            ...(affectedTopLevelIndices.length > 0 ? { affectedTopLevelIndices } : {}),
          });
        } else {
          setCowriterFocusAnchor(null);
        }
      })();
    },
    [pushCowriterLayoutToServer, getAuthHeaders, conversationId],
  );

  const removeCowriterDoc = useCallback(
    (docId) => {
      const id = String(docId || '').trim();
      if (!id) return;
      setCowriterFocusAnchor((prev) => (prev && prev.docId === id ? null : prev));
      setCowriterOpenDocIds((prev) => {
        const next = prev.filter((x) => x !== id);
        if (next.length === 0) {
          setChatLayoutMode('default');
          setCowriterActiveDocId(null);
          void pushCowriterLayoutToServer({ layout_mode: 'default' });
        } else {
          setCowriterActiveDocId((cur) => {
            const na = cur === id ? next[0] : cur;
            const active = na && next.includes(na) ? na : next[0];
            const serverIds = cowriterLayoutDocIdsForServer(next);
            if (serverIds.length > 0) {
              const activeServer =
                active && !isCowriterCreateDraftDocId(active) && serverIds.includes(active)
                  ? active
                  : serverIds[0];
              void pushCowriterLayoutToServer({
                layout_mode: 'cowriter',
                doc_ids: serverIds,
                active_doc_id: activeServer,
              });
            }
            return active;
          });
        }
        return next;
      });
    },
    [pushCowriterLayoutToServer],
  );

  /** tab 切换当前文档：本地立即切换，同时把 active_doc_id 落库（刷新后回填不丢）。 */
  const onSelectCowriterDocTab = useCallback(
    (docId) => {
      const d = String(docId || '').trim();
      if (!d) return;
      setCowriterActiveDocId(d);
      if (isCowriterCreateDraftDocId(d)) return;
      // 用 setter 读取最新 openDocIds（不改内容），避免闭包拿到过期列表。
      setCowriterOpenDocIds((prev) => {
        const serverIds = cowriterLayoutDocIdsForServer(prev);
        if (serverIds.length > 0 && serverIds.includes(d)) {
          void pushCowriterLayoutToServer({
            layout_mode: 'cowriter',
            doc_ids: serverIds,
            active_doc_id: d,
          });
        }
        return prev;
      });
    },
    [pushCowriterLayoutToServer],
  );

  useEffect(() => {
    const cid = String(conversationId || '').trim();
    if (!cid) return;
    for (const b of currentAssistantBlocks) {
      if (b.type !== 'tool' || b.tool_name !== 'doc_create_from_md' || b.status !== 'completed') continue;
      const idx = typeof b.index === 'number' ? b.index : -1;
      if (idx < 0) continue;
      const pendingId = makeCowriterCreateDraftDocId(cid, idx);
      const r = b.result;
      const baseKey = `${cid}:${idx}`;
      if (r && typeof r === 'object' && r.success && r.doc_id) {
        const settleKey = `${baseKey}:ok`;
        if (createDocFromMdSettledRef.current.has(settleKey)) continue;
        createDocFromMdSettledRef.current.add(settleKey);
        const realId = String(r.doc_id);
        setCowriterDraftMarkdownByDocId((prev) => {
          if (!(pendingId in prev)) return prev;
          const next = { ...prev };
          delete next[pendingId];
          return next;
        });
        setCowriterDraftTabTitleByDocId((prev) => {
          if (!(pendingId in prev)) return prev;
          const next = { ...prev };
          delete next[pendingId];
          return next;
        });
        setCowriterOpenDocIds((prev) => {
          if (prev.includes(pendingId)) return prev.map((id) => (id === pendingId ? realId : id));
          if (prev.includes(realId)) return prev;
          return [...prev, realId];
        });
        setCowriterActiveDocId((cur) => (cur === pendingId ? realId : cur));
      } else if (r && typeof r === 'object' && r.success === false) {
        const settleKey = `${baseKey}:fail`;
        if (createDocFromMdSettledRef.current.has(settleKey)) continue;
        createDocFromMdSettledRef.current.add(settleKey);
        removeCowriterDoc(pendingId);
        setCowriterDraftMarkdownByDocId((prev) => {
          if (!(pendingId in prev)) return prev;
          const next = { ...prev };
          delete next[pendingId];
          return next;
        });
        setCowriterDraftTabTitleByDocId((prev) => {
          if (!(pendingId in prev)) return prev;
          const next = { ...prev };
          delete next[pendingId];
          return next;
        });
      }
    }
  }, [currentAssistantBlocks, conversationId, removeCowriterDoc]);

  useEffect(() => {
    const cid = String(conversationId || '').trim();
    if (!cid) return;
    for (const b of currentAssistantBlocks) {
      if (b.type !== 'tool' || b.tool_name !== 'doc_delete' || b.status !== 'completed') continue;
      const r = b.result;
      if (!r || typeof r !== 'object') continue;
      const deletedRaw = r.deleted;
      if (!Array.isArray(deletedRaw) || deletedRaw.length === 0) continue;
      const idx = typeof b.index === 'number' ? b.index : -1;
      const settleKey =
        idx >= 0 ? `${cid}:${idx}:doc_delete` : `${cid}:doc_delete:${JSON.stringify(deletedRaw)}`;
      if (deleteDocCowriterSettledRef.current.has(settleKey)) continue;
      deleteDocCowriterSettledRef.current.add(settleKey);
      const ids = [...new Set(deletedRaw.map((x) => String(x || '').trim()).filter(Boolean))];
      for (const docId of ids) {
        removeCowriterDoc(docId);
      }
    }
  }, [currentAssistantBlocks, conversationId, removeCowriterDoc]);

  const exitCowriterLayout = useCallback(() => {
    setChatLayoutMode('default');
    setCowriterOpenDocIds([]);
    setCowriterActiveDocId(null);
    setCowriterFocusAnchor(null);
    setCowriterDraftMarkdownByDocId({});
    setCowriterDraftTabTitleByDocId({});
    void pushCowriterLayoutToServer({ layout_mode: 'default' });
  }, [pushCowriterLayoutToServer]);

  const cowriterVisible =
    chatLayoutMode === 'cowriter' && cowriterOpenDocIds.length > 0 && Boolean(authenticated);
  // Coplanner 与 cowriter 互斥可见（chatLayoutMode 二选一），共用同一分栏外壳几何。
  // coplanner 无需已打开项目即可见（无项目时展示项目选择器兜底，对标 Desktop）。
  const coplannerVisible = chatLayoutMode === 'coplanner' && Boolean(authenticated);
  // Cocoder（代码工作区）可见（Web W2）：无根时展示添加根弹窗兜底，对标 Desktop。共用分栏外壳几何。
  const cocoderVisible = chatLayoutMode === 'cocoder' && Boolean(authenticated);
  // 左区（cowriter | coplanner | cocoder）是否可见 + 当前内容类型（coplanner/cocoder 走 flowbase 宽版桶）。
  const leftPaneVisible = cowriterVisible || coplannerVisible || cocoderVisible;
  // 宽度桶 kind：与拖拽侧共用 isFlowbaseWidthKind。cocoder git tab→flowbase 宽、普通文件→document 窄（自适应）。
  const leftPaneDocKind = isFlowbaseWidthKind({ chatLayoutMode, cowriterDocKind, cocoderActiveGitTab, cocoderActiveLensTab })
    ? 'flowbase'
    : chatLayoutMode === 'cocoder'
      ? 'document'
      : cowriterDocKind;

  const cowriterPaneEffectiveWidthPx = useMemo(() => {
    if (!leftPaneVisible) return cowriterPaneWidth;
    const row = chatBodyRowWidthPx;
    // flowbase / coplanner 走宽版桶（独立持久化 + 宽 cap）；cocoder 普通文件走 cocoder 专用窄桶；
    // 其余（cowriter 散文）走文档窄桶。三桶各自独立持久化，互不污染。
    const isFlowbase = leftPaneDocKind === 'flowbase';
    const userW = isFlowbase
      ? cowriterFlowbasePaneWidth
      : chatLayoutMode === 'cocoder'
        ? cocoderPaneWidth
        : cowriterPaneWidth;
    return effectiveCowriterPaneWidthPx(
      userW,
      row,
      cowriterChromeTextPreset,
      leftPaneDocKind,
    );
  }, [leftPaneVisible, cowriterPaneWidth, cowriterFlowbasePaneWidth, cocoderPaneWidth, chatLayoutMode, chatBodyRowWidthPx, cowriterChromeTextPreset, leftPaneDocKind]);

  /** CoWriter 下对话「正文」max-width（px），随 `.chat-body-main` 宽度 clamp */
  const effectiveCowriterChatContentMaxPx = useMemo(() => {
    if (!leftPaneVisible) {
      return clampCowriterChatContentMaxWidthPx(
        cowriterChatContentUserPx,
        0,
        COWRITER_WEB_CHAT_INLINE_PAD_PX,
      );
    }
    return clampCowriterChatContentMaxWidthPx(
      cowriterChatContentUserPx,
      chatBodyMainWidthPx,
      COWRITER_WEB_CHAT_INLINE_PAD_PX,
    );
  }, [leftPaneVisible, cowriterChatContentUserPx, chatBodyMainWidthPx]);

  /** 窄窗下正文已占满列宽时隐藏右侧拖拽条，避免 handle 的 left+gap 溢出触发横向滚动；拖拽中仍显示 */
  const cowriterChatColumnResizeHandleEligible = useMemo(() => {
    if (!leftPaneVisible || chatBodyMainWidthPx <= 0) return false;
    const cap = maxCowriterChatContentWidthForMainPx(
      chatBodyMainWidthPx,
      COWRITER_WEB_CHAT_INLINE_PAD_PX,
    );
    return effectiveCowriterChatContentMaxPx < cap;
  }, [leftPaneVisible, chatBodyMainWidthPx, effectiveCowriterChatContentMaxPx]);

  const showCowriterChatColumnResizeHandle =
    leftPaneVisible &&
    (cowriterChatContentResizing || cowriterChatColumnResizeHandleEligible);

  /** 正文列占用的横向外宽（与 wide-tree / group 居中估算一致）：正文 max-width + 左右 inline pad */
  const cowriterChatMainLayoutOuterPx = useMemo(
    () => cowriterChatMainOuterWidthPx(effectiveCowriterChatContentMaxPx, COWRITER_WEB_CHAT_INLINE_PAD_PX),
    [effectiveCowriterChatContentMaxPx],
  );

  /**
   * 宽模式判定：chat-body 在显示「树 + 文档 pane + 聊天列（正文最大宽）」之后，是否能容纳下。
   * 阈值与 CSS 变量同源：
   *   - 聊天列「正文 + 左右 inline pad」外宽 = cowriterChatMainLayoutOuterPx（默认 ≈ 640+24）
   *   - 文档壳左右 margin 之和 = 20 + 20 = 40
   *   - 外置树宽 = cowriterExternalTreeWidth + 12(margin-right)
   *   - 两侧保留一点安全边距（比如总共 40px）
   *   当 chatBodyRowWidthPx 大于等于 these 总和时，外置树作为 flex item 渲染，三者一起居中。
   */
  const cowriterWideTreeActive = useMemo(() => {
    if (!leftPaneVisible) return false;
    const CHAT_MAIN_MAX_W = cowriterChatMainLayoutOuterPx;
    const DOC_SHELL_MARGIN_H = 40;
    const TREE_OCCUPY_W = cowriterExternalTreeWidth + 12;
    const SAFE_PADDING = 40;

    // 注意：这里用的是 cowriterPaneEffectiveWidthPx（文档当前实际宽度）
    const totalNeeded = TREE_OCCUPY_W + cowriterPaneEffectiveWidthPx + DOC_SHELL_MARGIN_H + CHAT_MAIN_MAX_W + SAFE_PADDING;
    return chatBodyRowWidthPx >= totalNeeded;
  }, [leftPaneVisible, cowriterPaneEffectiveWidthPx, chatBodyRowWidthPx, cowriterExternalTreeWidth, cowriterChatMainLayoutOuterPx]);

  const cowriterGroupPaddingLeft = useMemo(() => {
    if (!leftPaneVisible) return 0;
    const CHAT_MAIN_MAX_W = cowriterChatMainLayoutOuterPx;
    const DOC_SHELL_MARGIN_H = 40;
    const TREE_OCCUPY_W = cowriterWideTreeActive ? cowriterExternalTreeWidth + 12 : 0;
    const groupW = TREE_OCCUPY_W + cowriterPaneEffectiveWidthPx + DOC_SHELL_MARGIN_H + CHAT_MAIN_MAX_W;
    const freeSpace = chatBodyRowWidthPx - groupW;
    if (freeSpace <= 0) return 0;

    const maxDiff = COWRITER_EXTERNAL_TREE_OFFSET_MAX_DIFF_PX;
    if (maxDiff === 0) {
      return freeSpace / 2;
    }
    const threshold = maxDiff * 3;
    if (freeSpace < threshold) {
      // 左右 1:2 分配，左侧占 1/3
      return freeSpace / 3;
    } else {
      // 保持右侧比左侧多出 maxDiff，即 2 * Left = freeSpace - maxDiff
      return (freeSpace - maxDiff) / 2;
    }
  }, [
    leftPaneVisible,
    cowriterWideTreeActive,
    cowriterExternalTreeWidth,
    cowriterPaneEffectiveWidthPx,
    chatBodyRowWidthPx,
    cowriterChatMainLayoutOuterPx,
  ]);

  const getCurrentConversationKConvWire = useCallback(
    () => makeKConvWire(conversationId),
    [makeKConvWire, conversationId],
  );

  const cowriterExternalTreeManager = useMemo(() => {
    if (!cowriterVisible) return null;
    return new DocTreeManager({
      getAuthHeaders,
      getConversationId: () => String(conversationId || '').trim(),
      getKConvWire: getCurrentConversationKConvWire,
      treeScope: 'session',
      baseUrl: '/api/flowdoc/tx',
    });
  }, [cowriterVisible, getAuthHeaders, conversationId, getCurrentConversationKConvWire]);

  /** 跟踪当前活跃 Cowriter 文档的类型（document/paper/flowbase），用于决定 pane 宽度方案 */
  useEffect(() => {
    if (!cowriterActiveDocId || !cowriterExternalTreeManager) {
      setCowriterDocKind('');
      return undefined;
    }
    let cancelled = false;
    // getItem 是异步（回后端/缓存）；早前同步取 .type 恒为 undefined → docKind 恒 ''，
    // flowbase 宽度方案永不生效。这里 await 后再落地。
    (async () => {
      try {
        const item = await cowriterExternalTreeManager.getItem(cowriterActiveDocId);
        if (cancelled) return;
        const t = String(item?.type || '');
        setCowriterDocKind((prev) => (prev === t ? prev : t));
      } catch {
        if (!cancelled) setCowriterDocKind('');
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [cowriterActiveDocId, cowriterExternalTreeManager]);

  /** 输入区「从 FlowDoc 选取」：不依赖 Cowriter 分栏是否打开 */
  const flowdocPickTreeManager = useMemo(
    () =>
      new DocTreeManager({
        getAuthHeaders,
        getConversationId: () => String(conversationId || '').trim(),
        getKConvWire: getCurrentConversationKConvWire,
        treeScope: 'session',
        baseUrl: '/api/flowdoc/tx',
      }),
    [getAuthHeaders, conversationId, getCurrentConversationKConvWire],
  );

  const openDocFromExternalTree = useCallback(
    (docId) => {
      const doc = typeof docId === 'string' ? docId.trim() : '';
      if (!doc) return;
      onActivateCowriterFromDoc(doc);
    },
    [onActivateCowriterFromDoc],
  );

  /**
   * 用户从 FlowDoc 文档树挑了一篇 → 创建一条 flowdoc_full 指针引用。
   * 不在前端拉文档正文：模型若需要读会自己调 doc_read(doc_id)，避免炸上下文。
   */
  const insertFlowDocReferenceInComposer = useCallback((docId, label, docType = '') => {
    const id = typeof docId === 'string' ? docId.trim() : '';
    if (!id) return;
    const name = String(label || '').trim() || id;
    const dt = typeof docType === 'string' ? docType.trim().toLowerCase() : '';
    /* 全文引用：只截短标题，没有行号后缀 */
    const refPayload = {
      key: `flowdoc_full:${id}`,
      kind: 'flowdoc_full',
      title: name,
      content_md: '',
      char_count: 0,
      source: {
        doc_id: id,
        ...(dt ? { doc_type: dt } : {}),
      },
      mention_text: `@${truncateMentionTitle(name)}`,
    };
    const bridge = editComposerBridgeRef.current;
    if (bridge) {
      bridge.insertRef(refPayload);
      requestAnimationFrame(() => bridge.focus());
      return;
    }
    insertRefIntoComposer(refPayload);
    requestAnimationFrame(() => composerRef.current?.focus());
  }, [insertRefIntoComposer]);

  /**
   * Cowriter 选区 → 摘录引用。RichEditor 在工具栏点击"引用到聊天"时调用。
   * key 用 doc_id + 选区前缀哈希以避免同一段重复添加；不同选区可并存。
   */
  const handlePickSelectionAsChatRef = useCallback(
    ({ docId, title, selectionMd, lineStart, lineEnd, docType, hostDocId, hostDocType, hostTitle }) => {
      const id = typeof docId === 'string' ? docId.trim() : '';
      const md = typeof selectionMd === 'string' ? selectionMd : '';
      if (!id || !md.trim()) return;
      const titleStr = String(title || id);
      const titleShort = truncateMentionTitle(titleStr);
      const lineSuffix = formatMentionLineRange(lineStart, lineEnd);
      const dt = typeof docType === 'string' ? docType.trim().toLowerCase() : '';
      const hostId = typeof hostDocId === 'string' ? hostDocId.trim() : '';
      const hostDt = typeof hostDocType === 'string' ? hostDocType.trim().toLowerCase() : '';
      const hostTitleStr = typeof hostTitle === 'string' ? hostTitle.trim() : '';
      /*
       * 同一篇文档的多段引用 mention 必须在「显示与文本去重」上都唯一。
       * - 优先方案：mention = "@{titleShort} (12-34)"，跟 Cursor 风格一致
       * - 兜底方案（行号缺失）：mention = "@{titleShort}·摘录"。同段会被 key 去重，多段则相同显示但 backend 仍能区分。
       *   再加一个序号「·#N」最稳，但在大多数实操场景下行号都能拿到，就不再为该兜底加序号。
       */
      const mention = lineSuffix
        ? `@${titleShort} ${lineSuffix}`
        : `@${titleShort}·摘录`;
      // 稳定 key：doc_id + (host_doc_id?) + 行范围 + 选区头 24 字符 + 长度。
      // 加 host 段以避免同一 subdoc 被嵌进不同 paper 时键碰撞（场景少见但廉价）。
      const head = md.slice(0, 24).replace(/\s+/g, ' ');
      const lineKey = lineSuffix ? lineSuffix.slice(1, -1) : 'noLine';
      const hostKey = hostId ? `@${hostId}` : '';
      const key = `flowdoc_selection:${id}${hostKey}:${lineKey}:${md.length}:${head}`;
      const refPayload = {
        key,
        kind: 'flowdoc_selection',
        title: titleStr,
        content_md: md,
        char_count: md.length,
        source: {
          doc_id: id,
          ...(dt ? { doc_type: dt } : {}),
          ...(Number.isInteger(lineStart) && lineStart > 0 ? { line_start: lineStart } : {}),
          ...(Number.isInteger(lineEnd) && lineEnd > 0 ? { line_end: lineEnd } : {}),
          ...(hostId ? { host_doc_id: hostId } : {}),
          ...(hostId && hostDt ? { host_doc_type: hostDt } : {}),
          ...(hostId && hostTitleStr ? { host_title: hostTitleStr } : {}),
        },
        mention_text: mention,
      };
      const bridge = editComposerBridgeRef.current;
      if (bridge) {
        bridge.insertRef(refPayload);
        requestAnimationFrame(() => bridge.focus());
        return;
      }
      insertRefIntoComposer(refPayload);
      requestAnimationFrame(() => composerRef.current?.focus());
    },
    [insertRefIntoComposer],
  );

  const onComposerAttachButtonClick = useCallback(() => {
    if (conversationFetchLoading) return;
    setComposerAttachMenuOpen((v) => !v);
  }, [conversationFetchLoading]);

  const onComposerPickLocalFiles = useCallback(() => {
    setComposerAttachMenuOpen(false);
    requestAnimationFrame(() => attachmentInputRef.current?.click());
  }, [attachmentInputRef]);

  const onComposerPickFlowDoc = useCallback(() => {
    setComposerAttachMenuOpen(false);
    setComposerFlowdocPickOpen(true);
  }, []);

  // -------------------- 语音听写（composer 内实时上屏） --------------------
  // idle | starting | recording | finalizing
  const [dictationState, setDictationState] = useState('idle');
  const [dictationError, setDictationError] = useState('');
  const dictationSessionRef = useRef(null);
  const dictationErrorTimerRef = useRef(null);

  const flashDictationError = useCallback((message) => {
    setDictationError(message);
    if (dictationErrorTimerRef.current) clearTimeout(dictationErrorTimerRef.current);
    dictationErrorTimerRef.current = setTimeout(() => setDictationError(''), 4000);
  }, []);

  const stopDictationSession = useCallback((commit) => {
    const session = dictationSessionRef.current;
    if (!session) return;
    if (commit) {
      session.stop();
      setDictationState('finalizing');
    } else {
      session.cancel();
      dictationSessionRef.current = null;
      composerRef.current?.dictationCancel();
      setDictationState('idle');
    }
  }, []);

  const onComposerMicClick = useCallback(async () => {
    if (!composerAccessRef.current.canAct) return;
    if (dictationState === 'finalizing') return;
    if (dictationState === 'recording' || dictationState === 'starting') {
      stopDictationSession(true);
      return;
    }
    setDictationState('starting');
    composerRef.current?.dictationBegin();
    const session = new VoiceDictationSession({
      token,
      onResult: (text) => {
        composerRef.current?.dictationUpdate(text);
      },
      onDone: (finalText) => {
        if (dictationSessionRef.current === session) dictationSessionRef.current = null;
        composerRef.current?.dictationCommit(finalText || '');
        setDictationState('idle');
        requestAnimationFrame(() => composerRef.current?.focus());
      },
      onError: (message) => {
        if (dictationSessionRef.current === session) dictationSessionRef.current = null;
        // 网络/服务故障时已有的增量文本保留为定稿，别让用户白说
        composerRef.current?.dictationCommit(session.lastText || '');
        setDictationState('idle');
        flashDictationError(message);
      },
    });
    dictationSessionRef.current = session;
    await session.start();
    if (dictationSessionRef.current === session && session.state === 'recording') {
      setDictationState('recording');
    }
  }, [dictationState, stopDictationSession, token, flashDictationError]);

  // 卸载 / 切换对话:放弃进行中的听写
  useEffect(() => {
    return () => {
      if (dictationSessionRef.current) {
        dictationSessionRef.current.cancel();
        dictationSessionRef.current = null;
        setDictationState('idle');
      }
      if (dictationErrorTimerRef.current) clearTimeout(dictationErrorTimerRef.current);
    };
  }, [conversationId]);

  /** 听写进行中:发送键化身「结束听写」 */
  const dictationActive = dictationState !== 'idle';
  const realtimeLiveHere = Boolean(realtimeCall.isBoundToViewingConversation);
  const realtimeMutedHere = Boolean(realtimeLiveHere && realtimeCall.callState?.muted);
  /**
   * 麦克风模式:原本发送键灰着没事干的那个状态(没在跑、没字、没附件)。
   * 有附件在传/已就绪时保持发送语义,避免按钮含义在上传过程中跳变。
   */
  const composerMicMode =
    !dictationActive &&
    !loading &&
    !streaming &&
    composerSnapshot.isEmpty &&
    pendingAttachments.length === 0;
  const webMicActionActive = Boolean(realtimeLiveHere || dictationActive || composerMicMode);

  // Web 麦克风按住向左拖拽锁定 → 直接进入当前会话持续实时语音通话（短按仍为原有语音转文字）
  const [webMicSlideUi, setWebMicSlideUi] = useState({
    slideActive: false,
    slideX: 0,
    sliding: false,
    slideLocked: false,
    slideAtLock: false,
    max: 0,
  });
  const webMicSlideTrackRef = useRef(null);
  const webMicGestureDepsRef = useRef(null);
  webMicGestureDepsRef.current = {
    disabled: Boolean(
      !composerAccessRef.current.canAct ||
      composerSnapshot.pendingRefCount > 0 ||
      conversationFetchLoading ||
      dictationState === 'finalizing' ||
      (!dictationActive && !composerMicMode),
    ),
    canSlideToLock: () => Boolean(!realtimeLiveHere && (composerMicMode || dictationActive)),
    triggerRealtimeLock: () => {
      if (dictationState !== 'idle') {
        stopDictationSession(false);
      }
      realtimeCall.startCallFromGesture({
        conversationId: conversationId || '',
        conversation,
        normalTurnActive: Boolean(streaming),
        providerKeyStatus: liveProviderKeyStatus,
      });
    },
  };
  const webMicGestureRef = useRef(null);
  if (!webMicGestureRef.current) {
    webMicGestureRef.current = createMicHoldDragController({
      isDisabled: () => Boolean(webMicGestureDepsRef.current?.disabled),
      canSlideToLock: () => Boolean(webMicGestureDepsRef.current?.canSlideToLock?.()),
      computeMax: () => computeSlideTrackMax(webMicSlideTrackRef.current?.clientWidth || 0),
      onStateChange: (next) => setWebMicSlideUi(next),
      onLockTriggered: () => {
        webMicGestureDepsRef.current?.triggerRealtimeLock?.();
      },
    });
  }
  useEffect(() => {
    if (!webMicSlideUi.slideActive) return undefined;
    const raf = requestAnimationFrame(() => {
      const m = computeSlideTrackMax(webMicSlideTrackRef.current?.clientWidth || 0);
      if (m > 0) webMicGestureRef.current?.updateMeasuredMax(m);
    });
    return () => cancelAnimationFrame(raf);
  }, [webMicSlideUi.slideActive]);
  useEffect(() => {
    const onBlur = () => webMicGestureRef.current?.cancel();
    window.addEventListener('blur', onBlur);
    return () => {
      window.removeEventListener('blur', onBlur);
      webMicGestureRef.current?.destroy();
    };
  }, []);
  const handleWebMicPrimaryClick = useCallback(() => {
    if (webMicGestureRef.current?.consumeSuppressClick()) {
      return;
    }
    if (realtimeLiveHere) {
      realtimeCall.toggleMute();
      return;
    }
    void onComposerMicClick();
  }, [realtimeLiveHere, realtimeCall, onComposerMicClick]);

  /**
   * 聊天框粘贴 FlowDoc 访问链接 → 自动转 ref-pill，与「加号 → FlowDoc 文档…」picker 选中等价。
   * 同步判定 URL 是否命中：命中就 preventDefault 让 Slate 跳过纯文本粘贴；title 异步去 tx 拉，
   * pill 先用 docId 作为占位（拉到名字后 ref-pill 已经在编辑器里，title 不会再改 —— 这里换成 await：
   *   缓存命中（同会话之前请求过）几乎瞬返；冷起最坏一次 RTT。
   * 失败回退到 docId-as-title，至少 pill 能插进去。
   */
  const pasteConversationReference = useConversationReferencePaste({
    api: conversationRefsApi, beginRef: beginComposerRef, recordsRef: refDataByKeyRef,
  });
  const handleDropTabRef = useCallback(
    (refDesc) => {
      if (!refDesc || !composerAccessRef.current.canAct) return;
      if (refDesc.kind === 'flowdoc_full') {
        const id = String(refDesc.docId || '').trim();
        if (!id) return;
        const name = String(refDesc.title || '').trim() || id;
        const dt = typeof refDesc.docType === 'string' ? refDesc.docType.trim().toLowerCase() : '';
        insertRefIntoComposer({
          key: `flowdoc_full:${id}`,
          kind: 'flowdoc_full',
          title: name,
          content_md: '',
          char_count: 0,
          captured_at: Math.floor(Date.now() / 1000),
          source: {
            doc_id: id,
            ...(dt ? { doc_type: dt } : {}),
          },
          mention_text: `@${truncateMentionTitle(name)}`,
        });
        requestAnimationFrame(() => composerRef.current?.focus?.());
        return;
      }
      if (refDesc.kind === 'local_file_full') {
        const p = String(refDesc.path || '').trim();
        if (!p) return;
        insertCocoderFileRef({
          deviceId: refDesc.deviceId,
          path: p,
          name: refDesc.name,
        });
      }
    },
    [insertRefIntoComposer, insertCocoderFileRef],
  );
  const onComposerPasteText = useCallback(
    (text) => {
      if (pasteConversationReference(text)) return true;
      const docId = parseFlowDocUrl(text);
      if (!docId) return false;
      // cowriter 立开走同步路径：不等 title 拉回，匹配 picker 体验
      onActivateCowriterFromDoc(docId);
      (async () => {
        let label = '';
        let docType = '';
        try {
          const item = await flowdocPickTreeManager.getItem(docId);
          label = String(item?.name || '').trim();
          docType = String(item?.type || '').trim();
        } catch {
          /* 离线 / 无权限：用 docId 兜底，仍能插入 pill */
        }
        insertFlowDocReferenceInComposer(docId, label, docType);
      })();
      return true;
    },
    [pasteConversationReference, flowdocPickTreeManager, insertFlowDocReferenceInComposer, onActivateCowriterFromDoc],
  );

  useEffect(() => {
    if (!composerAttachMenuOpen) return;
    const onMouseDown = (e) => {
      const el = composerAttachMenuRef.current;
      if (!el || el.contains(e.target)) return;
      setComposerAttachMenuOpen(false);
    };
    document.addEventListener('mousedown', onMouseDown);
    return () => document.removeEventListener('mousedown', onMouseDown);
  }, [composerAttachMenuOpen]);

  useEffect(() => {
    if (!composerAttachMenuOpen && !composerFlowdocPickOpen && !composerCoplannerPickOpen) return;
    const onKey = (e) => {
      if (e.key !== 'Escape') return;
      if (composerFlowdocPickOpen) setComposerFlowdocPickOpen(false);
      else if (composerCoplannerPickOpen) setComposerCoplannerPickOpen(false);
      else setComposerAttachMenuOpen(false);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [composerAttachMenuOpen, composerFlowdocPickOpen, composerCoplannerPickOpen]);

  useEffect(() => {
    if (!cowriterVisible) return;
    if (chatBodyRowWidthPx <= 0) return;
    setCowriterPaneWidth((w) => clampCowriterPaneWidthPx(w, chatBodyRowWidthPx, cowriterChromeTextPreset));
  }, [cowriterChromeTextPreset, cowriterVisible, chatBodyRowWidthPx]);

  // getKUserBytesLocal 已上移到 handleAuthorizationDecision 之前定义（避免 useCallback 依赖数组 TDZ）。

  /** 正在捞的父对话 id，防同一父对话被并发拉多次（多处解密路径会同时撞上同一个 child）。 */
  const parentKeyFetchInFlightRef = useRef(new Set());

  /**
   * S9 加密子对话解锁：K_conv 存在**父对话 meta 的加密字段** subagent_children 里，
   * 只有解开父对话才拿得到。用户可能从通知/链接直接点进子对话，此时父对话在本次会话里
   * 压根没打开过 → 缓存 miss → helper 回 lockedReason='need_parent'。
   *
   * 这里不把「先去打开父对话」这件事甩给用户，而是自动去捞一次：
   * 走 /conversations/{parentId}/meta 轻量端点（不带 messages —— 为一把 key 拉父对话
   * 上百条消息再逐条解密纯属浪费），拿到 k_conv_blob + subagent_children_ciphertext 后
   * 本地解出全部子 key 入缓存，再重拉当前子对话。真捞不到（父对话被删/越权）才让锁定态留着。
   */
  const recoverChildKeyFromParent = useCallback(async (childId, parentId) => {
    const pid = String(parentId || '').trim();
    const cid = String(childId || '').trim();
    if (!pid || !cid || !authenticated) return false;
    if (parentKeyFetchInFlightRef.current.has(pid)) return false;
    parentKeyFetchInFlightRef.current.add(pid);
    try {
      const res = await fetch(buildConversationMetaUrl(pid), { headers: getAuthHeaders() });
      if (!res.ok) return false;  // 父对话没了 / 越权 → 保持锁定，让用户看到解释
      const parentMeta = await res.json();
      const n = primeChildKeysFromParent(parentMeta, getKUserBytesLocal());
      if (!getCachedKConv(cid)) return false;
      // 拿到钥匙了：清锁定态 + 重拉本对话（这次能解开）+ 让侧栏把同父的兄弟标题一起解开
      setEncryptedConvLockedReason((prev) => (prev === 'need_parent' ? null : prev));
      notifyKConvCacheUpdated(n);
      if (conversationIdRef.current === cid) {
        const refetch = refetchConversationCanonicalRef.current;
        if (typeof refetch === 'function') await refetch(cid);
      }
      return true;
    } catch (e) {
      console.warn('[encrypted child] 捞父对话密钥失败:', e?.message || e);
      return false;
    } finally {
      parentKeyFetchInFlightRef.current.delete(pid);
    }
  }, [authenticated, getAuthHeaders, getKUserBytesLocal]);

  /** 拉一条对话的顶层 meta（/meta 轻量端点，不带 messages）。授权与 mint 都只要 meta 里那几个字段。 */
  // fetchConvMetaForCrypto 已上移到 handleAuthorizationDecision 之前定义（避免 useCallback 依赖数组 TDZ）。

  // 档 B 对话访问 / 批量标题授权：授权按钮已内嵌进触发它的工具卡（见 handleAuthorizationDecision +
  // ToolCardFrame awaiting_authorization 分支）。live 走 run-SSE tool_authorization_required 标记该工具
  // block、刷新/重启走 GET 投影按 tool_call_id 标记；不再走 inbox window 事件 + 独立卡 + 各自 submit。

  /**
   * WP3 eager-mint：服务端刚 spawn 一条加密子对话 → 趁本端此刻手里有父对话的 K_conv，
   * 立刻把子对话 mint 成 direct（k_conv_blob = AES-GCM(child_K_conv, K_user)）。
   *
   * 全程静默：这只是把「用户真正打开该子对话时才会做的自愈」提前到 spawn 瞬间，
   * 失败了也不影响任何功能（打开时还会再做一次），所以不弹任何东西、不报错给用户。
   */
  useEffect(() => {
    const minted = new Set();
    const onChildSpawned = (ev) => {
      const childId = String(ev?.detail?.childConversationId || '').trim();
      if (!childId || minted.has(childId) || !authenticated) return;
      minted.add(childId);
      (async () => {
        try {
          const blobB64 = await mintChildDirectBlob(childId, {
            fetchConvMeta: fetchConvMetaForCrypto,
            getKUserBytes: getKUserBytesLocal,
          });
          if (!blobB64) return;  // 拿不到父钥匙等场景：不是错误，交给打开时的自愈路径
          const res = await fetch(
            `${API_BASE}/conversations/${encodeURIComponent(childId)}/upgrade_encrypted_kconv`,
            {
              method: 'POST',
              headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
              body: JSON.stringify({ k_conv_blob: blobB64 }),
            },
          );
          if (!res.ok) minted.delete(childId);  // 失败允许下次事件重试
        } catch (e) {
          minted.delete(childId);
          console.warn('[eager-mint] 升级 direct 失败（不影响功能）:', e?.message || e);
        }
      })();
    };
    window.addEventListener(SUBAGENT_CHILD_SPAWNED_EVENT, onChildSpawned);
    return () => window.removeEventListener(SUBAGENT_CHILD_SPAWNED_EVENT, onChildSpawned);
  }, [authenticated, getAuthHeaders, fetchConvMetaForCrypto, getKUserBytesLocal]);
  /**
   * 加密对话:server 给的 messages 带 *_ciphertext 形态,本地用 K_conv 解明文回填。
   * 派 K_conv / 解 messages / 解 title 这套 orchestration 已下沉到 chat-ui;
   * 这里只剩 host 三件事:
   *   1) 给 helper 传"从本 app localStorage 取 K_user"的取值函数(key 名各 app 不同)
   *   2) 看 lockedReason 决定弹"重登" UI 与否
   *   3) FlopsWeb 独有的"老 plaintext agent 后台静默升级为 encrypted"业务策略
   */
  const decryptIncomingMessagesIfNeeded = useCallback((convData) => {
    // FlopsWeb 独有:看到老 plaintext bound agent 时后台升级为 encrypted。
    // 失败不影响当前 chat(仍走明文 agent 路径)。helper 只管"已加密"分支的 K_agent 派生。
    try {
      const prof = convData?.agent_profile;
      if (prof && prof.agent_id && !prof.encrypted) {
        const aid = prof.agent_id;
        const kUserStr = window.localStorage?.getItem('flops_kUser');
        if (kUserStr && !getCachedKAgent(aid)) {
          (async () => {
            try {
              const kUserBytes = base64ToBytes(kUserStr);
              const { kAgentBytes, kAgentBlobB64 } = generateKAgentAndBlob(kUserBytes);
              const res = await fetch(`${API_BASE}/agentf/encrypt`, {
                method: 'POST',
                headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
                body: JSON.stringify({ agent_id: aid, k_agent_blob: kAgentBlobB64 }),
              });
              if (res.ok) {
                setCachedKAgent(aid, kAgentBytes);
                console.info(`[encrypted agent] auto-upgraded "${aid}" to encrypted`);
              }
            } catch (e) {
              console.warn('[encrypted agent] auto-upgrade failed:', e?.message || e);
            }
          })();
        }
      }
    } catch (e) { console.warn('[encrypted agent] plaintext upgrade probe:', e); }

    const { lockedReason, childKeysCached, parentIdNeeded } = decryptIncomingConvIfNeeded(convData, {
      getKUserBytes: getKUserBytesLocal,
      // S9：解子对话要拿父对话的 k_conv_blob + subagent_children_ciphertext。helper 是同步的，
      // 所以这里只能查表（chat-ui 模块级父 meta 缓存，打开过任一父对话就有）；
      // 查不到 → lockedReason='need_parent' → 下面异步去捞。
      getParentConvData: getParentConvMeta,
    });
    if (!lockedReason && Array.isArray(convData?.messages)) {
      const key = getCachedKConv(convData.id);
      convData.messages = convData.messages.map(msg => decryptProviderDisplay(msg, key));
    }
    // 打开的是父对话：顺带解出来的子 key 让侧栏那些 [encrypted title] 的子会话当场解锁
    if (childKeysCached > 0) notifyKConvCacheUpdated(childKeysCached);
    if (lockedReason === 'need_parent') {
      // 先亮锁定态（网络往返期间不让用户对着空白猜），捞成功了 recover 里会把它清掉
      setEncryptedConvLockedReason('need_parent');
      recoverChildKeyFromParent(convData?.id, parentIdNeeded);
    } else if (lockedReason) {
      setEncryptedConvLockedReason(lockedReason);
    }
    return convData;
  }, [getKUserBytesLocal, recoverChildKeyFromParent]);

  /** refetchConversationCanonical 定义在下面，recoverChildKeyFromParent 又要用它 —— 用 ref 绕开 TDZ。 */
  const refetchConversationCanonicalRef = useRef(null);

  /** SSE history_revision：服务端修订了持久化消息（流式中未单独推送），与 GET /conversations/:id 对齐 */
  const refetchConversationCanonical = useCallback(
    async (cid, options) => {
      const skipActiveRunTruncate = options && options.skipActiveRunTruncate === true;
      const metaOnly = options && options.metaOnly === true;
      const rid = String(cid || '').trim();
      if (!rid || !authenticated || conversationIdRef.current !== rid) return;
      // metaOnly：只为读 active_chat_v2_run_id 触发 restore effect（约 3108）的探查路径。
      // 走轻量 /meta 端点（不返 messages），把 run id 合并进 conversation state 即可——
      // 不拉/不解密/不合并 messages，避免为读一个顶层字段而全量加载并逐条解密。
      if (metaOnly) {
        try {
          const metaResponse = await fetch(buildConversationMetaUrl(rid), {
            headers: getAuthHeaders(),
          });
          if (!metaResponse.ok || conversationIdRef.current !== rid) return;
          const meta = await metaResponse.json();
          const activeRunId = meta?.active_chat_v2_run_id ?? null;
          const activeRunContinuesTurn =
            activeRunId && typeof meta?.active_chat_v2_run_continues_turn === 'boolean'
              ? meta.active_chat_v2_run_continues_turn
              : null;
          setConversation((prev) =>
            prev
              ? {
                  ...prev,
                  active_chat_v2_run_id: activeRunId,
                  active_chat_v2_run_continues_turn: activeRunContinuesTurn,
                }
              : prev,
          );
        } catch {
          /* meta 探查失败不阻断流式 */
        }
        return;
      }
      try {
        const preserveManualUnread = shouldUseMarkReadFalseForRefetch(
          rid,
          manualUnreadHoldIdsRef.current,
          options,
        );
        const reloadResponse = await fetch(
          buildConversationGetUrl(rid, preserveManualUnread ? { markRead: false } : undefined),
          {
            headers: getAuthHeaders(),
          },
        );
        if (!reloadResponse.ok || conversationIdRef.current !== rid) return;
        const updatedConv = await reloadResponse.json();
        decryptIncomingMessagesIfNeeded(updatedConv);
        setConversation(withCachedProjection(updatedConv));
        applyMessageWindowFromApiPayload(setMessageWindowMeta, updatedConv);
        let lm = rawMessagesToLocal(updatedConv.messages || []);
        // 治本后按 run 边界 truncate：active run 的 partial 砍掉等 replay 重填、其它 run 已落库内容保留。
        // skipActiveRunTruncate 仅作向后兼容开关（默认不跳过；by-run_id 已不会误删挂起轮内容）。
        if (updatedConv.active_chat_v2_run_id && !skipActiveRunTruncate) {
          lm = truncateMessagesAfterLastUser(lm, updatedConv.active_chat_v2_run_id);
        }
        // 构建期落 psr：这次 canonical/子对话取钥重拉会用全新 completed 块覆盖本地，若不在此就地重建成
        // 待确认，就会清掉初始已翻转的确认卡（正是「Web 刷新才偶现按钮」的竞态根因）。
        lm = applyPendingSafetyReviewToLocal(lm, updatedConv.pending_safety_review, conversationIdRef.current);
        // 防御：续起/后台 run 正在 save_merged_conversation（message_order = delete+rpush 非原子）的瞬间，
        // GET 可能读到空 message_order → 空 messages 覆盖本地 → "全部消息瞬间消失再 resume"。
        // 本地已有内容、这次却拉到空时，判定为撞上写空窗，保留本地，等下次 refetch / SSE 续播补齐。
        setMessages((prev) => (lm.length === 0 && Array.isArray(prev) && prev.length > 0 ? prev : lm));
        if (updatedConv.cowriter_layout != null && typeof updatedConv.cowriter_layout === 'object') {
          const sq = Math.floor(Number(updatedConv.cowriter_layout_seq ?? 0));
          cowriterLayoutSeqRef.current = Number.isFinite(sq) ? sq : 0;
          try {
            await applyCowriterLayoutFromServerPayload(
              { seq: cowriterLayoutSeqRef.current, layout: updatedConv.cowriter_layout },
              { hydrate: true },
            );
          } catch {
            /* ignore */
          }
        }
        captureConversationBoundProject(updatedConv);
      } catch {
        /* refetch 失败不阻断流式 */
      }
    },
    [authenticated, getAuthHeaders, applyCowriterLayoutFromServerPayload],
  );
  refetchConversationCanonicalRef.current = refetchConversationCanonical;

  /**
   * 侧栏 inbox SSE 报告某会话 run 状态变化时回调（ConversationList 透传）。
   * 若是「当前打开的对话」由空闲变为运行中、且本端没在流式（不是自己发起的 run）——
   * 多半是后台事件自主触发的 run。拉取一次 conversation 元数据，active_chat_v2_run_id
   * 出现后，已有的 restore effect 会自动订阅并实时回放/续播（不需要刷新页面）。
   */
  const manualUnreadHoldIdsRef = useRef(new Set());
  const prevConvIdForManualUnreadRef = useRef('');
  const [activeConvInboxState, setActiveConvInboxState] = useState({
    conversationId: '',
    unread: false,
    running: false,
  });

  useEffect(() => {
    const cur = String(conversationId || '').trim();
    const prev = prevConvIdForManualUnreadRef.current;
    prevConvIdForManualUnreadRef.current = cur;
    if (prev && prev !== cur) {
      manualUnreadHoldIdsRef.current.delete(prev);
    }
  }, [conversationId]);

  const handleConversationUnreadEvent = useCallback((convId, unread, reason) => {
    manualUnreadHoldIdsRef.current = applyInboxUnreadToWebHold(
      manualUnreadHoldIdsRef.current,
      { conversationId: convId, unread, reason },
      conversationIdRef.current,
    );
  }, []);

  const handleInboxUnreadSnapshot = useCallback((unreadSnapshot, manualUnreadSnapshot) => {
    manualUnreadHoldIdsRef.current = applyInboxSnapshotToWebHold(
      manualUnreadHoldIdsRef.current,
      unreadSnapshot,
      manualUnreadSnapshot,
      conversationIdRef.current,
    );
  }, []);

  const markConversationUnread = useCallback(
    async (targetId) => {
      const cid = String(targetId || conversationIdRef.current || '').trim();
      if (!cid || !authenticated) return;
      const isActive = cid === String(conversationIdRef.current || '').trim();
      if (isActive) {
        manualUnreadHoldIdsRef.current.add(cid);
      }
      try {
        window.dispatchEvent(
          new CustomEvent('flops-manual-unread-optimistic', {
            detail: { conversationId: cid, unread: true },
          }),
        );
      } catch {
        /* ignore */
      }
      try {
        const res = await fetch(`${API_BASE}/conversations/${encodeURIComponent(cid)}/unread`, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ unread: true }),
        });
        if (!res.ok) {
          const data = await res.json().catch(() => ({}));
          throw new Error(data?.detail || `标为未读失败(${res.status})`);
        }
      } catch (err) {
        if (isActive) {
          manualUnreadHoldIdsRef.current.delete(cid);
        }
        try {
          window.dispatchEvent(
            new CustomEvent('flops-manual-unread-optimistic', {
              detail: { conversationId: cid, unread: false },
            }),
          );
        } catch {
          /* ignore */
        }
        alert(err?.message || '标为未读失败，请重试');
      }
    },
    [authenticated, getAuthHeaders],
  );

  const handleClearActiveUnread = useCallback(
    (targetId) => {
      const cid = String(targetId || '').trim();
      if (!cid || !authenticated) return;
      manualUnreadHoldIdsRef.current.delete(cid);
      try {
        window.dispatchEvent(
          new CustomEvent('flops-manual-unread-optimistic', {
            detail: { conversationId: cid, unread: false },
          }),
        );
      } catch {
        /* ignore */
      }
      void fetch(`${API_BASE}/conversations/${encodeURIComponent(cid)}?messages_limit=1`, {
        headers: getAuthHeaders(),
      }).catch(() => {});
    },
    [authenticated, getAuthHeaders],
  );

  const handleInboxConversationRun = useCallback(
    (convId, running) => {
      const cid = String(convId || '').trim();
      if (!cid || cid !== conversationIdRef.current) return;
      if (running) {
        manualUnreadHoldIdsRef.current.delete(cid);
      }
      if (streamingRef.current) return; // 已在流，由流的收束路径补历史。
      if (!running) {
        // A short or protected run can finish without a locally consumed stream.
        // Read the canonical history to reconcile the pointer and receipt outcome.
        void refetchConversationCanonical(cid);
        return;
      }
      // 残留旧 run id 的处理：inbox 事件无 run_id（payload 仅 conversation_id + running），无法直接比对。
      // 但能到这一步说明已过 guard 3（本端未在流）——而 restore effect 真正实时跟随某 run 时会 setStreaming(true)，
      // 故此处若仍带 active_chat_v2_run_id，这个 id 必不是正在被跟随的 run：要么上一轮结束后没清干净的残留，
      // 要么即将被新 run 取代。inbox 已权威告知本会话 running=true，先清掉本地残留，让下面 metaOnly 探到的
      // 服务端真值（新 run id / 已结束则 null）成为一次状态变化、重新触发 restore effect；不再因残留而静默吞掉。
      if (conversationRef.current?.active_chat_v2_run_id) {
        setConversation((prev) =>
          prev ? { ...prev, active_chat_v2_run_id: null } : prev,
        );
      }
      // 跨设备 follow：除了让 active_chat_v2_run_id 出现以触发 restore effect，还要把对端刚发的用户消息补进来。
      // 走非 metaOnly 的常规 refetch（已带 messages_limit=60，只拉尾部一窗，不是全量）——同一路径会按 run 边界
      // truncate 砍掉 active run partial 等 replay 重填、保留用户消息，避免 done 前列表里只见 agent 输出不见用户消息。
      refetchConversationCanonical(cid);
    },
    [refetchConversationCanonical],
  );

  // B 挂起恢复：确认/回答 POST 成功后，续起是个新 run。主动轮询拉 conversation 把续跑结果接回来
  // （绕过 inbox 通知的时序/抑制门）。一旦 restore effect 订阅上活跃 run / 已在流 / 拉到最终态即停。
  const pollResumeRunAfterDecision = useCallback(
    (cid) => {
      const id = String(cid || '').trim();
      if (!id) return;
      let tries = 0;
      const timer = setInterval(async () => {
        tries += 1;
        if (
          id !== conversationIdRef.current ||
          streamingRef.current ||
          conversationRef.current?.active_chat_v2_run_id ||
          tries >= 25
        ) {
          clearInterval(timer);
          return;
        }
        // 只需 active_chat_v2_run_id 出现以让 restore effect 接手续起 run（订阅后 SSE replay 自会重填
        // 续跑结果），无需为轮询全量拉/解密 messages → 走 metaOnly 轻量探查。
        try { await refetchConversationCanonical(id, { metaOnly: true }); } catch { /* ignore */ }
      }, 600);
    },
    [refetchConversationCanonical],
  );
  pollResumeRunRef.current = pollResumeRunAfterDecision;

  // B 挂起恢复：刷新后从历史渲染，会把"待确认"的敏感 tool_call 显示成普通"成功"卡、且丢了确认按钮。
  // GET 对话时服务端附带 pending_safety_review；这里据它把对应 tool block 重建成可点的确认卡。
  useEffect(() => {
    const psr = conversation?.pending_safety_review;
    if (!psr?.review_id || !psr?.tool_call_id) return;
    const tcid = String(psr.tool_call_id);
    setMessages((prev) =>
      prev.map((msg) => {
        if (!Array.isArray(msg?.blocks)) return msg;
        let changed = false;
        const blocks = msg.blocks.map((b) => {
          if (b?.type === 'tool' && String(b.tool_call_id || '') === tcid && b.status !== 'awaiting_confirmation') {
            changed = true;
            return {
              // P0 归一化出口：统一卡片优先用它的 prompt/options（没有则回退旧字段）
              pending_decision: conversation?.pending_decision || undefined,
              ...b,
              status: 'awaiting_confirmation',
              review_id: psr.review_id,
              conversation_id: conversationIdRef.current,
              review: psr.review,
              command: psr.command ?? b.command,
              cwd: psr.cwd ?? b.cwd,
            };
          }
          return b;
        });
        return changed ? { ...msg, blocks } : msg;
      }),
    );
  }, [conversation?.pending_safety_review?.review_id, conversation?.pending_safety_review?.tool_call_id]);

  // B 挂起恢复（批量标题授权 / 档B 对话访问授权）：与 pending_safety_review 同理——刷新/重启后 GET 附带
  // pending_titles_authorization / pending_conversation_access（含 tool_call_id），据它把**触发它的那条
  // 工具 block** 按 tool_call_id 重建成 awaiting_authorization + auth_request（授权按钮内嵌进该工具卡）。
  useEffect(() => {
    const pca = conversation?.pending_conversation_access;
    const pta = conversation?.pending_titles_authorization;
    const src = pca?.request_id ? { kind: 'access', p: pca } : pta?.request_id ? { kind: 'titles', p: pta } : null;
    if (!src) return;
    const p = src.p;
    const tcid = String(p.tool_call_id || '');
    if (!tcid) return;
    const authReq = {
      kind: src.kind,
      // 重载后从 pending_conversation_access.action 还原 send/read 文案（决策路径不变）。
      action: ['send', 'use_agent'].includes(p.action) ? p.action : 'read',
      request_id: String(p.request_id),
      requester_conversation_id: String(p.requester_conversation_id || conversationIdRef.current || ''),
      count: Number(p.count || (Array.isArray(p.target_ids) ? p.target_ids.length : 0)),
      target_ids: Array.isArray(p.target_ids) ? p.target_ids.map(String) : [],
      // 刷新/重启恢复出来的卡也要带，否则点允许少带 target_k_agent_wire
      need_conv_key: p.need_conv_key !== false,
      need_agent_key: p.need_agent_key === true,
      target_agent_id: String(p.target_agent_id || ''),
      target_conversation_id: String(p.target_conversation_id || ''),
      reason: String(p.reason || ''),
    };
    setMessages((prev) =>
      prev.map((msg) => {
        if (!Array.isArray(msg?.blocks)) return msg;
        let changed = false;
        const blocks = msg.blocks.map((b) => {
          if (b?.type === 'tool' && String(b.tool_call_id || '') === tcid && b.status !== 'awaiting_authorization') {
            changed = true;
            return { ...b, status: 'awaiting_authorization', auth_request: authReq,
              // P0 归一化出口：有就挂上，统一卡片优先用它的 prompt/options（没有则回退旧字段）
              pending_decision: conversation?.pending_decision || undefined,
              authorization_error: '' };
          }
          return b;
        });
        return changed ? { ...msg, blocks } : msg;
      }),
    );
  }, [conversation?.pending_conversation_access?.request_id, conversation?.pending_titles_authorization?.request_id]);

  // Bug2（resume 提问卡显示未选择态）：续起本轮完成后会 hydrate 重建 messages（server 落库 ask result 只有
  // {status:'answered'}、无 answers）→ 抹掉刚回答时的选中态。每次 messages 变化都按归档的答案重补：helper 在
  // 无匹配时原样返回同一引用，setMessages 收到相同引用即 bail-out 不 re-render，故不会自激成环。
  useEffect(() => {
    if (answeredAskAnswersRef.current.size === 0) return;
    setMessages((prev) => applyAnsweredAskAnswers(prev, answeredAskAnswersRef.current));
  }, [messages]);

  // 切会话：清掉上个会话归档的 ask 答案，避免问题文本相同时跨会话误覆盖。
  // 同时清掉上个会话缓存的真投影，避免跨会话把 A 的环显示给 B。
  useEffect(() => {
    answeredAskAnswersRef.current = new Map();
    lastGoodProjectionRef.current = null;
    contextUsageRef.current = null;
  }, [conversationId]);

  /** 投影是否「可用」（chat_stream 在真明文上算的真值；非 E2E 占位符兜底）。
   * source==='snapshot'：E2E 会话 GET 回的纯数字投影快照（server 上次发消息时落库），
   * plaintext_available 为 false 但字段完整，仍视为可用（不必有 K_conv）。 */
  const projectionIsUsable = useCallback((p) => {
    if (!p || typeof p !== 'object') return false;
    if (p.source !== 'snapshot' && p.plaintext_available === false) return false;
    return (
      Number.isFinite(Number(p.total_projection_tokens)) ||
      Number.isFinite(Number(p.verbatim_tail_l1_chars))
    );
  }, []);

  /**
   * reload GET 拿到的 conversation：若其投影可用则记下，否则用缓存的真投影回填。
   * E2E 会话 GET 总返回 {plaintext_available:false}，靠这层把 chat_stream SSE 的真值续上。
   */
  const withCachedProjection = useCallback(
    (conv) => {
      if (!conv || typeof conv !== 'object') return conv;
      const contextUsage = chooseContextUsageSnapshot(conv.context_usage, contextUsageRef.current, conv.id);
      contextUsageRef.current = contextUsage;
      conv = { ...conv, context_usage: contextUsage };
      if (projectionIsUsable(conv.context_projection_l1)) {
        lastGoodProjectionRef.current = conv.context_projection_l1;
        return conv;
      }
      if (lastGoodProjectionRef.current) {
        return { ...conv, context_projection_l1: lastGoodProjectionRef.current };
      }
      return conv;
    },
    [projectionIsUsable],
  );

  /** Phase 5：把当前明文对话升级为加密。客户端现场：
   *   1) 生成 K_conv + K_user 包成 k_conv_blob
   *   2) 把所有 messages 的 content / tool_calls / reasoning_* 全部 AES-GCM(K_conv) 加密
   *   3) POST /api/conversations/{id}/upgrade_to_encrypted { k_conv_blob, messages }
   *   4) 成功后 setCachedKConv + refetchConversationCanonical 重载
   */
  const upgradeCurrentConvToEncrypted = useCallback(async () => {
    if (!conversation || !conversation.id) return;
    if (conversation.encrypted) return;
    if (!window.confirm('把当前对话升级为端到端加密？\n\n升级后历史消息会重新以密文存 server；加密后无法回退到明文。')) return;
    const cid = conversation.id;
    try {
      const kUserStr = window.localStorage?.getItem('flops_kUser');
      if (!kUserStr) throw new Error('本机无 K_user，请先重新登录');
      // crypto 统一走 flops-chat-ui（generateKConvAndBlob 已从 userSystem 迁出，
      // 且 userSystem 被 rewind 到加密前；其它调用点早已直接 import，这处补齐）
      const kUserBytes = base64ToBytes(kUserStr);
      const { kConvBytes, kConvBlobB64 } = generateKConvAndBlob(kUserBytes);
      const FIELDS = [
        ['content', 'content_ciphertext'],
        ['tool_calls', 'tool_calls_ciphertext'],
        ['reasoning_content', 'reasoning_content_ciphertext'],
        ['reasoning_seconds', 'reasoning_seconds_ciphertext'],
      ];
      const encMessages = (conversation.messages || []).map((m) => {
        if (!m || typeof m !== 'object') return m;
        const out = { ...m };
        for (const [pk, ck] of FIELDS) {
          if (!(pk in out)) continue;
          const value = out[pk];
          delete out[pk];
          const ptBytes = new TextEncoder().encode(JSON.stringify(value));
          const blob = aesGcmEncrypt(ptBytes, kConvBytes);
          out[ck] = bytesToBase64(blob);
        }
        return out;
      });
      const res = await fetch(`${API_BASE}/conversations/${cid}/upgrade_to_encrypted`, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ k_conv_blob: kConvBlobB64, messages: encMessages }),
      });
      if (!res.ok) {
        const errBody = await res.json().catch(() => ({}));
        throw new Error(errBody.detail || `升级失败 ${res.status}`);
      }
      setCachedKConv(cid, kConvBytes);
      loadedConversationIdRef.current = null;
      await refetchConversationCanonical(cid);
      alert('升级成功。当前对话已端到端加密。');
    } catch (e) {
      alert(`升级失败：${e?.message || e}`);
    }
  }, [conversation, getAuthHeaders, refetchConversationCanonical]);

  useEffect(() => {
    // SSO 登录凭证放在 HttpOnly Cookie 中，前端永远读不到 token。路由层已经
    // 用 /api/validate_login 的 user 作为唯一登录态；这里再以 token 判定会让
    // 已登录用户被送往 /login，而 PublicRoute 又会立即送回首页，形成重定向循环。
    if (!user) {
      navigate('/login');
      return;
    }

    const ac = new AbortController();
    const rid = conversationId;
    const scopeIsCurrent = () =>
      !ac.signal.aborted && composerAccessRef.current.scope === composerScope;

    const loadConversation = async () => {
      setConversationLoadFailure(null);
      if (!rid) {
        loadedConversationIdRef.current = null;
        setConversationFetchLoading(false);
        setConversation(null);
        setMessages([]);
        setMessageWindowMeta(null);
        return;
      }
      // 同一会话已经加载过：effect 因别的 dep 抖动 re-fire 时不重抓、不清空（如打开设置遮罩切 tab 等场景）
      if (loadedConversationIdRef.current === rid && composerHistoryScope === composerScope) {
        setConversationFetchLoading(false);
        return;
      }
      // 首条消息创建会话后的路由切换：保留本地乐观状态，不阻塞在 GET（见 deferConversationGetUntilStreamDoneRef 注释）
      if (deferConversationGetUntilStreamDoneRef.current === rid) {
        loadedConversationIdRef.current = rid;
        setComposerHistoryScope(composerScope);
        setConversationFetchLoading(false);
        return;
      }
      setComposerHistoryScope(null);
      setComposerMetaScope(null);
      setConversationFetchLoading(true);
      // A scoped, authenticated metadata response can arrive before the message window.
      void fetch(buildConversationMetaUrl(rid), {
        headers: getAuthHeaders(),
        signal: ac.signal,
      }).then(response => response.ok ? response.json() : null).then(meta => {
        if (!scopeIsCurrent() || meta?.id !== rid || meta.locked_reason) return;
        if (meta.encrypted && !getCachedKConv(rid)) {
          const userKey = getKUserBytesLocal();
          if (!userKey || !meta.k_conv_blob) return;
          setCachedKConv(rid, deriveKConvFromBlob(meta.k_conv_blob, userKey));
        }
        setComposerMetaScope(composerScope);
      }).catch(() => {});
      setConversation(null);
      setMessages([]);
      setMessageWindowMeta(null);
      try {
        const response = await fetch(buildConversationGetUrl(rid), {
          headers: getAuthHeaders(),
          signal: ac.signal,
        });
        if (!response.ok) throw new Error(`获取对话失败 (${response.status})`);
        const data = await response.json();
        if (!scopeIsCurrent()) return;
        if (data?.id !== rid) throw new Error('对话标识不匹配');
        // 加密对话：把 messages 在本地解开（K_conv 缓存命中或从 k_conv_blob 现派）
        decryptIncomingMessagesIfNeeded(data);
        setConversation(withCachedProjection(data));
        setComposerHistoryScope(composerScope);
        loadedConversationIdRef.current = rid;
        applyMessageWindowFromApiPayload(setMessageWindowMeta, data);
        let localMsgs = rawMessagesToLocal(data.messages || []);
        if (data.active_chat_v2_run_id) {
          localMsgs = truncateMessagesAfterLastUser(localMsgs, data.active_chat_v2_run_id);
        }
        // 构建期落 psr：命中 tool_call_id 的块直接生成为待确认，块「出生即待确认」，不依赖事后 effect 翻转。
        localMsgs = applyPendingSafetyReviewToLocal(localMsgs, data.pending_safety_review, conversationIdRef.current);
        setMessages(localMsgs);
        // 消息已就绪即可显示，不再等 CoWriter 布局水合（那是又一次远程往返）。提前清 loading：
        // 聊天先出来；下方 hydrate 会同步铺出文档区骨架，文档内容随后加载，布局一步到位不跳动。
        if (conversationIdRef.current === rid) {
          setConversationFetchLoading(false);
        }
        if (data.cowriter_layout != null && typeof data.cowriter_layout === 'object') {
          const sq = Math.floor(Number(data.cowriter_layout_seq ?? 0));
          cowriterLayoutSeqRef.current = Number.isFinite(sq) ? sq : 0;
          try {
            await applyCowriterLayoutFromServerPayload(
              { seq: cowriterLayoutSeqRef.current, layout: data.cowriter_layout },
              { hydrate: true },
            );
          } catch (e) {
            console.warn('[cowriter_layout hydrate]', e);
          }
        } else {
          const saved = readChatLayoutMap()[rid];
          const norm = normalizeCowriterLayoutFromSaved(saved);
          if (norm) {
            setChatLayoutMode('cowriter');
            setCowriterOpenDocIds(norm.ids);
            setCowriterActiveDocId(norm.active);
          }
        }
        // 会话绑定项目的单项回填：仅在 cowriter_layout 未恢复出 coplanner 打开列表时兜底（capture 自身有空判定）。
        captureConversationBoundProject(data);
      } catch (error) {
        if (!scopeIsCurrent()) return;
        ac.abort();
        setComposerMetaScope(null);
        setComposerHistoryScope(null);
        console.error('加载对话失败:', error);
        setConversationFetchLoading(false);
        setConversationLoadFailure(composerScope);
      } finally {
        if (scopeIsCurrent()) setConversationFetchLoading(false);
      }
    };

    loadConversation();
    return () => {
      ac.abort();
    };
  }, [conversationId, composerScope, conversationRetry, user, navigate, getAuthHeaders, getKUserBytesLocal, applyCowriterLayoutFromServerPayload]);

  /** 切换走别的会话或回首页时，勿让「跳过 GET」标记泄漏到后续进入 /c/:id */
  useEffect(() => {
    const d = deferConversationGetUntilStreamDoneRef.current;
    if (!d) return;
    if (conversationId !== d) {
      deferConversationGetUntilStreamDoneRef.current = null;
    }
  }, [conversationId]);

  const loadOlderMessages = useCallback(async () => {
    if (!conversationId || !authenticated) return;
    // 同步 ref 闸：React 的 loadingOlderMessages 状态异步，上滚时多个 scroll 事件会在状态翻 true 前
    // 都穿过守卫 → 并发重复加载同一批（闭包里 vs/messages 还是旧值）。用 ref 同步挡住。
    if (loadingOlderRef.current) return;
    if (!messageWindowMeta?.hasOlder) return;
    const vs = messageWindowMeta.viewStart;
    if (vs == null || vs <= 0) return;

    const curRaw = conversation?.messages;
    if (!Array.isArray(curRaw)) return;

    const scrollEl = chatMessagesScrollRef.current;
    const prev =
      scrollEl && scrollEl.scrollTop < 160
        ? { h: scrollEl.scrollHeight, t: scrollEl.scrollTop }
        : null;

    loadingOlderRef.current = true;
    setLoadingOlderMessages(true);
    try {
      const u = `${API_BASE}/conversations/${encodeURIComponent(
        String(conversationId).trim(),
      )}/messages/before?before_index=${vs}&limit=${CHAT_MESSAGES_LOAD_OLDER}`;
      const res = await fetch(u, { headers: getAuthHeaders() });
      if (!res.ok) return;
      const data = await res.json();
      let older = Array.isArray(data.messages) ? data.messages : [];
      const w = data.window;
      if (!w || typeof w.total !== 'number') return;

      // 加密 conv：先把 older 的密文解开（用同 conv 的 K_conv 缓存）
      if (conversation && conversation.encrypted) {
        const fake = { id: conversationId, encrypted: true, messages: older, k_conv_blob: conversation.k_conv_blob };
        decryptIncomingMessagesIfNeeded(fake);
        older = fake.messages;
      }

      const combined = [...older, ...curRaw];
      setConversation((c) => (c ? { ...c, messages: combined } : c));
      let lm = rawMessagesToLocal(combined);
      if (conversation?.active_chat_v2_run_id) {
        lm = truncateMessagesAfterLastUser(lm, conversation.active_chat_v2_run_id);
      }
      // prepend 不是「新内容到底部」，抑制本次 messages 变化触发的自动滚底，由下方锚点恢复定位
      suppressAutoScrollOnceRef.current = true;
      setMessages(lm);
      setMessageWindowMeta({
        total: w.total,
        viewStart: w.returned_start,
        hasOlder: !!w.has_older,
        userCountBefore: typeof w.user_count_before === 'number' ? w.user_count_before : 0,
      });
      if (prev && scrollEl) {
        olderScrollRestoreRef.current = { el: scrollEl, prevH: prev.h, prevT: prev.t };
      }
    } catch {
      /* 上滚分页失败保持当前视窗 */
    } finally {
      loadingOlderRef.current = false;
      setLoadingOlderMessages(false);
    }
  }, [
    conversationId,
    authenticated,
    getAuthHeaders,
    messageWindowMeta,
    conversation?.messages,
    conversation?.active_chat_v2_run_id,
  ]);

  useLayoutEffect(() => {
    const r = olderScrollRestoreRef.current;
    if (!r) return;
    olderScrollRestoreRef.current = null;
    const { el, prevH, prevT } = r;
    if (!el) return;
    const delta = el.scrollHeight - prevH;
    el.scrollTop = prevT + delta;
  }, [messages.length]);

  useEffect(() => {
    const el = chatMessagesScrollRef.current;
    if (!el || !conversationId) return;
    const onScroll = () => {
      if (el.scrollTop > 160) return;
      if (loadingOlderRef.current) return;
      if (!messageWindowMeta?.hasOlder) return;
      void loadOlderMessages();
    };
    el.addEventListener('scroll', onScroll, { passive: true });
    return () => el.removeEventListener('scroll', onScroll);
  }, [conversationId, loadingOlderMessages, messageWindowMeta, loadOlderMessages]);

  /**
   * 消息区键盘滚动（Web 行为——与 Desktop 需 Cmd/Ctrl 不同，按用户预期改为裸箭头）：
   *   · 裸 ↑/↓        → 跳一段（100px）；Shift+↑/↓ 跳更远（400px）＝快速滚动
   *   · 按住(repeat)  → 自适应心跳驱动的匀速连滚（Shift 更快），松箭头/失焦自动停
   *   · 双击 ↓(350ms) → 直接到底（不要求修饰键）
   * 焦点守卫：焦点在 input/textarea/contenteditable 时放行原生（光标移动/选区/slash 菜单方向键），不劫持。
   * Cmd/Ctrl+箭头作为别名一并接管（macOS 上 Cmd+↑↓ 原生跳顶/底会被 preventDefault 接过来；
   *   Ctrl+↑↓ 被系统 Mission Control 拦截、接不到属正常）。
   * 暂停/恢复流式跟随不靠布尔：Web 是「近底才跟」的黏底模型（scrollThreadIfNearBottom，100px 阈值）——
   * 往上滚离开底部→黏底判定失效→自动暂停；双击 ↓ 用 smoothSnapChatThreadToEnd 平滑滚到末尾（动画后瞬时校正落真底），
   * 下一拍流式 near-bottom 成立→自然恢复跟随。
   */
  useEffect(() => {
    const DBL_TAP_MS = 350; // 两次单击 ↓ 触发「到底」的窗口
    const JUMP_PX = 100; // 单击跳距
    const JUMP_PX_FAST = 400; // Shift 单击跳距
    const HOLD_V = 1080; // 连滚速度 px/秒
    const HOLD_V_FAST = 3240; // Shift 连滚速度 px/秒
    const FIRST_GRACE_MS = 250; // 收到首个 repeat 后撑到第二个 repeat 的宽限
    const DEADLINE_MIN = 120; // 心跳超时下限
    const DEADLINE_MAX = 500; // 心跳超时上限

    let activeKey = null; // 当前方向键，null = 未滚
    let raf = 0;
    let lastRepeatTime = 0;
    let stopDeadline = 0;
    let lastFrameT = 0;
    let acc = 0; // 亚像素累加，避免取整丢速
    let lastDownTapTime = 0;
    let shiftHeld = false;

    const getEl = () => chatMessagesScrollRef.current;

    const stop = () => {
      if (raf) {
        cancelAnimationFrame(raf);
        raf = 0;
      }
      activeKey = null;
      lastRepeatTime = 0;
      lastFrameT = 0;
      acc = 0;
    };

    const frame = (t) => {
      if (!activeKey) {
        raf = 0;
        return;
      }
      if (Date.now() > stopDeadline) {
        stop();
        return;
      }
      const el = getEl();
      if (!el) {
        raf = 0;
        return;
      }
      const dt = lastFrameT ? Math.min(50, t - lastFrameT) : 16;
      lastFrameT = t;
      const v = shiftHeld ? HOLD_V_FAST : HOLD_V;
      acc += (activeKey === 'ArrowUp' ? -1 : 1) * v * (dt / 1000);
      const whole = Math.trunc(acc);
      if (whole !== 0) {
        el.scrollBy({ top: whole, behavior: 'auto' });
        acc -= whole;
      }
      raf = requestAnimationFrame(frame);
    };

    const onKeyDown = (e) => {
      if (e.key === 'Shift') {
        shiftHeld = true;
        return;
      }
      if (e.key !== 'ArrowUp' && e.key !== 'ArrowDown') return;
      // 输入框焦点守卫：焦点在输入框/文本域/可编辑区 → 放行原生（光标/选区/slash 菜单方向键），不劫持
      const t = e.target;
      if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable)) return;
      const el = getEl();
      if (!el) return;
      e.preventDefault();
      shiftHeld = e.shiftKey;
      const now = Date.now();

      // 按住中的 repeat：驱动/维持连滚
      if (e.repeat) {
        const interval = lastRepeatTime ? now - lastRepeatTime : 0;
        lastRepeatTime = now;
        stopDeadline =
          now +
          (interval > 0
            ? Math.min(DEADLINE_MAX, Math.max(DEADLINE_MIN, interval * 2.2))
            : FIRST_GRACE_MS);
        activeKey = e.key;
        if (!raf) {
          lastDownTapTime = 0; // 进入连滚 → 取消双击配对
          lastFrameT = 0;
          raf = requestAnimationFrame(frame);
        }
        return;
      }

      // 双击 ↓ → 到底（平滑动画，对齐 Desktop）
      if (e.key === 'ArrowDown' && lastDownTapTime && now - lastDownTapTime < DBL_TAP_MS) {
        lastDownTapTime = 0;
        stop();
        smoothSnapChatThreadToEnd(messagesEndRef, virtualMessageListRef);
        return;
      }

      activeKey = e.key;
      if (e.key === 'ArrowDown') lastDownTapTime = now;

      // 单击平滑跳；若此后键仍按住，repeat 自然接管为连滚
      const dist = (e.shiftKey ? JUMP_PX_FAST : JUMP_PX) * (e.key === 'ArrowUp' ? -1 : 1);
      el.scrollBy({ top: dist, behavior: 'smooth' });
    };

    const onKeyUp = (e) => {
      if (e.key === 'Shift') {
        shiftHeld = false;
        return;
      }
      if (e.key === 'Meta' || e.key === 'Control') {
        stop();
        return;
      }
      // 非 macOS+Cmd 场景箭头 keyup 会正常触发 → 立即停
      if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
        stop();
        return;
      }
      if (!e.metaKey && !e.ctrlKey) stop();
    };
    const onBlur = () => stop();

    window.addEventListener('keydown', onKeyDown, true);
    window.addEventListener('keyup', onKeyUp, true);
    window.addEventListener('blur', onBlur);
    return () => {
      window.removeEventListener('keydown', onKeyDown, true);
      window.removeEventListener('keyup', onKeyUp, true);
      window.removeEventListener('blur', onBlur);
      stop();
    };
  }, []);

  /** 首页新会话草稿：拉取可选逻辑 agent 列表 */
  useEffect(() => {
    if (!authenticated || conversationId) return;
    const ac = new AbortController();
    (async () => {
      try {
        const res = await fetch(`${API_BASE}/agentf/agent-ids`, {
          headers: getAuthHeaders(),
          signal: ac.signal,
        });
        if (!res.ok) return;
        const data = await res.json();
        const ids = Array.isArray(data.agent_ids) ? data.agent_ids.map(String) : [];
        setAgentIds(ids);
      } catch (e) {
        if (e?.name !== 'AbortError') {
          /* 可选：列表失败时仍可发首条消息，由服务端解析默认 agent */
        }
      }
    })();
    return () => ac.abort();
  }, [authenticated, conversationId, getAuthHeaders]);

  /** 草稿页默认选中列表首项（GET agent-ids：用户可排序，无自定义序时为字母序；与 resolve_conversation_bound_agent_id 一致） */
  useEffect(() => {
    if (conversationId) return;
    if (!agentIds.length) return;
    setDraftAgentId((prev) => (prev && agentIds.includes(prev) ? prev : agentIds[0]));
  }, [conversationId, agentIds]);

  /** 首页草稿：拉取当前选中 agent 的显示名等（用于气泡标签） */
  useEffect(() => {
    if (!authenticated || conversationId || !draftAgentId) return;
    const ac = new AbortController();
    (async () => {
      try {
        const res = await fetch(
          `${API_BASE}/agent/profile?agent_id=${encodeURIComponent(draftAgentId)}`,
          { headers: getAuthHeaders(), signal: ac.signal },
        );
        if (!res.ok) {
          setDraftAgentProfile({ display_name: '', call_name: '' });
          return;
        }
        const data = await res.json();
        setDraftAgentProfile({
          display_name: typeof data.display_name === 'string' ? data.display_name : '',
          call_name: typeof data.call_name === 'string' ? data.call_name : '',
        });
      } catch (e) {
        if (e?.name !== 'AbortError') {
          setDraftAgentProfile({ display_name: '', call_name: '' });
        }
      }
    })();
    return () => ac.abort();
  }, [authenticated, conversationId, draftAgentId, getAuthHeaders]);

  const fetchModelConfig = useCallback(
    async ({ signal, silent = false } = {}) => {
      if (!authenticated) return;
      const reqId = ++modelConfigRequestSeqRef.current;
      if (!silent) {
        setModelConfigStatus((prev) => (prev === 'loaded' ? prev : 'loading'));
        setModelConfigError('');
      }
      try {
        const res = await fetch(`${API_BASE}/models/config`, {
          headers: getAuthHeaders(),
          signal,
        });
        if (reqId !== modelConfigRequestSeqRef.current) return;
        if (!res.ok) {
          setModelConfigStatus('error');
          setModelConfigError(`HTTP ${res.status}`);
          return;
        }
        const data = await res.json();
        if (reqId !== modelConfigRequestSeqRef.current) return;
        const snap = modelConfigSnapshotFromApiData(data);
        if (snap) {
          setModelConfigSnapshot(snap);
          setModelConfigStatus('loaded');
          setModelConfigError('');
        } else {
          setModelConfigStatus('error');
          setModelConfigError('Invalid model config response');
        }
      } catch (e) {
        if (e?.name === 'AbortError') return;
        if (reqId !== modelConfigRequestSeqRef.current) return;
        setModelConfigStatus('error');
        setModelConfigError(e?.message || String(e));
      }
    },
    [authenticated, getAuthHeaders],
  );

  const handleRetryModelConfig = useCallback(() => {
    setModelConfigStatus('loading');
    setModelConfigError('');
    void fetchModelConfig();
  }, [fetchModelConfig]);

  useEffect(() => {
    if (!authenticated) {
      modelConfigRequestSeqRef.current += 1;
      setModelConfigSnapshot(createEmptyModelConfigSnapshot());
      setModelConfigStatus('idle');
      setModelConfigError('');
      return;
    }
    const ac = new AbortController();
    setModelConfigStatus('loading');
    setModelConfigError('');
    void fetchModelConfig({ signal: ac.signal });
    return () => ac.abort();
  }, [authenticated, user?.user_id, user?.id, fetchModelConfig]);

  useEffect(() => {
    if (!authenticated) return;
    const onRefresh = () => {
      void fetchModelConfig({ silent: true });
    };
    window.addEventListener(FLOPS_MODELS_CONFIG_REFRESH_EVENT, onRefresh);
    return () => window.removeEventListener(FLOPS_MODELS_CONFIG_REFRESH_EVENT, onRefresh);
  }, [authenticated, fetchModelConfig]);

  useEffect(() => {
    const onStorage = (e) => {
      if (!e.key || e.key === 'flops_public_language') {
        setLandingLang(resolveLandingLanguage());
      }
    };
    window.addEventListener('storage', onStorage);
    return () => window.removeEventListener('storage', onStorage);
  }, []);

  const modelLandingState = useMemo(
    () =>
      deriveModelLandingState({
        authenticated,
        fetchStatus: modelConfigStatus,
        fetchError: modelConfigError,
        snapshot: modelConfigSnapshot,
      }),
    [authenticated, modelConfigStatus, modelConfigError, modelConfigSnapshot],
  );

  const wasInSettingsPathRef = useRef(false);
  useEffect(() => {
    const inSettings = (location.pathname || '').startsWith('/settings');
    if (wasInSettingsPathRef.current && !inSettings && authenticated && modelLandingState.kind !== 'ready') {
      void fetchModelConfig({ silent: true });
    }
    wasInSettingsPathRef.current = inSettings;
  }, [location.pathname, authenticated, modelLandingState.kind, fetchModelConfig]);

  const modelOptions = useMemo(() => {
    const am = modelConfigSnapshot.available_models || {};
    const entries = Object.entries(am);
    if (entries.length > 0) {
      return entries
        .filter(([, v]) => typeof v === 'string' && v.trim())
        .map(([label, modelId]) => ({ label: label || modelId, value: modelId.trim() }))
        .sort((a, b) => a.label.localeCompare(b.label, 'zh-CN'));
    }
    const sel = modelConfigSnapshot.selected_model;
    if (typeof sel === 'string' && sel.trim()) {
      return [
        {
          label: modelConfigSnapshot.selected_model_label || sel.trim(),
          value: sel.trim(),
        },
      ];
    }
    return [];
  }, [modelConfigSnapshot]);

  /** 当前生效的模型（对话级）：开了对话用该对话的 model；草稿（无对话）用用户默认模型。
   *  对话的 model 已不在可切换列表（如供应商被移出 allowlist）时回退用户默认——与后端 get_conversation_model 一致。 */
  const effectiveSelectedModel = useMemo(() => {
    const userDefault = modelConfigSnapshot.selected_model || '';
    if (!conversationId) return userDefault;
    const convModel = String(conversation?.model || '').trim();
    if (convModel && modelOptions.some((o) => o.value === convModel)) return convModel;
    return userDefault;
  }, [conversationId, conversation, modelConfigSnapshot.selected_model, modelOptions]);

  const selectedModelLabel = useMemo(() => {
    const sel = effectiveSelectedModel;
    if (!sel) return '模型';
    const found = modelOptions.find((o) => o.value === sel);
    if (found) return found.label;
    return modelConfigSnapshot.selected_model_label || sel;
  }, [effectiveSelectedModel, modelConfigSnapshot, modelOptions]);

  /** 当前模型是否能看图：与后端 _strip_image_url_parts_for_nonvision_model 同口径判定，
   *  据此决定历史消息里的图片是渲染缩略图还是「图片已隐藏」占位卡片。
   *  能力表尚未加载（空）时按支持处理，避免首屏把图闪成占位。 */
  const selectedModelVisionSupported = useMemo(() => {
    const capsMap = modelConfigSnapshot.model_capabilities;
    if (!capsMap || typeof capsMap !== 'object' || Object.keys(capsMap).length === 0) return true;
    return modelSupportsVision(capsMap, effectiveSelectedModel);
  }, [modelConfigSnapshot.model_capabilities, effectiveSelectedModel]);

  /** 当前生效模型在 thinking 维度可下发的强度档（由 server /models/config 返回）。 */
  const currentThinkingStrengths = useMemo(() => {
    const sel = effectiveSelectedModel;
    if (!sel) return null;
    const m = modelConfigSnapshot.model_thinking_strengths || {};
    const arr = m[marketIdOf(sel)];
    // null 表示目录暂缺；[] 才是已明确没有可用档位。两者都不改写用户偏好。
    return Array.isArray(arr) ? arr : null;
  }, [effectiveSelectedModel, modelConfigSnapshot]);

  /** 该模型的"最贴近 auto"默认强度：adaptive > medium > high > low > enabled。
   *  挑不出的（如纯 always-on / 不支持 thinking）返回 null。 */
  const defaultThinkingStrength = useMemo(() => {
    const arr = currentThinkingStrengths || [];
    for (const s of ['adaptive', 'medium', 'high', 'low', 'enabled']) {
      if (arr.includes(s)) return s;
    }
    return null;
  }, [currentThinkingStrengths]);

  const { thinkingStrength, setThinkingStrength, adoptDraftThinkingStrength } = useThinkingStrength({
    apiBase: API_BASE,
    userId: authenticated ? user?.id : null,
    conversationId,
    // 路由刚切换、会话还没返回时，不以旧会话的模型读写新会话偏好。
    modelId: conversationId && conversation?.id !== conversationId ? '' : effectiveSelectedModel,
    supportedStrengths: currentThinkingStrengths,
    defaultStrength: defaultThinkingStrength,
  });

  /** 当前完整模型（含 owner）在账号目录中声明可用的加速档（null=目录暂缺/旧后端；[]=已确认无加速档）。 */
  const currentSpeedModes = useMemo(() => {
    const sel = effectiveSelectedModel;
    if (!sel) return null;
    const m = modelConfigSnapshot.model_speed_modes;
    if (!m || typeof m !== 'object') return null;
    const arr = m[sel];
    return Array.isArray(arr) ? arr : [];
  }, [effectiveSelectedModel, modelConfigSnapshot]);

  const {
    speedPreference,
    setSpeedPreference,
    adoptDraftSpeedPreference,
    unavailableSpeedPreference,
  } = useSpeedPreference({
    apiBase: API_BASE,
    userId: authenticated ? user?.id : null,
    conversationId,
    modelId: conversationId && conversation?.id !== conversationId ? '' : effectiveSelectedModel,
    supportedSpeedModes: currentSpeedModes,
  });

  const handleSelectModel = useCallback(
    async (modelId) => {
      const model = String(modelId || '').trim();
      if (!model) return;
      setModelMenuOpen(false);
      const cid = String(conversationId || '').trim();
      // 开了对话：只改这个对话的模型（对话级覆盖，可中途切换），不动用户默认
      if (cid) {
        const prevModel = String(conversation?.model || '').trim();
        if (model === prevModel) return;
        setConversation((c) => (c ? { ...c, model } : c));
        try {
          const res = await fetch(`${API_BASE}/models/select`, {
            method: 'POST',
            headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
            body: JSON.stringify({ model, conversation_id: cid }),
          });
          if (!res.ok) {
            const errText = await res.text().catch(() => '');
            throw new Error(errText || `HTTP ${res.status}`);
          }
          const data = await res.json();
          const sel = typeof data?.conversation_model === 'string' ? data.conversation_model : model;
          setConversation((c) => (c ? { ...c, model: sel } : c));
          // 价格表等全局映射顺带刷新（若返回），其余对话级状态不动
          if (data?.model_price_reference && typeof data.model_price_reference === 'object') {
            setModelConfigSnapshot((s) => ({ ...s, model_price_reference: data.model_price_reference }));
          }
        } catch (e) {
          console.error(e);
          setConversation((c) => (c ? { ...c, model: prevModel } : c));
        }
        return;
      }
      // 草稿（无对话）：改用户默认模型——它会成为新对话创建时的种子
      if (model === modelConfigSnapshot.selected_model) return;
      const snapshotBefore = modelConfigSnapshot;
      const opt = modelOptions.find((o) => o.value === model);
      setModelConfigSnapshot((s) => ({
        ...s,
        selected_model: model,
        selected_model_label: opt?.label ?? s.selected_model_label,
      }));
      try {
        const res = await fetch(`${API_BASE}/models/select`, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ model }),
        });
        if (!res.ok) {
          const errText = await res.text().catch(() => '');
          throw new Error(errText || `HTTP ${res.status}`);
        }
        const data = await res.json();
        setModelConfigSnapshot((s) => mergeSelectModelConfigSnapshot(s, data, model, opt?.label));
      } catch (e) {
        console.error(e);
        setModelConfigSnapshot(snapshotBefore);
      }
    },
    [conversationId, conversation, modelConfigSnapshot, modelOptions, getAuthHeaders],
  );

  const agentPickerOptions = useMemo(
    () => agentIds.map((id) => ({ value: id, label: formatAgentDisplayLabel(id) })),
    [agentIds],
  );

  const conversationAttachmentsMap = useMemo(() => {
    const list = Array.isArray(conversation?.attachments) ? conversation.attachments : [];
    if (list.length === 0) return null;
    const m = new Map();
    for (const att of list) {
      if (!att || typeof att !== 'object') continue;
      const url = String(att.url || '').trim();
      if (!url) continue;
      if (!m.has(url)) m.set(url, att);
    }
    return m.size > 0 ? m : null;
  }, [conversation?.attachments]);

  // 工具卡片右键「复制诊断信息」：与对话级诊断同格式的 blob，额外带定位字段（消息 index、
  // block index、tool_call_id、tool_name、status…）。cardKey 形如 msg-tool-<msgIdx>-<blockIdx>。
  const buildToolDiag = useCallback(({ block, cardKey } = {}) => {
    try {
      const convId = String(conversation?.id || conversationId || '').trim();
      // cardKey 两种形态：持久化 msg-<msgIdx>-tool-<blockIdx>；直播中 stream-tool-<blockIdx>
      // 或 stream-cont-tool-<blockIdx>。解析出 index；原始 card_key 始终带上作为兜底定位
      //（tool_call_id 才是最可靠的锚）。
      const mk = String(cardKey || '');
      let messageIndex = null;
      let blockIndex = null;
      let liveStreaming = false;
      let mm;
      if ((mm = mk.match(/^msg-(\d+)-tool-(\d+)$/))) {
        messageIndex = Number(mm[1]);
        blockIndex = Number(mm[2]);
      } else if ((mm = mk.match(/^stream(?:-cont)?-tool-(\d+)$/))) {
        blockIndex = Number(mm[1]);
        liveStreaming = true;
      }
      const { userId } = authStorage.get() || {};
      const payload = {
        schema_version: 1,
        kind: 'tool_call',
        conv_id: convId || null,
        user_id: userId || null,
        bound_agent_id: String(conversation?.bound_agent_id || '').trim() || null,
        exported_at: new Date().toISOString(),
        card_key: mk || null,
        message_index: messageIndex,
        block_index: blockIndex,
        tool_name: block?.tool_name || null,
        tool_status: block?.status || null,
        tool_call_id: block?.tool_call_id || null,
      };
      if (liveStreaming) payload.live_streaming = true;
      if (Number.isInteger(block?.index)) payload.tool_block_index = block.index;
      if (conversation?.encrypted && convId) {
        const kConv = getCachedKConv(convId);
        if (kConv) payload.k_conv_b64 = bytesToBase64(kConv);
      }
      return encodeDiagBlob(payload);
    } catch (e) {
      console.error('[diag] build tool diag failed:', e);
      return null;
    }
  }, [conversation, conversationId]);

  const openConversationInfoFromHeader = useCallback(() => {
    if (!conversationId || conversationFetchLoading || !conversation) return;
    setConversationInfoSummary({
      id: conversation.id || conversationId,
      title: conversation.title,
      created_at: conversation.created_at,
      updated_at: conversation.updated_at,
      message_count: Array.isArray(conversation.messages) ? conversation.messages.length : undefined,
      bound_agent_id: conversation.bound_agent_id,
      agent_profile: conversation.agent_profile,
      memory_impressions: conversation.memory_impressions,
      encrypted: Boolean(conversation.encrypted),
    });
  }, [conversationId, conversationFetchLoading, conversation]);

  /**
   * 顶栏标题原地编辑后保存：POST /api/conversations/{id}/title。
   * 成功后 server 会在 conv meta 上打 title_user_set=true，自动起名 agent 从此跳过此对话。
   * EditableTitle 约定：throw 即触发回滚到上一次保存值（见 EditableTitle.jsx handleSave catch）。
   */
  const handleSaveConvTitle = useCallback(
    async (newTitle) => {
      const cid = conversationId;
      if (!cid || !conversation) throw new Error('对话未就绪');
      const trimmed = String(newTitle || '').trim();
      if (!trimmed) throw new Error('标题不能为空');

      const body = { title: trimmed };
      if (conversation.encrypted) {
        const kc = getCachedKConv(cid);
        if (!kc) throw new Error('加密对话需要本机 K_conv 才能改名');
        try {
          const pub = await getTransportPubkey();
          body.k_conv_wire = wrapKConvForWire(kc, pub);
        } catch {
          throw new Error('加密对话改名失败：本机无法包装密钥');
        }
      }
      const res = await fetch(`${API_BASE}/conversations/${encodeURIComponent(cid)}/title`, {
        method: 'POST',
        headers: withClientInstanceHeader({
          ...getAuthHeaders(),
          'Content-Type': 'application/json',
        }),
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        let detail = '';
        try { detail = (await res.json()).detail || ''; } catch { /* ignore */ }
        throw new Error(detail || `保存标题失败 (${res.status})`);
      }
      setConversation((prev) => (prev ? { ...prev, title: trimmed, title_user_set: true } : prev));
      // 侧栏 ConversationList 监听这俩事件刷新列表（详见 ConversationList.jsx useEffect）
      try {
        window.dispatchEvent(new CustomEvent('conversation-updated', { detail: { id: cid } }));
      } catch { /* ignore */ }
    },
    [conversationId, conversation, getAuthHeaders],
  );

  /**
   * 从一个已存在的对话整段 fork 出一个新对话 (续聊)。
   *
   * 加密对话: 客户端现场生成 K_child, 用 transport.pub 包好 K_parent + K_child
   * 上送; server 解出来在内存里把消息密文从 K_parent 重加密到 K_child 后落库
   * (lifecycle 同 chat_v2)。明文对话: 不带 wire 参数, 只发新 plain title。
   *
   * convOverride 用于"从列表行而非当前 conv"触发: 调用方传一个最小 conv 对象
   * { id, title, encrypted, k_conv_blob } 即可; 当前 conv 触发时传 undefined。
   *
   * 成功后: 缓存 K_child / navigate 到新 cid。
   */
  const handleContinueConversation = useCallback(
    async (convOverride, targetWin) => {
      // targetWin：调用方（确认弹窗）在用户手势内预开的空白标签页，规避 await 后 window.open
      // 被弹窗拦截；任一失败路径都要把它关掉，成功则把它导航到新对话。
      const failWin = () => { try { targetWin?.close(); } catch { /* ignore */ } };
      const src = convOverride || conversation;
      const srcId = src?.id || (convOverride ? null : conversationId);
      if (!srcId) {
        alert('对话未就绪，无法续聊');
        failWin();
        return null;
      }
      const srcTitle = (src?.title || '').trim() || '新对话';
      const newTitle = `${srcTitle}（续）`;
      const srcEncrypted = Boolean(src?.encrypted);

      const body = {};
      let _kChildBytesForCache = null;
      if (srcEncrypted) {
        // 加密路径: 需要 K_parent (本机缓存或从 k_conv_blob 派生) + 现场生成 K_child
        let kParent = getCachedKConv(srcId);
        if (!kParent) {
          const blob = src?.k_conv_blob;
          if (!blob) {
            alert('加密对话续聊失败：本机缺少 K_conv 且 conv 无 k_conv_blob');
            failWin();
            return null;
          }
          try {
            const kUserStr = window.localStorage?.getItem('flops_kUser');
            if (!kUserStr) throw new Error('本机无 K_user，请重新登录');
            kParent = deriveKConvFromBlob(blob, base64ToBytes(kUserStr));
            setCachedKConv(srcId, kParent);
          } catch (e) {
            alert(`加密对话续聊失败：派生 K_parent 失败：${e?.message || e}`);
            failWin();
            return null;
          }
        }

        try {
          const kUserStr = window.localStorage?.getItem('flops_kUser');
          if (!kUserStr) throw new Error('本机无 K_user，请重新登录');
          const kUserBytes = base64ToBytes(kUserStr);
          const { kConvBytes, kConvBlobB64 } = generateKConvAndBlob(kUserBytes);
          _kChildBytesForCache = kConvBytes;
          const pub = await getTransportPubkey();
          body.k_parent_wire = wrapKConvForWire(kParent, pub);
          body.k_child_wire = wrapKConvForWire(kConvBytes, pub);
          body.k_child_blob = kConvBlobB64;
          body.wrapped_parent_kconv = wrapParentKConv(kParent, kConvBytes);
          body.new_title_ciphertext = encryptTitleWithKConv(newTitle, kConvBytes);
          // 源 title 在 K_child 下重加密的快照，给 child UI 渲染"来自 X" tag 用
          // （源后改名不跟随；缺这个字段则 UI 退化为"由其它对话续聊而来"占位）
          if (srcTitle) {
            try {
              body.source_title_ciphertext = encryptTitleWithKConv(srcTitle, kConvBytes);
            } catch { /* ignore — UI 退化为占位 */ }
          }
        } catch (e) {
          alert(`加密对话续聊失败：${e?.message || e}`);
          failWin();
          return null;
        }
      } else {
        body.new_title = newTitle;
      }

      let newConv = null;
      try {
        const res = await fetch(
          `${API_BASE}/conversations/${encodeURIComponent(srcId)}/continue`,
          {
            method: 'POST',
            headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
          },
        );
        if (!res.ok) {
          let detail = '';
          try { detail = (await res.json()).detail || ''; } catch { /* ignore */ }
          throw new Error(detail || `续聊失败 (${res.status})`);
        }
        newConv = await res.json();
      } catch (e) {
        alert(`续聊失败：${e?.message || e}`);
        failWin();
        return null;
      }

      // 加密 child: K_child 立刻缓存, 跳转后无需重派
      if (srcEncrypted && _kChildBytesForCache && newConv?.id) {
        try { setCachedKConv(newConv.id, _kChildBytesForCache); } catch { /* ignore */ }
      }

      // 触发侧栏列表刷新
      try { window.dispatchEvent(new Event('conversation-updated')); } catch { /* ignore */ }

      // 在新标签页打开新分支对话（原页不跳转）。加密 child 的 K_conv 新标签会从
      // 持久化的 k_child_blob 现场派生，不依赖本页内存缓存。
      if (newConv?.id) {
        const url = `/c/${encodeURIComponent(newConv.id)}`;
        if (targetWin) {
          try { targetWin.location.replace(url); } catch { window.open(url, '_blank', 'noopener,noreferrer'); }
        } else {
          window.open(url, '_blank', 'noopener,noreferrer');
        }
      } else {
        failWin();
      }
      return newConv;
    },
    [conversation, conversationId, getAuthHeaders],
  );

  /**
   * 续聊入口（侧栏行 / header ⋯ 菜单）统一先弹二次确认，避免误点 —— 该按钮紧挨
   * "复制诊断资料"等，容易点错。确认后才真正 fork（见 handleContinueConversation）。
   */
  const requestContinueConversation = useCallback(
    (convOverride) => {
      const src = convOverride || conversation;
      const srcId = src?.id || (convOverride ? null : conversationId);
      if (!srcId) {
        alert('对话未就绪，无法续聊');
        return;
      }
      const messageCount = typeof src?.message_count === 'number'
        ? src.message_count
        : (Array.isArray(src?.messages) ? src.messages.length : null);
      setBranchConfirmRequest({
        convOverride: convOverride || null,
        title: (src?.title || '').trim(),
        messageCount,
      });
    },
    [conversation, conversationId],
  );

  const conversationAttachmentsList = useMemo(
    () => (conversationAttachmentsMap ? Array.from(conversationAttachmentsMap.values()) : []),
    [conversationAttachmentsMap],
  );

  const composerAgentLabel = useMemo(() => {
    const fromProf = (conversation?.agent_profile?.display_name || '').trim();
    if (fromProf) return fromProf;
    if (conversationId) {
      const bound = String(conversation?.bound_agent_id || '').trim();
      return formatAgentDisplayLabel(bound || 'default');
    }
    const draftDn = (draftAgentProfile.display_name || '').trim();
    if (draftDn) return draftDn;
    return formatAgentDisplayLabel(draftAgentId);
  }, [
    conversationId,
    conversation?.bound_agent_id,
    conversation?.agent_profile?.display_name,
    draftAgentId,
    draftAgentProfile.display_name,
  ]);

  /** 每条助手气泡与流式占位左侧标题（与 composer 区 agent 标签一致） */
  const assistantBubbleName = composerAgentLabel;

  const handleSelectAgent = useCallback((agentId) => {
    const id = String(agentId || '').trim();
    if (!id) return;
    setDraftAgentId(id);
    setAgentMenuOpen(false);
  }, []);

  useEffect(() => {
    if (!modelMenuOpen && !agentMenuOpen) return;
    function handleDocumentPointerDown(event) {
      if (modelMenuOpen && modelMenuRef.current && !modelMenuRef.current.contains(event.target)) {
        setModelMenuOpen(false);
      }
      if (agentMenuOpen && agentMenuRef.current && !agentMenuRef.current.contains(event.target)) {
        setAgentMenuOpen(false);
      }
    }
    document.addEventListener('mousedown', handleDocumentPointerDown);
    return () => document.removeEventListener('mousedown', handleDocumentPointerDown);
  }, [modelMenuOpen, agentMenuOpen]);

  /** 切换路由会话时清掉「上一会话」的流式块与思考条，避免 sayMessage 的 assistant 块挂到新会话上（finally 在换页时可能故意不清 streaming 以免竞态） */
  useEffect(() => {
    messagesScrollBeforeComposerLayoutRef.current = null;
    setCurrentAssistantBlocks([]);
    setThinkingStatus('');
    setTrailingThinkingText(null);
    setStreamingFromResume(false);
    setAgentMenuOpen(false);
    if (skipOutboundStreamResetOnRouteRef.current) {
      skipOutboundStreamResetOnRouteRef.current = false;
    } else {
      setStreaming(false);
    }
  }, [conversationId]);

  useEffect(() => {
    return () => {
      // 与 skipOutboundStreamResetOnRouteRef 一致：首页首条消息 navigate 到 /c/:id 时勿中止刚发起的 outbound 流
      if (skipOutboundStreamResetOnRouteRef.current) return;
      outboundStreamAbortRef.current?.abort();
      outboundStreamAbortRef.current = null;
    };
  }, [conversationId]);

  /** 页面刷新或重新打开：服务端仍标记有进行中的 chat_v2 run 时，自动订阅并回放 + 续播 */
  useEffect(() => {
    const rid = conversation?.active_chat_v2_run_id;
    if (!authenticated || !conversationId || !rid) return;

    const effectConvId = conversationId;
    const ac = new AbortController();
    resumeStreamAbortRef.current = ac;
    let cancelled = false;
    const isRestoreActive = () => conversationIdRef.current === effectConvId && !cancelled;
    const thinkingHeartbeat = createThinkingHeartbeatController({
      onChange: (text) => {
        if (isRestoreActive()) setTrailingThinkingText(text);
      },
    });

    (async () => {
      setStreaming(true);
      setStreamingFromResume(true);
      setCurrentAssistantBlocks([]);
      setThinkingStatus('');
      setTrailingThinkingText(null);
      thinkingHeartbeat.beginRun({ resume: true });

      let v2RunId = rid;
      let replayFrom = 0;
      let reconnectAttempt = 0;
      let streamCompleted = false;
      let assistantMessageContent = '';
      let isNewStep = false;
      let localAssistantBlocks = [];
      /* 本 step 起点（最近一次 step_complete 之后 blocks 长度）；v2_step_rollback 时回滚到此处。 */
      let stepStartBlocksIdx = 0;

      const syncBlocks = () => {
        if (!isRestoreActive()) return;
        setCurrentAssistantBlocks([...localAssistantBlocks]);
      };

      const appendTextChunk = (chunk) => {
        if (!chunk) return;
        const last = localAssistantBlocks[localAssistantBlocks.length - 1];
        if (last && last.type === 'text') {
          last.content += chunk;
        } else {
          localAssistantBlocks = [...localAssistantBlocks, { type: 'text', content: chunk }];
        }
        syncBlocks();
      };

      const appendThinkingChunk = (chunk) => {
        if (!chunk) return;
        const last = localAssistantBlocks[localAssistantBlocks.length - 1];
        if (last && last.type === 'thinking' && !last.closed) {
          last.content += chunk;
        } else {
          localAssistantBlocks = [
            ...localAssistantBlocks,
            { type: 'thinking', content: chunk, closed: false, startedAt: Date.now() },
          ];
        }
        syncBlocks();
      };

      const closeOpenThinking = () => {
        const last = localAssistantBlocks[localAssistantBlocks.length - 1];
        if (last && last.type === 'thinking' && !last.closed) {
          last.closed = true;
          last.endedAt = Date.now();
          syncBlocks();
        }
      };

      const findLastToolByIndex = (index) => {
        for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
          if (localAssistantBlocks[i].type === 'tool' && localAssistantBlocks[i].index === index) return i;
        }
        return -1;
      };

      const upsertToolByIndex = (idx, name, patch) => {
        const i = findLastToolByIndex(idx);
        const existing = i >= 0 && localAssistantBlocks[i].status === 'completed';
        if (i >= 0 && !existing) {
          localAssistantBlocks[i] = { ...localAssistantBlocks[i], ...patch };
        } else {
          localAssistantBlocks = [
            ...localAssistantBlocks,
            {
              type: 'tool',
              index: idx,
              tool_name: name || '',
              status: 'pending',
              arguments: '',
              result: null,
              ...patch,
            },
          ];
        }
        syncBlocks();
      };

      const consumeReader = async (reader) => {
        const decoder = new TextDecoder('utf-8');
        let buffer = '';
        while (isRestoreActive()) {
          let readResult;
          try {
            readResult = await reader.read();
          } catch (err) {
            /* server reload / 网络断开：reader.read() 会抛 TypeError（NetworkError）。
               AbortError（切对话/手动停止）须让外层 catch 正确处理；其他错误静默退出，
               让外层 while 检查 streamCompleted=false 进入 subscribe_only + replay_from 重连。 */
            if (err?.name === 'AbortError') throw err;
            console.warn('[chat_v2 restore] reader interrupted, will reconnect:', err?.message || err);
            return;
          }
          const { done, value } = readResult;
          if (done) break;
          if (!value) continue;
          buffer += decoder.decode(value, { stream: true });
          let newlineIndex;
          while ((newlineIndex = buffer.indexOf('\n')) !== -1) {
            const line = buffer.slice(0, newlineIndex);
            buffer = buffer.slice(newlineIndex + 1);
            if (line.trim() === '') continue;
            if (!line.startsWith('data: ')) continue;
            try {
              const jsonStr = line.slice(6).trim();
              if (!jsonStr) continue;
              let data = JSON.parse(jsonStr);
              if (data && data.type === 'encrypted_chunk' && data.ciphertext) {
                const _kc = getCachedKConv(effectConvId);
                if (_kc) {
                  try {
                    const innerStr = decryptSseChunkLocal(`data: ${jsonStr}\n\n`, _kc);
                    if (innerStr && innerStr.startsWith('data: ')) {
                      data = JSON.parse(innerStr.slice(6).replace(/\n\n$/, '').trim());
                    }
                  } catch (e) { console.warn('[encrypted_chunk restore] decrypt failed:', e?.message || e); continue; }
                } else { console.warn('[encrypted_chunk restore] no cached K_conv'); continue; }
              }
              const isLiveFrame =
                typeof data._replay_from === 'number' && Number.isFinite(data._replay_from);
              const isReplayed =
                !isLiveFrame &&
                data.type !== 'v2_buffer_cursor' &&
                data.type !== 'v2_reload_pending';
              if (isLiveFrame) {
                replayFrom = data._replay_from;
              } else if (
                data.type === 'v2_buffer_cursor' &&
                typeof data.replay_from === 'number' &&
                Number.isFinite(data.replay_from)
              ) {
                replayFrom = data.replay_from;
              } else {
                replayFrom += 1;
              }
              thinkingHeartbeat.onEvent(data, { replayed: isReplayed });
              if (data.type === 'v2_run') {
                if (typeof data.run_id === 'string' && data.run_id) v2RunId = data.run_id;
                continue;
              }
              if (data.error) throw new Error(data.error);

              if (data.type === 'prefill_progress' || data.type === 'llm_call_end') {
                continue;
              } else if (data.type === 'llm_call_start') {
                if (!isReplayed && isRestoreActive()) flushSync(() => setThinkingStatus('thinking'));
              } else if (data.type === 'llm_retrying') {
                closeOpenThinking();
                if (stepStartBlocksIdx < localAssistantBlocks.length) {
                  localAssistantBlocks = localAssistantBlocks.slice(0, stepStartBlocksIdx);
                  if (isRestoreActive()) syncBlocks();
                }
                assistantMessageContent = '';
                isNewStep = true;
                if (isRestoreActive()) flushSync(() => setThinkingStatus('thinking'));
              } else if (data.type === 'provider_activity') {
                closeOpenThinking();
                localAssistantBlocks = mergeProviderActivity(localAssistantBlocks, data, stepStartBlocksIdx);
                syncBlocks();
              } else if (data.type === 'llm_attempt_reset' && data.reason === 'steer' && data.scope === 'reasoning') {
                localAssistantBlocks = resetSteeredAttempt(localAssistantBlocks, stepStartBlocksIdx);
                if (isRestoreActive()) flushSync(() => setThinkingStatus('thinking'));
                syncBlocks();
              } else if (data.type === 'thinking') {
                if (isRestoreActive()) flushSync(() => setThinkingStatus('thinking'));
              } else if (data.type === 'thinking_delta') {
                if (isRestoreActive()) flushSync(() => setThinkingStatus('thinking'));
                if (isNewStep) {
                  assistantMessageContent = '';
                  isNewStep = false;
                }
                appendThinkingChunk(typeof data.content === 'string' ? data.content : '');
              } else if (data.type === 'checking_tools') {
                if (isRestoreActive()) flushSync(() => setThinkingStatus('checking_tools'));
              } else if (data.type === 'tool_call_start') {
                closeOpenThinking();
                const idx = data.index ?? 0;
                flushSync(() => {
                  upsertToolByIndex(idx, data.name, {
                    tool_name: data.name || '',
                    status: 'pending',
                    arguments: '',
                    streaming_content: '',
                  });
                });
              } else if (data.type === 'tool_call_delta') {
                const idx = data.index ?? 0;
                const i = findLastToolByIndex(idx);
                if (i >= 0) {
                  localAssistantBlocks[i] = {
                    ...localAssistantBlocks[i],
                    arguments: (localAssistantBlocks[i].arguments || '') + (data.arguments_delta || ''),
                  };
                  syncBlocks();
                }
              } else if (data.type === 'tool_call_ready') {
                const idx = data.index ?? 0;
                upsertToolByIndex(idx, data.name, {
                  tool_name: data.name || '',
                  arguments: data.arguments ?? '{}',
                  status: 'waiting',
                });
              } else if (data.type === 'tool_call_executing') {
                const idx = data.index ?? 0;
                const i = findLastToolByIndex(idx);
                if (i >= 0) {
                  localAssistantBlocks[i] = { ...localAssistantBlocks[i], status: 'running' };
                  if (isRestoreActive()) setThinkingStatus('tool_running');
                  syncBlocks();
                }
              } else if (data.type === 'tool_call_done') {
                const idx = data.index ?? 0;
                const i = findLastToolByIndex(idx);
                if (i >= 0) {
                  localAssistantBlocks[i] = { ...localAssistantBlocks[i], status: 'completed' };
                  if (isRestoreActive()) setThinkingStatus('tool_result');
                  syncBlocks();
                }
              } else if (data.type === 'tool_start') {
                if (isRestoreActive()) setThinkingStatus('tool_running');
                const idx = data.index;
                const toolName = data.tool_name || '';
                const toolArgs = data.arguments ?? '{}';
                if (typeof idx === 'number') {
                  upsertToolByIndex(idx, toolName, {
                    status: 'running',
                    arguments: toolArgs,
                    streaming_content: '',
                  });
                } else {
                  localAssistantBlocks = [
                    ...localAssistantBlocks,
                    {
                      type: 'tool',
                      tool_name: toolName,
                      status: 'running',
                      arguments: toolArgs,
                      result: null,
                      streaming_content: '',
                    },
                  ];
                  syncBlocks();
                }
              } else if (data.type === 'tool_stream') {
                const chunk = typeof data.chunk === 'string' ? data.chunk : '';
                if (chunk) {
                  const toolName = data.tool_name || 'local_cursor_agent';
                  for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
                    const b = localAssistantBlocks[i];
                    if (b.type === 'tool' && (b.tool_name === toolName || b.name === toolName) && b.status === 'running') {
                      localAssistantBlocks[i] = {
                        ...b,
                        streaming_content: (b.streaming_content || '') + chunk,
                      };
                      break;
                    }
                  }
                  syncBlocks();
                }
              } else if (data.type === 'safety_confirmation_required') {
                if (isRestoreActive()) flushSync(() => setThinkingStatus('awaiting_safety_confirmation'));
                const toolName = data.tool_name || '';
                const convId = String(data.conversation_id || effectConvId || '').trim();
                const reviewPayload =
                  data.review && typeof data.review === 'object' && !Array.isArray(data.review)
                    ? { ...data.review }
                    : {};
                // 优先按 index 精准命中，避免并行多工具时落到错的卡上；老服务端不带 index 时回退按 tool_name 找
                let attachedIdx = -1;
                if (typeof data.index === 'number') {
                  const ix = findLastToolByIndex(data.index);
                  if (ix >= 0 && localAssistantBlocks[ix].type === 'tool') attachedIdx = ix;
                }
                if (attachedIdx < 0) {
                  for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
                    const b = localAssistantBlocks[i];
                    const canAttachSafety =
                      b.type === 'tool' &&
                      b.tool_name === toolName &&
                      (b.status === 'running' || b.status === 'waiting' || b.status === 'pending');
                    if (canAttachSafety) {
                      attachedIdx = i;
                      break;
                    }
                  }
                }
                if (attachedIdx >= 0) {
                  const b = localAssistantBlocks[attachedIdx];
                  const mergedResult = mergeToolBlockResultForSafetyEvent(b.result, data);
                  localAssistantBlocks[attachedIdx] = {
                    ...b,
                    status: 'awaiting_confirmation',
                    review_id: data.review_id || '',
                    conversation_id: convId,
                    review: reviewPayload,
                    cwd: data.cwd || b.cwd || '',
                    ...(mergedResult != null ? { result: mergedResult } : {}),
                  };
                }
                syncBlocks();
              } else if (data.type === 'tool_authorization_required') {
                attachAuthorizationToBlocks(localAssistantBlocks, data, findLastToolByIndex);
                syncBlocks();
              } else if (data.type === 'tool_result_chunk') {
                const idx = data.index ?? 0;
                const i = findLastToolByIndex(idx);
                if (i >= 0) {
                  const cur = localAssistantBlocks[i];
                  const result = mergeToolResultChunk(cur.result, data);
                  localAssistantBlocks[i] = { ...cur, result };
                  syncBlocks();
                }
              } else if (data.type === 'tool_result') {
                if (data.resumed && data.tool_call_id) {
                  completeSuspendedBlockByToolCallId(data.tool_call_id, data.result);
                }
                const idx = data.index;
                const toolStatusOk = (s) =>
                  s === 'running' || s === 'awaiting_confirmation' || s === 'confirming';
                if (typeof idx === 'number') {
                  const i = findLastToolByIndex(idx);
                  if (i >= 0 && toolStatusOk(localAssistantBlocks[i].status)) {
                    localAssistantBlocks[i] = {
                      ...localAssistantBlocks[i],
                      status: 'completed',
                      result: data.result,
                    };
                  }
                } else {
                  for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
                    const b = localAssistantBlocks[i];
                    if (
                      b.type === 'tool' &&
                      (b.tool_name === data.tool_name || b.name === data.tool_name) &&
                      toolStatusOk(b.status)
                    ) {
                      localAssistantBlocks[i] = { ...b, status: 'completed', result: data.result };
                      break;
                    }
                  }
                }
                if (isRestoreActive()) setThinkingStatus('tool_result');
                syncOpenedToolPackagesFromToolResult(data.tool_name, data.result);
                dispatchCowriterAnchorSubdocsRefreshForToolResult(data.tool_name, data.result);
                dispatchDocTitleUpdatedForToolResult(data.tool_name, data.result);
                syncBlocks();
              } else if (data.type === 'cowriter_layout') {
                applyCowriterLayoutFromServerPayload(data);
              } else if (data.type === 'history_revision') {
                void refetchConversationCanonical(data.conversation_id);
              } else if (data.type === 'user_injection') {
                // P2：服务端把「立刻穿插」消息流式推来 → 内联进当前流式工作块；撤掉本地乐观钉
                localAssistantBlocks = upsertInjection(localAssistantBlocks, data);
                syncBlocks();
                {
                  setLiveInjections((p) => reconcileInjections(p, [data]));
                }
              } else if (data.type === 'task_event') {
                // 后台任务事件：trigger 按稳定身份并入独立历史卡，injection 内联进当前流式工作块并去重
                if (data.arrival === 'trigger') {
                  setMessages((prev) => upsertTriggerTaskEventMessage(prev, data));
                } else {
                  localAssistantBlocks = upsertTaskEventBlock(localAssistantBlocks, data);
                  syncBlocks();
                }
              } else if (data.type === 'send_queue_trigger') {
                // P2：流式中途消费了待发队首作为新 trigger 用户回合 → 定格当前 assistant 回合
                //      + 加 user 气泡 + 重置流式累积块（done 再 re-fetch 纠正）+ 移除已消费待发条
                const _finBlocks = mergeDocumentBlocks(localAssistantBlocks);
                if (_finBlocks.length > 0 || (assistantMessageContent && assistantMessageContent.trim())) {
                  setMessages((prev) => [
                    ...prev,
                    { role: 'assistant', content: assistantMessageContent, blocks: _finBlocks, local_unverified: true },
                  ]);
                }
                {
                  // content 原样进消息（数组含 image_url 段时用户气泡才出得来图）；去重比对用抽出的纯文本
                  const _tc = normalizeQueueContent(data.content);
                  setMessages((prev) => mergeDeliveredInput(prev, { role: 'user', content: _tc, metadata: data.metadata || {}, arrival: 'trigger' }));
                  setSendQueue((q) => q.filter((it) => it.id !== data.metadata?.client_msg_id));
                }
                localAssistantBlocks = [];
                assistantMessageContent = '';
                stepStartBlocksIdx = 0;
                isNewStep = true;
                setCurrentAssistantBlocks([]);
              } else if (data.type === 'step_complete') {
                if (isRestoreActive()) flushSync(() => setThinkingStatus('thinking'));
                closeOpenThinking();
                isNewStep = true;
                stepStartBlocksIdx = localAssistantBlocks.length;
              } else if (data.type === 'v2_step_rollback') {
                /* server reload 后 resume worker 重跑当前 step 前发此事件——回滚本 step 已显示的
                   partial blocks（content / 进行中的 tool），避免 LLM 重生成内容与旧 partial 重复。 */
                if (stepStartBlocksIdx < localAssistantBlocks.length) {
                  localAssistantBlocks = localAssistantBlocks.slice(0, stepStartBlocksIdx);
                  if (isRestoreActive()) syncBlocks();
                }
                assistantMessageContent = '';
                isNewStep = true;
              } else if (data.type === 'v2_reload_pending') {
                /* server SIGTERM 前主动通知：nginx/TLS 在 close 信号传播上不可靠，靠应用层事件让 client
                   立刻退出本次 reader 并走 reconnect。setStreamingFromResume 触发 UI 显示「Resuming…」。 */
                console.warn('[chat_v2 restore] server reload pending, will reconnect:', data.message || '');
                if (isRestoreActive()) flushSync(() => {
                  setStreamingFromResume(true);
                  setReloadPending(true);
                });
                return;
              } else if (data.content) {
                if (isRestoreActive()) flushSync(() => setThinkingStatus(''));
                closeOpenThinking();
                if (isNewStep) {
                  assistantMessageContent = '';
                  isNewStep = false;
                }
                assistantMessageContent += data.content;
                appendTextChunk(data.content);
              } else if (data.type === 'context_usage') {
                if (data.context_usage && conversationIdRef.current === effectConvId && data.conversation_id === effectConvId) {
                  const next = chooseContextUsageSnapshot(data.context_usage, contextUsageRef.current, effectConvId);
                  contextUsageRef.current = next;
                  setConversation(prev => prev ? { ...prev, context_usage: next } : prev);
                }
              } else if (data.type === 'context_projection_l1') {
                // chat_stream 在真明文上算的上下文环真投影（E2E 会话唯一可信来源）。缓存并覆盖。
                if (
                  data.context_projection_l1 &&
                  conversationIdRef.current === effectConvId &&
                  data.conversation_id === effectConvId
                ) {
                  lastGoodProjectionRef.current = data.context_projection_l1;
                  setConversation((prev) =>
                    prev ? { ...prev, context_projection_l1: data.context_projection_l1 } : prev,
                  );
                }
              } else if (data.type === 'usage') {
                if (
                  data.usage_stats &&
                  conversationIdRef.current === effectConvId &&
                  data.conversation_id === effectConvId
                ) {
                  setConversation((prev) => {
                    const next = { ...(prev || {}), usage_stats: data.usage_stats };
                    if (data.usage_run) {
                      const ur = [...(prev?.usage_runs || [])];
                      const ix = ur.findIndex((r) => r.run_id === data.usage_run.run_id);
                      if (ix >= 0) ur[ix] = data.usage_run;
                      else ur.push(data.usage_run);
                      next.usage_runs = ur;
                    }
                    return next;
                  });
                }
              } else if (data.type === 'cancelled') {
                if (!isRestoreActive()) return;
                streamCompleted = true;
                setCurrentAssistantBlocks([]);
                setStreaming(false);
                setStreamingFromResume(false);
                setThinkingStatus('');
                setLoading(false);
                const reloadResponse = await fetch(buildConversationGetUrl(effectConvId), {
                  headers: getAuthHeaders(),
                });
                if (reloadResponse.ok && conversationIdRef.current === effectConvId) {
                  const updatedConv = await reloadResponse.json();
                  setConversation(withCachedProjection(updatedConv));
                  applyMessageWindowFromApiPayload(setMessageWindowMeta, updatedConv);
                  setMessages(rawMessagesToLocal(decryptIncomingMessagesIfNeeded(updatedConv).messages || []));
                  window.dispatchEvent(new Event('conversation-updated'));
                }
                return;
              } else if (data.type === 'suspended_awaiting_user') {
                // 本轮因等待用户确认/回答而挂起结束：结束流，但**保留 awaiting 卡**（不 reload 替换，
                // 否则冲掉 review_id/awaiting 态、卡片失去可操作性）。用户回应后服务端自主续起新 run。
                if (!isRestoreActive()) return;
                streamCompleted = true;
                setStreaming(false);
                setStreamingFromResume(false);
                setThinkingStatus('');
                setMessages((prev) => [...prev, { role: 'assistant', content: assistantMessageContent, blocks: mergeDocumentBlocks(localAssistantBlocks), local_unverified: true }]);
                setCurrentAssistantBlocks([]);
                return;
              } else if (data.done) {
                if (!isRestoreActive()) return;
                streamCompleted = true;
                setCurrentAssistantBlocks([]);
                setStreaming(false);
                setStreamingFromResume(false);
                setThinkingStatus('');
                if (data.send_queue_pending > 0) pendingAutoFireQueueRef.current = true;

                setMessages((prev) => [...prev, { role: 'assistant', content: assistantMessageContent, blocks: mergeDocumentBlocks(localAssistantBlocks), local_unverified: true }]);

                const reloadResponse = await fetch(buildConversationGetUrl(effectConvId), {
                  headers: getAuthHeaders(),
                });
                if (reloadResponse.ok) {
                  const updatedConv = await reloadResponse.json();
                  if (conversationIdRef.current === effectConvId) {
                    setConversation(withCachedProjection(updatedConv));
                    applyMessageWindowFromApiPayload(setMessageWindowMeta, updatedConv);
                    setMessages(rawMessagesToLocal(decryptIncomingMessagesIfNeeded(updatedConv).messages || []));
                    window.dispatchEvent(new Event('conversation-updated'));
                  }
                }
                return;
              }
            } catch (e) {
              console.error('解析 SSE 数据失败:', e, 'Line:', line);
            }
          }
          if (streamCompleted) return;
        }
        if (streamCompleted) return;
      };

      try {
        while (!streamCompleted && isRestoreActive()) {
          const isReconnect = reconnectAttempt > 0;
          const requestPayload = {
            subscribe_only: true,
            run_id: v2RunId,
            replay_from: isReconnect ? replayFrom : 0,
          };
          {
            const _kcSend = getCachedKConv(effectConvId);
            const _boundAgentId = String(conversation?.bound_agent_id || '').trim();
            const _kaSend = _boundAgentId ? _resolveKAgentForSend(conversation, _boundAgentId) : null;
            if (_kcSend || _kaSend) {
              try {
                const _pub = await getTransportPubkey();
                if (_kcSend) requestPayload.k_conv_wire = wrapKConvForWire(_kcSend, _pub);
                if (_kaSend) requestPayload.k_agent_wire = wrapKAgentForWire(_kaSend, _pub);
              } catch (e) {
                console.error('[encrypted chat_v2 restore] wrap K_conv/K_agent for wire failed:', e?.message || e);
                throw new Error('加密对话恢复失败：本机无法包装密钥');
              }
            }
          }
          let response;
          try {
            response = await fetch(`${API_BASE}/conversations/${effectConvId}/chat_v2`, {
              method: 'POST',
              headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
              body: JSON.stringify(requestPayload),
              signal: ac.signal,
            });
          } catch (fetchErr) {
            if (fetchErr?.name === 'AbortError') throw fetchErr;
            /* 重连阶段 server 还在起来时 fetch 直接抛 NetworkError；首次发起则透传给外层 catch。 */
            if (!isReconnect) throw fetchErr;
            console.warn(`[chat_v2 restore] reconnect fetch failed (attempt ${reconnectAttempt}):`, fetchErr?.message || fetchErr);
            reconnectAttempt += 1;
            if (reconnectAttempt > CHAT_V2_RECONNECT_MAX) throw new Error('恢复流重连次数已达上限（fetch）');
            await new Promise((r) => setTimeout(r, CHAT_V2_RECONNECT_DELAY_MS));
            continue;
          }
          if (!response.ok) {
            if (response.status === 404) {
              const again = await fetch(buildConversationGetUrl(effectConvId), { headers: getAuthHeaders() });
              if (again.ok && conversationIdRef.current === effectConvId) {
                const updatedConv = await again.json();
                setConversation(withCachedProjection(updatedConv));
                applyMessageWindowFromApiPayload(setMessageWindowMeta, updatedConv);
                setMessages(rawMessagesToLocal(decryptIncomingMessagesIfNeeded(updatedConv).messages || []));
              }
            }
            if (!isReconnect) throw new Error(`恢复流失败(${response.status})`);
            throw new Error(`恢复流重连失败(${response.status})`);
          }
          if (!response.body) throw new Error('流响应缺少 body');
          /* fetch 200：server 已恢复在线，清「服务器热更新中」banner（若之前 v2_reload_pending 设过） */
          setReloadPending(false);
          await consumeReader(response.body.getReader());
          if (streamCompleted || !isRestoreActive()) break;
          if (!v2RunId) throw new Error('流缺少 run_id');
          reconnectAttempt += 1;
          if (reconnectAttempt > CHAT_V2_RECONNECT_MAX) {
            throw new Error('恢复流重连次数已达上限');
          }
          await new Promise((r) => setTimeout(r, CHAT_V2_RECONNECT_DELAY_MS));
        }
      } catch (err) {
        if (err?.name === 'AbortError' || cancelled) return;
        console.error('恢复 chat_v2 流失败:', err);
        if (conversationIdRef.current !== effectConvId) return;
        const again = await fetch(buildConversationGetUrl(effectConvId), { headers: getAuthHeaders() });
        if (again.ok && conversationIdRef.current === effectConvId) {
          const updatedConv = await again.json();
          setConversation(withCachedProjection(updatedConv));
          applyMessageWindowFromApiPayload(setMessageWindowMeta, updatedConv);
          setMessages(rawMessagesToLocal(decryptIncomingMessagesIfNeeded(updatedConv).messages || []));
        }
      } finally {
        thinkingHeartbeat.dispose();
        if (!cancelled && conversationIdRef.current === effectConvId) {
          setStreaming(false);
          setStreamingFromResume(false);
          setCurrentAssistantBlocks([]);
          setThinkingStatus('');
          setTrailingThinkingText(null);
        }
      }
    })();

    return () => {
      cancelled = true;
      thinkingHeartbeat.dispose();
      resumeStreamAbortRef.current = null;
      ac.abort();
      setStreaming(false);
      setStreamingFromResume(false);
      setCurrentAssistantBlocks([]);
      setThinkingStatus('');
      setTrailingThinkingText(null);
    };
  }, [conversationId, conversation?.active_chat_v2_run_id, authenticated, getAuthHeaders, refetchConversationCanonical]);

  /**
   * 切会话 / 拉完列表 / 流式结束：绘制前瞬贴底，避免闪动。
   * 流式进行中：在同一 layout 阶段用已提交的 DOM 做 near-bottom + smooth，避免块内抢跑导致 scrollHeight 过时。
   */
  useLayoutEffect(() => {
    if (!getChatMessagesScrollEl(messagesEndRef)) return;
    // 上滚加载更早消息的 prepend：不滚底，位置交给 olderScrollRestoreRef 的锚点恢复
    if (suppressAutoScrollOnceRef.current) {
      suppressAutoScrollOnceRef.current = false;
      return;
    }
    // sendMessage 刚追加乐观 user 气泡：无视当前是否近底，强制贴底
    if (pendingSnapToEndRef.current) {
      pendingSnapToEndRef.current = false;
      snapChatThreadToEnd(messagesEndRef, virtualMessageListRef);
      return;
    }
    // 恢复流刷新后 scrollTop 常为 0，near-bottom 不成立，需与加载完成一样瞬贴底。
    if (conversationFetchLoading || !streaming || streamingFromResume) {
      snapChatThreadToEnd(messagesEndRef, virtualMessageListRef);
      return;
    }
    scrollThreadIfNearBottom(messagesEndRef, 'smooth');
  }, [
    conversationId,
    messages,
    currentAssistantBlocks,
    conversationFetchLoading,
    streaming,
    streamingFromResume,
    /* banner 出现/消失也参与一次 near-bottom + smooth 滚动，跟 FlopsDesktop 90f0942 行为一致 */
    reloadPending,
  ]);

  const postCancelConversation = useCallback(
    async (cid) => {
      if (!cid) return;
      try {
        const res = await fetch(`${API_BASE}/conversations/${cid}/cancel`, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({}),
        });
        if (!res.ok) await res.json().catch(() => ({}));
      } catch {
        /* ignore */
      }
    },
    [getAuthHeaders],
  );

  const handleStopCurrentRun = useCallback(async () => {
    if (!loading && !streaming) return;
    const cid = conversationIdRef.current;
    manualStopRef.current = true;

    const snapshotBlocks = [...currentAssistantBlocks];
    const snapshotText = snapshotBlocks
      .filter((b) => b.type === 'text')
      .map((b) => b.content)
      .join('');

    if (snapshotBlocks.length > 0 || (snapshotText && snapshotText.trim())) {
      const stopNote = '[用户手动打断回复]';
      const text = (snapshotText || '').trim();
      const stoppedContent = text ? `${text}\n\n${stopNote}` : stopNote;
      const rawStoppedBlocks =
        snapshotBlocks.length > 0
          ? [...snapshotBlocks, { type: 'text', content: stopNote }]
          : [{ type: 'text', content: stopNote }];
      flushSync(() => {
        setMessages((prev) => [
          ...prev,
          {
            role: 'assistant',
            content: stoppedContent,
            blocks: mergeDocumentBlocks(rawStoppedBlocks),
            local_unverified: true,
          },
        ]);
      });
    }

    outboundStreamAbortRef.current?.abort();
    resumeStreamAbortRef.current?.abort();
    audioSubRef.current?.stopPlayback(); // 用户主动停止：静音当前语音，保持订阅

    if (cid) {
      await postCancelConversation(cid);
    }

    setLoading(false);
    setStreaming(false);
    setStreamingFromResume(false);
    setCurrentAssistantBlocks([]);
    setThinkingStatus('');
    setTrailingThinkingText(null);
    manualStopRef.current = false;
    window.dispatchEvent(new Event('conversation-updated'));
  }, [loading, streaming, currentAssistantBlocks, postCancelConversation]);

  const sendMessage = async (opts) => {
    if (!composerAccessRef.current.canAct || composerAccessRef.current.scope !== composerScope) return;
    const isContinueAgent = Boolean(opts && opts.continueAgent);
    /*
     * 编辑器是真相源：composerRef.current.getText() 已包含 /slug 前缀（来自 skill-pill）和 @mention（来自 ref-pill）。
     * 不再有「先组合 input + activeSkillToken + pendingRefs」这一路径。
     * continue_agent 走服务端静默续写，不增可见 user。
     */
    // overrideText：程序化发一条消息（如 ask_user_question 选项点选的答案、兜底续发认领的待发队首），
    // 不读 composer、不带 composer 附件/引用，也不清空用户草稿。
    // overrideContent 是待发队列里存的原始 content（可能是含 image_url 段的多模态数组）——有它就原样
    // 重发，否则退回 overrideText 纯文本。
    const isOverride =
      !isContinueAgent &&
      Boolean(opts) &&
      (typeof opts.overrideText === 'string' || Array.isArray(opts.overrideContent));
    const overrideContent = isOverride ? normalizeQueueContent(opts.overrideContent) : '';
    const hasOverrideContentArray = Array.isArray(overrideContent) && overrideContent.length > 0;
    const editorText = isContinueAgent
      ? ''
      : isOverride
        ? (hasOverrideContentArray ? extractQueueText(overrideContent) : opts.overrideText || '')
        : (composerRef.current?.getText() || '');
    if (!isContinueAgent && !isOverride && composerRef.current?.hasPendingRefs?.()) return;
    const editorRefKeys = (isContinueAgent || isOverride) ? [] : (composerRef.current?.getRefKeys() || []);
    const textPart = editorText.trim();
    const filesSnapshot = (isContinueAgent || isOverride) ? [] : [...pendingAttachments];
    const readyItems = (isContinueAgent || isOverride) ? [] : getReadyAttachmentsForSend(filesSnapshot);
    const hasReadyAttachments = readyItems.length > 0;
    /* 按编辑器节点顺序回填完整 RefData；map 里查不到的（不应发生）跳过 */
    const refsSnapshot = isContinueAgent
      ? []
      : isOverride
        ? (Array.isArray(opts.overrideRefs)
            ? opts.overrideRefs.filter((r) => r && typeof r === 'object')
            : [])
        : editorRefKeys
            .map((k) => refDataByKeyRef.current.get(k))
            .filter((r) => r && typeof r === 'object');
    const hasRefs = refsSnapshot.length > 0;
    const directSubagentCheck =
      isContinueAgent || isOverride
        ? { intercept: false }
        : (await directSubagentRef.current?.prepareSubmissionAsync?.({
            rawPrompt: editorText,
            hasAttachments: filesSnapshot.length > 0,
          })) || { intercept: false };
    if (directSubagentCheck.intercept && !directSubagentCheck.ok) {
      return;
    }
    const directSubagentPayload =
      directSubagentCheck.intercept && directSubagentCheck.ok
        ? directSubagentCheck.direct_subagent
        : (opts?.directSubagent || null);
    const slashSkillPayload = directSubagentPayload
      ? null
      : (opts?.slashSkill || (!isOverride ? buildSlashSkillPayload(composerRef.current?.getSkillTarget?.()) : null));

    if (isContinueAgent) {
      if (!conversationId || loading || streaming) return;
    } else {
      if ((!textPart && !hasReadyAttachments && !hasRefs && !directSubagentPayload && !slashSkillPayload) || loading || streaming) return;
      if (!isOverride && !directSubagentPayload && modelLandingState.needsSetup) {
        handleOpenModelSettings(modelLandingState.primaryAction || 'models');
        return;
      }
      if (filesSnapshot.some((a) => a.status === 'uploading')) {
        alert('附件仍在上传，请稍候再发送');
        return;
      }
      if (filesSnapshot.some((a) => a.status === 'error')) {
        alert('有附件上传失败，请移除后再发送');
        return;
      }
      if (filesSnapshot.length > 0 && !hasReadyAttachments) {
        alert('请等待附件上传完成');
        return;
      }
    }

    setLoading(true);
    setCurrentAssistantBlocks([]);
    setThinkingStatus('thinking');
    setTrailingThinkingText(null);

    // 认领续发：队列里存的 content 原样重发（含图片段），不经 buildChatOutboundMessage 重拼
    const userMessage = isContinueAgent
      ? null
      : directSubagentCheck.intercept && directSubagentCheck.ok
        ? directSubagentCheck.displayMessage
        : hasOverrideContentArray
          ? overrideContent
          : buildChatOutboundMessage(textPart, readyItems);

    const sendThinkingStrength = opts && Object.prototype.hasOwnProperty.call(opts, 'thinkingStrength')
      ? opts.thinkingStrength : thinkingStrength;
    const sendSpeedPreference = opts && Object.prototype.hasOwnProperty.call(opts, 'speedPreference')
      ? opts.speedPreference : speedPreference;
    const sendSpeedField =
      sendSpeedPreference && sendSpeedPreference !== 'standard'
        ? { speed_preference: sendSpeedPreference }
        : {};
    const clientMessageId = opts?.clientMsgId || crypto.randomUUID();
    if (!isContinueAgent) startInputPresentation({ id: clientMessageId, content: userMessage, refs: refsSnapshot,
      conversationId, direct: true, thinkingStrength: sendThinkingStrength, speedPreference: sendSpeedPreference,
      historyLength: opts?.historyLength ?? messages.length,
      clearComposer: () => { if (!isOverride) {
        composerRef.current?.clear(); refDataByKeyRef.current = new Map(); clearPendingAttachments();
        if (directSubagentPayload) directSubagentRef.current?.resetAll();
      } },
      publish: snapshot => setDirectInputs(current => [
        ...current.filter(item => item.id !== snapshot.id),
        directSubagentPayload
          ? {
              ...snapshot,
              metadata: {
                ...(snapshot.metadata || {}),
                direct_subagent: directSubagentPayload,
                direct_subagent_kind: DIRECT_SUBAGENT_SOURCE,
              },
            }
          : slashSkillPayload
            ? {
                ...snapshot,
                metadata: {
                  ...(snapshot.metadata || {}),
                  slash_skill: slashSkillPayload,
                },
              }
            : snapshot,
      ]),
    });
    let currentConversationId = conversationId;
    // 首条消息走 POST /api/conversations 创建会话后，setConversation(newConv) 的 React state
    // 更新是异步的；本函数闭包里的 conversation 仍指向 null/旧值。下面 chat_v2 发送时计算
    // _boundAgentId / _resolveKAgentForSend 都要从对话对象取，所以这里 hoist 一个本地 ref
    // 在 create 分支里立刻指向 newConv，发送侧用 (currentConversationObj || conversation) 兜底。
    // 不修这条会导致首条消息的 chat_v2 漏发 k_agent_wire → server 400（第二次发送 state 更上
    // 才成功）。
    let currentConversationObj = null;

    if (!isContinueAgent && !currentConversationId) {
      try {
        const pendingPid = (() => {
          const v = pendingNewChatFlowtaskProjectIdRef.current;
          return typeof v === 'string' && v.trim() ? v.trim() : null;
        })();
        const pendingFid = (() => {
          const v = pendingNewChatFlowtaskFolderIdRef.current;
          return typeof v === 'string' && v.trim() ? v.trim() : null;
        })();
        const createBodyObj = {};
        if (draftAgentId && typeof draftAgentId === 'string' && draftAgentId.trim()) {
          createBodyObj.bound_agent_id = draftAgentId.trim();
        }
        if (pendingPid) {
          createBodyObj.flowtask_project_id = pendingPid;
          if (pendingFid) {
            createBodyObj.flowtask_folder_id = pendingFid;
          }
        }
        // 加密对话意图：菜单 "新建加密对话" → pendingNewChatEncryptedRef=true。
        // 这里现场生成 K_conv，用本机 K_user 包成 k_conv_blob 一起 POST，
        // server 落 meta.encrypted=true + meta.k_conv_blob，从此对话端到端加密。
        let _pendingKConvForCache = null;
        if (pendingNewChatEncryptedRef.current) {
          try {
            const kUserStr = window.localStorage?.getItem('flops_kUser');
            if (!kUserStr) throw new Error('本机无 K_user，请先重新登录');
            const kUserBytes = base64ToBytes(kUserStr);
            const { kConvBytes, kConvBlobB64 } = generateKConvAndBlob(kUserBytes);
            createBodyObj.encrypted = true;
            createBodyObj.k_conv_blob = kConvBlobB64;
            _pendingKConvForCache = kConvBytes;
          } catch (e) {
            pendingNewChatEncryptedRef.current = false;
            setDirectInputs(current => current.map(item => item.id === clientMessageId
              ? { ...item, pending: false, local_pending: true } : item));
            alert(`加密对话创建失败：${e?.message || e}`);
            setLoading(false);
            return;
          }
        }
        const createBody = JSON.stringify(createBodyObj);
        const createResponse = await fetch(`${API_BASE}/conversations`, {
          method: 'POST',
          headers: withClientInstanceHeader({
            ...getAuthHeaders(),
            'Content-Type': 'application/json',
          }),
          body: createBody,
        });
        if (!createResponse.ok) throw new Error('创建对话失败');
        const newConv = await createResponse.json();
        // 创建成功后清掉 pending 项目 / 文件夹 / 加密意图，避免影响后续创建
        pendingNewChatFlowtaskProjectIdRef.current = null;
        pendingNewChatFlowtaskFolderIdRef.current = null;
        pendingNewChatEncryptedRef.current = false;
        // 加密 conv 现场缓存 K_conv，下一步 chat_v2 立刻能用
        if (_pendingKConvForCache && newConv && newConv.id) {
          try { setCachedKConv(newConv.id, _pendingKConvForCache); } catch {}
        }
        // bound 加密 agent：从 newConv.agent_profile 派 K_agent 缓存
        // （这条 conv 没经过 loadConversation 就直接 chat_v2，否则会漏 K_agent 致 server 400）
        try {
          const prof = newConv && newConv.agent_profile;
          if (prof && prof.encrypted && prof.k_agent_blob && prof.agent_id) {
            const kUserStr = window.localStorage?.getItem('flops_kUser');
            if (kUserStr) {
              const kUserBytes = base64ToBytes(kUserStr);
              const kAgent = deriveKAgentFromBlob(prof.k_agent_blob, kUserBytes);
              setCachedKAgent(prof.agent_id, kAgent);
            }
          }
        } catch (e) { console.warn('[encrypted agent new-conv cache]', e); }
        currentConversationId = newConv.id;
        // 在路由切换前归属本次草稿的显式选择；首条请求仍使用发送时冻结的档位。
        adoptDraftThinkingStrength(currentConversationId);
        adoptDraftSpeedPreference(currentConversationId);
        setDirectInputs(current => current.map(item => item.id === clientMessageId
          ? { ...item, conversation_id: newConv.id } : item));
        currentConversationObj = newConv;
        setConversation(newConv);
        // 须在 navigate 之前设置：Router 可能同步提交路由，若 defer 晚于 navigate，loadConversation 会先发起阻塞 GET
        conversationIdRef.current = currentConversationId;
        skipOutboundStreamResetOnRouteRef.current = true;
        deferConversationGetUntilStreamDoneRef.current = currentConversationId;
        navigate(`/c/${currentConversationId}`, { replace: true });
        window.dispatchEvent(new Event('conversation-updated'));
      } catch (error) {
        setDirectInputs(current => current.map(item => item.id === clientMessageId
          ? { ...item, pending: false, local_pending: true } : item));
        console.error('创建对话失败:', error);
        setLoading(false);
        return;
      }
    }

    let pendingInputRecord = null;
    if (!isContinueAgent) {
      try {
        pendingInputRecord = retainInput(API_BASE, currentConversationId, {
          client_msg_id: clientMessageId, message: userMessage, ...(hasRefs ? { flops_refs: refsSnapshot } : {}),
          ...(directSubagentPayload ? { direct_subagent: directSubagentPayload } : {}),
          ...(slashSkillPayload ? { slash_skill: slashSkillPayload } : {}),
          ...(sendThinkingStrength ? { thinking_strength: sendThinkingStrength } : {}),
          ...sendSpeedField,
          _input_endpoint: 'chat_v2',
        }, Boolean((currentConversationObj || conversation)?.encrypted));
      } catch (error) {
        setDirectInputs(current => current.map(item => item.id === clientMessageId ? { ...item, pending: false, local_pending: true } : item));
        window.alert(error.message); setLoading(false); return;
      }
    }

    outboundStreamAbortRef.current?.abort();
    const streamAc = new AbortController();
    outboundStreamAbortRef.current = streamAc;
    const streamConvId = currentConversationId;
    const streamAlive = () =>
      conversationIdRef.current === streamConvId && !streamAc.signal.aborted;

    /* 发送即贴底：不管原来滚到哪都把视图带到最新一条。layout effect 消费一次后自清 */
    pendingSnapToEndRef.current = true;
    setStreaming(true);
    if (isContinueAgent) {
      setStreamingContinuesLastAssistant(true);
    }
    setStreamingFromResume(false);
    setCurrentAssistantBlocks([]);
    setTrailingThinkingText(null);
    const thinkingHeartbeat = createThinkingHeartbeatController({
      onChange: (text) => {
        if (streamAlive()) setTrailingThinkingText(text);
      },
    });
    thinkingHeartbeat.beginRun({ resume: false });

    let inputAccepted = false;
    try {
      let v2RunId = '';
      let replayFrom = 0;
      let reconnectAttempt = 0;
      let streamCompleted = false;
      let assistantMessageContent = '';
      let isNewStep = false;
      let localAssistantBlocks = [];
      /* 本 step 起点（最近一次 step_complete 之后 blocks 长度）；v2_step_rollback 时回滚到此处。 */
      let stepStartBlocksIdx = 0;

      const syncBlocks = () => {
        if (!streamAlive()) return;
        setCurrentAssistantBlocks([...localAssistantBlocks]);
      };

      const appendTextChunk = (chunk) => {
        if (!chunk) return;
        const last = localAssistantBlocks[localAssistantBlocks.length - 1];
        if (last && last.type === 'text') {
          last.content += chunk;
        } else {
          localAssistantBlocks = [...localAssistantBlocks, { type: 'text', content: chunk }];
        }
        syncBlocks();
      };

      const appendThinkingChunk = (chunk) => {
        if (!chunk) return;
        const last = localAssistantBlocks[localAssistantBlocks.length - 1];
        if (last && last.type === 'thinking' && !last.closed) {
          last.content += chunk;
        } else {
          localAssistantBlocks = [
            ...localAssistantBlocks,
            { type: 'thinking', content: chunk, closed: false, startedAt: Date.now() },
          ];
        }
        syncBlocks();
      };

      const closeOpenThinking = () => {
        const last = localAssistantBlocks[localAssistantBlocks.length - 1];
        if (last && last.type === 'thinking' && !last.closed) {
          last.closed = true;
          last.endedAt = Date.now();
          syncBlocks();
        }
      };

      const findLastToolByIndex = (index) => {
        for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
          if (localAssistantBlocks[i].type === 'tool' && localAssistantBlocks[i].index === index) return i;
        }
        return -1;
      };

      const upsertToolByIndex = (idx, name, patch) => {
        const i = findLastToolByIndex(idx);
        const existing = i >= 0 && localAssistantBlocks[i].status === 'completed';
        if (i >= 0 && !existing) {
          localAssistantBlocks[i] = { ...localAssistantBlocks[i], ...patch };
        } else {
          localAssistantBlocks = [
            ...localAssistantBlocks,
            {
              type: 'tool',
              index: idx,
              tool_name: name || '',
              status: 'pending',
              arguments: '',
              result: null,
              ...patch,
            },
          ];
        }
        syncBlocks();
      };

      const consumeReader = async (reader) => {
        const decoder = new TextDecoder('utf-8');
        let buffer = '';
        while (streamAlive()) {
          let readResult;
          try {
            readResult = await reader.read();
          } catch (err) {
            if (err?.name === 'AbortError') throw err;
            console.warn('[chat_v2 send] reader interrupted, will reconnect:', err?.message || err);
            return;
          }
          const { done, value } = readResult;
          if (done) break;
          if (!value) continue;
          buffer += decoder.decode(value, { stream: true });
          let newlineIndex;
          while ((newlineIndex = buffer.indexOf('\n')) !== -1) {
            const line = buffer.slice(0, newlineIndex);
            buffer = buffer.slice(newlineIndex + 1);
            if (line.trim() === '') continue;
            if (!line.startsWith('data: ')) continue;
            try {
              const jsonStr = line.slice(6).trim();
              if (!jsonStr) continue;
              let data = JSON.parse(jsonStr);
              // 加密 conv：把 {type:'encrypted_chunk',ciphertext} 用 K_conv 解出 inner JSON 再分发
              if (data && data.type === 'encrypted_chunk' && data.ciphertext) {
                const _kc = getCachedKConv(streamConvId);
                if (_kc) {
                  try {
                    const innerStr = decryptSseChunkLocal(`data: ${jsonStr}\n\n`, _kc);
                    if (innerStr && innerStr.startsWith('data: ')) {
                      data = JSON.parse(innerStr.slice(6).replace(/\n\n$/, '').trim());
                    }
                  } catch (e) { console.warn('[encrypted_chunk send] decrypt failed:', e?.message || e); continue; }
                } else { console.warn('[encrypted_chunk send] no cached K_conv'); continue; }
              }
              if (data.type === 'input_accepted' && pendingInputRecord) {
                pendingInputRecord.outbox.acknowledge(pendingInputRecord.scope, pendingInputRecord.id, data);
                inputAccepted = true;
                setDirectInputs(current => current.map(item => item.id === clientMessageId ? { ...item, pending: false, local_pending: false } : item));
                continue; // Admission control frames are not run-buffer cursor positions.
              }
              const isLiveFrame =
                typeof data._replay_from === 'number' && Number.isFinite(data._replay_from);
              const isReplayed =
                reconnectAttempt > 0 &&
                !isLiveFrame &&
                data.type !== 'v2_buffer_cursor' &&
                data.type !== 'v2_reload_pending';
              if (isLiveFrame) {
                replayFrom = data._replay_from;
              } else if (
                data.type === 'v2_buffer_cursor' &&
                typeof data.replay_from === 'number' &&
                Number.isFinite(data.replay_from)
              ) {
                replayFrom = data.replay_from;
              } else {
                replayFrom += 1;
              }
              thinkingHeartbeat.onEvent(data, { replayed: isReplayed });
              if (data.type === 'v2_run') {
                if (typeof data.run_id === 'string' && data.run_id) v2RunId = data.run_id;
                continue;
              }
              if (data.error) throw new Error(data.error);

              if (data.type === 'prefill_progress' || data.type === 'llm_call_end') {
                continue;
              } else if (data.type === 'llm_call_start') {
                if (!isReplayed && streamAlive()) flushSync(() => setThinkingStatus('thinking'));
              } else if (data.type === 'llm_retrying') {
                closeOpenThinking();
                if (stepStartBlocksIdx < localAssistantBlocks.length) {
                  localAssistantBlocks = localAssistantBlocks.slice(0, stepStartBlocksIdx);
                  if (streamAlive()) syncBlocks();
                }
                assistantMessageContent = '';
                isNewStep = true;
                if (streamAlive()) flushSync(() => setThinkingStatus('thinking'));
              } else if (data.type === 'provider_activity') {
                closeOpenThinking();
                localAssistantBlocks = mergeProviderActivity(localAssistantBlocks, data, stepStartBlocksIdx);
                syncBlocks();
              } else if (data.type === 'llm_attempt_reset' && data.reason === 'steer' && data.scope === 'reasoning') {
                localAssistantBlocks = resetSteeredAttempt(localAssistantBlocks, stepStartBlocksIdx);
                if (streamAlive()) flushSync(() => setThinkingStatus('thinking'));
                syncBlocks();
              } else if (data.type === 'thinking') {
                if (streamAlive()) flushSync(() => setThinkingStatus('thinking'));
              } else if (data.type === 'thinking_delta') {
                if (streamAlive()) flushSync(() => setThinkingStatus('thinking'));
                if (isNewStep) {
                  assistantMessageContent = '';
                  isNewStep = false;
                }
                appendThinkingChunk(typeof data.content === 'string' ? data.content : '');
              } else if (data.type === 'checking_tools') {
                if (streamAlive()) flushSync(() => setThinkingStatus('checking_tools'));
              } else if (data.type === 'tool_call_start') {
                closeOpenThinking();
                const idx = data.index ?? 0;
                flushSync(() => {
                  upsertToolByIndex(idx, data.name, {
                    tool_name: data.name || '',
                    status: 'pending',
                    arguments: '',
                    streaming_content: '',
                  });
                });
              } else if (data.type === 'tool_call_delta') {
                const idx = data.index ?? 0;
                const i = findLastToolByIndex(idx);
                if (i >= 0) {
                  localAssistantBlocks[i] = {
                    ...localAssistantBlocks[i],
                    arguments: (localAssistantBlocks[i].arguments || '') + (data.arguments_delta || ''),
                  };
                  syncBlocks();
                }
              } else if (data.type === 'tool_call_ready') {
                const idx = data.index ?? 0;
                upsertToolByIndex(idx, data.name, {
                  tool_name: data.name || '',
                  arguments: data.arguments ?? '{}',
                  status: 'waiting',
                });
              } else if (data.type === 'tool_call_executing') {
                const idx = data.index ?? 0;
                const i = findLastToolByIndex(idx);
                if (i >= 0) {
                  localAssistantBlocks[i] = { ...localAssistantBlocks[i], status: 'running' };
                  if (streamAlive()) setThinkingStatus('tool_running');
                  syncBlocks();
                }
              } else if (data.type === 'tool_call_done') {
                const idx = data.index ?? 0;
                const i = findLastToolByIndex(idx);
                if (i >= 0) {
                  localAssistantBlocks[i] = { ...localAssistantBlocks[i], status: 'completed' };
                  if (streamAlive()) setThinkingStatus('tool_result');
                  syncBlocks();
                }
              } else if (data.type === 'tool_start') {
                if (streamAlive()) setThinkingStatus('tool_running');
                const idx = data.index;
                const toolName = data.tool_name || '';
                const toolArgs = data.arguments ?? '{}';
                if (typeof idx === 'number') {
                  upsertToolByIndex(idx, toolName, {
                    status: 'running',
                    arguments: toolArgs,
                    streaming_content: '',
                  });
                } else {
                  localAssistantBlocks = [
                    ...localAssistantBlocks,
                    {
                      type: 'tool',
                      tool_name: toolName,
                      status: 'running',
                      arguments: toolArgs,
                      result: null,
                      streaming_content: '',
                    },
                  ];
                  syncBlocks();
                }
              } else if (data.type === 'tool_stream') {
                const chunk = typeof data.chunk === 'string' ? data.chunk : '';
                if (chunk) {
                  const toolName = data.tool_name || 'local_cursor_agent';
                  for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
                    const b = localAssistantBlocks[i];
                    if (b.type === 'tool' && (b.tool_name === toolName || b.name === toolName) && b.status === 'running') {
                      localAssistantBlocks[i] = {
                        ...b,
                        streaming_content: (b.streaming_content || '') + chunk,
                      };
                      break;
                    }
                  }
                  syncBlocks();
                }
              } else if (data.type === 'safety_confirmation_required') {
                if (streamAlive()) flushSync(() => setThinkingStatus('awaiting_safety_confirmation'));
                const toolName = data.tool_name || '';
                const convId = String(data.conversation_id || streamConvId || '').trim();
                const reviewPayload =
                  data.review && typeof data.review === 'object' && !Array.isArray(data.review)
                    ? { ...data.review }
                    : {};
                let attachedIdx = -1;
                if (typeof data.index === 'number') {
                  const ix = findLastToolByIndex(data.index);
                  if (ix >= 0 && localAssistantBlocks[ix].type === 'tool') attachedIdx = ix;
                }
                if (attachedIdx < 0) {
                  for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
                    const b = localAssistantBlocks[i];
                    const canAttachSafety =
                      b.type === 'tool' &&
                      b.tool_name === toolName &&
                      (b.status === 'running' || b.status === 'waiting' || b.status === 'pending');
                    if (canAttachSafety) {
                      attachedIdx = i;
                      break;
                    }
                  }
                }
                if (attachedIdx >= 0) {
                  const b = localAssistantBlocks[attachedIdx];
                  const mergedResult = mergeToolBlockResultForSafetyEvent(b.result, data);
                  localAssistantBlocks[attachedIdx] = {
                    ...b,
                    status: 'awaiting_confirmation',
                    review_id: data.review_id || '',
                    conversation_id: convId,
                    review: reviewPayload,
                    cwd: data.cwd || b.cwd || '',
                    ...(mergedResult != null ? { result: mergedResult } : {}),
                  };
                }
                syncBlocks();
              } else if (data.type === 'tool_authorization_required') {
                attachAuthorizationToBlocks(localAssistantBlocks, data, findLastToolByIndex);
                syncBlocks();
              } else if (data.type === 'tool_result_chunk') {
                const idx = data.index ?? 0;
                const i = findLastToolByIndex(idx);
                if (i >= 0) {
                  const cur = localAssistantBlocks[i];
                  const result = mergeToolResultChunk(cur.result, data);
                  localAssistantBlocks[i] = { ...cur, result };
                  syncBlocks();
                }
              } else if (data.type === 'tool_result') {
                if (data.resumed && data.tool_call_id) {
                  completeSuspendedBlockByToolCallId(data.tool_call_id, data.result);
                }
                const idx = data.index;
                const toolStatusOk = (s) =>
                  s === 'running' || s === 'awaiting_confirmation' || s === 'confirming';
                if (typeof idx === 'number') {
                  const i = findLastToolByIndex(idx);
                  if (i >= 0 && toolStatusOk(localAssistantBlocks[i].status)) {
                    localAssistantBlocks[i] = {
                      ...localAssistantBlocks[i],
                      status: 'completed',
                      result: data.result,
                    };
                  }
                } else {
                  for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
                    const b = localAssistantBlocks[i];
                    if (
                      b.type === 'tool' &&
                      (b.tool_name === data.tool_name || b.name === data.tool_name) &&
                      toolStatusOk(b.status)
                    ) {
                      localAssistantBlocks[i] = { ...b, status: 'completed', result: data.result };
                      break;
                    }
                  }
                }
                if (streamAlive()) setThinkingStatus('tool_result');
                syncOpenedToolPackagesFromToolResult(data.tool_name, data.result);
                dispatchCowriterAnchorSubdocsRefreshForToolResult(data.tool_name, data.result);
                dispatchDocTitleUpdatedForToolResult(data.tool_name, data.result);
                syncBlocks();
              } else if (data.type === 'cowriter_layout') {
                applyCowriterLayoutFromServerPayload(data);
              } else if (data.type === 'history_revision') {
                void refetchConversationCanonical(data.conversation_id);
              } else if (data.type === 'user_injection') {
                // P2：服务端把「立刻穿插」消息流式推来 → 内联进当前流式工作块；撤掉本地乐观钉
                localAssistantBlocks = upsertInjection(localAssistantBlocks, data);
                syncBlocks();
                {
                  setLiveInjections((p) => reconcileInjections(p, [data]));
                }
              } else if (data.type === 'task_event') {
                // 后台任务事件：trigger 按稳定身份并入独立历史卡，injection 内联进当前流式工作块并去重
                if (data.arrival === 'trigger') {
                  setMessages((prev) => upsertTriggerTaskEventMessage(prev, data));
                } else {
                  localAssistantBlocks = upsertTaskEventBlock(localAssistantBlocks, data);
                  syncBlocks();
                }
              } else if (data.type === 'send_queue_trigger') {
                // P2：流式中途消费了待发队首作为新 trigger 用户回合 → 定格当前 assistant 回合
                //      + 加 user 气泡 + 重置流式累积块（done 再 re-fetch 纠正）+ 移除已消费待发条
                const _finBlocks = mergeDocumentBlocks(localAssistantBlocks);
                if (_finBlocks.length > 0 || (assistantMessageContent && assistantMessageContent.trim())) {
                  setMessages((prev) => [
                    ...prev,
                    { role: 'assistant', content: assistantMessageContent, blocks: _finBlocks, local_unverified: true },
                  ]);
                }
                {
                  // content 原样进消息（数组含 image_url 段时用户气泡才出得来图）；去重比对用抽出的纯文本
                  const _tc = normalizeQueueContent(data.content);
                  setMessages((prev) => mergeDeliveredInput(prev, { role: 'user', content: _tc, metadata: data.metadata || {}, arrival: 'trigger' }));
                  setSendQueue((q) => q.filter((it) => it.id !== data.metadata?.client_msg_id));
                }
                localAssistantBlocks = [];
                assistantMessageContent = '';
                stepStartBlocksIdx = 0;
                isNewStep = true;
                setCurrentAssistantBlocks([]);
              } else if (data.type === 'step_complete') {
                if (streamAlive()) flushSync(() => setThinkingStatus('thinking'));
                closeOpenThinking();
                isNewStep = true;
                stepStartBlocksIdx = localAssistantBlocks.length;
              } else if (data.type === 'v2_step_rollback') {
                /* server reload 后 resume worker 重跑当前 step 前发此事件——回滚本 step 已显示的
                   partial blocks（content / 进行中的 tool），避免 LLM 重生成内容与旧 partial 重复。 */
                if (stepStartBlocksIdx < localAssistantBlocks.length) {
                  localAssistantBlocks = localAssistantBlocks.slice(0, stepStartBlocksIdx);
                  if (streamAlive()) syncBlocks();
                }
                assistantMessageContent = '';
                isNewStep = true;
              } else if (data.type === 'v2_reload_pending') {
                /* server SIGTERM 前主动通知：nginx/TLS 在 close 信号传播上不可靠，靠应用层事件让 client
                   立刻退出本次 reader 并走 reconnect。setStreamingFromResume 触发 UI 显示「Resuming…」。 */
                console.warn('[chat_v2 send] server reload pending, will reconnect:', data.message || '');
                if (streamAlive()) flushSync(() => {
                  setStreamingFromResume(true);
                  setReloadPending(true);
                });
                return;
              } else if (data.content) {
                if (streamAlive()) flushSync(() => setThinkingStatus(''));
                closeOpenThinking();
                if (isNewStep) {
                  assistantMessageContent = '';
                  isNewStep = false;
                }
                assistantMessageContent += data.content;
                appendTextChunk(data.content);
              } else if (data.type === 'context_usage') {
                if (data.context_usage && streamAlive() && conversationIdRef.current === streamConvId && data.conversation_id === streamConvId) {
                  const next = chooseContextUsageSnapshot(data.context_usage, contextUsageRef.current, streamConvId);
                  contextUsageRef.current = next;
                  setConversation(prev => prev ? { ...prev, context_usage: next } : prev);
                }
              } else if (data.type === 'context_projection_l1') {
                // chat_stream 在真明文上算的上下文环真投影（E2E 会话唯一可信来源）。缓存并覆盖。
                if (
                  data.context_projection_l1 &&
                  streamAlive() &&
                  conversationIdRef.current === streamConvId &&
                  data.conversation_id === streamConvId
                ) {
                  lastGoodProjectionRef.current = data.context_projection_l1;
                  setConversation((prev) =>
                    prev ? { ...prev, context_projection_l1: data.context_projection_l1 } : prev,
                  );
                }
              } else if (data.type === 'usage') {
                if (
                  data.usage_stats &&
                  streamAlive() &&
                  conversationIdRef.current === streamConvId &&
                  data.conversation_id === streamConvId
                ) {
                  setConversation((prev) => {
                    const next = { ...(prev || {}), usage_stats: data.usage_stats };
                    if (data.usage_run) {
                      const ur = [...(prev?.usage_runs || [])];
                      const ix = ur.findIndex((r) => r.run_id === data.usage_run.run_id);
                      if (ix >= 0) ur[ix] = data.usage_run;
                      else ur.push(data.usage_run);
                      next.usage_runs = ur;
                    }
                    return next;
                  });
                }
              } else if (data.type === 'cancelled') {
                if (!streamAlive()) return;
                streamCompleted = true;
                setCurrentAssistantBlocks([]);
                setStreaming(false);
                setStreamingFromResume(false);
                setThinkingStatus('');
                setLoading(false);
                const reloadResponse = await fetch(buildConversationGetUrl(streamConvId), {
                  headers: getAuthHeaders(),
                  signal: streamAc.signal,
                });
                if (reloadResponse.ok && conversationIdRef.current === streamConvId) {
                  const updatedConv = await reloadResponse.json();
                  setConversation(withCachedProjection(updatedConv));
                  applyMessageWindowFromApiPayload(setMessageWindowMeta, updatedConv);
                  setMessages(rawMessagesToLocal(decryptIncomingMessagesIfNeeded(updatedConv).messages || []));
                  window.dispatchEvent(new Event('conversation-updated'));
                }
                return;
              } else if (data.type === 'suspended_awaiting_user') {
                // 挂起结束：结束流但保留 awaiting 卡（不 reload 替换）。详见 restore 分支注释。
                if (!streamAlive()) return;
                streamCompleted = true;
                setStreaming(false);
                setStreamingFromResume(false);
                setThinkingStatus('');
                if (!isContinueAgent) {
                  setMessages((prev) => [
                    ...prev,
                    {
                      role: 'assistant',
                      content: assistantMessageContent,
                      blocks: mergeDocumentBlocks(localAssistantBlocks),
                      local_unverified: true,
                    },
                  ]);
                }
                setCurrentAssistantBlocks([]);
                return;
              } else if (data.done) {
                if (!streamAlive()) return;
                streamCompleted = true;
                setCurrentAssistantBlocks([]);
                setStreaming(false);
                setStreamingFromResume(false);
                setThinkingStatus('');
                if (data.send_queue_pending > 0) pendingAutoFireQueueRef.current = true;

                /* 继续生成时流已并入最后一条 assistant，勿再追一条，避免与拉全量重复 */
                if (!isContinueAgent && !data.accepted_only) {
                  setMessages((prev) => [
                    ...prev,
                    {
                      role: 'assistant',
                      content: assistantMessageContent,
                      blocks: mergeDocumentBlocks(localAssistantBlocks),
                      local_unverified: true,
                    },
                  ]);
                }

                const reloadResponse = await fetch(buildConversationGetUrl(streamConvId), {
                  headers: getAuthHeaders(),
                  signal: streamAc.signal,
                });
                if (reloadResponse.ok) {
                  const updatedConv = await reloadResponse.json();
                  if (conversationIdRef.current === streamConvId) {
                    setConversation(withCachedProjection(updatedConv));
                    applyMessageWindowFromApiPayload(setMessageWindowMeta, updatedConv);
                    setMessages(rawMessagesToLocal(decryptIncomingMessagesIfNeeded(updatedConv).messages || []));
                    window.dispatchEvent(new Event('conversation-updated'));
                  }
                }
                return;
              }
            } catch (e) {
              console.error('解析 SSE 数据失败:', e, 'Line:', line);
            }
          }
        }
      };

      while (!streamCompleted && streamAlive()) {
        const isReconnect = reconnectAttempt > 0;
        const requestPayload = isReconnect
          ? { subscribe_only: true, run_id: v2RunId, replay_from: replayFrom }
          : isContinueAgent
            ? {
                continue_agent: true,
                ...(sendThinkingStrength ? { thinking_strength: sendThinkingStrength } : {}),
                ...sendSpeedField,
              }
            : {
                message: userMessage,
                ...(hasRefs ? { flops_refs: refsSnapshot } : {}),
                ...(directSubagentPayload ? { direct_subagent: directSubagentPayload } : {}),
                ...(slashSkillPayload ? { slash_skill: slashSkillPayload } : {}),
                ...(sendThinkingStrength ? { thinking_strength: sendThinkingStrength } : {}),
                ...sendSpeedField,
              };
        // 加密 conv：用缓存 K_conv 算 k_conv_wire 附在 body 里（每次重发 / 重连都重算 nonce）
        {
          const _kcSend = getCachedKConv(streamConvId);
          // 首条消息分支用 currentConversationObj（=newConv）兜 conversation state 未更新的窗口；
          // 老对话路径 currentConversationObj=null，自然 fallback 到 conversation。
          const _convForCrypto = currentConversationObj || conversation;
          const _boundAgentId = String(_convForCrypto?.bound_agent_id || '').trim();
          const _kaSend = _boundAgentId ? _resolveKAgentForSend(_convForCrypto, _boundAgentId) : null;
          if (_kcSend || _kaSend) {
            try {
              const _pub = await getTransportPubkey();
              if (_kcSend) requestPayload.k_conv_wire = wrapKConvForWire(_kcSend, _pub);
              if (_kaSend) requestPayload.k_agent_wire = wrapKAgentForWire(_kaSend, _pub);
            } catch (e) {
              console.error('[encrypted chat_v2 send] wrap K_conv/K_agent for wire failed:', e?.message || e);
              throw new Error('加密对话发送失败：本机无法包装密钥');
            }
          }
        }
        let durableRecord = null;
        if (!isReconnect && !isContinueAgent) {
          durableRecord = pendingInputRecord;
          requestPayload.client_msg_id = durableRecord.id;
          await requireDurableProtocol(API_BASE, streamConvId, getAuthHeaders(), streamAc.signal);
        }
        Object.assign(requestPayload, await conversationRefsApi.prepare(requestPayload.flops_refs, streamConvId));
        let response;
        try {
          response = await fetch(`${API_BASE}/conversations/${streamConvId}/chat_v2`, {
            method: 'POST',
            headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
            body: JSON.stringify(requestPayload),
            signal: streamAc.signal,
          });
        } catch (fetchErr) {
          if (fetchErr?.name === 'AbortError') throw fetchErr;
          if (!isReconnect) throw fetchErr;
          console.warn(`[chat_v2 send] reconnect fetch failed (attempt ${reconnectAttempt}):`, fetchErr?.message || fetchErr);
          reconnectAttempt += 1;
          if (reconnectAttempt > CHAT_V2_RECONNECT_MAX) throw new Error('流重连次数已达上限（fetch）');
          await new Promise((r) => setTimeout(r, CHAT_V2_RECONNECT_DELAY_MS));
          continue;
        }
        if (durableRecord && response.headers.get('X-Flops-Input-Id') === durableRecord.id) {
          durableRecord.outbox.acknowledge(durableRecord.scope, durableRecord.id,
            { protocol: 2, receipt: { client_msg_id: durableRecord.id } });
          inputAccepted = true;
          setDirectInputs(current => current.map(item => item.id === clientMessageId ? { ...item, pending: false, local_pending: false } : item));
        }
        if (!response.ok) {
          const failure = await response.clone().json().catch(() => ({}));
          const detailMsg =
            failure.detail?.message ||
            (typeof failure.detail === 'string' && failure.detail.trim() ? failure.detail.trim() : '');
          if (detailMsg) {
            const detailErr = new Error(detailMsg);
            detailErr.status = response.status;
            throw detailErr;
          }
          if (response.status === 409) {
            throw new Error('该对话已有进行中的回复，请等待结束或刷新页面恢复');
          }
          if (isReconnect) throw new Error(`流重连失败(${response.status})`);
          if (isContinueAgent) {
            let detail = '继续生成失败';
            try {
              const errJson = await response.json();
              if (errJson && typeof errJson.detail === 'string') detail = errJson.detail;
            } catch {
              /* ignore */
            }
            throw new Error(detail);
          }
          throw new Error('发送消息失败');
        }
        /* 继续生成前服务端会剥除/删掉打断相关消息并已写 Redis；首包流之前拉一次与 canonical 对齐，避免本地仍带打断文案 */
        if (isContinueAgent && !isReconnect) {
          await refetchConversationCanonical(streamConvId, { skipActiveRunTruncate: true });
        }
        if (!response.body) throw new Error('流响应缺少 body');
        /* fetch 200：server 已恢复在线，清「服务器热更新中」banner（若之前 v2_reload_pending 设过） */
        setReloadPending(false);
        if (!isContinueAgent && !isReconnect && (slashSkillPayload || directSubagentPayload)) {
          void recordSlashRecentUsage({
            slashSkill: slashSkillPayload,
            directSubagent: directSubagentPayload,
            apiBase: '',
            getAuthHeaders,
            scope: API_BASE,
          });
        }
        await consumeReader(response.body.getReader());
        if (streamCompleted) break;
        if (!streamAlive()) break;
        if (!v2RunId) throw new Error('流中断且缺少 run_id，无法恢复');
        reconnectAttempt += 1;
        if (reconnectAttempt > CHAT_V2_RECONNECT_MAX) {
          throw new Error('流式连接中断，重连次数已达上限');
        }
        await new Promise((resolve) => setTimeout(resolve, CHAT_V2_RECONNECT_DELAY_MS));
      }
    } catch (error) {
      const recoveryCtx = directSubagentCheck?.recoveryContext;
      const errStatus = Number(error?.status || 0);
      if (
        recoveryCtx &&
        !inputAccepted &&
        error?.name !== 'AbortError' &&
        (errStatus === 400 || errStatus === 403)
      ) {
        setDirectInputs((current) => current.filter((item) => item.id !== clientMessageId));
        pendingInputRecord?.outbox?.discard?.(pendingInputRecord.scope, clientMessageId);
        directSubagentRef.current?.recoverAutoResumeToComposer?.({
          command: recoveryCtx.command,
          background: Boolean(recoveryCtx.background),
          rawPrompt: recoveryCtx.rawPrompt,
          errorMessage: error?.message || String(error),
        });
        return;
      }
      if (
        slashSkillPayload &&
        !inputAccepted &&
        error?.name !== 'AbortError' &&
        errStatus >= 400 &&
        errStatus < 500
      ) {
        setDirectInputs((current) => current.filter((item) => item.id !== clientMessageId));
        pendingInputRecord?.outbox?.discard?.(pendingInputRecord.scope, clientMessageId);
        window.alert(error?.message || '本地技能调用失败，请刷新 / 菜单重试');
        return;
      }
      if (!isContinueAgent && !inputAccepted) setDirectInputs(current => current.map(item => item.id === clientMessageId
        ? { ...item, pending: false, local_pending: true } : item));
      if (error?.name === 'AbortError' || streamAc.signal.aborted || conversationIdRef.current !== streamConvId) {
        /* 切换对话或主动中止 */
      } else {
        console.error('发送消息失败:', error);
        setMessages((prev) => [...prev, { role: 'assistant', content: `错误: ${error.message}`, blocks: [{ type: 'text', content: `错误: ${error.message}` }], local_unverified: true }]);
      }
    } finally {
      thinkingHeartbeat.dispose();
      if (outboundStreamAbortRef.current === streamAc) outboundStreamAbortRef.current = null;
      setLoading(false);
      setStreamingContinuesLastAssistant(false);
      if (deferConversationGetUntilStreamDoneRef.current === streamConvId) {
        deferConversationGetUntilStreamDoneRef.current = null;
      }
      if (conversationIdRef.current === streamConvId) {
        setStreaming(false);
        setStreamingFromResume(false);
        setCurrentAssistantBlocks([]);
        setThinkingStatus('');
        setTrailingThinkingText(null);
      }
    }
  };

  const sendMessageRef = useRef(sendMessage);
  sendMessageRef.current = sendMessage;

  const askAnswerInFlightRef = useRef(false);

  // ask_user_question 点选：卡片派发 flopsAskUserAnswer(detail.{conversationId, answers, nonce, ack}) → POST /ask/answer
  // 写 redis 解阻塞当前正阻塞等待的本轮 run；答案作为该工具的返回值回到主 agent，同一轮续跑（不结束本轮）。
  // 仅在 HTTP 2xx 确认成功后才归档 answeredAskAnswersRef 并覆盖 messages，失败时不污染状态并经 ack 回传错误供卡片重试。
  useEffect(() => {
    const onAnswer = (e) => {
      const answers = e?.detail?.answers;
      const ack = typeof e?.detail?.ack === 'function' ? e.detail.ack : null;
      if (!Array.isArray(answers) || !answers.length) return;
      const cid = String(conversationIdRef.current || '').trim();
      if (!cid) return;
      const evCid = String(e?.detail?.conversationId || '').trim();
      if (evCid && evCid !== cid) return;
      if (askAnswerInFlightRef.current) {
        ack?.({ ok: false, error: '正在提交中，请稍候' });
        return;
      }
      askAnswerInFlightRef.current = true;
      const submitPromise = (async () => {
        try {
          // 挂起/恢复：加密对话重发 k_conv_wire，供服务端续起 run 解密对话续跑（零知识，不持久持钥）。
          const _askBody = { answers };
          const _kcAsk = getCachedKConv(cid);
          // 加密 bound agent：续起 run 在 server 端入口(15759-15787)要求 k_agent_wire，缺则 400 被 spawner 吞、续起永不执行。与发消息同款重发。
          const _boundAgentIdAsk = String(conversation?.bound_agent_id || '').trim();
          const _kaAsk = _boundAgentIdAsk ? _resolveKAgentForSend(conversation, _boundAgentIdAsk) : null;
          if (_kcAsk || _kaAsk) {
            try {
              const _pubAsk = await getTransportPubkey();
              if (_kcAsk) _askBody.k_conv_wire = wrapKConvForWire(_kcAsk, _pubAsk);
              if (_kaAsk) _askBody.k_agent_wire = wrapKAgentForWire(_kaAsk, _pubAsk);
            }
            catch (e2) { console.warn('[ask/answer] wrap K_conv/K_agent failed:', e2?.message || e2); }
          }
          const res = await fetch(`${API_BASE}/conversations/${encodeURIComponent(cid)}/ask/answer`, {
            method: 'POST',
            headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
            body: JSON.stringify(_askBody),
          });
          if (!res.ok) {
            let detail = res.statusText;
            try {
              const j = await res.json();
              if (j?.detail) detail = typeof j.detail === 'string' ? j.detail : JSON.stringify(j.detail);
            } catch (_) { /* ignore */ }
            const errMsg = detail || `HTTP ${res.status}`;
            console.error('[ask/answer]', errMsg);
            return { ok: false, error: errMsg };
          }
          // Bug2（resume 提问卡显示为未选择态）：仅在服务端确认成功后把用户提交的 answers 按「问题内容签名」
          // 归档（answeredAskAnswersRef）并覆盖到对应未终态 ask block 的 result 上；失败时绝不污染，保留重试能力。
          if (String(conversationIdRef.current || '').trim() === cid) {
            const curMsgs = Array.isArray(messagesRef.current) ? messagesRef.current : [];
            let pendingSig = null;
            for (const msg of curMsgs) {
              if (pendingSig || !Array.isArray(msg?.blocks)) continue;
              for (const b of msg.blocks) {
                if (b?.type !== 'tool' || String(b.tool_name || '') !== 'ask_user_question') continue;
                const rs = b.result && typeof b.result === 'object' ? String(b.result.status || '') : '';
                const terminal =
                  rs === 'answered' || rs === 'timeout' || rs === 'cancelled' || rs === 'expired';
                if (terminal) continue;
                const sig = askCardSignature(b);
                if (sig) { pendingSig = sig; break; }
              }
            }
            if (pendingSig) {
              answeredAskAnswersRef.current.set(pendingSig, answers);
              setMessages((prev) => applyAnsweredAskAnswers(prev, answeredAskAnswersRef.current));
            }
          }
          // B 挂起恢复：回答成功，续起是新 run，主动把续跑结果接回来
          pollResumeRunRef.current?.(cid);
          return { ok: true };
        } catch (err) {
          const errMsg = err?.message || String(err || '网络错误，请重试');
          console.error('[ask/answer]', err);
          return { ok: false, error: errMsg };
        } finally {
          askAnswerInFlightRef.current = false;
        }
      })();
      ack?.(submitPromise);
    };
    window.addEventListener('flopsAskUserAnswer', onAnswer);
    return () => window.removeEventListener('flopsAskUserAnswer', onAnswer);
  }, [getAuthHeaders, conversation]);

  /* show_visual 图卡回注：卡片(iframe 里的 sendPrompt)派发 flopsWidgetSend，宿主拼上
   * 【图卡·title】溯源前缀后当作一条新的**用户消息**发出——agent 据前缀认出是自己画的哪张卡。
   * 空闲直发（sendMessage override），忙态入待发队列（P2 send_queue）。
   * 去重(nonce)/软上限/回执都在这层：卡片只表达意图，不关心传输，与 ask_user_question 同一分工。 */
  const loadingRef = useRef(loading);
  loadingRef.current = loading;
  const widgetEchoSeenNoncesRef = useRef(new Set());
  const widgetEchoQueuedRef = useRef(0);
  // 回合结束（不流不 loading）→ 队列会被服务端依序续发，忙态计数归零
  useEffect(() => {
    if (!streaming && !loading) widgetEchoQueuedRef.current = 0;
  }, [streaming, loading]);
  useEffect(() => {
    const ack = (nonce, status) => {
      try {
        window.dispatchEvent(new CustomEvent(WIDGET_ECHO_ACK_EVENT, { detail: { nonce, status } }));
      } catch { /* ignore */ }
    };
    const onWidgetSend = (e) => {
      const d = e?.detail || {};
      // 多 tab：所有打开的会话面板都挂着这个全局监听器，非本会话的事件放行
      if (String(d.conversationId || '') !== String(conversationIdRef.current || '')) return;
      const nonce = String(d.nonce || '');
      if (!nonce || widgetEchoSeenNoncesRef.current.has(nonce)) return;
      widgetEchoSeenNoncesRef.current.add(nonce);
      if (widgetEchoSeenNoncesRef.current.size > 64) widgetEchoSeenNoncesRef.current.clear();
      const text = String(d.text || '').trim().slice(0, WIDGET_ECHO_MAX_TEXT);
      if (!text) return;
      if (!composerAccessRef.current.canAct) { ack(nonce, 'dropped'); return; }
      const outbound = formatWidgetEcho(d.title, text);
      if (streamingRef.current || loadingRef.current) {
        // 忙态：入待发队列。软上限挡住「图卡狂点把队列灌满」，超出直接丢并回执给卡片提示。
        if (widgetEchoQueuedRef.current >= WIDGET_ECHO_QUEUE_SOFT_MAX) {
          ack(nonce, 'dropped');
          return;
        }
        widgetEchoQueuedRef.current += 1;
        ack(nonce, 'queued');
        void enqueueMessageRef.current?.({ overrideText: outbound });
      } else {
        ack(nonce, 'sent');
        void sendMessageRef.current?.({ overrideText: outbound });
      }
    };
    window.addEventListener(WIDGET_ECHO_EVENT, onWidgetSend);
    return () => window.removeEventListener(WIDGET_ECHO_EVENT, onWidgetSend);
  }, []);

  const requestContinueAgent = useCallback(() => {
    void sendMessageRef.current({ continueAgent: true });
  }, []);

  /* slash 菜单：并行独立加载云端技能与在线设备本地技能（带短暂失败有界自动重试、TTL 缓存与单源手动重试） */
  const loadSlashSkills = useCallback(({ force = false } = {}) => {
    return slashLoaderRef.current?.load({ force });
  }, []);

  const retrySlashSource = useCallback((source) => {
    return slashLoaderRef.current?.retrySource(source);
  }, []);

  const handleManageSlashSkill = useCallback((skill) => {
    const target = buildSlashSkillManageTarget(skill);
    if (!target) return;
    setSlashMenuOpen(false);
    slashLoaderRef.current?.cancel?.();
    navigate(buildWebSkillManageUrl(target));
  }, [navigate]);

  const slashCatalog = useMemo(
    () =>
      buildSlashSkillCatalog({
        globalData: slashGlobalData,
        devices: slashDevices,
        defaultExecutorId: conversation?.session_default_device_id || '',
      }),
    [slashGlobalData, slashDevices, conversation?.session_default_device_id],
  );
  const slashMenuSkills = slashCatalog.skills;

  /* slash 选择：Skill 转为带目标元数据的 skill-pill，直调命令交给 directSubagent */
  const handleSlashSelect = useCallback((item) => {
    if (!item) return;
    if (item.kind === 'direct_command') {
      setSlashMenuOpen(false);
      setSlashQuery('');
      directSubagentRef.current?.selectCommand?.(item.commandSpec);
      return;
    }
    const skill = item.skill || item;
    const slug = String(skill?.slug || '').trim();
    if (!slug) return;
    composerRef.current?.insertSkillPillFromSlash(skill);
    setSlashMenuOpen(false);
    setSlashQuery('');
    requestAnimationFrame(() => composerRef.current?.focus());
  }, []);

  /* 滚动菜单中指定 index 的按钮进视口 */
  const scrollSlashMenuItemIntoView = useCallback((idx, waitExtraFrame = false) => {
    const run = () => {
      const container = slashMenuListRef.current || slashMenuRef.current;
      if (!container) return;
      const item = container.querySelectorAll('.slash-skill-menu__item')[idx];
      if (item) item.scrollIntoView({ block: 'nearest' });
    };
    requestAnimationFrame(() => {
      if (waitExtraFrame) requestAnimationFrame(run);
      else run();
    });
  }, []);

  const handleSlashMenuListScroll = useCallback((e) => {
    const el = e.currentTarget;
    if (!el) return;
    const total = slashMenuFilteredRef.current.length;
    if (slashMenuVisibleLimitRef.current >= total) return;
    if (el.scrollTop + el.clientHeight >= el.scrollHeight - 28) {
      setSlashMenuVisibleLimit((prev) => Math.min(total, prev + SLASH_MENU_PAGE_SIZE));
    }
  }, []);

  /**
   * 由 MiniSlateComposer 转发上来的 keydown：仅处理「slash 菜单导航」与「menu 打开时的 Enter/Tab 选中」。
   * 其它情况返回不 preventDefault，让 Slate 走默认行为，再由 composer 自己的 onSend（Enter 无 shift）触发发送。
   */
  const fetchDirectDevices = useCallback(async () => {
    const r = await fetch(`${API_BASE}/local_executor/devices`, { headers: getAuthHeaders() });
    if (!r.ok) throw new Error(`加载设备失败 (${r.status})`);
    const d = await r.json();
    return Array.isArray(d?.devices) ? d.devices : [];
  }, [getAuthHeaders]);

  const fetchDirectCodingSessions = useCallback(async ({ deviceId, agentType, conversationId: cid }) => {
    const qs = new URLSearchParams({ agent_type: agentType, limit: '30' });
    if (cid) qs.set('conversation_id', cid);
    const r = await fetch(
      `${API_BASE}/local_executor/${encodeURIComponent(deviceId)}/coding_sessions?${qs.toString()}`,
      { headers: getAuthHeaders() },
    );
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      throw new Error(err?.detail || `读取会话列表失败 (${r.status})`);
    }
    return r.json();
  }, [getAuthHeaders]);

  const directSubagent = useDirectSubagentComposer({
    fetchDevices: fetchDirectDevices,
    fetchCodingSessions: fetchDirectCodingSessions,
    defaultExecutorId: conversation?.session_default_device_id || '',
    conversationId: conversationId || '',
    messages,
    composerText: composerSnapshot.text || '',
    composerPill: composerSnapshot.directSubagentPill || null,
    composerPrompt: composerSnapshot.directSubagentPrompt || '',
    composerCaretOffset:
      typeof composerSnapshot.firstParagraphCaretOffset === 'number'
        ? composerSnapshot.firstParagraphCaretOffset
        : null,
    clearComposerText: () => composerRef.current?.clear(),
    replaceLeadingRange: (startOffset, endOffset, replacementText) => {
      composerRef.current?.replaceFirstParagraphRange?.(startOffset, endOffset, replacementText);
    },
    collapsePrefixToPill: (prefixEndOffset, pillData, opts) => {
      composerRef.current?.collapsePrefixToDirectSubagentPill?.(prefixEndOffset, pillData, opts);
    },
    unwrapPillToText: (replacementText, opts) => {
      composerRef.current?.unwrapDirectSubagentPillToText?.(replacementText, opts);
    },
    setTextWithCaret: (text, caretOffset) => {
      composerRef.current?.setTextWithFirstParagraphCaret?.(text, caretOffset);
    },
    focusComposer: () => composerRef.current?.focus(),
    disabled: !composerCanAct,
  });
  const directSubagentRef = useRef(directSubagent);
  directSubagentRef.current = directSubagent;

  const handleComposerKeyDown = useCallback(
    (e) => {
      if (
        e.nativeEvent?.isComposing ||
        e.isComposing ||
        e.keyCode === 229 ||
        e.key === 'Process' ||
        composerRef.current?.isComposing?.()
      ) {
        return;
      }
      if (directSubagentRef.current?.handleKeyDown(e)) return;
      if (slashMenuOpen && !directSubagentRef.current?.menuOpen && !directSubagentRef.current?.hasSelection) {
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          const next = nextSlashMenuActiveState({
            currentIdx: slashMenuActiveIdxRef.current,
            direction: 'down',
            totalCount: slashMenuFilteredRef.current.length,
            visibleLimit: slashMenuVisibleLimitRef.current,
            pageSize: SLASH_MENU_PAGE_SIZE,
          });
          if (next.expanded) {
            slashMenuVisibleLimitRef.current = next.visibleLimit;
            setSlashMenuVisibleLimit(next.visibleLimit);
          }
          slashMenuActiveIdxRef.current = next.activeIdx;
          setSlashMenuActiveIdx(next.activeIdx);
          scrollSlashMenuItemIntoView(next.activeIdx, next.expanded);
          return;
        }
        if (e.key === 'ArrowUp') {
          e.preventDefault();
          const next = nextSlashMenuActiveState({
            currentIdx: slashMenuActiveIdxRef.current,
            direction: 'up',
            totalCount: slashMenuFilteredRef.current.length,
            visibleLimit: slashMenuVisibleLimitRef.current,
            pageSize: SLASH_MENU_PAGE_SIZE,
          });
          slashMenuActiveIdxRef.current = next.activeIdx;
          setSlashMenuActiveIdx(next.activeIdx);
          scrollSlashMenuItemIntoView(next.activeIdx, false);
          return;
        }
        if (e.key === 'Escape') {
          e.preventDefault();
          setSlashMenuOpen(false);
          slashLoaderRef.current?.cancel?.();
          return;
        }
        if (
          (e.key === 'Tab' && !e.shiftKey && !e.metaKey && !e.ctrlKey && !e.altKey) ||
          (e.key === 'Enter' && !e.shiftKey && !e.metaKey && !e.ctrlKey && !e.altKey)
        ) {
          /* Tab / Enter（无修饰键）= 选中当前高亮项；preventDefault 同时阻止 composer 默认的 Enter→send */
          e.preventDefault();
          const skill = slashMenuFilteredRef.current[slashMenuActiveIdxRef.current];
          if (skill) handleSlashSelect(skill);
          return;
        }
      }
      if ((streaming || loading) && conversationIdRef.current) {
        const resolved = resolveMidGenerationEnterAction(e, { mode: midGenerationSendMode });
        if (!resolved) return;
        e.preventDefault();
        if (resolved.action === 'consume') return;
        if (!composerAccessRef.current.canAct || composerRef.current?.hasPendingRefs?.()) return;
        const imageAtts = pendingAttachments;
        if (imageAtts.some((a) => a.status === 'uploading')) {
          alert('附件仍在上传，请稍候再发送');
          return;
        }
        if (imageAtts.some((a) => a.status === 'error')) {
          alert('有附件上传失败，请移除后再发送');
          return;
        }
        const hasQueueableImages = getReadyAttachmentsForSend(pendingAttachments).length > 0;
        const rawComposerText = composerRef.current?.getText() || '';
        const isDirectCmd = Boolean(
          directSubagentRef.current?.hasSelection || detectDirectSubagentCommand(rawComposerText),
        );
        if (composerSnapshot.isEmpty && !hasQueueableImages && !isDirectCmd) return;
        if (resolved.action === 'interject' && !isDirectCmd) {
          void enqueueAndInjectRef.current?.();
        } else {
          void enqueueMessageRef.current?.();
        }
      }
    },
    [
      slashMenuOpen,
      slashMenuActiveIdx,
      handleSlashSelect,
      streaming,
      loading,
      midGenerationSendMode,
      pendingAttachments,
      composerSnapshot.isEmpty,
    ],
  );

  /**
   * Composer 的发送触发器（Enter 无 shift；菜单关闭时）：与原 handleKeyPress 同语义。
   * disabled 校验复用 sendMessage 内部的判定，这里只挡住「明显不该发」的状态以防误触。
   */
  const handleComposerSend = useCallback(() => {
    if (!composerAccessRef.current.canAct) return;
    if (composerRef.current?.hasPendingRefs?.()) return;
    // P2：agent 在跑时（loading 或 streaming 都算运行中）按 Enter —— 按用户偏好入待发或立即穿插
    if ((streaming || loading) && conversationIdRef.current) {
      // 图片能随消息一起入队 → 与普通发送同款上传门槛：还在传/传失败时先拦住，
      // 否则这张图会被留在待发行里、和它本该同行的文字分家。
      const imageAtts = pendingAttachments;
      if (imageAtts.some((a) => a.status === 'uploading')) {
        alert('附件仍在上传，请稍候再发送');
        return;
      }
      if (imageAtts.some((a) => a.status === 'error')) {
        alert('有附件上传失败，请移除后再发送');
        return;
      }
      const hasQueueableImages = getReadyAttachmentsForSend(pendingAttachments).length > 0;
      const rawComposerText = composerRef.current?.getText() || '';
      const isDirectCmd = Boolean(
        directSubagentRef.current?.hasSelection || detectDirectSubagentCommand(rawComposerText),
      );
      if (!composerSnapshot.isEmpty || hasQueueableImages || isDirectCmd) {
        if (!isDirectCmd && resolveMidGenerationPrimaryAction(midGenerationSendMode) === 'interject') {
          void enqueueAndInjectRef.current?.();
        } else {
          void enqueueMessage();
        }
      }
      return;
    }
    if (loading || streaming) return;
    if (pendingAttachments.some((a) => a.status === 'uploading')) return;
    if (pendingAttachments.some((a) => a.status === 'error')) return;
    const canSendAttachments = pendingAttachments.some((a) => a.status === 'ready' && a.cosUrl);
    if (
      composerSnapshot.isEmpty &&
      !canSendAttachments &&
      pendingAttachments.length === 0 &&
      !directSubagentRef.current?.hasSelection
    ) {
      return;
    }
    /* sendMessage 是组件内 async 函数，未 useCallback；用 sendMessageRef 拿到最新闭包，避免依赖踩坑 */
    void sendMessageRef.current?.();
    // 注：enqueueMessage 在本函数之后定义，故不入 deps（body 在调用时解析；它本身只读 ref，无陈旧）
  }, [loading, streaming, pendingAttachments, composerSnapshot.isEmpty, midGenerationSendMode]);

  /**
   * Composer onChange 同步 + slash 菜单触发：编辑器为真相源，每次变更我们把 snapshot 缓存下来供 UI 使用。
   * 触发 slash 菜单的条件：首段开头是 /query（无空格）且尚未有 skill-pill。
   * 与旧版 handleComposerChange 行为等价。
   */
  const handleComposerSnapshotChange = useCallback(
    (snap) => {
      setComposerSnapshot(snap);
      if (snap.skillSlug || snap.directSubagentPill) {
        if (slashMenuOpen) setSlashMenuOpen(false);
        return;
      }
      const firstLine = (snap.text || '').split('\n', 1)[0] || '';
      const m = firstLine.match(/^\/([^\s]*)$/);
      if (m) {
        const q = m[1];
        setSlashQuery((prev) => {
          if (prev !== q) {
            setSlashMenuActiveIdx(0);
            setSlashMenuVisibleLimit(SLASH_MENU_INITIAL_LIMIT);
            if (slashMenuListRef.current) slashMenuListRef.current.scrollTop = 0;
          }
          return q;
        });
        if (!slashMenuOpen) {
          setSlashMenuActiveIdx(0);
          setSlashMenuVisibleLimit(SLASH_MENU_INITIAL_LIMIT);
          if (slashMenuListRef.current) slashMenuListRef.current.scrollTop = 0;
          setSlashMenuOpen(true);
          void loadSlashSkills();
        }
      } else if (slashMenuOpen) {
        setSlashMenuOpen(false);
        slashLoaderRef.current?.cancel?.();
      }
    },
    [slashMenuOpen, loadSlashSkills],
  );

  /** A complete request owns its global anchor and edits, independently of the message window. */
  const handleRegenerate = async (request, { confirmNonLatestRegenerate = false, optimisticState = null } = {}) => {
    if (!composerAccessRef.current.canAct || composerAccessRef.current.scope !== composerScope) return;
    const cid = request.convId;
    if (!cid || cid !== conversationIdRef.current) return;
    const { message: editedMessage, flops_refs: editedFlopsRefs } = request.payload;
    // 内部 confirm-retry 路径豁免 loading/streaming bail：catch 里把 loading 清掉了但
    // 闭包里 loading 还是 true（state 异步未刷新），不豁免就被这行直接 return。
    if (editedMessage === undefined && (loading || streaming) && !confirmNonLatestRegenerate) return;

    let truncateIdx = -1;
    if (!confirmNonLatestRegenerate) {
      try {
        truncateIdx = findRegenerateTarget(messages, request, messageWindowMeta?.userCountBefore || 0);
      } catch (error) {
        alert(error.message);
        return;
      }
      if (truncateIdx < 0 && !request.payload.regenerate_reply_message_id && !request.payload.regenerate_user_message_id) {
        alert('重新回答目标不在当前窗口，请重新加载后重试');
        return;
      }
    }
    if (!confirmNonLatestRegenerate && flopsRefsUnavailable(messages[truncateIdx]?.metadata)) {
      alert(FLOPS_REFS_UNAVAILABLE_TEXT);
      return;
    }

    if (editedMessage !== undefined && (loading || streaming)) {
      await handleStopCurrentRun();
    }

    // 409 reload may replace the window entirely. Keep the first attempt's edited
    // projection and window cursor with the confirmation, separate from its wire body.
    const retryOptimisticState = optimisticState || (!confirmNonLatestRegenerate ? structuredClone({
      messages: (() => {
        const sliced = messages.slice(0, truncateIdx + 1);
        if (editedMessage === undefined) return sliced;
        return sliced.map((m, i) => {
          if (i !== truncateIdx || m.role !== 'user') return m;
          const nextMeta = { ...(m.metadata || {}) };
          if (Array.isArray(editedFlopsRefs)) {
            nextMeta.flops_refs = editedFlopsRefs;
          } else {
            delete nextMeta.flops_refs;
          }
          return { ...m, content: editedMessage, metadata: nextMeta };
        });
      })(),
      messageWindowMeta: { ...messageWindowMeta },
    }) : null);
    if (retryOptimisticState) {
      setMessages(structuredClone(retryOptimisticState.messages));
      setMessageWindowMeta({ ...retryOptimisticState.messageWindowMeta });
    }
    setLoading(true);
    setStreaming(true);
    setStreamingFromResume(false);
    setCurrentAssistantBlocks([]);
    setThinkingStatus('thinking');
    setTrailingThinkingText(null);

    outboundStreamAbortRef.current?.abort();
    const streamAc = new AbortController();
    outboundStreamAbortRef.current = streamAc;
    const streamConvId = cid;
    const streamAlive = () =>
      conversationIdRef.current === streamConvId && !streamAc.signal.aborted;
    const thinkingHeartbeat = createThinkingHeartbeatController({
      onChange: (text) => {
        if (streamAlive()) setTrailingThinkingText(text);
      },
    });
    thinkingHeartbeat.beginRun({ resume: false });

    let assistantMessageContent = '';
    let isNewStep = false;
    let localAssistantBlocks = [];
    /* 本 step 起点（最近一次 step_complete 之后 blocks 长度）；v2_step_rollback 时回滚到此处。 */
    let stepStartBlocksIdx = 0;

    const syncBlocks = () => {
      if (!streamAlive()) return;
      setCurrentAssistantBlocks([...localAssistantBlocks]);
    };

    const appendTextChunk = (chunk) => {
      if (!chunk) return;
      const last = localAssistantBlocks[localAssistantBlocks.length - 1];
      if (last && last.type === 'text') {
        last.content += chunk;
      } else {
        localAssistantBlocks = [...localAssistantBlocks, { type: 'text', content: chunk }];
      }
      syncBlocks();
    };

    const appendThinkingChunk = (chunk) => {
      if (!chunk) return;
      const last = localAssistantBlocks[localAssistantBlocks.length - 1];
      if (last && last.type === 'thinking' && !last.closed) {
        last.content += chunk;
      } else {
        localAssistantBlocks = [
          ...localAssistantBlocks,
          { type: 'thinking', content: chunk, closed: false, startedAt: Date.now() },
        ];
      }
      syncBlocks();
    };

    const closeOpenThinking = () => {
      const last = localAssistantBlocks[localAssistantBlocks.length - 1];
      if (last && last.type === 'thinking' && !last.closed) {
        last.closed = true;
        last.endedAt = Date.now();
        syncBlocks();
      }
    };

    const findLastToolByIndex = (index) => {
      for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
        if (localAssistantBlocks[i].type === 'tool' && localAssistantBlocks[i].index === index) return i;
      }
      return -1;
    };

    const upsertToolByIndex = (idx, name, patch) => {
      const i = findLastToolByIndex(idx);
      const existing = i >= 0 && localAssistantBlocks[i].status === 'completed';
      if (i >= 0 && !existing) {
        localAssistantBlocks[i] = { ...localAssistantBlocks[i], ...patch };
      } else {
        localAssistantBlocks = [
          ...localAssistantBlocks,
          { type: 'tool', index: idx, tool_name: name || '', status: 'pending', arguments: '', result: null, ...patch },
        ];
      }
      syncBlocks();
    };

    try {
      let v2RunId = '';
      let replayFrom = 0;
      let reconnectAttempt = 0;
      let streamCompleted = false;

      const consumeReader = async (reader) => {
        const decoder = new TextDecoder('utf-8');
        let buffer = '';
        while (streamAlive()) {
          let readResult;
          try {
            readResult = await reader.read();
          } catch (err) {
            if (err?.name === 'AbortError') throw err;
            console.warn('[chat_v2 regen] reader interrupted, will reconnect:', err?.message || err);
            return;
          }
          const { done, value } = readResult;
          if (done) break;
          if (value) {
            buffer += decoder.decode(value, { stream: true });
            let newlineIndex;
            while ((newlineIndex = buffer.indexOf('\n')) !== -1) {
              const line = buffer.slice(0, newlineIndex);
              buffer = buffer.slice(newlineIndex + 1);
              if (line.trim() === '') continue;
              if (line.startsWith('data: ')) {
                try {
                  const jsonStr = line.slice(6).trim();
                  if (!jsonStr) continue;
                  let data = JSON.parse(jsonStr);
                  if (data && data.type === 'encrypted_chunk' && data.ciphertext) {
                    const _kc = getCachedKConv(conversationId);
                    if (_kc) {
                      try {
                        const innerStr = decryptSseChunkLocal(`data: ${jsonStr}\n\n`, _kc);
                        if (innerStr && innerStr.startsWith('data: ')) {
                          data = JSON.parse(innerStr.slice(6).replace(/\n\n$/, '').trim());
                        }
                      } catch (e) { console.warn('[encrypted_chunk regen] decrypt failed:', e?.message || e); continue; }
                    } else { console.warn('[encrypted_chunk regen] no cached K_conv'); continue; }
                  }
                  const isLiveFrame =
                    typeof data._replay_from === 'number' && Number.isFinite(data._replay_from);
                  const isReplayed =
                    reconnectAttempt > 0 &&
                    !isLiveFrame &&
                    data.type !== 'v2_buffer_cursor' &&
                    data.type !== 'v2_reload_pending';
                  if (isLiveFrame) {
                    replayFrom = data._replay_from;
                  } else if (
                    data.type === 'v2_buffer_cursor' &&
                    typeof data.replay_from === 'number' &&
                    Number.isFinite(data.replay_from)
                  ) {
                    replayFrom = data.replay_from;
                  } else {
                    replayFrom += 1;
                  }
                  thinkingHeartbeat.onEvent(data, { replayed: isReplayed });
                  if (data.type === 'v2_run') {
                    if (typeof data.run_id === 'string' && data.run_id) v2RunId = data.run_id;
                    continue;
                  }
                  if (data.error) throw new Error(data.error);
                  if (data.type === 'prefill_progress' || data.type === 'llm_call_end') {
                    continue;
                  } else if (data.type === 'llm_call_start') {
                    if (!isReplayed && streamAlive()) flushSync(() => setThinkingStatus('thinking'));
                  } else if (data.type === 'llm_retrying') {
                    closeOpenThinking();
                    if (stepStartBlocksIdx < localAssistantBlocks.length) {
                      localAssistantBlocks = localAssistantBlocks.slice(0, stepStartBlocksIdx);
                      if (streamAlive()) syncBlocks();
                    }
                    assistantMessageContent = '';
                    isNewStep = true;
                    if (streamAlive()) flushSync(() => setThinkingStatus('thinking'));
                  } else if (data.type === 'provider_activity') {
                closeOpenThinking();
                localAssistantBlocks = mergeProviderActivity(localAssistantBlocks, data, stepStartBlocksIdx);
                syncBlocks();
              } else if (data.type === 'llm_attempt_reset' && data.reason === 'steer' && data.scope === 'reasoning') {
                    localAssistantBlocks = resetSteeredAttempt(localAssistantBlocks, stepStartBlocksIdx);
                    if (streamAlive()) flushSync(() => setThinkingStatus('thinking'));
                    syncBlocks();
                  } else if (data.type === 'thinking') {
                    if (streamAlive()) flushSync(() => setThinkingStatus('thinking'));
                  } else if (data.type === 'thinking_delta') {
                    if (streamAlive()) flushSync(() => setThinkingStatus('thinking'));
                    if (isNewStep) {
                      assistantMessageContent = '';
                      isNewStep = false;
                    }
                    appendThinkingChunk(typeof data.content === 'string' ? data.content : '');
                  } else if (data.type === 'checking_tools') {
                    if (streamAlive()) flushSync(() => setThinkingStatus('checking_tools'));
                  } else if (data.type === 'tool_call_start') {
                    closeOpenThinking();
                    const idx = data.index ?? 0;
                    flushSync(() =>
                      upsertToolByIndex(idx, data.name, {
                        tool_name: data.name || '',
                        status: 'pending',
                        arguments: '',
                        streaming_content: '',
                      }),
                    );
                  } else if (data.type === 'tool_call_delta') {
                    const idx = data.index ?? 0;
                    const i = findLastToolByIndex(idx);
                    if (i >= 0) {
                      localAssistantBlocks[i] = {
                        ...localAssistantBlocks[i],
                        arguments: (localAssistantBlocks[i].arguments || '') + (data.arguments_delta || ''),
                      };
                      syncBlocks();
                    }
                  } else if (data.type === 'tool_call_ready') {
                    const idx = data.index ?? 0;
                    upsertToolByIndex(idx, data.name, {
                      tool_name: data.name || '',
                      arguments: data.arguments ?? '{}',
                      status: 'waiting',
                    });
                  } else if (data.type === 'tool_call_executing') {
                    const idx = data.index ?? 0;
                    const i = findLastToolByIndex(idx);
                    if (i >= 0) {
                      localAssistantBlocks[i] = { ...localAssistantBlocks[i], status: 'running' };
                      if (streamAlive()) setThinkingStatus('tool_running');
                      syncBlocks();
                    }
                  } else if (data.type === 'tool_call_done') {
                    const idx = data.index ?? 0;
                    const i = findLastToolByIndex(idx);
                    if (i >= 0) {
                      localAssistantBlocks[i] = { ...localAssistantBlocks[i], status: 'completed' };
                      if (streamAlive()) setThinkingStatus('tool_result');
                      syncBlocks();
                    }
                  } else if (data.type === 'tool_start') {
                    if (streamAlive()) setThinkingStatus('tool_running');
                    const idx = data.index;
                    const toolName = data.tool_name || '';
                    const toolArgs = data.arguments ?? '{}';
                    if (typeof idx === 'number') {
                      upsertToolByIndex(idx, toolName, { status: 'running', arguments: toolArgs, streaming_content: '' });
                    } else {
                      localAssistantBlocks = [
                        ...localAssistantBlocks,
                        {
                          type: 'tool',
                          tool_name: toolName,
                          status: 'running',
                          arguments: toolArgs,
                          result: null,
                          streaming_content: '',
                        },
                      ];
                      syncBlocks();
                    }
                  } else if (data.type === 'tool_stream') {
                    const chunk = typeof data.chunk === 'string' ? data.chunk : '';
                    if (chunk) {
                      const toolName = data.tool_name || 'local_cursor_agent';
                      for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
                        const b = localAssistantBlocks[i];
                        if (b.type === 'tool' && (b.tool_name === toolName || b.name === toolName) && b.status === 'running') {
                          localAssistantBlocks[i] = { ...b, streaming_content: (b.streaming_content || '') + chunk };
                          break;
                        }
                      }
                      syncBlocks();
                    }
                  } else if (data.type === 'safety_confirmation_required') {
                    if (streamAlive()) flushSync(() => setThinkingStatus('awaiting_safety_confirmation'));
                    const toolName = data.tool_name || '';
                    const convId = String(data.conversation_id || streamConvId || '').trim();
                    const reviewPayload =
                      data.review && typeof data.review === 'object' && !Array.isArray(data.review)
                        ? { ...data.review }
                        : {};
                    let attachedIdx = -1;
                    if (typeof data.index === 'number') {
                      const ix = findLastToolByIndex(data.index);
                      if (ix >= 0 && localAssistantBlocks[ix].type === 'tool') attachedIdx = ix;
                    }
                    if (attachedIdx < 0) {
                      for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
                        const b = localAssistantBlocks[i];
                        const canAttachSafety =
                          b.type === 'tool' &&
                          b.tool_name === toolName &&
                          (b.status === 'running' || b.status === 'waiting' || b.status === 'pending');
                        if (canAttachSafety) {
                          attachedIdx = i;
                          break;
                        }
                      }
                    }
                    if (attachedIdx >= 0) {
                      const b = localAssistantBlocks[attachedIdx];
                      const mergedResult = mergeToolBlockResultForSafetyEvent(b.result, data);
                      localAssistantBlocks[attachedIdx] = {
                        ...b,
                        status: 'awaiting_confirmation',
                        review_id: data.review_id || '',
                        conversation_id: convId,
                        review: reviewPayload,
                        cwd: data.cwd || b.cwd || '',
                        ...(mergedResult != null ? { result: mergedResult } : {}),
                      };
                    }
                    syncBlocks();
                  } else if (data.type === 'tool_authorization_required') {
                    attachAuthorizationToBlocks(localAssistantBlocks, data, findLastToolByIndex);
                    syncBlocks();
                  } else if (data.type === 'tool_result_chunk') {
                    const idx = data.index ?? 0;
                    const i = findLastToolByIndex(idx);
                    if (i >= 0) {
                      const cur = localAssistantBlocks[i];
                      const result = mergeToolResultChunk(cur.result, data);
                      localAssistantBlocks[i] = { ...cur, result };
                      syncBlocks();
                    }
                  } else if (data.type === 'tool_result') {
                    if (data.resumed && data.tool_call_id) {
                      completeSuspendedBlockByToolCallId(data.tool_call_id, data.result);
                    }
                    const idx = data.index;
                    const toolStatusOk = (s) =>
                      s === 'running' || s === 'awaiting_confirmation' || s === 'confirming';
                    if (typeof idx === 'number') {
                      const i = findLastToolByIndex(idx);
                      if (i >= 0 && toolStatusOk(localAssistantBlocks[i].status)) {
                        localAssistantBlocks[i] = {
                          ...localAssistantBlocks[i],
                          status: 'completed',
                          result: data.result,
                        };
                      }
                    } else {
                      for (let i = localAssistantBlocks.length - 1; i >= 0; i--) {
                        const b = localAssistantBlocks[i];
                        if (
                          b.type === 'tool' &&
                          (b.tool_name === data.tool_name || b.name === data.tool_name) &&
                          toolStatusOk(b.status)
                        ) {
                          localAssistantBlocks[i] = { ...b, status: 'completed', result: data.result };
                          break;
                        }
                      }
                    }
                    if (streamAlive()) setThinkingStatus('tool_result');
                    syncOpenedToolPackagesFromToolResult(data.tool_name, data.result);
                    dispatchCowriterAnchorSubdocsRefreshForToolResult(data.tool_name, data.result);
                    dispatchDocTitleUpdatedForToolResult(data.tool_name, data.result);
                    syncBlocks();
                  } else if (data.type === 'cowriter_layout') {
                    applyCowriterLayoutFromServerPayload(data);
                  } else if (data.type === 'history_revision') {
                    void refetchConversationCanonical(data.conversation_id);
                  } else if (data.type === 'user_injection') {
                    localAssistantBlocks = upsertInjection(localAssistantBlocks, data);
                    syncBlocks();
                    {
                      setLiveInjections((p) => reconcileInjections(p, [data]));
                    }
                  } else if (data.type === 'task_event') {
                    // 后台任务事件：trigger 按稳定身份并入独立历史卡，injection 内联进当前流式工作块并去重
                    if (data.arrival === 'trigger') {
                      setMessages((prev) => upsertTriggerTaskEventMessage(prev, data));
                    } else {
                      localAssistantBlocks = upsertTaskEventBlock(localAssistantBlocks, data);
                      syncBlocks();
                    }
                  } else if (data.type === 'send_queue_trigger') {
                    // P2：流式中途消费待发队首作为 trigger 用户回合 → 定格 assistant 回合 + 加 user 气泡
                    //      + 重置流式累积块（done 再 re-fetch 纠正）+ 移除已消费待发条
                    const _finBlocks = mergeDocumentBlocks(localAssistantBlocks);
                    if (_finBlocks.length > 0 || (assistantMessageContent && assistantMessageContent.trim())) {
                      setMessages((prev) => [
                        ...prev,
                        { role: 'assistant', content: assistantMessageContent, blocks: _finBlocks, local_unverified: true },
                      ]);
                    }
                    {
                      // content 原样进消息（数组含 image_url 段时用户气泡才出得来图）；去重比对用抽出的纯文本
                      const _tc = normalizeQueueContent(data.content);
                      setMessages((prev) => mergeDeliveredInput(prev, { role: 'user', content: _tc, metadata: data.metadata || {}, arrival: 'trigger' }));
                      setSendQueue((q) => q.filter((it) => it.id !== data.metadata?.client_msg_id));
                    }
                    localAssistantBlocks = [];
                    assistantMessageContent = '';
                    stepStartBlocksIdx = 0;
                    isNewStep = true;
                    setCurrentAssistantBlocks([]);
                  } else if (data.type === 'step_complete') {
                    if (streamAlive()) flushSync(() => setThinkingStatus('thinking'));
                    closeOpenThinking();
                    isNewStep = true;
                    stepStartBlocksIdx = localAssistantBlocks.length;
                  } else if (data.type === 'v2_step_rollback') {
                    /* server reload 后 resume worker 重跑当前 step 前发此事件——回滚本 step 已显示的
                       partial blocks（content / 进行中的 tool），避免 LLM 重生成内容与旧 partial 重复。 */
                    if (stepStartBlocksIdx < localAssistantBlocks.length) {
                      localAssistantBlocks = localAssistantBlocks.slice(0, stepStartBlocksIdx);
                      if (streamAlive()) syncBlocks();
                    }
                    assistantMessageContent = '';
                    isNewStep = true;
                  } else if (data.type === 'v2_reload_pending') {
                    /* server SIGTERM 前主动通知：nginx/TLS 在 close 信号传播上不可靠，靠应用层事件让 client
                       立刻退出本次 reader 并走 reconnect。setStreamingFromResume 触发 UI 显示「Resuming…」。 */
                    console.warn('[chat_v2 regen] server reload pending, will reconnect:', data.message || '');
                    if (streamAlive()) flushSync(() => {
                      setStreamingFromResume(true);
                      setReloadPending(true);
                    });
                    return;
                  } else if (data.content) {
                    if (streamAlive()) flushSync(() => setThinkingStatus(''));
                    closeOpenThinking();
                    if (isNewStep) {
                      assistantMessageContent = '';
                      isNewStep = false;
                    }
                    assistantMessageContent += data.content;
                    appendTextChunk(data.content);
                  } else if (data.type === 'context_usage') {
                    if (data.context_usage && streamAlive() && conversationIdRef.current === streamConvId && data.conversation_id === streamConvId) {
                      const next = chooseContextUsageSnapshot(data.context_usage, contextUsageRef.current, streamConvId);
                      contextUsageRef.current = next;
                      setConversation(prev => prev ? { ...prev, context_usage: next } : prev);
                    }
                  } else if (data.type === 'context_projection_l1') {
                    // chat_stream 在真明文上算的上下文环真投影（E2E 会话唯一可信来源）。缓存并覆盖。
                    if (
                      data.context_projection_l1 &&
                      streamAlive() &&
                      conversationIdRef.current === streamConvId &&
                      data.conversation_id === streamConvId
                    ) {
                      lastGoodProjectionRef.current = data.context_projection_l1;
                      setConversation((prev) =>
                        prev ? { ...prev, context_projection_l1: data.context_projection_l1 } : prev,
                      );
                    }
                  } else if (data.type === 'usage') {
                    if (
                      data.usage_stats &&
                      streamAlive() &&
                      conversationIdRef.current === streamConvId &&
                      data.conversation_id === streamConvId
                    ) {
                      setConversation((prev) => {
                        const next = { ...(prev || {}), usage_stats: data.usage_stats };
                        if (data.usage_run) {
                          const ur = [...(prev?.usage_runs || [])];
                          const ix = ur.findIndex((r) => r.run_id === data.usage_run.run_id);
                          if (ix >= 0) ur[ix] = data.usage_run;
                          else ur.push(data.usage_run);
                          next.usage_runs = ur;
                        }
                        return next;
                      });
                    }
                  } else if (data.type === 'cancelled') {
                    if (!streamAlive()) return;
                    streamCompleted = true;
                    setCurrentAssistantBlocks([]);
                    setStreaming(false);
                    setStreamingFromResume(false);
                    setThinkingStatus('');
                    setLoading(false);
                    const reloadResponse = await fetch(buildConversationGetUrl(streamConvId), {
                      headers: getAuthHeaders(),
                      signal: streamAc.signal,
                    });
                    if (reloadResponse.ok && conversationIdRef.current === streamConvId) {
                      const updatedConv = await reloadResponse.json();
                      setConversation(withCachedProjection(updatedConv));
                      applyMessageWindowFromApiPayload(setMessageWindowMeta, updatedConv);
                      setMessages(rawMessagesToLocal(decryptIncomingMessagesIfNeeded(updatedConv).messages || []));
                      window.dispatchEvent(new Event('conversation-updated'));
                    }
                    return;
                  } else if (data.type === 'suspended_awaiting_user') {
                    // 挂起结束：结束流但保留 awaiting 卡（不 reload 替换）。详见 restore 分支注释。
                    if (!streamAlive()) return;
                    streamCompleted = true;
                    setStreaming(false);
                    setStreamingFromResume(false);
                    setThinkingStatus('');
                    setMessages((prev) => [...prev, { role: 'assistant', content: assistantMessageContent, blocks: mergeDocumentBlocks(localAssistantBlocks), local_unverified: true }]);
                    setCurrentAssistantBlocks([]);
                    return;
                  } else if (data.done) {
                    if (!streamAlive()) return;
                    streamCompleted = true;
                    setCurrentAssistantBlocks([]);
                    setStreaming(false);
                    setStreamingFromResume(false);
                    setThinkingStatus('');
                    if (data.send_queue_pending > 0) pendingAutoFireQueueRef.current = true;
                    setMessages((prev) => [...prev, { role: 'assistant', content: assistantMessageContent, blocks: mergeDocumentBlocks(localAssistantBlocks), local_unverified: true }]);
                    const reloadResponse = await fetch(buildConversationGetUrl(streamConvId), {
                      headers: getAuthHeaders(),
                      signal: streamAc.signal,
                    });
                    if (reloadResponse.ok) {
                      const updatedConv = await reloadResponse.json();
                      if (conversationIdRef.current === streamConvId) {
                        setConversation(withCachedProjection(updatedConv));
                        applyMessageWindowFromApiPayload(setMessageWindowMeta, updatedConv);
                        setMessages(rawMessagesToLocal(decryptIncomingMessagesIfNeeded(updatedConv).messages || []));
                        window.dispatchEvent(new Event('conversation-updated'));
                      }
                    }
                    return;
                  }
                } catch (e) {
                  console.error('解析 SSE 数据失败:', e, 'Line:', line);
                }
              }
            }
          }
        }
      };

      while (!streamCompleted && streamAlive()) {
        const isReconnect = reconnectAttempt > 0;
        const requestPayload = isReconnect
          ? { subscribe_only: true, run_id: v2RunId, replay_from: replayFrom }
          : regenerateRequestBody(request, confirmNonLatestRegenerate);
        {
          const _kcSend = getCachedKConv(streamConvId);
          const _boundAgentId = String(conversation?.bound_agent_id || '').trim();
          const _kaSend = _boundAgentId ? _resolveKAgentForSend(conversation, _boundAgentId) : null;
          if (_kcSend || _kaSend) {
            try {
              const _pub = await getTransportPubkey();
              if (_kcSend) requestPayload.k_conv_wire = wrapKConvForWire(_kcSend, _pub);
              if (_kaSend) requestPayload.k_agent_wire = wrapKAgentForWire(_kaSend, _pub);
            } catch (e) {
              console.error('[encrypted chat_v2 regen] wrap K_conv/K_agent for wire failed:', e?.message || e);
              throw new Error('加密对话发送失败：本机无法包装密钥');
            }
          }
        }
        Object.assign(requestPayload, await conversationRefsApi.prepare(requestPayload.flops_refs, streamConvId));
        let response;
        try {
          response = await fetch(`${API_BASE}/conversations/${streamConvId}/chat_v2`, {
            method: 'POST',
            headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
            body: JSON.stringify(requestPayload),
            signal: streamAc.signal,
          });
        } catch (fetchErr) {
          if (fetchErr?.name === 'AbortError') throw fetchErr;
          if (!isReconnect) throw fetchErr;
          console.warn(`[chat_v2 regen] reconnect fetch failed (attempt ${reconnectAttempt}):`, fetchErr?.message || fetchErr);
          reconnectAttempt += 1;
          if (reconnectAttempt > CHAT_V2_RECONNECT_MAX) throw new Error('重新回答流重连次数已达上限（fetch）');
          await new Promise((r) => setTimeout(r, CHAT_V2_RECONNECT_DELAY_MS));
          continue;
        }
        if (!response.ok) {
          if (isReconnect) throw new Error(`重新回答流重连失败(${response.status})`);
          // server 409 安全闸：detail 带结构化数据。整包带回 catch，让弹窗 + 重试逻辑处理。
          if (response.status === 409) {
            let structured = null;
            try {
              const errBody = await response.json();
              if (errBody && errBody.detail && typeof errBody.detail === 'object') {
                structured = errBody.detail;
              }
            } catch (_e) { /* ignore */ }
            const e = new Error(
              (structured && (structured.message || structured.error)) || '重新回答请求失败'
            );
            if (structured) {
              e.httpStatus = 409;
              e.detail = structured;
            }
            throw e;
          }
          const failure = await response.json().catch(() => ({}));
          throw new Error(failure.detail?.message || failure.detail || '重新回答请求失败');
        }
        if (!response.body) throw new Error('流响应缺少 body');
        /* fetch 200：server 已恢复在线，清「服务器热更新中」banner（若之前 v2_reload_pending 设过） */
        setReloadPending(false);
        await consumeReader(response.body.getReader());
        if (streamCompleted) break;
        if (!streamAlive()) break;
        if (!v2RunId) throw new Error('流中断且缺少 run_id，无法恢复');
        reconnectAttempt += 1;
        if (reconnectAttempt > CHAT_V2_RECONNECT_MAX) {
          throw new Error('重新回答流式连接中断，重连次数已达上限');
        }
        await new Promise((resolve) => setTimeout(resolve, CHAT_V2_RECONNECT_DELAY_MS));
      }
    } catch (error) {
      if (error?.name === 'AbortError' || streamAc.signal.aborted || conversationIdRef.current !== streamConvId) {
        /* 切换对话等 */
      } else if (
        error &&
        error.detail &&
        error.detail.error === 'non_latest_regenerate_requires_confirm' &&
        !confirmNonLatestRegenerate
      ) {
        // server 安全闸命中：所选锚点之后会删除独立 user 消息，需要确认。
        // 先把 UI 从乐观截断态拉回真实状态，再开自定义全屏 modal 等用户确认（不用原生 window.confirm）。
        try {
          const reloadResponse = await fetch(buildConversationGetUrl(streamConvId), {
            headers: getAuthHeaders(),
          });
          if (reloadResponse.ok) {
            const updatedConv = await reloadResponse.json();
            if (conversationIdRef.current === streamConvId) {
              setConversation(withCachedProjection(updatedConv));
              applyMessageWindowFromApiPayload(setMessageWindowMeta, updatedConv);
              setMessages(rawMessagesToLocal(decryptIncomingMessagesIfNeeded(updatedConv).messages || []));
            }
          }
        } catch (_e) { /* ignore reload errors */ }
        if (conversationIdRef.current === streamConvId) {
          setRegenConfirmRequest({ detail: error.detail, request, optimisticState: retryOptimisticState });
        }
      } else {
        console.error('重新回答失败:', error);
        setMessages((prev) => [...prev, { role: 'assistant', content: `错误: ${error.message}`, blocks: [{ type: 'text', content: `错误: ${error.message}` }], local_unverified: true }]);
      }
    } finally {
      thinkingHeartbeat.dispose();
      if (outboundStreamAbortRef.current === streamAc) outboundStreamAbortRef.current = null;
      setLoading(false);
      if (conversationIdRef.current === streamConvId) {
        setStreaming(false);
        setStreamingFromResume(false);
        setCurrentAssistantBlocks([]);
        setThinkingStatus('');
        setTrailingThinkingText(null);
      }
    }
  };

  const handleRegenerateRef = useRef(handleRegenerate);
  handleRegenerateRef.current = handleRegenerate;
  const requestRegenerate = useCallback((target, editedMessage) => {
    if (!target || typeof target !== 'object') return;
    void handleRegenerateRef.current?.(createRegenerateRequest({
      convId: conversationId,
      ...target,
      editedPayload: editedMessage,
      userCountBefore: messageWindowMeta?.userCountBefore || 0, thinkingStrength, speedPreference,
    }));
  }, [conversationId, messageWindowMeta?.userCountBefore, thinkingStrength, speedPreference]);
  const requestReprocess = useCallback((messageId) => {
    const mid = typeof messageId === 'string' ? messageId.trim() : '';
    if (mid) requestRegenerate({ reprocessMessageId: mid });
  }, [requestRegenerate]);

  // ── P2 待发队列 ───────────────────────────────────────────────────────
  /** 拉服务端待发队列并解密 content 显示（多端/刷新场景）。 */
  const fetchSendQueue = useCallback(
    async (cid) => {
      const id = String(cid || conversationIdRef.current || '');
      if (!id || !authenticated) return;
      try {
        const res = await fetch(`${API_BASE}/conversations/${id}/send_queue`, {
          headers: getAuthHeaders(),
        });
        if (conversationIdRef.current !== id) return;
        if (!res.ok) throw new Error('queue unavailable');
        const data = await res.json();
        const items = Array.isArray(data.items) ? data.items : [];
        let decItems = items;
        try {
          const fake = {
            id,
            encrypted: Boolean(conversationRef.current?.encrypted),
            k_conv_blob: conversationRef.current?.k_conv_blob,
            messages: items.map((x) => ({ ...x })),
          };
          decryptIncomingMessagesIfNeeded(fake);
          decItems = fake.messages || items;
        } catch {
          /* 解密失败则原样（密文）显示兜底 */
        }
        const outbox = inputOutboxFor(id, Boolean(conversationRef.current?.encrypted));
        const scope = `${API_BASE}:${id}`;
        await Promise.all(outbox.list(scope).map(async (record) => {
          const known = items.find((item) => item.client_msg_id === record.id);
          if (data.protocol !== 2) return;
          try {
            const response = known ? { protocol: 2, receipt: known } : await fetch(
              `${API_BASE}/conversations/${id}/inbound/${record.id}`, { headers: getAuthHeaders() }
            ).then(async (reply) => reply.ok ? reply.json() : null);
            if (response?.receipt?.client_msg_id === record.id) outbox.acknowledge(scope, record.id, response);
          } catch { /* Keep unconfirmed drafts on network errors. */ }
        }));
        if (conversationIdRef.current !== id) return;
        const local = outbox.list(scope).map((record) => ({ id: record.id, thinking_strength: record.payload.thinking_strength, speed_preference: record.payload.speed_preference, direct_input: record.payload._input_endpoint === 'chat_v2', content: record.payload.message,
            text: extractQueueText(record.payload.message), metadata: { flops_refs: record.payload.flops_refs }, local_pending: true }));
        const normalizedRemote = decItems.map((m, idx) => ({
          id: items[idx]?.id,
          client_msg_id: items[idx]?.client_msg_id || items[idx]?.id,
          arrival: items[idx]?.arrival || m.arrival || 'trigger',
          state: m.state,
          direct_input: m.metadata?.supersede_suspension,
          message_id: m.message_id,
          delivered_at: m.delivered_at,
          // content 原样留着：穿插乐观钉 / 兜底续发 / 收回待发要按原样（含图片/附件）保留，不能只剩文本
          content: normalizeQueueContent(m.content),
          text: m.state === 'waiting_key' ? '等待密钥，解锁后继续投递' : extractQueueText(m.content),
          waiting_key: m.state === 'waiting_key',
          metadata: m.metadata,
        })).filter(isPendingInput);
        const remoteInjections = isGeneratingRef.current
          ? normalizedRemote.filter((it) => it.arrival === 'injection' && !it.direct_input)
          : [];
        const remoteQueued = isGeneratingRef.current
          ? normalizedRemote.filter((it) => it.arrival !== 'injection' || it.direct_input)
          : normalizedRemote;
        setSendQueue(current => reconcilePendingPresentation(mergePendingInputs(
          remoteQueued,
          local,
        ), current));
        if (isGeneratingRef.current) {
          setLiveInjections((current) => {
            const incomingIds = new Set(remoteInjections.map((it) => it.id));
            const preserved = current.filter((it) => it.pending && !incomingIds.has(it.id));
            return [
              ...remoteInjections.map((it) => ({
                id: it.id,
                client_msg_id: it.client_msg_id || it.id,
                content: it.content,
                text: it.text,
                metadata: it.metadata,
                waiting_key: it.waiting_key,
                pending: false,
              })),
              ...preserved,
            ];
          });
        }
      } catch {
        try {
          const local = inputOutboxFor(id, Boolean(conversationRef.current?.encrypted))
            .list(`${API_BASE}:${id}`).map((record) => ({ id: record.id, thinking_strength: record.payload.thinking_strength, speed_preference: record.payload.speed_preference, direct_input: record.payload._input_endpoint === 'chat_v2', content: record.payload.message,
              text: extractQueueText(record.payload.message), metadata: { flops_refs: record.payload.flops_refs }, local_pending: true }));
          if (conversationIdRef.current === id) setSendQueue((current) => mergePendingInputs(current, local));
        } catch { /* Encrypted drafts remain stored until their key is available. */ }
      }
    },
    [authenticated, getAuthHeaders],
  );
  // A client may wake the server consumer, but never claim or remove queued input.
  const claimSendQueueHead = useCallback(
    async (cid) => {
      if (!composerAccessRef.current.canAct || cid !== conversationIdRef.current) return null;
      const id = String(cid || conversationIdRef.current || '');
      if (!id || !authenticated) return null;
      try {
        const body = { drain_only: true };
        const kc = getCachedKConv(id);
        const aid = String(conversationRef.current?.bound_agent_id || '');
        const ka = aid ? _resolveKAgentForSend(conversationRef.current, aid) : null;
        if (kc || ka) {
          const pub = await getTransportPubkey();
          if (kc) body.k_conv_wire = wrapKConvForWire(kc, pub);
          if (ka) body.k_agent_wire = wrapKAgentForWire(ka, pub);
        }
        await fetch(`${API_BASE}/conversations/${id}/send_queue`, {
          method: 'POST', headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' }, body: JSON.stringify(body),
        });
      } catch {
        // Input remains owned by the server; a later notification can retry.
      }
      return null;
    },
    [authenticated, getAuthHeaders, getTransportPubkey],
  );
  useEffect(() => {
    if (composerCanAct && !streaming && sendQueue.length > 0) void claimSendQueueHead(conversationId);
  }, [composerCanAct, streaming, sendQueue.length, conversationId, claimSendQueueHead]);
  /** 入队一条（agent 跑时发送走这里）。乐观显示 + 失败回滚。
   *  message 与普通发送同构：有图时是 text + image_url 的多模态数组，续发/穿插原样喂给模型。
   *  opts.overrideText：程序化入队一条纯文本（show_visual 图卡忙态回注），不读/不清 composer、
   *  不带附件与引用。注意本函数也被直接当 onClick 用（收到的是 MouseEvent，无该字段）→ 行为不变。 */
  const queueSubmitPendingRef = useRef(false);
  const enqueueMessage = useCallback(async (opts) => {
    if (!composerAccessRef.current.canAct) return;
    const id = conversationIdRef.current;
    if (queueSubmitPendingRef.current) return;
    if (!id) return;
    const overrideText =
      opts && typeof opts.overrideText === 'string' ? opts.overrideText.trim() : '';
    const isOverride = Boolean(overrideText);
    const rawEditorText = isOverride ? overrideText : (composerRef.current?.getText() || '');
    const editorText = rawEditorText.trim();
    if (!isOverride && composerRef.current?.hasPendingRefs?.()) return;
    const editorRefKeys = isOverride ? [] : composerRef.current?.getRefKeys() || [];
    const refsSnapshot = editorRefKeys
      .map((k) => refDataByKeyRef.current.get(k))
      .filter((r) => r && typeof r === 'object');
    const queueableRaw = isOverride ? [] : pendingAttachments.filter(a => a.status === 'ready' && a.cosUrl);
    const queueableImages = getReadyAttachmentsForSend(queueableRaw);
    const dsQueueCheck = isOverride
      ? { intercept: false }
      : (await directSubagentRef.current?.prepareSubmissionAsync?.({
          rawPrompt: rawEditorText,
          hasAttachments: !isOverride && pendingAttachments.length > 0,
        })) || { intercept: false };
    if (dsQueueCheck.intercept && !dsQueueCheck.ok) return;
    const directSubagentPayload = dsQueueCheck.intercept && dsQueueCheck.ok ? dsQueueCheck.direct_subagent : null;
    const slashSkillPayload = directSubagentPayload
      ? null
      : (!isOverride ? buildSlashSkillPayload(composerRef.current?.getSkillTarget?.()) : null);
    if (!editorText && refsSnapshot.length === 0 && queueableImages.length === 0 && !directSubagentPayload && !slashSkillPayload) return;
    // 空正文 + 有图时 buildChatOutboundMessage 会补一句默认引导语 → 队列条目展示的正文取回它，
    // 保持「条目上看到的」与「真正发出去的」一致。
    const outbound = directSubagentPayload
      ? dsQueueCheck.displayMessage
      : buildChatOutboundMessage(editorText, queueableImages);
    const queuedText = extractQueueText(outbound);
    const queueSpeedField =
      speedPreference && speedPreference !== 'standard' ? { speed_preference: speedPreference } : {};
    queueSubmitPendingRef.current = true;
    let durableRecord;
    try {
      durableRecord = retainInput(
        API_BASE,
        id,
        {
          message: outbound,
          flops_refs: refsSnapshot,
          ...(directSubagentPayload ? { direct_subagent: directSubagentPayload } : {}),
          ...(slashSkillPayload ? { slash_skill: slashSkillPayload } : {}),
          ...(thinkingStrength ? { thinking_strength: thinkingStrength } : {}),
          ...queueSpeedField,
        },
        Boolean(conversationRef.current?.encrypted),
      );
    } catch (error) {
      queueSubmitPendingRef.current = false;
      window.alert(error.message);
      return;
    }
    const tempId = durableRecord.id;
    const optimisticMeta = directSubagentPayload
      ? {
          flops_refs: refsSnapshot,
          direct_subagent: directSubagentPayload,
          direct_subagent_kind: DIRECT_SUBAGENT_SOURCE,
        }
      : slashSkillPayload
        ? { flops_refs: refsSnapshot, slash_skill: slashSkillPayload }
        : { flops_refs: refsSnapshot };
    startInputPresentation({ id: tempId, content: outbound, refs: refsSnapshot, conversationId: id, direct: false,
      thinkingStrength, speedPreference,
      clearComposer: () => { if (!isOverride) {
        composerRef.current?.clear?.(); refDataByKeyRef.current = new Map();
        removePendingAttachmentsByIds(queueableRaw.map(a => a.id));
        if (directSubagentPayload) directSubagentRef.current?.resetAll();
      } },
      publish: snapshot => setSendQueue(q => [...q, { ...snapshot, text: queuedText, metadata: optimisticMeta }]),
    });

    const body = {
      client_msg_id: tempId,
      message: outbound,
      ...(refsSnapshot.length > 0 ? { flops_refs: refsSnapshot } : {}),
      ...(directSubagentPayload ? { direct_subagent: directSubagentPayload } : {}),
      ...(slashSkillPayload ? { slash_skill: slashSkillPayload } : {}),
      ...(thinkingStrength ? { thinking_strength: thinkingStrength } : {}),
      ...queueSpeedField,
    };
    try {
      const kc = getCachedKConv(id);
      // 加密 bound agent：空闲时入队会触发服务端自起消费 run，入口要求 k_agent_wire，
      // 缺则 400 被 spawner 吞、消息搁浅 —— 与安全确认续起同款双 wire 重发。
      const _convSq = conversationRef.current;
      const _aidSq = String(_convSq?.bound_agent_id || '').trim();
      const ka = _aidSq ? _resolveKAgentForSend(_convSq, _aidSq) : null;
      if (kc || ka) {
        const pub = await getTransportPubkey();
        if (kc) body.k_conv_wire = wrapKConvForWire(kc, pub);
        if (ka) body.k_agent_wire = wrapKAgentForWire(ka, pub);
      }
    } catch (e) {
      console.warn('[send_queue] wrap K_conv/K_agent failed:', e?.message || e);
    }
    try {
      Object.assign(body, await conversationRefsApi.prepare(refsSnapshot, id));
      await requireDurableProtocol(API_BASE, id, getAuthHeaders());
      const res = await fetch(`${API_BASE}/conversations/${id}/send_queue`, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        const failure = await res.json().catch(() => ({}));
        const err = new Error(failure.detail?.message || failure.detail || `enqueue ${res.status}`);
        err.status = res.status;
        err.directSubagentCode = res.headers?.get?.('X-Flops-Direct-Subagent-Code') || '';
        throw err;
      }
      const data = await res.json();
      durableRecord.outbox.acknowledge(durableRecord.scope, tempId, data);
      if (slashSkillPayload || directSubagentPayload) {
        void recordSlashRecentUsage({
          slashSkill: slashSkillPayload,
          directSubagent: directSubagentPayload,
          apiBase: '',
          getAuthHeaders,
          scope: API_BASE,
        });
      }
      setSendQueue((q) =>
        q.map((it) => (it.id === tempId ? { id: data.id, content: outbound, text: queuedText, metadata: optimisticMeta } : it)),
      );
    } catch (e) {
      const errStatus = Number(e?.status || 0);
      const recoveryCtx = dsQueueCheck?.recoveryContext;
      if (recoveryCtx && (errStatus === 400 || errStatus === 403)) {
        durableRecord?.outbox?.discard?.(durableRecord.scope, tempId);
        setSendQueue((q) => q.filter((it) => it.id !== tempId));
        directSubagentRef.current?.recoverAutoResumeToComposer?.({
          command: recoveryCtx.command,
          background: Boolean(recoveryCtx.background),
          rawPrompt: recoveryCtx.rawPrompt,
          errorMessage: e?.message || String(e),
        });
        return;
      }
      if (slashSkillPayload && errStatus >= 400 && errStatus < 500) {
        durableRecord?.outbox?.discard?.(durableRecord.scope, tempId);
        setSendQueue((q) => q.filter((it) => it.id !== tempId));
        window.alert(e?.message || '本地技能入队失败，请刷新 / 菜单重试');
        return;
      }
      setSendQueue((q) => q.map((it) => it.id === tempId ? { ...it, pending: false, local_pending: true } : it));
      window.alert(e?.message || '入队失败，请重试');
      console.warn('[send_queue] enqueue failed:', e?.message || e);
    } finally { queueSubmitPendingRef.current = false; }
  }, [
    conversationRefsApi,
    getAuthHeaders,
    getTransportPubkey,
    pendingAttachments,
    removePendingAttachmentsByIds,
    thinkingStrength,
    speedPreference,
  ]);
  /* enqueueMessage 定义在图卡回注 effect 之后：那边只能经 ref 取最新闭包（入 deps 会踩 TDZ） */
  const enqueueMessageRef = useRef(enqueueMessage);
  enqueueMessageRef.current = enqueueMessage;
  /** 生成回复期间直接「立即穿插」：先可靠入队（持久化 + 密文），再请求 /inject 转为穿插。 */
  const enqueueAndInject = useCallback(async () => {
    if (!composerAccessRef.current.canAct) return;
    const id = conversationIdRef.current;
    if (queueSubmitPendingRef.current) return;
    if (!id) return;
    const rawComposerText = composerRef.current?.getText() || '';
    if (directSubagentRef.current?.hasSelection || detectDirectSubagentCommand(rawComposerText)) {
      await enqueueMessageRef.current?.();
      return;
    }
    const editorText = rawComposerText.trim();
    if (composerRef.current?.hasPendingRefs?.()) return;
    const editorRefKeys = composerRef.current?.getRefKeys() || [];
    const refsSnapshot = editorRefKeys
      .map((k) => refDataByKeyRef.current.get(k))
      .filter((r) => r && typeof r === 'object');
    const queueableRaw = pendingAttachments.filter(a => a.status === 'ready' && a.cosUrl);
    const queueableImages = getReadyAttachmentsForSend(queueableRaw);
    const slashSkillPayload = buildSlashSkillPayload(composerRef.current?.getSkillTarget?.());
    if (!editorText && refsSnapshot.length === 0 && queueableImages.length === 0 && !slashSkillPayload) return;
    const outbound = buildChatOutboundMessage(editorText, queueableImages);
    const queuedText = extractQueueText(outbound);
    const optimisticMeta = {
      flops_refs: refsSnapshot,
      ...(slashSkillPayload ? { slash_skill: slashSkillPayload } : {}),
      flops_attachments: queueableImages
        .filter((a) => a && a.url)
        .map((a) => ({ url: a.url, filename: a.filename || a.name, mime_type: a.mime_type || a.mimeType })),
    };
    queueSubmitPendingRef.current = true;
    let durableRecord;
    try {
      durableRecord = retainInput(
        API_BASE,
        id,
        {
          message: outbound,
          flops_refs: refsSnapshot,
          ...(slashSkillPayload ? { slash_skill: slashSkillPayload } : {}),
        },
        Boolean(conversationRef.current?.encrypted),
      );
    } catch (error) {
      queueSubmitPendingRef.current = false;
      window.alert(error.message);
      return;
    }
    const tempId = durableRecord.id;
    composerRef.current?.clear?.();
    refDataByKeyRef.current = new Map();
    removePendingAttachmentsByIds(queueableRaw.map(a => a.id));
    if (queuedText || refsSnapshot.length > 0 || extractInjectionAttachments(outbound, optimisticMeta).length > 0) {
      setLiveInjections((p) => [
        ...p,
        { id: tempId, client_msg_id: tempId, content: outbound, text: queuedText, metadata: optimisticMeta, pending: true },
      ]);
    }
    const body = {
      client_msg_id: tempId,
      message: outbound,
      ...(refsSnapshot.length > 0 ? { flops_refs: refsSnapshot } : {}),
      ...(slashSkillPayload ? { slash_skill: slashSkillPayload } : {}),
    };
    try {
      const kc = getCachedKConv(id);
      const _convSq = conversationRef.current;
      const _aidSq = String(_convSq?.bound_agent_id || '').trim();
      const ka = _aidSq ? _resolveKAgentForSend(_convSq, _aidSq) : null;
      if (kc || ka) {
        const pub = await getTransportPubkey();
        if (kc) body.k_conv_wire = wrapKConvForWire(kc, pub);
        if (ka) body.k_agent_wire = wrapKAgentForWire(ka, pub);
      }
    } catch (e) {
      console.warn('[send_queue] wrap K_conv/K_agent failed:', e?.message || e);
    }
    try {
      Object.assign(body, await conversationRefsApi.prepare(refsSnapshot, id));
      await requireDurableProtocol(API_BASE, id, getAuthHeaders());
      const res = await fetch(`${API_BASE}/conversations/${id}/send_queue`, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        const failure = await res.json().catch(() => ({}));
        throw new Error(failure.detail?.message || failure.detail || `enqueue ${res.status}`);
      }
      const data = await res.json();
      durableRecord.outbox.acknowledge(durableRecord.scope, tempId, data);
      if (slashSkillPayload) {
        void recordSlashRecentUsage({
          slashSkill: slashSkillPayload,
          apiBase: '',
          getAuthHeaders,
          scope: API_BASE,
        });
      }
      const newId = data.id || tempId;
      const injRes = await fetch(`${API_BASE}/conversations/${id}/send_queue/${newId}/inject`, {
        method: 'POST',
        headers: getAuthHeaders(),
      });
      if (injRes.ok) {
        setLiveInjections((p) =>
          p.map((it) => (it.id === tempId || it.id === newId ? { ...it, id: newId, client_msg_id: newId, pending: false } : it)),
        );
      } else {
        // Run 可能恰好结束或已被消费：撤乐观钉并以服务端真相刷新队列，绝不丢消息
        setLiveInjections((p) => p.filter((it) => it.id !== tempId && it.id !== newId));
        await fetchSendQueue(id);
      }
    } catch (e) {
      setLiveInjections((p) => p.filter((it) => it.id !== tempId));
      setSendQueue((q) => [
        ...q.filter((it) => it.id !== tempId),
        { id: tempId, content: outbound, text: queuedText, metadata: optimisticMeta, pending: false, local_pending: true },
      ]);
      window.alert(e?.message || '穿插发送失败，已保留在待发队列供重试');
      console.warn('[send_queue] enqueueAndInject failed:', e?.message || e);
    } finally {
      queueSubmitPendingRef.current = false;
    }
  }, [
    conversationRefsApi,
    getAuthHeaders,
    getTransportPubkey,
    pendingAttachments,
    removePendingAttachmentsByIds,
    fetchSendQueue,
  ]);
  const enqueueAndInjectRef = useRef(enqueueAndInject);
  enqueueAndInjectRef.current = enqueueAndInject;
  const retryPendingInput = useCallback(async (item) => {
    if (!composerAccessRef.current.canAct) return;
    const cid = conversationIdRef.current;
    const outbox = inputOutboxFor(cid, Boolean(conversationRef.current?.encrypted));
    const scope = `${API_BASE}:${cid}`;
    const record = outbox.list(scope).find((entry) => entry.id === item.id);
    if (!record) return;
    try {
      await requireDurableProtocol(API_BASE, cid, getAuthHeaders());
      const body = { ...record.payload, client_msg_id: record.id,
        ...await conversationRefsApi.prepare(record.payload.flops_refs, cid) };
      const kc = getCachedKConv(cid);
      const aid = String(conversationRef.current?.bound_agent_id || '');
      const ka = aid ? _resolveKAgentForSend(conversationRef.current, aid) : null;
      if (kc || ka) {
        const pub = await getTransportPubkey();
        if (kc) body.k_conv_wire = wrapKConvForWire(kc, pub);
        if (ka) body.k_agent_wire = wrapKAgentForWire(ka, pub);
      }
      const endpoint = record.payload._input_endpoint === 'chat_v2' ? 'chat_v2' : 'send_queue';
      delete body._input_endpoint;
      const response = await fetch(`${API_BASE}/conversations/${cid}/${endpoint}`, {
        method: 'POST', headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' }, body: JSON.stringify(body),
      });
      if (endpoint === 'chat_v2' && response.headers.get('X-Flops-Input-Id') === record.id) {
        outbox.acknowledge(scope, record.id, { protocol: 2, receipt: { client_msg_id: record.id } });
        await response.body?.cancel();
        await fetchSendQueue(cid);
        return;
      }
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || '重试失败，消息已保留');
      outbox.acknowledge(scope, record.id, data);
      await fetchSendQueue(cid);
    } catch (error) { window.alert(error.message); }
  }, [conversationRefsApi, getAuthHeaders, getTransportPubkey, fetchSendQueue]);
  const deleteQueueItem = useCallback(async (itemId) => {
    const cid = conversationIdRef.current;
    if (!cid || !itemId) return;
    try {
      await cancelAndRefreshInput({ id: itemId,
        cancel: async () => {
          const response = await fetch(`${API_BASE}/conversations/${cid}/send_queue/${itemId}/cancel`, {
            method: 'POST', headers: getAuthHeaders(),
          });
          if (!response.ok) throw new Error('取消未确认，消息已保留，请稍后重试');
          const data = await response.json();
          // Validate the receipt before removing the local durable copy.
          cancellationOutcome(data, itemId);
          const outbox = inputOutboxFor(cid, Boolean(conversationRef.current?.encrypted));
          if (data.receipt) outbox.acknowledge(`${API_BASE}:${cid}`, itemId, data);
          else outbox.discard(`${API_BASE}:${cid}`, itemId);
          return data;
        },
        refresh: () => fetchSendQueue(cid),
        remove: () => { if (conversationIdRef.current === cid) setSendQueue((items) => items.filter((it) => it.id !== itemId)); },
        notify: (message) => window.alert(message),
      });
    } catch (error) { window.alert(error.message); }
  }, [getAuthHeaders, fetchSendQueue]);
  /** 把某条待发改为「立刻穿插」：移出队列 → 注入当前活跃 run。 */
  const injectQueueItem = useCallback(
    async (itemId) => {
      if (!composerAccessRef.current.canAct) return;
      const id = conversationIdRef.current;
      if (!id || !itemId || String(itemId).startsWith('tmp-')) return;
      if (injectingIdsRef.current.has(itemId)) return;
      injectingIdsRef.current.add(itemId);
      // 同步从 ref 取内容（不能靠 setSendQueue updater 副作用，那是异步的，乐观钉会拿不到内容）
      const found = sendQueueRef.current.find((it) => it.id === itemId);
      const injContent = normalizeQueueContent(found?.content ?? found?.text ?? '');
      const injText = extractQueueText(injContent);
      setSendQueue((q) => q.filter((it) => it.id !== itemId));
      // 乐观钉在当前流式消息末尾（持久化版到达 messages 后由 effect 移除，避免重复）
      // 钉子带上完整 content（含图片段）：块渲染器自己抽 text 显示，text 字段留给去重比对
      if (injText || found?.metadata?.flops_refs?.length || extractInjectionAttachments(injContent, found?.metadata).length) {
        setLiveInjections((p) => [
          ...p.filter((it) => it.id !== itemId),
          { id: itemId, client_msg_id: itemId, content: injContent, text: injText, metadata: found?.metadata, pending: true },
        ]);
      }
      try {
        const res = await fetch(`${API_BASE}/conversations/${id}/send_queue/${itemId}/inject`, {
          method: 'POST',
          headers: getAuthHeaders(),
        });
        if (!res.ok) {
          const failure = await res.json().catch(() => ({}));
          setLiveInjections((p) => p.filter((it) => it.id !== itemId));
          await fetchSendQueue(id);
          if (failure?.detail) window.alert(failure.detail);
          return;
        }
        setLiveInjections((p) => p.map((it) => (it.id === itemId ? { ...it, pending: false } : it)));
      } catch {
        setLiveInjections((p) => p.filter((it) => it.id !== itemId));
        await fetchSendQueue(id);
      } finally {
        injectingIdsRef.current.delete(itemId);
      }
    },
    [getAuthHeaders, fetchSendQueue],
  );
  /** 「收回待发」：仅在服务端真实原子确认消息尚未被 agent 消化时，才移回待发队列（前端绝不凭显示状态判定）。 */
  const recallInjection = useCallback(
    async (itemId) => {
      if (!composerAccessRef.current.canAct) return;
      const cid = conversationIdRef.current;
      if (!cid || !itemId || String(itemId).startsWith('tmp-')) return;
      if (recallingInjectionIdsRef.current.has(itemId)) return;
      recallingInjectionIdsRef.current.add(itemId);
      setRecallingInjectionIds(new Set(recallingInjectionIdsRef.current));
      const found = liveInjectionsRef.current.find((it) => it.id === itemId || it.client_msg_id === itemId);
      try {
        const res = await fetch(`${API_BASE}/conversations/${cid}/send_queue/${itemId}/uninject`, {
          method: 'POST',
          headers: getAuthHeaders(),
        });
        const data = await res.json().catch(() => ({}));
        if (conversationIdRef.current !== cid) return;
        if (res.ok && data?.protocol === 2 && (data.recalled === true || data.already_pending === true)) {
          setLiveInjections((p) => p.filter((it) => it.id !== itemId && it.client_msg_id !== itemId));
          let restored = found ? { ...found, id: itemId, arrival: 'trigger', pending: false } : null;
          if (data.item && typeof data.item === 'object') {
            let dec = data.item;
            try {
              const fake = {
                id: cid,
                encrypted: Boolean(conversationRef.current?.encrypted),
                k_conv_blob: conversationRef.current?.k_conv_blob,
                messages: [{ ...data.item }],
              };
              decryptIncomingMessagesIfNeeded(fake);
              dec = fake.messages?.[0] || data.item;
            } catch {
              /* fall back to found snapshot if local decryption fails */
            }
            const decContent = normalizeQueueContent(dec.content ?? found?.content ?? found?.text ?? '');
            restored = {
              id: data.item.id || itemId,
              client_msg_id: data.item.client_msg_id || itemId,
              arrival: 'trigger',
              state: dec.state || 'pending',
              content: decContent,
              text: dec.state === 'waiting_key' ? '等待密钥，解锁后继续投递' : extractQueueText(decContent),
              waiting_key: dec.state === 'waiting_key',
              metadata: dec.metadata || found?.metadata,
            };
          }
          if (restored) {
            setSendQueue((q) => [
              ...q.filter((it) => it.id !== restored.id),
              restored,
            ]);
          }
          await fetchSendQueue(cid);
          return;
        }
        if (res.status === 409) {
          if (data?.receipt?.state === 'delivered' || data?.receipt?.state === 'completed' || data?.reason === 'already_consumed') {
            setLiveInjections((p) =>
              p.map((it) => (it.id === itemId || it.client_msg_id === itemId ? { ...it, consumed: true } : it)),
            );
          } else {
            setLiveInjections((p) => p.filter((it) => it.id !== itemId && it.client_msg_id !== itemId));
          }
          window.alert(data?.detail || '消息已被助手接收，无法收回待发');
          await fetchSendQueue(cid);
          return;
        }
        window.alert(data?.detail || '收回待发失败，请刷新后重试');
        await fetchSendQueue(cid);
      } catch (err) {
        if (conversationIdRef.current === cid) {
          window.alert(err?.message || '网络异常，收回待发未确认，请稍后重试');
          await fetchSendQueue(cid);
        }
      } finally {
        recallingInjectionIdsRef.current.delete(itemId);
        setRecallingInjectionIds(new Set(recallingInjectionIdsRef.current));
      }
    },
    [getAuthHeaders, fetchSendQueue],
  );
  // 打开对话 / 流式起止时同步待发队列（消费由服务端在回合收尾做，这里拉最新态）
  useEffect(() => {
    if (conversationId) fetchSendQueue(conversationId);
    else setSendQueue([]);
    if (!streaming && !loading) setLiveInjections([]); // 流结束清掉乐观穿插（持久化版已在 messages 里）
  }, [conversationId, streaming, loading, fetchSendQueue]);
  // 兜底续发：干净收尾的 done 报 send_queue_pending>0（即本 run 收尾窗口里又入队、没被服务端自动
  // 续发的条目）时，待 streaming 落定后认领队首、用 sendMessage override 起一条新 run 发出；其余条目
  // 由新 run 的回合边界 _try_continue_with_send_queue 依序续发。取消/挂起/报错路径不置位（队列保持）。
  useEffect(() => {
    if (!composerCanAct || streaming) return;
    if (!pendingAutoFireQueueRef.current) return;
    pendingAutoFireQueueRef.current = false;
    const cid = conversationIdRef.current;
    if (!cid) return;
    let alive = true;
    (async () => {
      if (autoFiringQueueRef.current) return;
      autoFiringQueueRef.current = true;
      try {
        const head = await claimSendQueueHead(cid);
        if (
          alive &&
          conversationIdRef.current === cid &&
          head &&
          (head.text ||
            (Array.isArray(head.content) && head.content.length > 0) ||
            (Array.isArray(head.refs) && head.refs.length > 0))
        ) {
          await sendMessageRef.current?.({
            overrideContent: head.content,
            overrideText: head.text || '',
            overrideRefs: head.refs,
            directSubagent: head.metadata?.direct_subagent || null,
            slashSkill: head.metadata?.slash_skill || null,
          });
        }
      } finally {
        autoFiringQueueRef.current = false;
      }
    })();
    return () => {
      alive = false;
    };
  }, [composerCanAct, streaming, claimSendQueueHead]);
  // 持久化的穿插用户消息（user_injection block）到达 messages 后，移除对应的乐观钉，避免重复
  useEffect(() => {
    setLiveInjections((prev) => {
      if (prev.length === 0) return prev;
      return reconcileInjections(prev, injectionBlocks(messages));
    });
  }, [messages]);

  /**
   * 新对话入口；可选携带 FlowTask 项目 / 文件夹归属，落地页发送首条消息时一并 POST 给 /api/conversations。
   * @param {{ flowtaskProjectId?: string|null, flowtaskFolderId?: string|null } | undefined} opts
   */
  const handleNewChat = (opts) => {
    const pid = opts && typeof opts.flowtaskProjectId === 'string' && opts.flowtaskProjectId.trim()
      ? opts.flowtaskProjectId.trim()
      : null;
    const fid = opts && typeof opts.flowtaskFolderId === 'string' && opts.flowtaskFolderId.trim()
      ? opts.flowtaskFolderId.trim()
      : null;
    pendingNewChatFlowtaskProjectIdRef.current = pid;
    pendingNewChatFlowtaskFolderIdRef.current = pid ? fid : null;
    // 新对话 **始终加密**（不再提供创建明文对话的路径）；本机无 K_user 时弹模态引导重登
    const hasKUser = (() => {
      try { return Boolean(window.localStorage?.getItem('flops_kUser')); } catch { return false; }
    })();
    if (!hasKUser) {
      setEncryptedConvLockedReason('no_kuser');
      return;
    }
    pendingNewChatEncryptedRef.current = true;
    navigate('/');
    setConversation(null);
    setMessages([]);
  };

  /** 用户在 pending 项目意图下转去打开已有会话，应清掉意图避免污染下次创建 */
  useEffect(() => {
    if (conversationId) {
      pendingNewChatFlowtaskProjectIdRef.current = null;
      pendingNewChatFlowtaskFolderIdRef.current = null;
    }
  }, [conversationId]);

  const streamStatusLabel =
    currentAssistantBlocks.some((b) => b.type === 'tool' && b.status === 'running')
      ? 'calling tools'
      : trailingThinkingText || thinkingStatus === 'thinking'
        ? 'thinking'
        : thinkingStatus === 'checking_tools'
          ? 'checking tools'
          : thinkingStatus === 'tool_running' || thinkingStatus === 'tool_result'
            ? 'calling tools'
            : thinkingStatus === 'awaiting_safety_confirmation'
              ? 'awaiting confirmation'
              : streamingFromResume
                ? 'resuming'
                : 'talking';

  const streamBlocks = useMemo(() => mergeDocumentBlocks(currentAssistantBlocks), [currentAssistantBlocks]);

  /**
   * 按 usage_runs 映射到每条「合并后」assistant 气泡下的本段用量。
   * last_message_index 是服务端原始 messages 下标，需经 mapRawMessageIndexToLocalAssistantIndex 对齐到界面 idx。
   */
  const usageByAssistantIdx = useMemo(() => {
    const m = {};
    const runs = conversation?.usage_runs;
    const raw = conversation?.messages;
    if (!Array.isArray(runs)) return m;
    const rawToLocal =
      Array.isArray(raw) && raw.length > 0 ? mapRawMessageIndexToLocalAssistantIndex(raw) : null;
    for (const r of runs) {
      const rawIdx = r.last_message_index;
      let localIdx = -1;
      if (rawToLocal) {
        localIdx = resolveLocalAssistantIndexFromRawUsageIndex(rawToLocal, rawIdx);
      }
      if (localIdx < 0 && typeof rawIdx === 'number' && rawIdx >= 0) {
        localIdx = rawIdx;
      }
      if (localIdx >= 0) m[localIdx] = r.usage;
    }
    return m;
  }, [conversation?.usage_runs, conversation?.messages]);

  /** Web 试点：在摘要覆盖边界插入非消息 UI（依赖 GET 会话中的 context_summaries / active） */
  /** 会话级上下文：输入框下方右侧环形进度（hover 详情，可点时跳转摘要） */
  /* 统一 slash 过滤列表（Skill + /codex /cc /cursor /agy，含 MRU 排序与受控模糊搜索） */
  const slashMenuFiltered = useMemo(
    () => buildUnifiedSlashOptions(slashMenuSkills, slashQuery, { recentUsage: slashRecentUsage }),
    [slashMenuSkills, slashQuery, slashRecentUsage],
  );
  /* ref 供 keydown 同步读取（闭包问题） */
  const slashMenuFilteredRef = useRef(slashMenuFiltered);
  slashMenuFilteredRef.current = slashMenuFiltered;
  const slashMenuActiveIdxRef = useRef(slashMenuActiveIdx);
  slashMenuActiveIdxRef.current = slashMenuActiveIdx;
  const slashMenuRef = useRef(null); // 菜单容器

  const slashMenuSlice = useMemo(
    () => computeSlashMenuVisibleSlice(slashMenuFiltered, slashMenuVisibleLimit),
    [slashMenuFiltered, slashMenuVisibleLimit],
  );

  useEffect(() => {
    if (slashMenuFiltered.length === 0) {
      if (slashMenuActiveIdx !== 0) setSlashMenuActiveIdx(0);
    } else if (slashMenuActiveIdx >= slashMenuFiltered.length) {
      setSlashMenuActiveIdx(slashMenuFiltered.length - 1);
    }
  }, [slashMenuFiltered.length, slashMenuActiveIdx]);

  const headerUsageStats =
    showTokenUsageInChat &&
    conversation?.usage_stats &&
    !conversationFetchLoading &&
    conversationId
      ? conversation.usage_stats
      : null;

  const headerUsageDisplay = useMemo(
    () =>
      formatConversationHeaderUsageDisplay(headerUsageStats, {
        currencyMode: usageCurrencyDisplay,
        modelPriceReference: modelConfigSnapshot.model_price_reference,
        selectedModelId: effectiveSelectedModel,
      }),
    [
      headerUsageStats,
      usageCurrencyDisplay,
      modelConfigSnapshot.model_price_reference,
      effectiveSelectedModel,
    ],
  );

  const composerContextMeter = useMemo(() => {
    if (!showTokenUsageInChat || !conversationId || conversationFetchLoading || !conversation) {
      return null;
    }
    if (!conversation.context_usage) return null;
    const contextOptions = {
      selectedModelId: effectiveSelectedModel,
      streamActive: streaming || streamingFromResume,
      modelContextWindowInfo: modelConfigSnapshot.model_context_window_info,
      modelContextWindowDefaultInfo: modelConfigSnapshot.model_context_window_default_info,
    };
    const ringPct = getComposerContextRingPercent(conversation, contextOptions);
    const msgPct = getConversationContextCompressMessagePercent(conversation);
    const scrollable = msgPct != null;
    let hoverDetail = formatContextComposerHoverDetail(conversation, { ...contextOptions, includeScrollHint: scrollable }).trim();
    if (!hoverDetail) {
      hoverDetail = ringPct == null ? '当前占用未知' : `约 ${Math.round(ringPct)}%`;
    }
    const ariaLabel =
      hoverDetail.replace(/\n/g, ' ').trim() + (scrollable ? ' 点击跳转摘要分界。' : '');
    return { ringPercent: ringPct, hoverDetail, scrollable, ariaLabel };
  }, [
    showTokenUsageInChat,
    conversationId,
    conversationFetchLoading,
    conversation,
    conversation?.active_context_summary_id,
    conversation?.context_summaries,
    conversation?.messages,
    conversation?.context_usage,
    streaming,
    streamingFromResume,
    effectiveSelectedModel,
    modelConfigSnapshot.model_context_window_info,
    modelConfigSnapshot.model_context_window_default_info,
  ]);

  const lastAssistantMessageIndex = useMemo(() => {
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i]?.role === 'assistant') return i;
    }
    return -1;
  }, [messages]);

  const contextCompressPlacement = useMemo(
    () =>
      resolveContextCompressDividerPlacement({
        messageCount: messages.length,
        rawMessages: conversation?.messages,
        contextSummaries: conversation?.context_summaries,
        activeContextSummaryId: conversation?.active_context_summary_id,
        rawViewOffset: messageWindowMeta != null ? messageWindowMeta.viewStart : 0,
        rawTotal:
          messageWindowMeta != null
            ? messageWindowMeta.total
            : Array.isArray(conversation?.messages)
              ? conversation.messages.length
              : 0,
      }),
    [
      messages.length,
      conversation?.messages,
      conversation?.context_summaries,
      conversation?.active_context_summary_id,
      messageWindowMeta,
    ],
  );

  const scrollToContextCompressAnchor = useCallback(() => {
    const doFine = () => {
      scrollChatToContextCompressCentered(messagesEndRef);
    };
    if (virtualMessageListRef.current?.scrollToContextCompressAnchor) {
      virtualMessageListRef.current.scrollToContextCompressAnchor(contextCompressPlacement, doFine);
      return;
    }
    doFine();
  }, [contextCompressPlacement]);

  const [manualCompactByConv, setManualCompactByConv] = useState({});
  const [manualCompactMonitorNonce, setManualCompactMonitorNonce] = useState(0);
  const manualCompactInflightRef = useRef(new Set());
  const activeConvIdForCompactRef = useRef(conversationId);
  activeConvIdForCompactRef.current = conversationId;
  const manualCompactLoadedConversationId = conversation?.id;
  const manualCompactActiveSummaryIdRef = useRef(conversation?.active_context_summary_id);
  manualCompactActiveSummaryIdRef.current = conversation?.active_context_summary_id;

  useEffect(() => {
    const cid = String(conversationId || '').trim();
    if (
      !cid ||
      !authenticated ||
      conversationFetchLoading ||
      !manualCompactLoadedConversationId ||
      String(manualCompactLoadedConversationId) !== cid
    ) {
      return undefined;
    }
    let disposed = false;
    let timer = null;
    let controller = null;

    const applyStatus = (payload) => {
      const next = manualCompactionStatusForUi(payload);
      setManualCompactByConv((prev) => {
        if (disposed) return prev;
        if (next) return { ...prev, [cid]: next };
        if (!Object.prototype.hasOwnProperty.call(prev, cid)) return prev;
        const copy = { ...prev };
        delete copy[cid];
        return copy;
      });
      return next;
    };

    const readStatus = async () => {
      controller = new AbortController();
      try {
        const response = await fetch(
          `${API_BASE}/conversations/${encodeURIComponent(cid)}/compact`,
          { headers: getAuthHeadersRef.current(), signal: controller.signal },
        );
        const payload = await response.json().catch(() => null);
        if (!response.ok) {
          throw new Error(String(payload?.detail || payload?.message || `请求失败（HTTP ${response.status}）`));
        }
        if (disposed) return;
        const next = applyStatus(payload);
        if (next?.state === 'running') {
          timer = window.setTimeout(readStatus, 1500);
        } else if (
          next?.state === 'compacted' &&
          typeof payload?.current_active_context_summary_id === 'string' &&
          payload.current_active_context_summary_id !== manualCompactActiveSummaryIdRef.current
        ) {
          // A refresh can load the conversation just before the compaction CAS.
          // Re-read once at the terminal edge so the summary/ring matches it.
          void refetchConversationCanonical(cid);
        }
      } catch (err) {
        if (disposed || err?.name === 'AbortError') return;
        applyStatus({
          status: 'unknown',
          message: String(err?.message || '暂时无法确认压缩状态，请稍后刷新。'),
        });
      }
    };

    void readStatus();
    return () => {
      disposed = true;
      if (timer != null) window.clearTimeout(timer);
      controller?.abort();
    };
  }, [
    conversationId,
    authenticated,
    conversationFetchLoading,
    manualCompactLoadedConversationId,
    manualCompactMonitorNonce,
    refetchConversationCanonical,
  ]);

  const manualCompactControl = useMemo(() => {
    const cid = String(conversationId || '').trim();
    if (!cid) {
      return { canCompact: false, disabledReason: '尚未创建对话，暂无可压缩内容' };
    }
    if (conversationFetchLoading || !conversation) {
      return { canCompact: false, disabledReason: '对话加载中，请稍候' };
    }
    const runBusy = Boolean(
      loading ||
        streaming ||
        streamingFromResume ||
        (typeof conversation?.active_chat_v2_run_id === 'string' && conversation.active_chat_v2_run_id.trim()),
    );
    if (runBusy) {
      return { canCompact: false, disabledReason: '对话正在运行中，请等待本轮回复结束后再压缩' };
    }
    const rawCount =
      messageWindowMeta != null && Number.isFinite(messageWindowMeta.total)
        ? messageWindowMeta.total
        : Array.isArray(conversation?.messages)
          ? conversation.messages.length
          : messages.length;
    if (rawCount < 2) {
      return { canCompact: false, disabledReason: '对话消息过少，暂无可压缩内容' };
    }
    return { canCompact: true, disabledReason: '' };
  }, [
    conversationId,
    conversationFetchLoading,
    conversation,
    loading,
    streaming,
    streamingFromResume,
    messageWindowMeta,
    messages.length,
  ]);

  const handleManualCompact = useCallback(async () => {
    const cid = String(conversationId || '').trim();
    if (!cid || !manualCompactControl.canCompact) return;
    if (manualCompactInflightRef.current.has(cid)) return;
    manualCompactInflightRef.current.add(cid);
    setManualCompactByConv((prev) => ({
      ...prev,
      [cid]: { state: 'running', message: '正在压缩当前对话上下文…' },
    }));
    try {
      const resolved = await resolveManualCompactionPost({
        submit: async () => {
          const body = {};
          const kc = getCachedKConv(cid);
          const boundAid = String(conversation?.bound_agent_id || '').trim();
          const ka = boundAid ? _resolveKAgentForSend(conversation, boundAid) : null;
          if (kc || ka) {
            const pub = await getTransportPubkey();
            if (kc) body.k_conv_wire = wrapKConvForWire(kc, pub);
            if (ka) body.k_agent_wire = wrapKAgentForWire(ka, pub);
          }
          const response = await fetch(`${API_BASE}/conversations/${encodeURIComponent(cid)}/compact`, {
            method: 'POST',
            headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
          });
          return {
            httpStatus: response.status,
            payload: await response.json().catch(() => null),
          };
        },
        readStatus: async () => {
          const response = await fetch(`${API_BASE}/conversations/${encodeURIComponent(cid)}/compact`, {
            headers: getAuthHeaders(),
          });
          const payload = await response.json().catch(() => null);
          if (!response.ok) {
            throw new Error(`压缩状态查询失败（HTTP ${response.status}）`);
          }
          return payload;
        },
      });
      const res = resolved.payload;

      if (res && res.compacted === true) {
        const activeSummaryRaw = res.active_context_summary_id ?? res.current_active_context_summary_id;
        const nextAid = typeof activeSummaryRaw === 'string' && activeSummaryRaw.trim()
          ? activeSummaryRaw.trim()
          : null;
        if (activeConvIdForCompactRef.current === cid) {
          if (res.context_usage) {
            const nextUsage = chooseContextUsageSnapshot(res.context_usage, contextUsageRef.current, cid);
            contextUsageRef.current = nextUsage;
          }
          if (projectionIsUsable(res.context_projection_l1)) {
            lastGoodProjectionRef.current = res.context_projection_l1;
          }
          setConversation((prev) => {
            if (!prev || prev.id !== cid) return prev;
            return {
              ...prev,
              ...(nextAid ? { active_context_summary_id: nextAid } : {}),
              ...(Array.isArray(res.context_summaries) ? { context_summaries: res.context_summaries } : {}),
              ...(res.context_usage ? { context_usage: contextUsageRef.current } : {}),
              ...(res.context_projection_l1 ? { context_projection_l1: res.context_projection_l1 } : {}),
            };
          });
        }
        const generation = Number.isInteger(res.generation) ? res.generation : res.current_generation;
        const genNote = Number.isInteger(generation) ? `（第 ${generation} 代）` : '';
        setManualCompactByConv((prev) => ({
          ...prev,
          [cid]: { state: 'compacted', message: `已完成上下文压缩${genNote}` },
        }));
        if (resolved.source !== 'post' || res.display_data_complete === false) {
          void refetchConversationCanonical(cid);
        }
      } else {
        const next = manualCompactionStatusForUi(res) || {
          state: 'error',
          message: MANUAL_COMPACTION_UNKNOWN_MESSAGE,
        };
        setManualCompactByConv((prev) => ({
          ...prev,
          [cid]: next,
        }));
        if (next.state === 'running') {
          setManualCompactMonitorNonce((value) => value + 1);
        }
      }
    } catch {
      setManualCompactByConv((prev) => ({
        ...prev,
        [cid]: {
          state: 'error',
          message: MANUAL_COMPACTION_UNKNOWN_MESSAGE,
        },
      }));
    } finally {
      manualCompactInflightRef.current.delete(cid);
    }
  }, [
    conversationId,
    manualCompactControl.canCompact,
    conversation,
    getAuthHeaders,
    projectionIsUsable,
    refetchConversationCanonical,
  ]);

  // ── Cocoder 代码引用点击（对齐 Desktop + CoBrowser showDocument 工作区承接）────
  // 1) 目标已落在某个已打开工作区根内（同执行端）→ 直接切到 cocoder、打开原文件并高亮行号；
  // 2) 目标不在任何已打开工作区内 → 先经目标执行端预检可访问性，再弹出与 CoBrowser showDocument
  //    相同的 CocoderAddRootModal 选择工作区根；添加后继续打开原文件和行号，取消不改变现状。
  const cocoderPickModalDevices = useMemo(
    () =>
      cocoderWorkspacePick
        ? mergePickModalDevices(
            cocoderDevices,
            cocoderWorkspacePick.deviceId,
            cocoderDeviceLabels[cocoderWorkspacePick.deviceId],
          )
        : cocoderDevices,
    [cocoderDevices, cocoderWorkspacePick, cocoderDeviceLabels],
  );
  const isCocoderPathInWorkspace = useCallback((deviceId, path) => {
    const dev = String(deviceId || '').trim();
    const p = String(path || '').trim();
    if (!dev || !p) return false;
    return cocoderRootsRef.current.some((r) => r.deviceId === dev && isPathWithinRoot(p, r.path));
  }, []);
  const openCocoderFileAtLineNow = useCallback(
    ({ deviceId, path, lineStart, lineEnd, preview = false }) => {
      const { lineStart: ls, lineEnd: le } = normalizeRefLineRange(lineStart, lineEnd);
      switchLeftPaneMode('cocoder');
      openCocoderFile({ deviceId, path }, { preview: !!preview });
      cocoderRevealNonceRef.current += 1;
      setCocoderRevealTarget({
        nonce: cocoderRevealNonceRef.current,
        fileKey: rootIdFor(deviceId, path),
        lineStart: ls,
        lineEnd: le,
      });
    },
    [switchLeftPaneMode, openCocoderFile],
  );
  const openCocoderTarget = useCallback(
    async ({ deviceId, path, selection, preview = false }) => {
      if (!isCocoderPathInWorkspace(deviceId, path)) return { success: false, reason: 'outside-roots' };
      try {
        await cocoderStatFile({ session: cocoderSession, deviceId, path });
      } catch (e) {
        if (!isUnknownStatToolError(e)) {
          return { success: false, reason: showDocReasonFromError(e) };
        }
      }
      openCocoderFileAtLineNow({
        deviceId,
        path,
        lineStart: selection && selection.lineStart ? selection.lineStart : undefined,
        lineEnd: selection && selection.lineEnd ? selection.lineEnd : undefined,
        preview: !!preview,
      });
      return { success: true, kind: 'file' };
    },
    [cocoderSession, isCocoderPathInWorkspace, openCocoderFileAtLineNow],
  );
  const openCocoderRef = useCallback(
    ({ deviceId, path, lineStart, lineEnd, preview = false } = {}) => {
      const dev = String(deviceId || '').trim();
      const p = String(path || '').trim();
      if (!dev || !p || !authenticated) return;
      if (isCocoderPathInWorkspace(dev, p)) {
        openCocoderFileAtLineNow({ deviceId: dev, path: p, lineStart, lineEnd, preview });
        return;
      }
      const { lineStart: ls, lineEnd: le } = normalizeRefLineRange(lineStart, lineEnd);
      const reqNonce = ++cocoderRefPickNonceRef.current;
      void (async () => {
        let realPath = '';
        try {
          const stat = await cocoderStatFile({ session: cocoderSession, deviceId: dev, path: p });
          if (stat && stat.path) realPath = stat.path;
        } catch (e) {
          if (cocoderRefPickNonceRef.current !== reqNonce) return;
          if (!isUnknownStatToolError(e)) {
            showCocoderRefToast(formatCocoderOpenErrorMessage(p, showDocReasonFromError(e)));
            return;
          }
        }
        if (cocoderRefPickNonceRef.current !== reqNonce) return;
        const matchedOpenPath = isCocoderPathInWorkspace(dev, p)
          ? p
          : realPath && isCocoderPathInWorkspace(dev, realPath)
            ? realPath
            : '';
        if (matchedOpenPath) {
          openCocoderFileAtLineNow({ deviceId: dev, path: matchedOpenPath, lineStart: ls, lineEnd: le, preview });
          return;
        }
        refreshCocoderDevices();
        setCocoderWorkspacePick({
          source: 'coderef',
          deviceId: dev,
          dir: suggestRootDirForRef(realPath || p, 'file'),
          target: {
            path: p,
            realPath,
            kind: 'file',
            selection: { lineStart: ls, lineEnd: le },
            preview: !!preview,
          },
        });
      })();
    },
    [
      authenticated,
      isCocoderPathInWorkspace,
      openCocoderFileAtLineNow,
      cocoderSession,
      showCocoderRefToast,
      refreshCocoderDevices,
    ],
  );
  useEffect(() => {
    const t = cocoderOpenAfterRoot;
    if (!t) return;
    if (!cocoderRoots.some((r) => r.id === t.rootId)) return;
    if (cocoderOpenAfterRootTimerRef.current) {
      clearTimeout(cocoderOpenAfterRootTimerRef.current);
      cocoderOpenAfterRootTimerRef.current = null;
    }
    setCocoderOpenAfterRoot(null);
    void openCocoderTarget({
      deviceId: t.deviceId,
      path: t.path,
      selection: t.selection,
      preview: !!t.preview,
    }).then(
      (result) => {
        if (!result || !result.success) {
          showCocoderRefToast(formatCocoderOpenErrorMessage(t.path, (result && result.reason) || 'open-failed'));
        }
      },
      () => {
        showCocoderRefToast(formatCocoderOpenErrorMessage(t.path, 'open-failed'));
      },
    );
  }, [cocoderRoots, cocoderOpenAfterRoot, openCocoderTarget, showCocoderRefToast]);

  return (
    <ConversationReferencesProvider key={conversationId || "new"} api={conversationRefsApi}>
    <CocoderRefContext.Provider value={openCocoderRef}>
    <CocoderWorkspaceContext.Provider value={isCocoderPathInWorkspace}>
    <div className="chat-container">
      <div
        className={`conversation-list-shell${
          conversationSidebarResizing ? ' conversation-list-shell--resizing' : ''
        }`}
        style={{ width: `${conversationSidebarWidth}px` }}
      >
        <ConversationList
          onNewChat={handleNewChat}
          onContinueConversation={requestContinueConversation}
          onMarkConversationUnread={markConversationUnread}
          onClearActiveUnread={handleClearActiveUnread}
          onConversationUnreadEvent={handleConversationUnreadEvent}
          onInboxUnreadSnapshot={handleInboxUnreadSnapshot}
          onActiveConversationInboxState={setActiveConvInboxState}
          expandArchivedRequest={activeExpandArchivedRequest}
          onConsumeExpandArchivedRequest={consumeExpandArchivedRequest}
          activeFlowtaskProjectId={routeFlowtaskProjectId}
          activeConversationId={conversationId}
          onConversationRun={handleInboxConversationRun}
          onConversationHistoryChanged={(cid) => handleInboxConversationRun(cid, false)}
          onBackgroundTasks={setBackgroundTasksByConversation}
          archivedIds={archivedConversationIds}
          syncedArchivedIds={syncedArchivedConversationIds}
          legacyPendingIds={legacyPendingArchiveIds}
          unconfirmedArchiveIds={unconfirmedArchiveIds}
          archiveSupported={archiveSupported}
          canArchive={canArchive}
          canOpenArchivedView={canOpenArchivedView}
          archiveError={archiveError}
          onClearArchiveError={clearArchiveError}
          onSetConversationArchived={setConversationArchived}
          onSyncLegacyArchive={syncLegacyArchiveToServer}
          onDismissLegacyArchive={dismissLegacyArchive}
          onSyncAllLegacyArchives={syncAllLegacyArchivesToServer}
          onDismissAllLegacyArchives={dismissAllLegacyArchives}
          onArchiveFrame={applyArchiveFrame}
          onRefreshArchives={refreshArchives}
          onCheckUnknownArchiveOp={checkUnknownArchiveOp}
          onDismissUnknownArchiveOp={dismissUnknownArchiveOp}
          onConversationDeleted={clearDeletedConversationArchive}
          onOwnedConversationIdsChange={handleOwnedConversationIdsChange}
        />
        <AccountMenu
          user={user}
          onLogout={logout}
          variant="sidebar"
          className="chat-sidebar-account-menu"
          onOpenArchivedConversations={
            canOpenArchivedView ? requestOpenArchivedConversations : undefined
          }
        />
        <div
          className="conversation-list-resize-handle"
          onMouseDown={onConversationSidebarResizeStart}
          title="拖拽调整会话列表宽度"
          role="separator"
          aria-orientation="vertical"
          aria-valuenow={conversationSidebarWidth}
        />
      </div>
      <ConversationInfoModal
        open={Boolean(conversationInfoSummary)}
        onClose={() => setConversationInfoSummary(null)}
        summary={conversationInfoSummary}
        agentIds={agentIds}
        getAuthHeaders={getAuthHeaders}
        conversationTitleById={conversationTitleById}
      />
      <MessageDetailsModal
        open={Boolean(messageDetailsTarget)}
        onClose={() => setMessageDetailsTarget(null)}
        message={messageDetailsTarget}
      />
      <SubagentViewModal
        open={subagentViewOpen}
        onClose={() => setSubagentViewOpen(false)}
        parentConversationId={conversationId}
        targetSessionId={subagentViewTarget}
        title={subagentViewTitle}
        agentType={subagentViewAgentType}
        deviceId={subagentViewDeviceId}
        cwd={subagentViewCwd}
        getAuthHeaders={getAuthHeaders}
        makeKConvWire={makeKConvWire}
        onOpenConversation={handleOpenConversation}
      />
      <ConversationDiagModal
        open={diagModalOpen}
        onClose={() => setDiagModalOpen(false)}
        conversation={conversation}
      />
      <AttachmentPreviewModal
        open={attachmentsPreviewOpen}
        onClose={() => setAttachmentsPreviewOpen(false)}
        attachments={conversationAttachmentsList}
        initialIndex={0}
        agentLabel={composerAgentLabel}
      />
      <RegenerateConfirmModal
        open={Boolean(regenConfirmRequest)}
        detail={regenConfirmRequest?.detail}
        onCancel={() => setRegenConfirmRequest(null)}
        onConfirm={() => {
          const payload = regenConfirmRequest;
          setRegenConfirmRequest(null);
          if (payload) {
            void handleRegenerateRef.current?.(
              payload.request,
              { confirmNonLatestRegenerate: true, optimisticState: payload.optimisticState },
            );
          }
        }}
      />
      <BranchConfirmModal
        open={Boolean(branchConfirmRequest)}
        title={branchConfirmRequest?.title}
        messageCount={branchConfirmRequest?.messageCount}
        onCancel={() => setBranchConfirmRequest(null)}
        onConfirm={() => {
          const req = branchConfirmRequest;
          setBranchConfirmRequest(null);
          if (!req) return;
          // 在用户手势内预开空白标签，规避 fetch 之后 window.open 被弹窗拦截；
          // 续聊成功 → 导航到新对话，失败 → handleContinueConversation 内部关掉它。
          let win = null;
          try { win = window.open('about:blank', '_blank'); } catch { /* ignore */ }
          void handleContinueConversation(req.convOverride, win);
        }}
      />
      <div
        className={`chat-main${isFileDragging && !routeFlowtaskProjectId ? ' chat-main--file-dragging' : ''}`}
        onDragEnter={onChatPageDragEnter}
        onDragOver={onChatPageDragOver}
        onDragLeave={onChatPageDragLeave}
        onDrop={onChatPageDrop}
        onPaste={onChatPagePaste}
      >
        {isFileDragging && !routeFlowtaskProjectId ? (
          <div className="chat-file-drop-overlay" aria-hidden="true">
            <div className="chat-file-drop-overlay__card">
              <div className="chat-file-drop-overlay__icon" aria-hidden="true">
                <svg viewBox="0 0 24 24" width="32" height="32" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round">
                  <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
                  <polyline points="17 8 12 3 7 8" />
                  <line x1="12" y1="3" x2="12" y2="15" />
                </svg>
              </div>
              <div className="chat-file-drop-overlay__title">松开以添加为附件</div>
              <div className="chat-file-drop-overlay__hint">
                图片走多模态；其它文件上传后以 URL 形式附带
              </div>
            </div>
          </div>
        ) : null}
        {routeFlowtaskProjectId ? (
          <FlowtaskProjectDetailPage
            projectId={routeFlowtaskProjectId}
            getAuthHeaders={getAuthHeaders}
            onNewChat={handleNewChat}
            archivedIds={archivedConversationIds}
          />
        ) : (
          <>
        <div className="chat-header">
          <div className="chat-header-title-block">
            <div className="chat-header-title-row">
              {/* 原地编辑标题：失焦保存。详情弹窗已挪到右上角 ⋯ 菜单 onOpenInfo。
                  encrypted 对话保存时会把 K_conv 包成 k_conv_wire 一起发，让 server 重加密 title。
                  保存成功后 server 打 title_user_set 标记，自动起名 agent 不再覆盖。 */}
              {conversationFetchLoading && conversationId ? (
                <div className="chat-header-title-display chat-header-title-display--loading">加载中…</div>
              ) : conversationId && conversation ? (
                <EditableTitle
                  title={conversation.title || ''}
                  onSave={handleSaveConvTitle}
                  placeholder="新对话"
                  className="chat-header-title-container"
                  titleClassName="chat-header-title-display"
                />
              ) : (
                <div className="chat-header-title-display chat-header-title-display--placeholder">新对话</div>
              )}
              {/* 加密对话标识：title 右边一个小绿锁，hover 看提示 */}
              {conversation && conversation.encrypted && conversationId && !conversationFetchLoading && (
                <span
                  title="此对话已端到端加密：消息 / 工具调用 / 思考全部密文落库，server 看不到原文。"
                  aria-label="端到端加密对话"
                  style={{
                    display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
                    marginLeft: 6, color: 'var(--color-success, #2e8b57)',
                    cursor: 'help', opacity: 0.85,
                  }}
                >
                  <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
                    <rect x="3" y="11" width="18" height="11" rx="2" ry="2" />
                    <path d="M7 11V7a5 5 0 0 1 10 0v4" />
                  </svg>
                </span>
              )}
              {/* 续聊标识：fork 出来的对话, 标题右边一个 GitBranch 图标 + 来自 X tag。
                  点 tag 跳到源对话; source_title_snapshot 是 fork 那一刻的快照,
                  源后改名不跟随(正文消息也都是快照)。 */}
              {conversation && conversation.forked_from && conversation.forked_from.conv_id && conversationId && !conversationFetchLoading && (() => {
                const ff = conversation.forked_from;
                const srcId = ff.conv_id;
                const srcTitle = (ff.source_title_snapshot || '').trim();
                const labelText = srcTitle ? `来自 ${srcTitle}` : '由其它对话续聊而来';
                return (
                  <button
                    type="button"
                    className="chat-header-forked-from-tag"
                    onClick={() => { try { navigate(`/c/${srcId}`); } catch { /* ignore */ } }}
                    title={`点击跳到源对话 (fork 时间: ${ff.forked_at || '未知'})`}
                    style={{
                      display: 'inline-flex', alignItems: 'center', gap: 4,
                      marginLeft: 8, padding: '2px 6px', borderRadius: 4,
                      border: '1px solid var(--color-border, #d8d8d8)',
                      background: 'transparent', color: 'var(--color-text-muted)',
                      fontSize: 12, cursor: 'pointer', maxWidth: 240,
                      overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap',
                    }}
                  >
                    <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
                      <line x1="6" y1="3" x2="6" y2="15" />
                      <circle cx="18" cy="6" r="3" />
                      <circle cx="6" cy="18" r="3" />
                      <path d="M18 9a9 9 0 0 1-9 9" />
                    </svg>
                    <span style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>{labelText}</span>
                  </button>
                );
              })()}
              {/* 明文对话升级为加密的入口现在挪到右上角 ⋯ 菜单里。 */}
              {headerUsageDisplay ? (
                <UsageHoverTooltip
                  className={USAGE_HINT_INLINE_ELLIPSIS_CLASS}
                  content={headerUsageDisplay.hoverDetail}
                  placement="below"
                  align="start"
                >
                  {headerUsageDisplay.headerLine}
                </UsageHoverTooltip>
              ) : null}
            </div>
          </div>
          <div className="header-actions">
            <VoiceToggleButton
              enabled={ttsAutoplay}
              suppressed={ttsAutoplay && voiceSuppressed}
              suppressedBy={voiceSuppressedBy}
              connState={ttsAutoplay ? voiceConnState : 'idle'}
              onToggle={toggleTtsAutoplay}
            />
            <ConversationHeaderMenu
              conversation={conversation}
              hasKUser={(() => {
                try { return Boolean(window.localStorage?.getItem('flops_kUser')); } catch { return false; }
              })()}
              isArchived={Boolean(conversationId && archivedConversationIds.has(String(conversationId)))}
              onToggleArchive={
                conversation &&
                conversationId &&
                !unconfirmedArchiveIds.has(String(conversationId)) &&
                (canArchive || archivedConversationIds.has(String(conversationId)))
                  ? () => {
                      const sid = String(conversationId);
                      const nextArchived = !archivedConversationIds.has(sid);
                      void setConversationArchived(sid, nextArchived).catch(() => {});
                    }
                  : undefined
              }
              onOpenInfo={openConversationInfoFromHeader}
              onMarkUnread={
                conversation &&
                conversationId &&
                !(activeConvInboxState.conversationId === conversationId && activeConvInboxState.unread) &&
                !(activeConvInboxState.conversationId === conversationId && activeConvInboxState.running) &&
                !streaming
                  ? () => void markConversationUnread(conversationId)
                  : undefined
              }
              onOpenDiag={() => setDiagModalOpen(true)}
              onUpgrade={upgradeCurrentConvToEncrypted}
              onContinue={conversation ? () => requestContinueConversation() : undefined}
            />
            {ADMIN_USER_IDS.includes(user?.id) && (
              <Link to="/admin" className="admin-button">
                进入后台
              </Link>
            )}
            <ThemeToggleButton />
          </div>
        </div>
        <FlowDocItemMetaProvider
          conversationId={conversationId}
          getAuthHeaders={getAuthHeaders}
          peekItemName={peekFlowdocTxItemName}
        >
          <>
          <div
            ref={chatBodyRef}
            className={`chat-body${
              leftPaneVisible ? ' chat-body--cowriter' : ''
            }${cowriterWideTreeActive ? ' chat-body--cowriter-wide-tree' : ''}`}
            style={{
              ...(cowriterWideTreeActive
                ? { '--cowriter-external-tree-width': `${cowriterExternalTreeWidth}px` }
                : {}),
              '--cowriter-group-padding-left': `${cowriterGroupPaddingLeft}px`,
            }}
          >
            {cowriterVisible && cowriterWideTreeActive && cowriterExternalTreeManager ? (
              <div className="cowriter-external-tree-wrap" aria-label="外置文档目录">
                <CowriterFlowDocTreeSidebar
                  open
                  onClose={() => {}}
                  treeManager={cowriterExternalTreeManager}
                  activeDocId={cowriterActiveDocId}
                  openDocIds={cowriterOpenDocIds}
                  onOpenDocument={openDocFromExternalTree}
                  draftsSectionMode="session"
                  currentConversationId={conversationId}
                  conversationTitleById={conversationTitleById}
                  agentDisplayName={composerAgentLabel}
                  getAuthHeaders={getAuthHeaders}
                  headerSlot={
                    <SidebarModeSwitcher
                      mode={chatLayoutMode}
                      onSelectMode={switchLeftPaneMode}
                      activeModes={activeLeftPaneModes}
                    />
                  }
                />
                <div
                  className="cowriter-external-tree-resize-handle"
                  onMouseDown={onCowriterExternalTreeResizeStart}
                  title="拖拽调整目录宽度"
                  role="separator"
                  aria-orientation="vertical"
                  aria-valuenow={cowriterExternalTreeWidth}
                />
              </div>
            ) : null}
            {/* Coplanner wide-tree 外置项目侧栏（头部含模式切换器）+ 拖拽条，几何与 cowriter 外置树一致。 */}
            {coplannerVisible && cowriterWideTreeActive ? (
              <div className="cowriter-external-tree-wrap" aria-label="外置项目目录">
                <CoplannerProjectTreeSidebar
                  selectedProjectId={coplannerActiveProjectId}
                  openProjectIds={coplannerOpenProjectIds}
                  onSelectProject={(pid) => openCoplannerProject(pid)}
                  onCreateProject={openCoplannerCreateProject}
                  headerSlot={
                    <SidebarModeSwitcher
                      mode={chatLayoutMode}
                      onSelectMode={switchLeftPaneMode}
                      activeModes={activeLeftPaneModes}
                    />
                  }
                />
                <div
                  className="cowriter-external-tree-resize-handle"
                  onMouseDown={onCowriterExternalTreeResizeStart}
                  title="拖拽调整目录宽度"
                  role="separator"
                  aria-orientation="vertical"
                  aria-valuenow={cowriterExternalTreeWidth}
                />
              </div>
            ) : null}
            {/* Cocoder wide-tree 外置文件目录列（头部含模式切换器）+ 拖拽条，几何与 cowriter/coplanner 外置树一致。
                空间足够（cowriterWideTreeActive）时常驻在外，CocoderPane 内联抽屉由 hideModeSwitcher 关闭。 */}
            {cocoderVisible && cowriterWideTreeActive ? (
              <div className="cowriter-external-tree-wrap" aria-label="外置代码目录">
                <CocoderFileTree
                  onInsertDirRef={insertCocoderDirRef}
                  onInsertFileRef={insertCocoderFileRef}
                  roots={cocoderRoots}
                  session={cocoderSession}
                  sessionId={conversationId}
                  deviceLabels={cocoderDeviceLabels}
                  offlineDeviceIds={cocoderOfflineDeviceIds}
                  onRetryDevice={refreshCocoderDevices}
                  activeFile={cocoderActiveFile}
                  expandedKeys={cocoderExpandedKeys}
                  onExpandedChange={handleCocoderExpandedChange}
                  onOpenFile={openCocoderFile}
                  onOpenFileAtLine={openCocoderRef}
                  onRemoveRoot={removeCocoderRoot}
                  safeMode={cocoderSafeMode}
                  onToggleSafeMode={toggleCocoderSafeMode}
                  onOpenTerminal={openCocoderTerminal}
                  onOpenGitGraph={openCocoderGitGraph}
                  onOpenPerformance={openCocoderPerformance}
                  onOpenDiskLens={openCocoderDiskLens}
                  headerSlot={
                    <SidebarModeSwitcher
                      mode={chatLayoutMode}
                      onSelectMode={switchLeftPaneMode}
                      activeModes={activeLeftPaneModes}
                    />
                  }
                />
                <div
                  className="cowriter-external-tree-resize-handle"
                  onMouseDown={onCowriterExternalTreeResizeStart}
                  title="拖拽调整目录宽度"
                  role="separator"
                  aria-orientation="vertical"
                  aria-valuenow={cowriterExternalTreeWidth}
                />
              </div>
            ) : null}
            {cowriterVisible ? (
              <div
                className={`cowriter-doc-pane-shell${
                  cowriterPaneResizing ? ' cowriter-doc-pane-shell--resizing' : ''
                }`}
                data-cowriter-chrome-text-preset={cowriterChromeTextPreset}
                data-cowriter-doc-kind={cowriterDocKind}
                style={{ width: `${cowriterPaneEffectiveWidthPx}px` }}
              >
                <CowriterDocPane
                  openDocIds={cowriterOpenDocIds}
                  activeDocId={cowriterActiveDocId}
                  conversationId={conversationId}
                  conversationTitleById={conversationTitleById}
                  agentDisplayName={composerAgentLabel}
                  getKConvWire={getCurrentConversationKConvWire}
                  serverBaseUrl=""
                  getAuthHeaders={getAuthHeaders}
                  token={token}
                  authenticated={authenticated}
                  layoutMode={chatLayoutMode}
                  onSelectLayoutMode={switchLeftPaneMode}
                  activeLayoutModes={activeLeftPaneModes}
                  collabUser={
                    user?.id
                      ? { id: String(user.id), nickname: user.nickname || '' }
                      : null
                  }
                  onSelectDoc={onSelectCowriterDocTab}
                  onOpenDoc={onActivateCowriterFromDoc}
                  onCloseDoc={removeCowriterDoc}
                  onClosePane={exitCowriterLayout}
                  focusAnchorRequest={cowriterFocusAnchor}
                  onFocusAnchorHandled={onCowriterFocusAnchorHandled}
                  pendingSubdocTab={cowriterPendingSubdocTab}
                  onConsumePendingSubdocTab={onConsumeCowriterPendingSubdocTab}
                  chromeTextPreset={cowriterChromeTextPreset}
                  onChromeTextPresetChange={setCowriterChromeTextPreset}
                  tabTitleOverrides={cowriterDraftTabTitleByDocId}
                  localDraftMarkdownByDocId={cowriterDraftMarkdownByDocId}
                  hideInlineTreeUI={cowriterWideTreeActive}
                  onPickSelectionAsChatRef={handlePickSelectionAsChatRef}
                  onPickDocAsChatRef={(id, detail) => insertFlowDocReferenceInComposer(id, detail?.label, detail?.docType)}
                />
                <div
                  className="cowriter-doc-pane-resize-handle"
                  onMouseDown={onCowriterPaneResizeStart}
                  title="拖拽调整文档区宽度"
                  role="separator"
                  aria-orientation="vertical"
                  aria-valuenow={cowriterPaneEffectiveWidthPx}
                />
              </div>
            ) : null}
            {/* Coplanner 左栏：与 cowriter 共用分栏外壳（宽度 + resize handle）；两块条件互斥，
                跨 mode 切换是整列卸载而非隐藏，切回由各自 state 恢复。 */}
            {coplannerVisible ? (
              <div
                className={`cowriter-doc-pane-shell${
                  cowriterPaneResizing ? ' cowriter-doc-pane-shell--resizing' : ''
                }`}
                data-cowriter-chrome-text-preset={cowriterChromeTextPreset}
                data-left-pane-mode="coplanner"
                data-cowriter-doc-kind="flowbase"
                style={{ width: `${cowriterPaneEffectiveWidthPx}px` }}
              >
                <CoplannerPane
                  isActive
                  layoutMode={chatLayoutMode}
                  onSelectLayoutMode={switchLeftPaneMode}
                  onClosePane={closeCoplannerActiveProject}
                  openProjectIds={coplannerOpenProjectIds}
                  activeProjectId={coplannerActiveProjectId}
                  userId={user?.id ? String(user.id) : ''}
                  onSelectProject={(pid) => openCoplannerProject(pid)}
                  onCloseProject={(pid) => closeCoplannerProject(pid)}
                  onCreateProject={openCoplannerCreateProject}
                  hideModeSwitcher={cowriterWideTreeActive}
                  activeLayoutModes={activeLeftPaneModes}
                  focusTaskRequest={coplannerFocusTask}
                  onFocusResult={handleCoplannerFocusResult}
                  onInsertTaskRef={insertFlowtaskTaskRef}
                />
                {coplannerFocusToast ? (
                  <div className="coplanner-focus-toast" role="status">
                    {coplannerFocusToast}
                  </div>
                ) : null}
                <div
                  className="cowriter-doc-pane-resize-handle"
                  onMouseDown={onCowriterPaneResizeStart}
                  title="拖拽调整项目区宽度"
                  role="separator"
                  aria-orientation="vertical"
                  aria-valuenow={cowriterPaneEffectiveWidthPx}
                />
              </div>
            ) : null}
            {/* Cocoder 代码工作区（Web W2 只读浏览）：与 cowriter/coplanner 共用分栏外壳几何。
                引用回调与 Desktop 共用两阶段生命周期；同步选区与异步 Git 引用保序插入。 */}
            {cocoderVisible ? (
              <div
                className={`cowriter-doc-pane-shell${
                  cowriterPaneResizing ? ' cowriter-doc-pane-shell--resizing' : ''
                }`}
                data-cowriter-chrome-text-preset={cowriterChromeTextPreset}
                data-left-pane-mode="cocoder"
                data-cowriter-doc-kind="flowbase"
                style={{ width: `${cowriterPaneEffectiveWidthPx}px` }}
              >
                {/* 空间足够（cowriterWideTreeActive）时树移到外置目录列（上方宿主渲染），此处隐藏内联 combo；
                    空间不足时 hideModeSwitcher=false 回落内联抽屉模式并注入树开关按钮（否则文件树困在无开关的
                    关闭抽屉里永远打不开，W2 实测点确认无反应根因）。 */}
                <CocoderPane
                  onInsertSelectionRef={insertCocoderSelectionRef}
                  onInsertDirRef={insertCocoderDirRef}
                  onInsertFileRef={insertCocoderFileRef}
                  onInsertRef={insertReadyRef}
                  onBeginRef={beginComposerRef}
                  layoutMode={chatLayoutMode}
                  onSelectLayoutMode={switchLeftPaneMode}
                  onClosePane={closeCocoderMode}
                  hideModeSwitcher={cowriterWideTreeActive}
                  LeadControls={CocoderTreeLeadControls}
                  activeLayoutModes={activeLeftPaneModes}
                  session={cocoderSession}
                  sessionId={conversationId}
                  roots={cocoderRoots}
                  devices={cocoderDevices}
                  deviceLabels={cocoderDeviceLabels}
                  offlineDeviceIds={cocoderOfflineDeviceIds}
                  onRetryDevice={refreshCocoderDevices}
                  deviceWorkspaceRoots={cocoderDeviceWorkspaceRoots}
                  onResolveWorkspaceRoot={registerCocoderWorkspaceRoot}
                  onPinPerformanceWidget={topBarWidgets?.enablePerformanceWidget}
                  isPerformanceWidgetPinned={topBarWidgets?.isPerformanceWidgetEnabled}
                  activeFile={cocoderActiveFile}
                  openFiles={cocoderOpenFiles}
                  activeFileKey={cocoderActiveFileKey}
                  previewFileKey={cocoderPreviewFileKey}
                  onPromoteFile={promoteCocoderPreview}
                  onOpenFile={openCocoderFile}
                  onOpenFileAtLine={openCocoderRef}
                  revealTarget={cocoderRevealTarget}
                  onSelectFile={selectCocoderFile}
                  onCloseFile={closeCocoderFile}
                  onCloseFiles={closeCocoderFiles}
                  onRemoveRoot={removeCocoderRoot}
                  expandedKeys={cocoderExpandedKeys}
                  onExpandedChange={handleCocoderExpandedChange}
                  safeMode={cocoderSafeMode}
                  onToggleSafeMode={toggleCocoderSafeMode}
                  onOpenTerminal={openCocoderTerminal}
                  terminals={cocoderTerminals}
                  activeTermKey={cocoderActiveTermKey}
                  onSelectTerminal={selectCocoderTerminal}
                  onCloseTerminal={closeCocoderTerminal}
                  onRenameTerminal={renameCocoderTerminal}
                  onRestartTerminal={restartCocoderTerminal}
                  onTerminalSessionGone={markCocoderTerminalExited}
                  onTerminalCwdRequired={handleCocoderTerminalCwdRequired}
                  onTerminalAlreadyReactivated={handleCocoderTerminalAlreadyReactivated}
                  onTerminalEstablished={forgetCocoderTerminalCreatable}
                  terminalCwds={cocoderTermCwdRef.current}
                  terminalReactivateMeta={cocoderTermReactivateRef.current}
                  terminalCreatableIds={cocoderTermCreatableRef.current}
                  onOpenGitGraph={openCocoderGitGraph}
                  gitView={cocoderActiveGitTab}
                  onCloseGitView={closeCocoderGitGraph}
                  onOpenPerformance={openCocoderPerformance}
                  onOpenDiskLens={openCocoderDiskLens}
                  lensView={cocoderActiveLensTab}
                  onCloseDiskLens={closeCocoderDiskLens}
                  onConfirmDiskLensTarget={confirmCocoderDiskLensTarget}
                  paneActive
                />
                <div
                  className="cowriter-doc-pane-resize-handle"
                  onMouseDown={onCowriterPaneResizeStart}
                  title="拖拽调整代码区宽度"
                  role="separator"
                  aria-orientation="vertical"
                  aria-valuenow={cowriterPaneEffectiveWidthPx}
                />
                {cocoderAddOpen ? (
                  <CocoderAddRootModal
                    session={cocoderSession}
                    devices={cocoderDevices}
                    onAdd={addCocoderRoot}
                    onClose={() => {
                      setCocoderAddOpen(false);
                      // 取消且当前没有真根 → 退出 cocoder（不留空工作区）。
                      if (cocoderRoots.length === 0) closeCocoderMode();
                    }}
                  />
                ) : null}
              </div>
            ) : null}
            {cocoderWorkspacePick ? (
              <CocoderAddRootModal
                key={`${cocoderWorkspacePick.source}:${cocoderWorkspacePick.deviceId}:${cocoderWorkspacePick.dir}:${cocoderWorkspacePick.target?.path || ''}`}
                session={cocoderSession}
                devices={cocoderPickModalDevices}
                preferredDeviceIds={[cocoderWorkspacePick.deviceId]}
                initialPath={cocoderWorkspacePick.dir}
                title="该路径不在已打开的工作区内 —— 选择要添加为工作区根的目录"
                confirmLabel="添加并打开"
                ariaLabel="选择要添加为工作区根的目录"
                onAdd={(dev, absPath, workspaceRoot) => {
                  const pick = cocoderWorkspacePick;
                  const t = pick.target;
                  addCocoderRoot(dev, absPath, workspaceRoot);
                  const resolved = resolvePickedTargetPath({
                    pickDeviceId: pick.deviceId,
                    pickedDeviceId: dev,
                    pickedRootPath: absPath,
                    target: t,
                  });
                  if (!resolved.ok) {
                    setCocoderWorkspacePick(null);
                    showCocoderRefToast(
                      formatCocoderOpenErrorMessage(t && t.path, resolved.reason, { rootPath: absPath }),
                    );
                    return;
                  }
                  setCocoderWorkspacePick(null);
                  const openToken = ++cocoderOpenAfterRootTokenRef.current;
                  setCocoderOpenAfterRoot({
                    token: openToken,
                    source: pick.source,
                    rootId: rootIdFor(dev, absPath),
                    deviceId: dev,
                    path: resolved.path,
                    kind: (t && t.kind) || 'file',
                    selection: (t && t.selection) || null,
                    preview: Boolean(t && t.preview),
                  });
                  if (cocoderOpenAfterRootTimerRef.current) clearTimeout(cocoderOpenAfterRootTimerRef.current);
                  cocoderOpenAfterRootTimerRef.current = setTimeout(() => {
                    cocoderOpenAfterRootTimerRef.current = null;
                    if (cocoderOpenAfterRootTokenRef.current !== openToken) return;
                    setCocoderOpenAfterRoot((cur) => (cur && cur.token === openToken ? null : cur));
                    showCocoderRefToast(formatCocoderOpenErrorMessage(resolved.path, 'open-failed'));
                  }, 10000);
                }}
                onClose={() => setCocoderWorkspacePick(null)}
              />
            ) : null}
            <div
              className={`chat-body-main${
                showCowriterChatColumnResizeHandle ? ' chat-body-main--cowriter-chat-handle' : ''
              }`}
              ref={chatBodyMainRef}
              style={
                leftPaneVisible
                  ? { '--chat-content-max-width': `${effectiveCowriterChatContentMaxPx}px` }
                  : undefined
              }
            >
              {cocoderRefToast ? (
                <div className="chat-drop-folder-toast" role="status">
                  {cocoderRefToast}
                </div>
              ) : null}
              <div className="chat-body-main__stack">
              <RealtimeCallFloatingBar
                isCallLive={realtimeCall.isCallLive}
                isViewingBoundConversation={realtimeCall.isViewingBoundConversation}
                boundConversationId={realtimeCall.boundConversationId}
                boundConversationTitle={realtimeCall.boundConversationTitle}
                callState={realtimeCall.callState}
                elapsedSeconds={realtimeCall.elapsedSeconds}
                onReturnToCall={realtimeCall.returnToBoundConversation}
                onToggleMute={realtimeCall.toggleMute}
                onEndCall={realtimeCall.endCall}
              />
              <RealtimeCallPanel
                conversationId={conversationId || null}
                conversationTitle={conversation?.title || ''}
                conversationModelId={effectiveSelectedModel || ''}
                conversationModelLabel={selectedModelLabel || ''}
                encrypted={Boolean(conversation?.encrypted || conversation?.is_encrypted)}
                normalTurnActive={Boolean(streaming)}
                panelOpen={realtimeCall.panelOpen}
                statusLoading={realtimeCall.statusLoading}
                statusSnapshot={realtimeCall.statusSnapshot}
                statusError={realtimeCall.statusError}
                remoteStopNotice={realtimeCall.remoteStopNotice}
                selectedProvider={realtimeCall.selectedProvider}
                selectedModel={realtimeCall.selectedModel}
                selectedVoice={realtimeCall.selectedVoice}
                callState={realtimeCall.callState}
                isCallLive={realtimeCall.isCallLive}
                isViewingBoundConversation={realtimeCall.isViewingBoundConversation}
                elapsedSeconds={realtimeCall.elapsedSeconds}
                onSelectProvider={realtimeCall.setSelectedProvider}
                onSelectModel={realtimeCall.setSelectedModel}
                onSelectVoice={realtimeCall.setSelectedVoice}
                onRefreshStatus={realtimeCall.refreshStatus}
                onStartCall={(extraOpts = {}) =>
                  realtimeCall.startCallFromGesture({
                    ...(extraOpts && typeof extraOpts === 'object' ? extraOpts : {}),
                    conversationId: conversationId || '',
                    conversation,
                    normalTurnActive: Boolean(streaming),
                    providerKeyStatus: liveProviderKeyStatus,
                  })
                }
                onRedial={(extraOpts = {}) =>
                  realtimeCall.startCallFromGesture({
                    ...(extraOpts && typeof extraOpts === 'object' ? extraOpts : {}),
                    conversationId: conversationId || '',
                    conversation,
                    normalTurnActive: Boolean(streaming),
                    providerKeyStatus: liveProviderKeyStatus,
                  })
                }
                onEndCall={realtimeCall.endCall}
                onEndRemoteCall={realtimeCall.endRemoteCall}
                onToggleMute={realtimeCall.toggleMute}
                onInterrupt={realtimeCall.interrupt}
                onSendText={realtimeCall.sendText}
                onUnlockAudio={realtimeCall.unlockAudioPlayback}
                onClearError={realtimeCall.clearError}
                onClosePanel={() => realtimeCall.setPanelOpen(false)}
                onOpenProviderSettings={() => handleOpenModelSettings('models')}
              />
              <ChatScrollRootContext.Provider value={chatMessagesScrollRef}>
              <ConversationAttachmentsContext.Provider value={conversationAttachmentsMap}>
              <ConversationAgentLabelContext.Provider value={composerAgentLabel}>
              <ConversationIdContext.Provider value={conversationId || ""}>
              <ModelVisionContext.Provider value={selectedModelVisionSupported}>
              <ToolCardDiagContext.Provider value={buildToolDiag}>
              <div className="chat-messages" ref={chatMessagesScrollRef}>
                <div className="chat-messages-inner">
                  {messageWindowMeta?.hasOlder ? (
                    <div
                      className="chat-load-older-hint"
                      aria-live={loadingOlderMessages ? 'polite' : 'off'}
                    >
                      {loadingOlderMessages ? '加载更早消息…' : '上滚加载更早消息'}
                    </div>
                  ) : null}
                  {conversationLoadFailure && conversationLoadFailure === composerScope ? (
                    <div className="chat-load-older-hint" role="alert">
                      加载对话失败
                      <button type="button" className="send-queue-btn"
                        onClick={() => retryConversationLoad(attempt => attempt + 1)}>重试</button>
                    </div>
                  ) : null}
                  <TtsPlaybackContext.Provider value={ttsPlaybackContextValue}>
                  <ChatMessagesThread
                    messagesEndRef={messagesEndRef}
                    virtualMessageListRef={virtualMessageListRef}
                    chatMessagesScrollRef={chatMessagesScrollRef}
                    conversationFetchLoading={conversationFetchLoading}
                    conversationId={conversationId}
                    conversation={conversation}
                    messages={inputPresentation.messages}
                    messageKeyOffset={
                      messageWindowMeta && Number.isFinite(messageWindowMeta.viewStart)
                        ? messageWindowMeta.viewStart
                        : 0
                    }
                    streaming={streaming}
                    streamingFromResume={streamingFromResume}
                    activeRunContinuesTurn={
                      typeof conversation?.active_chat_v2_run_continues_turn === 'boolean'
                        ? conversation.active_chat_v2_run_continues_turn
                        : null
                    }
                    loading={loading}
                    currentAssistantBlocks={currentAssistantBlocks}
                    streamBlocks={streamBlocks}
                    liveInjections={liveInjections}
                    onRecallInjection={recallInjection}
                    recallingInjectionIds={recallingInjectionIds}
                    composerCanAct={composerCanAct}
                    streamStatusLabel={streamStatusLabel}
                    trailingThinkingText={trailingThinkingText}
                    assistantBubbleName={assistantBubbleName}
                    editingUserAfterIndex={editingUserAfterIndex}
                    setEditingUserAfterIndex={setEditingUserAfterIndex}
                    requestRegenerate={requestRegenerate}
                    requestReprocess={requestReprocess}
                    requestContinueAgent={requestContinueAgent}
                    streamingContinuesLastAssistant={streamingContinuesLastAssistant}
                    showTokenUsageInChat={showTokenUsageInChat}
                    usageCurrencyDisplay={usageCurrencyDisplay}
                    modelConfigSnapshot={modelConfigSnapshot}
                    usageByAssistantIdx={usageByAssistantIdx}
                    lastAssistantMessageIndex={lastAssistantMessageIndex}
                    contextCompressPlacement={contextCompressPlacement}
                    toolCardViewMode={toolCardViewMode}
                    setToolCardMode={setToolCardMode}
                    onActivateCowriterFromDoc={onActivateCowriterFromDoc}
                    onFocusCoplannerTask={onFocusCoplannerTask}
                    onSafetyDecision={handleSafetyDecision}
                    submittingSafetyReviewId={submittingSafetyReviewId}
                    onAuthorizationDecision={handleAuthorizationDecision}
                    submittingAuthorizationId={submittingAuthorizationId}
                    onEditComposerBridgeReady={onEditComposerBridgeReady}
                    onEditComposerBridgeClear={onEditComposerBridgeClear}
                    onShowMessageDetails={handleShowMessageDetails}
                    onOpenSubagentView={handleOpenSubagentView}
                    onOpenConversation={handleOpenConversation}
                    modelLandingState={modelLandingState}
                    selectedModelLabel={selectedModelLabel}
                    landingLang={landingLang}
                    onOpenModelSettings={handleOpenModelSettings}
                    onRetryModelConfig={handleRetryModelConfig}
                    liveVoicePlayback={liveVoicePlayback}
                    onStopLiveVoice={handleStopLiveVoice}
                  />
                  </TtsPlaybackContext.Provider>
                  {reloadPending ? (
                    <div className="chat-reload-pending-banner" aria-live="polite">
                      <span className="chat-reload-pending-banner__dot" />
                      <span className="chat-reload-pending-banner__dot" />
                      <span className="chat-reload-pending-banner__dot" />
                      <span className="chat-reload-pending-banner__text">
                        服务器热更新中，稍后将继续…
                      </span>
                    </div>
                  ) : null}
                  {/* 档 B 对话访问授权 / 批量标题解密授权：已改「按钮内嵌进触发它的工具卡」——见
                      ToolCardFrame 的 awaiting_authorization 分支（由 tool_authorization_required SSE /
                      GET 投影按 tool_call_id 标记对应 list_conversations / request_conversation_access 工具 block）。 */}
                </div>
              </div>
              </ToolCardDiagContext.Provider>
              </ModelVisionContext.Provider>
              </ConversationIdContext.Provider>
              </ConversationAgentLabelContext.Provider>
              </ConversationAttachmentsContext.Provider>
              </ChatScrollRootContext.Provider>
              <div className="chat-composer-wrap">
                <div className="chat-composer-backdrop" aria-hidden="true" />
                <div className="chat-composer-chrome-parent">
                  <div className="chat-composer-chrome">
                    <div className="chat-input-container">
                      {pendingAttachments.length > 0 ? (
                        <div className="attachment-row">
                          {pendingAttachments.map((att, index) => (
                            <span
                              key={att.id}
                              className={`attachment-chip attachment-chip-image${
                                att.kind === 'file' ? ' attachment-chip-file' : ''
                              }${att.status === 'error' ? ' attachment-chip--error' : ''}`}
                            >
                              <span className="attachment-thumb-wrap">
                                {att.previewUrl ? (
                                  <img src={att.previewUrl} alt="" className="attachment-thumb" />
                                ) : (
                                  <span className="attachment-thumb attachment-thumb--file" aria-hidden="true">
                                    📎
                                  </span>
                                )}
                                {att.status === 'uploading' ? (
                                  <>
                                    {typeof att.uploadProgress === 'number' &&
                                    att.uploadProgress >= 0 &&
                                    att.uploadProgress < 100 ? (
                                      <span className="attachment-thumb-progress-track" aria-hidden="true">
                                        <span
                                          className="attachment-thumb-progress-fill"
                                          style={{
                                            width: `${Math.min(100, Math.max(0, att.uploadProgress))}%`,
                                          }}
                                        />
                                      </span>
                                    ) : null}
                                    <span
                                      className={`attachment-thumb-badge${
                                        typeof att.uploadProgress === 'number' &&
                                        att.uploadProgress > 0 &&
                                        att.uploadProgress < 100
                                          ? ' attachment-thumb-badge--compact-pct'
                                          : ''
                                      }`}
                                    >
                                      {typeof att.uploadProgress === 'number' &&
                                      att.uploadProgress > 0 &&
                                      att.uploadProgress < 100
                                        ? `${att.uploadProgress}%`
                                        : '上传中…'}
                                    </span>
                                  </>
                                ) : null}
                                {att.status === 'error' ? (
                                  <span className="attachment-thumb-badge attachment-thumb-badge--err">
                                    失败
                                  </span>
                                ) : null}
                              </span>
                              <span className="attachment-chip-filename" title={att.name}>
                                {att.name}
                              </span>
                              <button
                                type="button"
                                onClick={() => handleRemoveAttachment(index)}
                                className="attachment-chip-remove"
                                aria-label={`移除 ${att.name}`}
                                disabled={conversationFetchLoading}
                              >
                                ×
                              </button>
                            </span>
                          ))}
                        </div>
                      ) : null}
                      {/*
                       * 资源引用 chip 不再单独占行：所有引用以 inline pill 形式直接出现在
                       * MiniSlateComposer 的输入文字里（Backspace 即可整体删除）。
                       */}
                      {/* 统一 slash 选择菜单（云端/在线设备 Skill + /codex /cc /cursor /agy） */}
                      {slashMenuOpen && !directSubagent.menuOpen && !directSubagent.hasSelection && (
                        <div className="slash-skill-menu" ref={slashMenuRef}>
                          <div className="slash-skill-menu__head" role="note">
                            <span className="slash-skill-menu__head-title">
                              {slashQuery && slashQuery.trim()
                                ? `继续打字筛选 · 共 ${slashMenuFiltered.length} 项匹配`
                                : '继续打字筛选技能或命令（名称 / 设备 / 描述）'}
                            </span>
                            <button
                              type="button"
                              className="slash-skill-menu__refresh"
                              disabled={slashMenuLoading}
                              tabIndex={-1}
                              onMouseDown={(e) => {
                                e.preventDefault();
                                void loadSlashSkills({ force: true });
                              }}
                              title="刷新云端与在线设备技能列表"
                            >
                              {slashMenuLoading ? '刷新中…' : '刷新'}
                            </button>
                          </div>
                          {slashCloudError || slashDevicesError ? (
                            <div className="slash-skill-menu__notices">
                              {slashCloudError ? (
                                <div className="slash-skill-menu__notice" role="status" aria-live="polite">
                                  <span className="slash-skill-menu__notice-text">{slashCloudError}</span>
                                  <button
                                    type="button"
                                    className="slash-skill-menu__notice-retry"
                                    disabled={slashCloudLoading}
                                    aria-label="重试加载云端技能"
                                    onMouseDown={(e) => e.preventDefault()}
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      void retrySlashSource('cloud');
                                    }}
                                  >
                                    {slashCloudLoading ? '重试中…' : '重试'}
                                  </button>
                                </div>
                              ) : null}
                              {slashDevicesError ? (
                                <div className="slash-skill-menu__notice" role="status" aria-live="polite">
                                  <span className="slash-skill-menu__notice-text">{slashDevicesError}</span>
                                  <button
                                    type="button"
                                    className="slash-skill-menu__notice-retry"
                                    disabled={slashDevicesLoading}
                                    aria-label="重试加载在线设备技能"
                                    onMouseDown={(e) => e.preventDefault()}
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      void retrySlashSource('devices');
                                    }}
                                  >
                                    {slashDevicesLoading ? '重试中…' : '重试'}
                                  </button>
                                </div>
                              ) : null}
                            </div>
                          ) : null}
                          <div
                            className="slash-skill-menu__list"
                            role="listbox"
                            aria-label="选择技能或直调命令"
                            ref={slashMenuListRef}
                            onScroll={handleSlashMenuListScroll}
                          >
                            {slashMenuLoading && slashMenuFiltered.length === 0 ? (
                              <div className="slash-skill-menu__loading" role="status">加载中…</div>
                            ) : slashMenuFiltered.length === 0 ? (
                              <div className="slash-skill-menu__empty" role="status">
                                {slashQuery && slashQuery.trim()
                                  ? `未找到与 “/${slashQuery.trim()}” 匹配的技能或命令`
                                  : '暂无可用技能或命令'}
                              </div>
                            ) : (
                              <>
                                {slashMenuSlice.visibleItems.map((item, idx) => {
                                  if (item.kind === 'direct_command') {
                                    const cmd = item.commandSpec;
                                    return (
                                      <button
                                        key={item.key}
                                        type="button"
                                        role="option"
                                        aria-selected={idx === slashMenuActiveIdx}
                                        data-slash-kind="direct_command"
                                        data-slash-command={cmd.command}
                                        className={`slash-skill-menu__item${idx === slashMenuActiveIdx ? ' is-active' : ''}`}
                                        onMouseDown={(e) => {
                                          e.preventDefault();
                                          handleSlashSelect(item);
                                        }}
                                        onMouseEnter={() => setSlashMenuActiveIdx(idx)}
                                      >
                                        <span className="slash-skill-menu__slug">{cmd.command}</span>
                                        <span className="slash-skill-menu__badge slash-skill-menu__badge--direct">command</span>
                                        <span className="slash-skill-menu__desc">{cmd.description}</span>
                                      </button>
                                    );
                                  }
                                  const skill = item.skill;
                                  const isLocal = skill._source === 'local';
                                  const isGlobal = skill._source === 'global';
                                  const manageLabel = formatSlashSkillManageLabel(skill);
                                  return (
                                    <div
                                      key={item.key}
                                      role="option"
                                      aria-selected={idx === slashMenuActiveIdx}
                                      data-slash-kind="skill"
                                      data-slash-source={skill._source || 'cloud'}
                                      data-slash-device-id={isLocal ? skill._deviceId : undefined}
                                      className={`slash-skill-menu__item${idx === slashMenuActiveIdx ? ' is-active' : ''}`}
                                      onMouseDown={(e) => {
                                        if (e.target instanceof Element && e.target.closest('.slash-skill-menu__manage-btn')) {
                                          return;
                                        }
                                        /* 用 mousedown 而非 click，防止 textarea blur 先触发 */
                                        e.preventDefault();
                                        handleSlashSelect(item);
                                      }}
                                      onMouseEnter={() => setSlashMenuActiveIdx(idx)}
                                    >
                                      <span className="slash-skill-menu__slug">/{skill.slug}</span>
                                      {skill._isNative && (
                                        <span className="slash-skill-menu__badge">内置</span>
                                      )}
                                      {isGlobal && (
                                        <span className="slash-skill-menu__badge slash-skill-menu__badge--cloud">云端</span>
                                      )}
                                      {isLocal && (
                                        <span
                                          className="slash-skill-menu__badge slash-skill-menu__badge--local"
                                          title={`${skill._deviceDisplayLabel || skill._badge}${skill._isCurrentDevice ? '（本机）' : ''} · 设备 ID: ${skill._deviceId}${skill.skill_md_relative ? ` · ${skill.skill_md_relative}` : ''}`}
                                        >
                                          <Monitor
                                            size={11}
                                            strokeWidth={2}
                                            className="slash-skill-menu__badge-icon"
                                            aria-hidden="true"
                                          />
                                          <span className="slash-skill-menu__badge-text">
                                            {skill._deviceDisplayLabel || skill._badge}
                                          </span>
                                        </span>
                                      )}
                                      {skill._label && skill._label !== skill.slug && (
                                        <span className="slash-skill-menu__desc">{skill._label.slice(0, 60)}</span>
                                      )}
                                      <button
                                        type="button"
                                        className="slash-skill-menu__manage-btn"
                                        aria-label={manageLabel}
                                        title={manageLabel}
                                        onMouseDown={(e) => {
                                          e.stopPropagation();
                                        }}
                                        onClick={(e) => {
                                          e.preventDefault();
                                          e.stopPropagation();
                                          handleManageSlashSkill(skill);
                                        }}
                                        onFocus={() => setSlashMenuActiveIdx(idx)}
                                      >
                                        <Settings size={13} strokeWidth={1.9} aria-hidden="true" />
                                      </button>
                                    </div>
                                  );
                                })}
                                {slashMenuSlice.hasMore ? (
                                  <div className="slash-skill-menu__more" aria-hidden="true">
                                    已显示 {slashMenuSlice.visibleCount} / {slashMenuSlice.totalCount} 项 · 向下滚动或按 ↓ 加载更多
                                  </div>
                                ) : null}
                              </>
                            )}
                          </div>
                        </div>
                      )}

                {inputPresentation.retries.map(item => <button key={item.id} type="button"
                  disabled={!composerCanAct || loading || streaming} onClick={() => sendMessage({ overrideContent: item.content, overrideText: extractQueueText(item.content), overrideRefs: item.refs || item.metadata?.flops_refs || [], directSubagent: item.metadata?.direct_subagent || item.direct_subagent || null, slashSkill: item.metadata?.slash_skill || null, clientMsgId: item.id, thinkingStrength: item.thinking_strength, speedPreference: item.speed_preference, historyLength: item.history_length })}>
                  发送未确认，重试</button>)}
                      {inputPresentation.queue.length > 0 ? (
                        <div className="send-queue" aria-label="待发消息队列">
                          {inputPresentation.queue.map((it) => (
                            <div
                              key={it.id}
                              className={`send-queue-item${it.pending ? ' send-queue-item--pending' : ''}`}
                            >
                              <span className="send-queue-text"><UserMessageContent content={it.text || '（空）'} metadata={it.metadata} /></span>
                              <div className="send-queue-actions">
                                {it.local_pending ? <button type="button" disabled={!composerCanAct} onClick={() => retryPendingInput(it)}>未确认，重试</button> : null}
                                {it.state === 'processing' ? <span role="status">正在接收</span> : null}
                                {it.waiting_key ? <button type="button" disabled={!composerCanAct} onClick={() => claimSendQueueHead(conversationId)}>供钥并继续</button> : null}
                                {streaming && !isDirectSubagentQueueItem(it) ? (
                                  <button
                                    type="button"
                                    className="send-queue-btn"
                                    disabled={!composerCanAct}
                                    onClick={() => injectQueueItem(it.id)}
                                    title="立刻穿插：注入当前回复，agent 马上看到"
                                  >
                                    穿插
                                  </button>
                                ) : null}
                                <button
                                  type="button"
                                  className="send-queue-btn send-queue-btn--del"
                                  onClick={() => deleteQueueItem(it.id)}
                                  title="移除"
                                  aria-label="移除待发消息"
                                >
                                  ✕
                                </button>
                              </div>
                            </div>
                          ))}
                        </div>
                      ) : null}

                      <DirectSubagentComposerBar controller={directSubagent} />
                      <ComposerAutoOpenPackagesHint packages={pendingAutoOpenPackages} />
                      <div
                        className={`composer-pill${composerStacked ? ' composer-pill--stacked' : ''}`}
                        onDragOver={(e) => composerRef.current?.handleTabDragOver?.(e, e.currentTarget)}
                        onDragLeave={(e) => composerRef.current?.handleTabDragLeave?.(e, e.currentTarget)}
                        onDrop={(e) => composerRef.current?.handleTabDrop?.(e)}
                      >
                        <input
                          key={composerScope}
                          ref={attachmentInputRef}
                          type="file"
                          accept="*/*"
                          multiple
                          className="hidden-file-input"
                          onChange={(event) => {
                            if (composerAccessRef.current.canAct) handleAttachmentSelected(event);
                            else event.target.value = '';
                          }}
                        />
                        <div className="composer-attach-wrap" ref={composerAttachMenuRef}>
                          <button
                            type="button"
                            onClick={onComposerAttachButtonClick}
                            className="attach-button"
                            aria-label="添加附件"
                            aria-expanded={composerAttachMenuOpen}
                            aria-haspopup="menu"
                            aria-controls={composerAttachMenuOpen ? 'composer-attach-menu' : undefined}
                            disabled={!composerCanAct}
                          >
                            <svg viewBox="0 0 24 24" fill="none" className="attach-icon" aria-hidden="true">
                              <path d="M12 5V19" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
                              <path d="M5 12H19" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
                            </svg>
                          </button>
                          {composerAttachMenuOpen ? (
                            <div
                              id="composer-attach-menu"
                              className="composer-attach-menu"
                              role="menu"
                              aria-label="附件来源"
                            >
                              <button
                                type="button"
                                role="menuitem"
                                className="composer-attach-menu__item"
                                onMouseDown={(e) => {
                                  e.preventDefault();
                                  onComposerPickLocalFiles();
                                }}
                              >
                                本地上传…
                              </button>
                              <button
                                type="button"
                                role="menuitem"
                                className="composer-attach-menu__item"
                                onMouseDown={(e) => {
                                  e.preventDefault();
                                  onComposerPickFlowDoc();
                                }}
                              >
                                FlowDoc 文档…
                              </button>
                              <button
                                type="button"
                                role="menuitem"
                                className="composer-attach-menu__item"
                                onMouseDown={(e) => {
                                  e.preventDefault();
                                  setComposerAttachMenuOpen(false);
                                  setComposerCoplannerPickOpen(true);
                                }}
                              >
                                任务规划…
                              </button>
                              <button
                                type="button"
                                role="menuitem"
                                className="composer-attach-menu__item"
                                onMouseDown={(e) => {
                                  e.preventDefault();
                                  setComposerAttachMenuOpen(false);
                                  handleOpenCocoderFromComposer();
                                }}
                              >
                                代码…
                              </button>
                            </div>
                          ) : null}
                        </div>
                        {/* 富文本 composer：skill-pill / ref-pill 都内联在编辑器里 */}
                        <div className="composer-input-wrap" style={!composerCanEdit && conversationId ? { visibility: 'hidden' } : undefined}>
                          <MiniSlateComposer
                            key={composerScope}
                            ref={composerRef}
                            disabled={!composerCanEdit}
                            placeholder={
                              composerSnapshot.skillSlug
                                ? '追加内容（可选）…'
                                : modelLandingState.needsSetup
                                  ? (landingLang === 'en'
                                      ? 'Configure a model to start…'
                                      : '配置模型后即可开始对话…')
                                  : '输入消息…（/ 快速选技能）'
                            }
                            onChange={handleComposerSnapshotChange}
                            onKeyDown={handleComposerKeyDown}
                            onSend={handleComposerSend}
                            onPasteText={composerCanAct ? onComposerPasteText : undefined}
                            onDropTabRef={composerCanAct ? handleDropTabRef : undefined}
                          />
                        </div>
                        {dictationError ? (
                          <div className="composer-dictation-error" role="alert">
                            {dictationError}
                          </div>
                        ) : null}
                        {/* 一键多态:实时通话中=静音切换;听写中=结束听写;空闲且没内容=麦克风(短按转文字/按住向左拖拽锁定实时通话);其余=发送/停止/入队 */}
                        <button
                          type="button"
                          data-testid={webMicActionActive ? 'composer-mic-button' : 'composer-send-button'}
                          className={`send-button${
                            !dictationActive && !realtimeLiveHere && (loading || streaming) && composerSnapshot.isEmpty
                              ? ' is-stop'
                              : ''
                          }${realtimeLiveHere ? (realtimeMutedHere ? ' is-realtime-live is-realtime-muted' : ' is-realtime-live') : ''}${dictationActive ? ' is-dictation' : ''}${
                            dictationState === 'finalizing' ? ' is-finalizing' : ''
                          }${composerMicMode ? ' is-mic' : ''}${webMicSlideUi.slideActive ? ' is-sliding' : ''}`}
                          onPointerDown={
                            webMicActionActive && !realtimeLiveHere
                              ? (e) => webMicGestureRef.current?.handlePointerDown(e)
                              : undefined
                          }
                          onPointerMove={
                            webMicActionActive && !realtimeLiveHere
                              ? (e) => webMicGestureRef.current?.handlePointerMove(e)
                              : undefined
                          }
                          onPointerUp={
                            webMicActionActive && !realtimeLiveHere
                              ? (e) => webMicGestureRef.current?.handlePointerUp(e)
                              : undefined
                          }
                          onPointerLeave={
                            webMicActionActive && !realtimeLiveHere
                              ? (e) => webMicGestureRef.current?.handlePointerLeave(e)
                              : undefined
                          }
                          onPointerCancel={
                            webMicActionActive && !realtimeLiveHere
                              ? (e) => webMicGestureRef.current?.handlePointerCancel(e)
                              : undefined
                          }
                          onClick={
                            webMicActionActive
                              ? handleWebMicPrimaryClick
                              : loading || streaming
                                ? composerSnapshot.isEmpty
                                  ? handleStopCurrentRun
                                  : resolveMidGenerationPrimaryAction(midGenerationSendMode) === 'interject'
                                    ? enqueueAndInject
                                    : enqueueMessage
                                : sendMessage
                          }
                          disabled={
                            !composerCanAct || composerSnapshot.pendingRefCount > 0 || (realtimeLiveHere
                              ? false
                              : dictationActive
                                ? dictationState === 'finalizing'
                                : composerMicMode
                                  ? conversationFetchLoading
                                  : loading || streaming
                                    ? false
                                    : conversationFetchLoading ||
                                      pendingAttachments.some((a) => a.status === 'uploading') ||
                                      pendingAttachments.some((a) => a.status === 'error') ||
                                      /* 编辑器空 + 没有可发的附件 = 禁用 */
                                      (composerSnapshot.isEmpty &&
                                        !pendingAttachments.some((a) => a.status === 'ready' && a.cosUrl)))
                          }
                          aria-label={
                            realtimeLiveHere
                              ? realtimeMutedHere
                                ? '实时通话已静音 · 点击取消静音'
                                : '实时通话中 · 点击静音'
                              : dictationActive
                                ? dictationState === 'finalizing'
                                  ? '正在定稿…'
                                  : '结束语音输入'
                                : composerMicMode
                                  ? '语音输入（短按语音转文字 · 按住向左拖拽锁住进入实时通话）'
                                  : (loading || streaming) && composerSnapshot.isEmpty
                                    ? '停止'
                                    : loading || streaming
                                      ? resolveMidGenerationPrimaryAction(midGenerationSendMode) === 'interject'
                                        ? '立即穿插'
                                        : '加入待发队列'
                                      : '发送'
                          }
                          title={
                            realtimeLiveHere
                              ? realtimeMutedHere
                                ? '实时通话已静音 · 点击取消静音'
                                : '实时通话中 · 点击静音'
                              : dictationActive
                                ? '结束语音输入'
                                : composerMicMode
                                  ? '语音输入（短按语音转文字 · 按住向左拖拽锁住进入实时通话）'
                                  : (loading || streaming) && !composerSnapshot.isEmpty
                                    ? midGenerationSendMode === MID_GEN_SEND_MODE_BOTH_INTERJECT
                                      ? `Enter / ${midGenerationModifierLabel()} 均立即穿插`
                                      : midGenerationSendMode === MID_GEN_SEND_MODE_ENTER_INTERJECT
                                        ? `Enter 立即穿插 / ${midGenerationModifierLabel()} 加入待发`
                                        : `Enter 加入待发 / ${midGenerationModifierLabel()} 立即穿插`
                                    : undefined
                          }
                        >
                          {webMicActionActive ? (
                            <svg viewBox="0 0 24 24" fill="none" className="mic-icon" aria-hidden="true">
                              <rect x="9" y="3" width="6" height="11" rx="3" stroke="currentColor" strokeWidth="1.5" />
                              <path
                                d="M5.5 11.5a6.5 6.5 0 0 0 13 0"
                                stroke="currentColor"
                                strokeWidth="1.5"
                                strokeLinecap="round"
                              />
                              <path d="M12 18v3" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
                            </svg>
                          ) : (loading || streaming) && composerSnapshot.isEmpty ? (
                            '■'
                          ) : (
                            '↑'
                          )}
                        </button>
                        {webMicSlideUi.slideActive ? (
                          <div className="composer-mic-slide" aria-hidden="true">
                            <SlideToLock
                              ref={webMicSlideTrackRef}
                              thumbX={webMicSlideUi.slideX}
                              max={webMicSlideUi.max}
                              dragging={webMicSlideUi.sliding}
                              locked={webMicSlideUi.slideLocked || webMicSlideUi.slideAtLock}
                              mode="realtime"
                            />
                          </div>
                        ) : null}
                      </div>
                    </div>
                    {(modelOptions.length > 0 || authenticated || composerContextMeter) && (
                      <div className="chat-composer-model-agent-row">
                        <div className="chat-composer-model-agent-row-main">
                          {modelOptions.length > 0 ? (
                            <ModelPicker
                              menuRef={modelMenuRef}
                              isOpen={modelMenuOpen}
                              onOpenChange={setModelMenuOpen}
                              selectedModel={effectiveSelectedModel || ''}
                              selectedModelLabel={selectedModelLabel}
                              options={modelOptions}
                              modelPriceReference={modelConfigSnapshot.model_price_reference}
                              showModelPriceInDropdown={showTokenUsageInChat}
                              modelCapabilitiesMap={modelConfigSnapshot.model_capabilities}
                              modelThinkingStrengthsMap={modelConfigSnapshot.model_thinking_strengths}
                              onSelect={handleSelectModel}
                            />
                          ) : authenticated ? (
                            <div className="model-row">
                              <div className="model-select-wrap">
                                {modelLandingState.kind === 'loading' ? (
                                  <span
                                    className="model-trigger model-trigger--status"
                                    role="status"
                                    aria-live="polite"
                                  >
                                    {landingLang === 'en' ? 'Loading models…' : '正在加载模型…'}
                                  </span>
                                ) : modelLandingState.kind === 'error' ? (
                                  <button
                                    type="button"
                                    className="model-trigger model-trigger--action"
                                    onClick={handleRetryModelConfig}
                                  >
                                    {landingLang === 'en' ? 'Models unavailable · Retry' : '模型加载失败 · 重试'}
                                  </button>
                                ) : (
                                  <button
                                    type="button"
                                    className="model-trigger model-trigger--action"
                                    onClick={() =>
                                      handleOpenModelSettings(modelLandingState.primaryAction || 'models')
                                    }
                                  >
                                    {modelLandingState.kind === 'siwc_needs_reauth'
                                      ? (landingLang === 'en' ? 'Reconnect ChatGPT…' : 'ChatGPT 需重新授权…')
                                      : modelLandingState.kind === 'configured_none_enabled'
                                        ? (landingLang === 'en' ? 'Enable models…' : '去启用模型…')
                                        : (landingLang === 'en' ? 'Configure models…' : '配置模型…')}
                                  </button>
                                )}
                              </div>
                            </div>
                          ) : null}
                          <ThinkingStrengthPicker
                            options={currentThinkingStrengths}
                            value={thinkingStrength}
                            onChange={setThinkingStrength}
                            speedOptions={currentSpeedModes}
                            speedValue={speedPreference}
                            onSpeedChange={setSpeedPreference}
                            unavailableSpeed={unavailableSpeedPreference}
                            lang={landingLang}
                          />
                          {authenticated ? (
                            <AgentPicker
                              menuRef={agentMenuRef}
                              isOpen={agentMenuOpen}
                              onOpenChange={setAgentMenuOpen}
                              readOnly={Boolean(conversationId) || agentPickerOptions.length === 0}
                              displayLabel={composerAgentLabel}
                              options={agentPickerOptions}
                              selectedAgentId={
                                conversationId
                                  ? String(conversation?.bound_agent_id || '').trim()
                                  : String(draftAgentId || '').trim()
                              }
                              onSelect={handleSelectAgent}
                            />
                          ) : null}
                        </div>
                        {(() => {
                          const md = Array.isArray(conversation?.mentioned_devices)
                            ? conversation.mentioned_devices
                            : [];
                          const ids = md
                            .map((r) => String(r?.device_id || '').trim())
                            .filter(Boolean);
                          return <ComposerExecutorPill deviceIds={ids} getAuthHeaders={getAuthHeaders}
                            conversationId={conversationId} runningTasks={backgroundTasksByConversation[conversationId]}
                            onOpenDeviceList={handleOpenDeviceListInSettings} />;
                        })()}
                        {conversationAttachmentsMap && conversationAttachmentsMap.size > 0 ? (
                          <button
                            type="button"
                            className="chat-composer-attachments-pill"
                            onClick={() => setAttachmentsPreviewOpen(true)}
                            title={`本对话共 ${conversationAttachmentsMap.size} 个附件，点击查看`}
                            aria-label={`本对话附件 ${conversationAttachmentsMap.size} 个`}
                          >
                            <Paperclip size={13} aria-hidden="true" />
                            <span>{conversationAttachmentsMap.size}</span>
                          </button>
                        ) : null}
                        {composerContextMeter || (showTokenUsageInChat && !conversationId && !conversationFetchLoading) ? (
                          <ContextRingHoverCard
                            ringPercent={composerContextMeter ? composerContextMeter.ringPercent : null}
                            hoverDetail={
                              composerContextMeter
                                ? composerContextMeter.hoverDetail
                                : '尚未创建对话 · 发送首条消息后统计上下文用量'
                            }
                            ariaLabel={
                              composerContextMeter
                                ? composerContextMeter.ariaLabel
                                : '尚未创建对话，暂无上下文用量'
                            }
                            scrollable={Boolean(composerContextMeter?.scrollable)}
                            onScrollToSummary={
                              composerContextMeter?.scrollable ? scrollToContextCompressAnchor : undefined
                            }
                            canCompact={manualCompactControl.canCompact}
                            disabledReason={manualCompactControl.disabledReason}
                            compactStatus={conversationId ? manualCompactByConv[conversationId] || null : null}
                            onCompactNow={handleManualCompact}
                          />
                        ) : null}
                      </div>
                    )}
                  </div>
                </div>
              </div>
              </div>
              {showCowriterChatColumnResizeHandle ? (
                <div
                  className={`chat-cowriter-chat-column-resize-handle${
                    cowriterChatContentResizing ? ' chat-cowriter-chat-column-resize-handle--active' : ''
                  }`}
                  onMouseDown={onCowriterChatContentResizeStart}
                  title="拖拽调整对话正文宽度"
                  role="separator"
                  aria-orientation="vertical"
                  aria-valuenow={effectiveCowriterChatContentMaxPx}
                />
              ) : null}
            </div>
          </div>
          {composerFlowdocPickOpen ? (
            <CowriterFlowDocTreeSidebar
              open
              presentation="dialog"
              panelId="composer-flowdoc-pick-panel"
              onClose={() => setComposerFlowdocPickOpen(false)}
              treeManager={flowdocPickTreeManager}
              activeDocId=""
              openDocIds={[]}
              draftsSectionMode="session"
              currentConversationId={conversationId}
              conversationTitleById={conversationTitleById}
              agentDisplayName={composerAgentLabel}
              getAuthHeaders={getAuthHeaders}
              onPickDocument={(id, detail) => {
                setComposerFlowdocPickOpen(false);
                insertFlowDocReferenceInComposer(id, detail?.label, detail?.docType);
                onActivateCowriterFromDoc(id);
              }}
            />
          ) : null}
          {composerCoplannerPickOpen ? (
            <CoplannerProjectTreeSidebar
              open
              presentation="dialog"
              panelId="composer-coplanner-pick-panel"
              onClose={() => setComposerCoplannerPickOpen(false)}
              selectedProjectId={null}
              onSelectProject={(pid) => {
                setComposerCoplannerPickOpen(false);
                handleOpenCoplannerFromComposer(pid);
              }}
            />
          ) : null}
          <FlowtaskCreateProjectModal
            open={coplannerCreateProjectOpen}
            onClose={closeCoplannerCreateProject}
            onCreated={handleCoplannerProjectCreated}
            getAuthHeaders={getAuthHeaders}
          />
          </>
        </FlowDocItemMetaProvider>
        </>
        )}
      </div>
      {/* 档 B 对话访问授权 / 批量标题解密授权：已改「按钮内嵌进触发它的工具卡」（ToolCardFrame 的
          awaiting_authorization 分支），不再用全屏遮罩弹窗，也不再用对话流独立卡。 */}
      {encryptedConvLockedReason ? (        <div
          role="presentation"
          onClick={() => setEncryptedConvLockedReason(null)}
          style={{
            position: 'fixed', inset: 0, zIndex: 9999,
            background: 'rgba(0,0,0,0.45)',
            display: 'flex', alignItems: 'center', justifyContent: 'center',
          }}
        >
          <div
            role="dialog"
            aria-modal="true"
            onClick={(e) => e.stopPropagation()}
            style={{
              width: 'min(440px, 92vw)',
              background: 'var(--color-surface, #fff)',
              color: 'var(--color-text-primary, #222)',
              borderRadius: 12,
              padding: '24px 28px',
              boxShadow: '0 12px 36px rgba(0,0,0,0.25)',
            }}
          >
            <h2 style={{ margin: '0 0 12px', fontSize: '1.05rem' }}>此对话已加密</h2>
            <p style={{ margin: '0 0 16px', fontSize: '0.9rem', lineHeight: 1.55, color: 'var(--color-text-muted, #555)' }}>
              {encryptedConvLockedReason === 'no_kuser' && (
                <>本机暂未持有加密主密钥（K_user）。请重新登录以解锁加密对话。</>
              )}
              {encryptedConvLockedReason === 'derive_failed' && (
                <>本机 K_user 与此对话的密钥不匹配（可能是不同账号登录或本地数据损坏）。请重新登录。</>
              )}
              {encryptedConvLockedReason === 'no_kconv_blob' && (
                <>服务端未返回对话密钥包（k_conv_blob）。该对话数据可能异常，请联系管理员。</>
              )}
              {encryptedConvLockedReason === 'need_parent' && (
                <>
                  这是一个子 agent 的对话，它的密钥由<strong>发起它的那个对话</strong>保管（服务端也解不开）。
                  正在自动去取；若一直停在这里，多半是父对话已被删除或不在当前账号下 ——
                  先打开发起它的那个对话，再回来即可解锁。
                </>
              )}
            </p>
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
              <button
                type="button"
                onClick={() => setEncryptedConvLockedReason(null)}
                style={{
                  padding: '6px 16px', borderRadius: 6, border: '1px solid var(--color-border-secondary, #ddd)',
                  background: 'transparent', cursor: 'pointer', fontSize: '0.875rem',
                }}
              >
                先关闭
              </button>
              {encryptedConvLockedReason !== 'no_kconv_blob' && encryptedConvLockedReason !== 'need_parent' && (
                <button
                  type="button"
                  onClick={() => {
                    // 清本地凭据 + chat-ui 模块级 K_conv/K_agent cache + 跳登录页。
                    // 加密原语从 userSystem 搬到 chat-ui 后,storage.clear() 不再级联清这俩 cache,
                    // 切换账号时手动清一下,避免新用户读出 sentinel("用错钥匙解密失败")。
                    try { authStorage.clear(); } catch {}
                    try { clearCachedKConv(); clearCachedKAgent(); } catch {}
                    window.location.href = '/login';
                  }}
                  style={{
                    padding: '6px 16px', borderRadius: 6, border: 'none',
                    background: 'var(--color-primary, #2b6cff)', color: 'var(--color-white, #fff)',
                    cursor: 'pointer', fontSize: '0.875rem',
                  }}
                >
                  重新登录
                </button>
              )}
            </div>
          </div>
        </div>
      ) : null}
    </div>
    </CocoderWorkspaceContext.Provider>
    </CocoderRefContext.Provider>
    </ConversationReferencesProvider>
  );
}

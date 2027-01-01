import { extractInjectionAttachments } from "../flops-chat-ui/userMessageMedia.js";
import { injectionBlocks, reconcileInjections } from "../utils/injectionIdentity.mjs";
import { resolveRegenerateAnchor } from '../utils/regenerateRequest.mjs';
import { Fragment, useMemo, forwardRef, useImperativeHandle } from 'react';
import { useVirtualizer } from '@tanstack/react-virtual';
import { defaultRangeExtractor } from '@tanstack/virtual-core';
import {
  MarkdownContent,
  ThinkingHeartbeatSlot,
  ContextCompressDivider,
  UserMessageBubbleRow,
  isStreamResumeContinuation,
  resolveAssistantTurnState,
} from '../flops-chat-ui';
import AssistantMarkdownWithRefs from '../flops-chat-ui/AssistantMarkdownWithRefs.jsx';
import MiniSlateComposer from './MiniSlateComposer.jsx';
import TaskEventCard from './TaskEventCard.jsx';
import { formatAssistantUsageDisplay } from '../utils/formatUsage.js';
import { useMessageDetailsMenu } from './useMessageDetailsMenu.jsx';

/**
 * ask_user_question 卡的「问题内容签名」：从 arguments.questions 取 header+question 文本拼成稳定签名。
 * resume 时同一张提问卡可能两路同屏：messages（持久化旧 run 的 ask 卡，被 truncate 保留）+ 流式回放
 *（subscribe_only replay_from=0 把同一张投机 ask 卡又回放一遍）。两路对不上 tool_call_id（流式 block 没有），
 * 也不能用 result 是否已答做闸（已答卡仍会闪现），只能按问题内容去重。返回 null 表示不是 ask 卡 / 取不到问题。
 * @param {object} block
 * @returns {string | null}
 */
export function askCardSignature(block) {
  if (!block || block.type !== 'tool' || String(block.tool_name || '') !== 'ask_user_question') {
    return null;
  }
  let qs = null;
  try {
    const raw = block.arguments;
    const obj = typeof raw === 'string' ? JSON.parse(raw || '{}') : raw || {};
    if (Array.isArray(obj.questions)) qs = obj.questions;
  } catch {
    qs = null;
  }
  if (!Array.isArray(qs) || qs.length === 0) return null;
  return qs
    .map((q) => `${String(q?.header || '')}${String(q?.question || '')}`)
    .join('');
}

/**
 * 与 resolveContextCompressDividerPlacement 结果对应，在 virtualRows 里找到要滚到的那一行（含分界的行）。
 * @param {Array<{ k: string, i?: number }>} virtualRows
 * @param {object | null} placement
 * @returns {number} 下标，找不到为 -1
 */
export function getVirtualRowIndexForContextPlacement(virtualRows, placement) {
  if (!placement || !Array.isArray(virtualRows) || virtualRows.length === 0) {
    return -1;
  }
  if (placement.kind === 'beforeIndex') {
    for (let j = 0; j < virtualRows.length; j += 1) {
      if (virtualRows[j].k === 'cc-before') {
        return j;
      }
    }
    return -1;
  }
  if (placement.kind === 'afterLastVisible') {
    for (let j = 0; j < virtualRows.length; j += 1) {
      if (virtualRows[j].k === 'cc-after') {
        return j;
      }
    }
    return -1;
  }
  if (placement.kind === 'insideAssistantBlocks') {
    const ai = placement.assistantMessageIndex;
    if (typeof ai !== 'number' || !Number.isFinite(ai)) {
      return -1;
    }
    for (let j = 0; j < virtualRows.length; j += 1) {
      const r = virtualRows[j];
      if (r.k === 'asst' && r.i === ai) {
        return j;
      }
    }
    return -1;
  }
  return -1;
}

/**
 * 长对话时仅挂载视口附近消息行，滚动父为 .chat-messages（getScrollElement）。
 * 行模型与「逻辑气泡」一一对应：before/after 压缩分界、user、assistant、无回复、独立流式气泡等。
 * ref.scrollToEnd()：用 virtualizer.scrollToIndex(last, end)，与 getMaxScrollOffset 对齐，避免只设 scrollTop 时停在「最后一行中间」。
 */
const VirtualMessageList = forwardRef(function VirtualMessageList(
  {
  chatMessagesScrollRef,
  messages,
  /** 当前窗口首条消息的服务端绝对索引（messageWindowMeta.viewStart）。
   *  上滚 prepend 后 viewStart 减、本地 idx 加，offset+idx 恒定 → item key 跨 prepend 稳定，
   *  虚拟器保留已测高度、不整列重排，滚动锚点才能保住。 */
  messageKeyOffset = 0,
  conversation,
  conversationId,
  conversationFetchLoading,
  lastAssistantMessageIndex,
  contextCompressPlacement,
  modelConfigSnapshot,
  usageByAssistantIdx,
  showTokenUsageInChat,
  usageCurrencyDisplay,
  onActivateCowriterFromDoc,
  requestRegenerate,
  requestReprocess,
  requestContinueAgent,
  loading,
  streaming,
  streamingFromResume,
  activeRunContinuesTurn = null,
  currentAssistantBlocks,
  streamBlocks,
  liveInjections,
  streamStatusLabel,
  trailingThinkingText = null,
  assistantBubbleName,
  editingUserAfterIndex,
  setEditingUserAfterIndex,
  onEditComposerBridgeReady,
  onEditComposerBridgeClear,
  mergeStreamIntoLastAssistant,
  canContinueAgentTail,
  renderBlock,
  onShowMessageDetails,
  onOpenSubagentView,
  onOpenConversation,
  liveVoicePlayback = null,
  onStopLiveVoice = null,
  },
  ref,
) {
  // 文本消息右键「显示消息详情」菜单（组件顶层单实例，避免在 map/条件里调 hook）
  const { openMenuAt, menuPortal } = useMessageDetailsMenu(onShowMessageDetails, { ...conversation, id: conversationId });
  // Local ordinal is only an edit-selection key. Requests bind persisted IDs.
  const userCountBefore = useMemo(() => {
    const n = messages.length;
    const acc = new Array(n + 1);
    acc[0] = 0;
    for (let i = 0; i < n; i += 1) {
      const m = messages[i];
      // 与服务端 _is_standalone_user_turn 同口径：injection（立刻穿插）折叠进回合、不算独立轮
      const isStandaloneUser = m?.role === 'user' && !m?.isMeta && m?.arrival !== 'injection';
      acc[i + 1] = acc[i] + (isStandaloneUser ? 1 : 0);
    }
    return acc;
  }, [messages]);

  const virtualRows = useMemo(() => {
    if (conversationFetchLoading) return [];
    const rows = [];
    const ccPl = contextCompressPlacement;
    const n = messages.length;
    for (let idx = 0; idx < n; idx += 1) {
      if (ccPl?.kind === 'beforeIndex' && idx === ccPl.insertBeforeIndex) {
        rows.push({ k: 'cc-before' });
      }
      const msg = messages[idx];
      if (msg?.role === 'user') {
        rows.push({ k: 'user', i: idx });
      } else if (msg?.role === 'assistant') {
        rows.push({ k: 'asst', i: idx });
      } else if (msg?.role === 'task_event') {
        rows.push({ k: 'task-event', i: idx });
      }
    }
    if (ccPl?.kind === 'afterLastVisible' && n > 0) {
      rows.push({ k: 'cc-after' });
    }
    const showNo = n > 0 && !loading && !streaming && messages[n - 1]?.role === 'user';
    if (showNo) {
      rows.push({ k: 'no-reply', i: n - 1 });
    }
    if (streaming && !mergeStreamIntoLastAssistant) {
      rows.push({ k: 'stream' });
    }
    return rows;
  }, [
    messages,
    contextCompressPlacement,
    conversationFetchLoading,
    loading,
    streaming,
    mergeStreamIntoLastAssistant,
  ]);

  /** 流式并到最后一条 assistant 时，该气泡内带 continue 区，必须始终挂载（即使用户上滚到更早消息） */
  const pinnedAsstRowIndex = useMemo(() => {
    if (!mergeStreamIntoLastAssistant || !streaming) return -1;
    for (let i = 0; i < virtualRows.length; i += 1) {
      const r = virtualRows[i];
      if (r.k === 'asst' && r.i === lastAssistantMessageIndex) {
        return i;
      }
    }
    return -1;
  }, [virtualRows, mergeStreamIntoLastAssistant, streaming, lastAssistantMessageIndex]);

  // B 续起流式续段：仅当活跃恢复流确为同一轮续跑（无 user / task_event 边界，且服务端未标为独立新轮）
  // 时才隐藏 stream 行 agent header，避免后台触发新轮被误当成上一已完成回复的续段。
  const streamIsResumeContinuation = isStreamResumeContinuation({
    messages,
    streaming,
    streamingFromResume,
    activeRunContinuesTurn,
  });

  // Bug1（resume 提问卡重复）：messages（持久化旧 run 的 ask 卡，被 truncateMessagesAfterLastUser 保留）
  // 与流式回放（subscribe_only replay_from=0 把同一张投机 ask 卡再回放一遍）可能同屏。resume 期间
  // mergeStreamIntoLastAssistant 为 false → stream 走独立 'stream' 行，与 messages 里的卡并存。
  // 先收集 messages 里所有 ask 卡的问题内容签名，流式渲染时滤掉签名命中的 ask block（去重只在已有同卡时生效；
  // 正常 live 提问卡只在流式里、messages 还没这张卡 → 签名不命中、照常显示）。
  const messageAskSignatures = useMemo(() => {
    const set = new Set();
    for (const m of messages) {
      if (!Array.isArray(m?.blocks)) continue;
      for (const b of m.blocks) {
        const sig = askCardSignature(b);
        if (sig) set.add(sig);
      }
    }
    return set;
  }, [messages]);

  const streamBlocksForRender = useMemo(() => {
    if (!Array.isArray(streamBlocks)) return [];
    if (messageAskSignatures.size === 0) return streamBlocks;
    return streamBlocks.filter((b) => {
      const sig = askCardSignature(b);
      return !(sig && messageAskSignatures.has(sig));
    });
  }, [streamBlocks, messageAskSignatures]);

  const lastAssistantUsage =
    showTokenUsageInChat &&
    lastAssistantMessageIndex >= 0 &&
    !mergeStreamIntoLastAssistant
      ? usageByAssistantIdx?.[lastAssistantMessageIndex] ?? null
      : null;

  const lastAssistantUsageDisplay = useMemo(
    () =>
      formatAssistantUsageDisplay(lastAssistantUsage, {
        currencyMode: usageCurrencyDisplay,
        modelPriceReference: modelConfigSnapshot?.model_price_reference,
        selectedModelId: modelConfigSnapshot?.selected_model,
      }),
    [
      lastAssistantUsage,
      usageCurrencyDisplay,
      modelConfigSnapshot?.model_price_reference,
      modelConfigSnapshot?.selected_model,
    ],
  );

  const virtualizer = useVirtualizer({
    count: virtualRows.length,
    getScrollElement: () => (chatMessagesScrollRef ? chatMessagesScrollRef.current : null),
    estimateSize: () => 140,
    overscan: 6,
    /** 与 .chat-messages-inner 底缝、底部锚点协调 */
    scrollPaddingEnd: 8,
    rangeExtractor: (range) => {
      const base = defaultRangeExtractor(range);
      if (pinnedAsstRowIndex < 0) return base;
      if (base.includes(pinnedAsstRowIndex)) return base;
      return [...base, pinnedAsstRowIndex].sort((a, b) => a - b);
    },
    getItemKey: (index) => {
      const r = virtualRows[index];
      if (!r) return `row-${String(index)}`;
      if (r.k === 'user' || r.k === 'asst' || r.k === 'task-event') {
        // 稳定全局 key：viewStart + 该消息的起始 raw 下标 _key = 不随 prepend/append 漂移的绝对位置，
        // 已存在行 key 不变 → 虚拟器保留实测高度 → 滚动锚点保住（取经 FlopsMobile）。
        // 流式/乐观插入的消息无 _key（在末尾、不受 prepend 影响），退回本地下标且加前缀避免与 raw key 撞。
        const m = messages[r.i];
        const kk = m && typeof m._key === 'number' ? messageKeyOffset + m._key : `l${r.i}`;
        return `${r.k}-${kk}`;
      }
      if (r.k === 'no-reply') {
        return `no-reply-${r.i}`;
      }
      return r.k;
    },
  });

  useImperativeHandle(
    ref,
    () => ({
      scrollToEnd: () => {
        const n = virtualRows.length;
        if (n === 0) return;
        const lastIdx = n - 1;
        const run = () => {
          virtualizer.scrollToIndex(lastIdx, { align: 'end', behavior: 'auto' });
        };
        run();
        requestAnimationFrame(() => {
          run();
          requestAnimationFrame(run);
        });
      },
      /**
       * 先滚到含「摘要分界」的虚拟行（挂载 DOM），再交外层用 querySelector 做垂直微调。
       * @param {object | null} placement
       * @param {() => void} [onRowVisible]
       */
      scrollToContextCompressAnchor: (placement, onRowVisible) => {
        const rowIdx = getVirtualRowIndexForContextPlacement(virtualRows, placement);
        if (rowIdx < 0) {
          if (typeof onRowVisible === 'function') {
            onRowVisible();
          }
          return;
        }
        virtualizer.scrollToIndex(rowIdx, { align: 'center', behavior: 'auto' });
        requestAnimationFrame(() => {
          requestAnimationFrame(() => {
            if (typeof onRowVisible === 'function') {
              onRowVisible();
            }
          });
        });
      },
    }),
    [virtualizer, virtualRows],
  );

  function renderUserAtIdx(idx) {
    const msg = messages[idx];
    if (!msg || msg.role !== 'user') return null;
    if (msg.arrival === 'injection' && extractInjectionAttachments(msg.content, msg.metadata).length) {
      return renderBlock({ ...msg, type: 'user_injection' }, idx, 'standalone-injection');
    }
    const resolvedAnchor = resolveRegenerateAnchor(messages, idx);
    // Editing must replace this user, never a preceding reply or event.
    const anchor = resolvedAnchor?.userMessageId === msg._msg_id ? resolvedAnchor : null;
    const editDisabled = !conversationId || loading || streaming || conversationFetchLoading;
    const afterUserIndex = userCountBefore[idx + 1] - 1;
    return (
      <UserMessageBubbleRow
        content={msg.content}
        metadata={msg.metadata}
        EditComposer={MiniSlateComposer}
        onContextMenu={(e) => openMenuAt(e, msg)}
        afterUserIndex={afterUserIndex}
        requestRegenerate={(_unusedIndex, edit) => requestRegenerate(anchor, edit)}
        editDisabled={editDisabled}
        regenDisabled={editDisabled || !anchor}
        regenDisabledReason={!anchor ? '暂时无法定位这条消息的重答位置，编辑内容会保留。' : undefined}
        editingActive={editingUserAfterIndex === afterUserIndex}
        onRequestEdit={() => setEditingUserAfterIndex(afterUserIndex)}
        onDismissEdit={() => setEditingUserAfterIndex(null)}
        onEditComposerBridgeReady={onEditComposerBridgeReady}
        onEditComposerBridgeClear={onEditComposerBridgeClear}
      />
    );
  }

  function renderTaskEventAtIdx(idx) {
    const msg = messages[idx];
    if (!msg || msg.role !== 'task_event') return null;
    // trigger 卡（独立 turn 头）才给"重新处理"；穿插 inline block 不给（它在 assistant turn 内）
    const messageId = msg._msg_id;
    const onReprocess =
      messageId && typeof requestReprocess === 'function' ? () => requestReprocess(messageId) : undefined;
    return (
      <TaskEventCard
        conversationId={conversationId}
        userId={msg.user_id || conversation?.user_id}
        conversationLocked={Boolean(conversation?.locked_reason || conversation?.lockedReason)}
        taskEvent={msg.task_event}
        content={msg.content}
        variant="trigger"
        onReprocess={onReprocess}
        reprocessDisabled={!conversationId || loading || streaming || conversationFetchLoading}
        onOpenSubagentView={onOpenSubagentView}
        onOpenConversation={onOpenConversation}
      />
    );
  }

  function renderAssistantAtIdx(idx) {
    const msg = messages[idx];
    if (!msg || msg.role !== 'assistant') return null;
    const {
      isLastAssistantInThread,
      isContinuationAssistant,
      pinContinueStream,
      showEndToolbar,
      lastTextBlockIdx,
      toolbarInLastText,
      copyableReplyText,
    } = resolveAssistantTurnState({
      messages,
      idx,
      lastAssistantMessageIndex,
      streaming,
      streamingFromResume,
      mergeStreamIntoLastAssistant,
      activeRunContinuesTurn,
    });
    const anchor = resolveRegenerateAnchor(messages, idx);
    const replyActionDisabled = !conversationId || loading || streaming || conversationFetchLoading;
    const regenDisabled = !anchor || replyActionDisabled;
    const continueDisabled = replyActionDisabled;
    const canContinue = isLastAssistantInThread && canContinueAgentTail && typeof requestContinueAgent === 'function';
    const onRegenerateForThis = anchor ? () => requestRegenerate(anchor) : undefined;
    const canRegenerate = Boolean(anchor);
    const segmentTiny = isLastAssistantInThread ? lastAssistantUsageDisplay.segmentTiny : '';
    const segmentUsageHoverBase = isLastAssistantInThread
      ? lastAssistantUsageDisplay.segmentUsageHoverBase
      : '';
    const ccPl = contextCompressPlacement;
    const ccInside = ccPl?.kind === 'insideAssistantBlocks' && ccPl.assistantMessageIndex === idx;
    const ccBlockInsert =
      ccInside && Array.isArray(msg.blocks) && msg.blocks.length > 0
        ? Math.min(ccPl.insertBeforeBlockIndex, msg.blocks.length)
        : -1;
    const hasAudioSegments = Array.isArray(msg.metadata?.audio?.segments) && msg.metadata.audio.segments.length > 0;
    const msgIdStr = String(msg._msg_id || '');
    const runIdStr = String(msg.run_id || '');
    const audioLiveStreaming = Boolean(
      liveVoicePlayback?.playing &&
        runIdStr &&
        String(liveVoicePlayback.conversationId || '') === String(conversationId || '') &&
        String(liveVoicePlayback.runId || '') === runIdStr,
    );
    const canSynthesizeAudio = Boolean(
      showEndToolbar &&
        !msg.local_unverified &&
        (msgIdStr || runIdStr) &&
        copyableReplyText &&
        copyableReplyText.trim().length > 0,
    );
    const hasAudioAction = hasAudioSegments || audioLiveStreaming || canSynthesizeAudio;
    const showEndUsage = Boolean(showTokenUsageInChat && isLastAssistantInThread && segmentTiny);
    const hasAnyEndToolbarItem = Boolean(
      copyableReplyText ||
      (canRegenerate && typeof onRegenerateForThis === 'function') ||
      canContinue ||
      hasAudioAction ||
      showEndUsage,
    );

    // Count 0-based text block ordinal matching backend `block_idx` across interleaved tool blocks.
    const totalTextBlocks = Array.isArray(msg.blocks)
      ? msg.blocks.filter((b) => b?.type === 'text').length
      : 1;
    let textBlockCounter = 0;

    return (
      <div
        className="assistant-bubble-wrap"
        onContextMenu={(e) => openMenuAt(e, msg)}
      >
        <div className="bubble assistant-bubble">
          {!isContinuationAssistant ? (
            <span className="bubble-role">{assistantBubbleName}</span>
          ) : null}
          {msg.blocks && msg.blocks.length > 0 ? (
            <>
              <div className="tool-cards-wrap">
                {msg.blocks.map((block, blockIdx) => {
                  const textBlockIdx = block.type === 'text' ? textBlockCounter++ : -1;
                  const showContinueAgentHere = isLastAssistantInThread && canContinueAgentTail;
                  const isToolbarTextBlock =
                    block.type === 'text' && blockIdx === lastTextBlockIdx && toolbarInLastText;
                  const regenOpts =
                    block.type === 'text'
                      ? isToolbarTextBlock
                        ? {
                            onRegenerate: onRegenerateForThis,
                            disabled: regenDisabled,
                            showCopyButton: showEndToolbar,
                            showRegenerateButton: canRegenerate && showEndToolbar,
                            showContinueAgentButton: showContinueAgentHere && showEndToolbar,
                            onContinueAgent:
                              showContinueAgentHere && typeof requestContinueAgent === 'function'
                                ? requestContinueAgent
                                : undefined,
                            continueAgentDisabled: continueDisabled,
                            audio: showEndToolbar ? msg.metadata?.audio : undefined,
                            audioMessageId: msgIdStr,
                            audioRunId: runIdStr,
                            audioBlockIdx: textBlockIdx,
                            audioBlockCount: Math.max(1, totalTextBlocks),
                            audioShowButton: showEndToolbar,
                            audioCanSynthesize: canSynthesizeAudio,
                            audioLiveStreaming: showEndToolbar && audioLiveStreaming,
                            onAudioStopLive: onStopLiveVoice,
                          }
                        : {
                            audio: msg.metadata?.audio,
                            audioMessageId: msgIdStr,
                            audioRunId: runIdStr,
                            audioBlockIdx: textBlockIdx,
                            audioBlockCount: Math.max(1, totalTextBlocks),
                            audioShowButton: false,
                            audioCanSynthesize: false,
                            audioLiveStreaming,
                            onAudioStopLive: onStopLiveVoice,
                          }
                      : null;
                  const usageHintForBlock =
                    block.type === 'text' &&
                    blockIdx === lastTextBlockIdx &&
                    toolbarInLastText &&
                    showEndUsage &&
                    showEndToolbar
                      ? segmentTiny || undefined
                      : undefined;
                  const usageHoverForBlock =
                    block.type === 'text' &&
                    blockIdx === lastTextBlockIdx &&
                    toolbarInLastText &&
                    showEndUsage &&
                    showEndToolbar
                      ? segmentUsageHoverBase || undefined
                      : undefined;
                  return (
                    <Fragment key={`msg-${idx}-blkwrap-${blockIdx}`}>
                      {ccInside && ccBlockInsert === blockIdx && blockIdx < msg.blocks.length ? (
                        <ContextCompressDivider
                          activeSummary={ccPl.activeSummary}
                          rawMessages={conversation?.messages}
                        />
                      ) : null}
                      {renderBlock(
                        msg.local_unverified && block.type === 'text' ? { ...block, _unverified: true } : block,
                        blockIdx,
                        `msg-${idx}`,
                        regenOpts,
                        usageHintForBlock,
                        usageHoverForBlock,
                        null,
                        null,
                        null,
                        onActivateCowriterFromDoc,
                        pinContinueStream && block.type === 'text' ? false : undefined,
                        onShowMessageDetails && block.llm_index != null
                          ? (e) => openMenuAt(e, { ...msg, _llmIndex: block.llm_index })
                          : undefined,
                      )}
                    </Fragment>
                  );
                })}
                {ccInside && ccBlockInsert >= msg.blocks.length ? (
                  <ContextCompressDivider
                    activeSummary={ccPl.activeSummary}
                    rawMessages={conversation?.messages}
                  />
                ) : null}
              </div>
              {!toolbarInLastText && showEndToolbar && hasAnyEndToolbarItem ? (
                <div className="assistant-text-block assistant-usage-toolbar-only">
                  <MarkdownContent
                    text=""
                    copyTextOverride={copyableReplyText}
                    showCopyButton={Boolean(copyableReplyText)}
                    showRegenerateButton={canRegenerate}
                    onRegenerate={onRegenerateForThis}
                    regenerateDisabled={regenDisabled}
                    showContinueAgentButton={Boolean(canContinue)}
                    onContinueAgent={canContinue ? requestContinueAgent : undefined}
                    continueAgentDisabled={continueDisabled}
                    audio={msg.metadata?.audio}
                    audioConversationId={conversationId}
                    audioMessageId={msgIdStr}
                    audioRunId={runIdStr}
                    audioBlockIdx={Math.max(0, textBlockCounter - 1)}
                    audioBlockCount={Math.max(1, textBlockCounter)}
                    audioShowButton={true}
                    audioCanSynthesize={canSynthesizeAudio}
                    audioLiveStreaming={audioLiveStreaming}
                    onAudioStopLive={onStopLiveVoice}
                    usageHint={showEndUsage ? segmentTiny || undefined : undefined}
                    usageHoverTitle={showEndUsage ? segmentUsageHoverBase || undefined : undefined}
                  />
                </div>
              ) : null}
            </>
          ) : (
            <>
              {ccInside && ccPl.insertBeforeBlockIndex <= 0 ? (
                <ContextCompressDivider
                  activeSummary={ccPl.activeSummary}
                  rawMessages={conversation?.messages}
                />
              ) : null}
              <div className="assistant-text-block">
                <AssistantMarkdownWithRefs
                  deferredMarkdown={pinContinueStream ? false : undefined}
                  unverified={Boolean(msg.local_unverified)}
                  text={msg.content || ''}
                  showCopyButton={showEndToolbar && Boolean(copyableReplyText)}
                  showRegenerateButton={canRegenerate && showEndToolbar}
                  onRegenerate={onRegenerateForThis}
                  regenerateDisabled={regenDisabled}
                  showContinueAgentButton={
                    isLastAssistantInThread && canContinueAgentTail && showEndToolbar
                  }
                  onContinueAgent={
                    isLastAssistantInThread && canContinueAgentTail ? requestContinueAgent : undefined
                  }
                  continueAgentDisabled={continueDisabled}
                  audio={showEndToolbar ? msg.metadata?.audio : undefined}
                  audioConversationId={conversationId}
                  audioMessageId={msgIdStr}
                  audioRunId={runIdStr}
                  audioBlockIdx={0}
                  audioBlockCount={1}
                  audioShowButton={showEndToolbar}
                  audioCanSynthesize={canSynthesizeAudio}
                  audioLiveStreaming={showEndToolbar && audioLiveStreaming}
                  onAudioStopLive={onStopLiveVoice}
                  usageHint={showEndUsage && showEndToolbar ? segmentTiny || undefined : undefined}
                  usageHoverTitle={
                    showEndUsage && showEndToolbar ? segmentUsageHoverBase || undefined : undefined
                  }
                />
              </div>
            </>
          )}
          {pinContinueStream ? (
            <div className="assistant-continue-stream" aria-live="polite">
              {streamBlocksForRender.length > 0 || trailingThinkingText ? (
                <div className="tool-cards-wrap">
                  {(() => {
                    const liveStreamRunId =
                      liveVoicePlayback?.playing &&
                      liveVoicePlayback.runId != null &&
                      String(liveVoicePlayback.conversationId || '') === String(conversationId || '')
                        ? String(liveVoicePlayback.runId)
                        : '';
                    const totalStreamTextBlocks = streamBlocksForRender.filter((b) => b?.type === 'text').length;
                    let streamTextCounter = 0;
                    return streamBlocksForRender.map((block, blockIdx) => {
                      const sTextIdx = block?.type === 'text' ? streamTextCounter++ : -1;
                      const streamRegenOpts =
                        block?.type === 'text' && liveStreamRunId
                          ? {
                              audioRunId: liveStreamRunId,
                              audioBlockIdx: sTextIdx,
                              audioBlockCount: Math.max(1, totalStreamTextBlocks),
                              audioShowButton: false,
                              audioCanSynthesize: false,
                              audioLiveStreaming: true,
                              onAudioStopLive: onStopLiveVoice,
                            }
                          : null;
                      return renderBlock(
                        block,
                        blockIdx,
                        'stream-cont',
                        streamRegenOpts,
                        undefined,
                        undefined,
                        null,
                        null,
                        null,
                        onActivateCowriterFromDoc,
                      );
                    });
                  })()}
                  {trailingThinkingText ? (
                    <ThinkingHeartbeatSlot
                      text={trailingThinkingText}
                      className={streamBlocksForRender.length === 0 ? 'assistant-continue-hint' : ''}
                    />
                  ) : null}
                </div>
              ) : (
                (() => {
                  const _text = currentAssistantBlocks
                    .filter((b) => b.type === 'text')
                    .map((b) => b.content)
                    .join('')
                    .trim();
                  const liveStreamRunId =
                    liveVoicePlayback?.playing &&
                    liveVoicePlayback.runId != null &&
                    String(liveVoicePlayback.conversationId || '') === String(conversationId || '')
                      ? String(liveVoicePlayback.runId)
                      : '';
                  return _text ? (
                    <div className="assistant-text-block assistant-continue-hint">
                      <AssistantMarkdownWithRefs
                        streaming
                        deferredMarkdown={false}
                        text={_text}
                        audioConversationId={conversationId}
                        audioRunId={liveStreamRunId}
                        audioBlockIdx={0}
                        audioShowButton={false}
                        audioLiveStreaming={Boolean(liveStreamRunId)}
                        onAudioStopLive={onStopLiveVoice}
                      />
                    </div>
                  ) : null;
                })()
              )}
              {renderLiveInjections('stream-cont')}
            </div>
          ) : null}
        </div>
      </div>
    );
  }

  // P2：流式进行中，用户点「立刻穿插」后乐观钉在当前流式消息末尾的消息（持久化版到达后由父层移除）
  function renderLiveInjections(keyPrefix) {
    if (!Array.isArray(liveInjections) || liveInjections.length === 0) return null;
    const pending = reconcileInjections(liveInjections,
      [...injectionBlocks(messages), ...(streamBlocks || []), ...(currentAssistantBlocks || [])]);
    return (
      <div className="stream-live-injections">
        {pending.map((inj, i) =>
          renderBlock(
            // content 优先（穿插的可能是含图片段的多模态数组，块渲染器自己抽 text）
            { ...inj, type: 'user_injection', content: inj.content ?? inj.text, arrival: 'injection', _recallable: !inj.consumed },
            i,
            `${keyPrefix}-inj`,
          ),
        )}
      </div>
    );
  }

  function renderVRow(row) {
    switch (row.k) {
      case 'cc-before':
        return (
          <ContextCompressDivider
            activeSummary={contextCompressPlacement?.activeSummary}
            rawMessages={conversation?.messages}
          />
        );
      case 'cc-after':
        return (
          <ContextCompressDivider
            activeSummary={contextCompressPlacement?.activeSummary}
            rawMessages={conversation?.messages}
          />
        );
      case 'user':
        return renderUserAtIdx(row.i);
      case 'asst':
        return renderAssistantAtIdx(row.i);
      case 'task-event':
        return renderTaskEventAtIdx(row.i);
      case 'no-reply': {
        const anchor = resolveRegenerateAnchor(messages, row.i);
        const regenDisabled = !anchor || !conversationId || loading || streaming || conversationFetchLoading;
        return (
          <div className="assistant-bubble-wrap">
            <div className="bubble assistant-bubble">
              <span className="bubble-role">{assistantBubbleName}</span>
              <div className="tool-cards-wrap">
                <div className="assistant-text-block assistant-empty-reply-block">
                  <MarkdownContent
                    text="Flops未回复任何内容"
                    showRegenerateButton
                    onRegenerate={() => requestRegenerate(anchor)}
                    regenerateDisabled={regenDisabled}
                  />
                </div>
              </div>
            </div>
          </div>
        );
      }
      case 'stream': {
        const liveStreamRunId =
          liveVoicePlayback?.playing &&
          liveVoicePlayback.runId != null &&
          String(liveVoicePlayback.conversationId || '') === String(conversationId || '')
            ? String(liveVoicePlayback.runId)
            : '';
        const totalStreamTextBlocks = streamBlocksForRender.filter((b) => b?.type === 'text').length;
        let streamTextCounter = 0;
        return (
          <div className="assistant-bubble-wrap">
            <div className="bubble assistant-bubble">
              {!streamIsResumeContinuation ? (
                <span className="bubble-role">
                  {assistantBubbleName} ({streamStatusLabel})
                </span>
              ) : null}
              {streamBlocksForRender.length > 0 || trailingThinkingText ? (
                <div className="tool-cards-wrap">
                  {streamBlocksForRender.map((block, blockIdx) => {
                    const sTextIdx = block?.type === 'text' ? streamTextCounter++ : -1;
                    const streamRegenOpts =
                      block?.type === 'text' && liveStreamRunId
                        ? {
                            audioRunId: liveStreamRunId,
                            audioBlockIdx: sTextIdx,
                            audioBlockCount: Math.max(1, totalStreamTextBlocks),
                            audioShowButton: false,
                            audioCanSynthesize: false,
                            audioLiveStreaming: true,
                            onAudioStopLive: onStopLiveVoice,
                          }
                        : null;
                    return renderBlock(
                      block,
                      blockIdx,
                      'stream',
                      streamRegenOpts,
                      undefined,
                      undefined,
                      null,
                      null,
                      null,
                      onActivateCowriterFromDoc,
                    );
                  })}
                  {trailingThinkingText ? (
                    <ThinkingHeartbeatSlot text={trailingThinkingText} />
                  ) : null}
                </div>
              ) : (
                (() => {
                  const _text = currentAssistantBlocks
                    .filter((b) => b.type === 'text')
                    .map((b) => b.content)
                    .join('')
                    .trim();
                  return _text ? (
                    <div className="assistant-text-block">
                      <AssistantMarkdownWithRefs
                        streaming
                        deferredMarkdown={false}
                        text={_text}
                        audioConversationId={conversationId}
                        audioRunId={liveStreamRunId}
                        audioBlockIdx={0}
                        audioShowButton={false}
                        audioLiveStreaming={Boolean(liveStreamRunId)}
                        onAudioStopLive={onStopLiveVoice}
                      />
                    </div>
                  ) : null;
                })()
              )}
              {renderLiveInjections('stream')}
            </div>
          </div>
        );
      }
      default:
        return null;
    }
  }

  if (virtualRows.length === 0) {
    return null;
  }

  return (
    <div
      className="chat-virtual-outer"
      style={{
        position: 'relative',
        width: '100%',
        height: virtualizer.getTotalSize(),
      }}
    >
      {virtualizer.getVirtualItems().map((vi) => {
        const gapped = vi.index < virtualRows.length - 1;
        return (
          <div
            key={String(vi.key)}
            className={gapped ? 'chat-virtual-row chat-virtual-row--gapped' : 'chat-virtual-row'}
            data-index={vi.index}
            ref={virtualizer.measureElement}
            style={{
              position: 'absolute',
              top: 0,
              left: 0,
              width: '100%',
              transform: `translateY(${vi.start}px)`,
            }}
          >
            {renderVRow(virtualRows[vi.index])}
          </div>
        );
      })}
      {menuPortal}
    </div>
  );
});

export default VirtualMessageList;

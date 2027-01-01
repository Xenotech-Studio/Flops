import { ListPlus } from "lucide-react";
import UserMessageImages, { InjectionAttachmentIndicators } from "../flops-chat-ui/UserMessageImages.jsx";
import { extractInjectionAttachments } from "../flops-chat-ui/userMessageMedia.js";
import { UserInjectionContent } from "../flops-chat-ui/UserMessageContent.jsx";
import ProviderActivity from './ProviderActivity.jsx';
import { injectionText, withoutPersistedInjections } from "../utils/injectionIdentity.mjs";
import { memo, useMemo } from 'react';
import { ConversationDefaultExecutorContext, ToolBlockRenderer, ToolPackageNavLineContent, UserInjectionRecallButton } from '../flops-chat-ui';
import AssistantMarkdownWithRefs from '../flops-chat-ui/AssistantMarkdownWithRefs.jsx';
import VirtualMessageList from './VirtualMessageList.jsx';
import ThinkingBlock from './ThinkingBlock.jsx';
import TaskEventCard from './TaskEventCard.jsx';
import ChatEmptyLanding from './ChatEmptyLanding.jsx';
import { isToolPackageNav } from '../utils/chatToolPackageNav.js';

function areChatMessagesThreadPropsEqual(prev, next) {
  return (
    prev.messagesEndRef === next.messagesEndRef &&
    prev.conversationFetchLoading === next.conversationFetchLoading &&
    prev.conversationId === next.conversationId &&
    prev.conversation === next.conversation &&
    prev.messages === next.messages &&
    prev.messageKeyOffset === next.messageKeyOffset &&
    prev.streaming === next.streaming &&
    prev.streamingFromResume === next.streamingFromResume &&
    prev.activeRunContinuesTurn === next.activeRunContinuesTurn &&
    prev.loading === next.loading &&
    prev.currentAssistantBlocks === next.currentAssistantBlocks &&
    prev.streamBlocks === next.streamBlocks &&
    prev.liveInjections === next.liveInjections &&
    prev.onRecallInjection === next.onRecallInjection &&
    prev.recallingInjectionIds === next.recallingInjectionIds &&
    prev.composerCanAct === next.composerCanAct &&
    prev.streamStatusLabel === next.streamStatusLabel &&
    prev.trailingThinkingText === next.trailingThinkingText &&
    prev.assistantBubbleName === next.assistantBubbleName &&
    prev.editingUserAfterIndex === next.editingUserAfterIndex &&
    prev.setEditingUserAfterIndex === next.setEditingUserAfterIndex &&
    prev.showTokenUsageInChat === next.showTokenUsageInChat &&
    prev.usageCurrencyDisplay === next.usageCurrencyDisplay &&
    prev.modelConfigSnapshot === next.modelConfigSnapshot &&
    prev.usageByAssistantIdx === next.usageByAssistantIdx &&
    prev.lastAssistantMessageIndex === next.lastAssistantMessageIndex &&
    prev.contextCompressPlacement === next.contextCompressPlacement &&
    prev.toolCardViewMode === next.toolCardViewMode &&
    prev.requestRegenerate === next.requestRegenerate &&
    prev.requestReprocess === next.requestReprocess &&
    prev.requestContinueAgent === next.requestContinueAgent &&
    prev.streamingContinuesLastAssistant === next.streamingContinuesLastAssistant &&
    prev.setToolCardMode === next.setToolCardMode &&
    prev.onActivateCowriterFromDoc === next.onActivateCowriterFromDoc &&
    prev.onFocusCoplannerTask === next.onFocusCoplannerTask &&
    prev.onSafetyDecision === next.onSafetyDecision &&
    prev.submittingSafetyReviewId === next.submittingSafetyReviewId &&
    prev.onAuthorizationDecision === next.onAuthorizationDecision &&
    prev.submittingAuthorizationId === next.submittingAuthorizationId &&
    prev.chatMessagesScrollRef === next.chatMessagesScrollRef &&
    prev.virtualMessageListRef === next.virtualMessageListRef &&
    prev.onEditComposerBridgeReady === next.onEditComposerBridgeReady &&
    prev.onEditComposerBridgeClear === next.onEditComposerBridgeClear &&
    prev.onShowMessageDetails === next.onShowMessageDetails &&
    prev.onOpenSubagentView === next.onOpenSubagentView &&
    prev.onOpenConversation === next.onOpenConversation &&
    prev.modelLandingState === next.modelLandingState &&
    prev.selectedModelLabel === next.selectedModelLabel &&
    prev.landingLang === next.landingLang &&
    prev.onOpenModelSettings === next.onOpenModelSettings &&
    prev.onRetryModelConfig === next.onRetryModelConfig &&
    prev.liveVoicePlayback === next.liveVoicePlayback &&
    prev.onStopLiveVoice === next.onStopLiveVoice
  );
}

function ChatMessagesThreadInner({
  messageKeyOffset,
  messagesEndRef,
  chatMessagesScrollRef,
  virtualMessageListRef,
  conversationFetchLoading,
  conversationId,
  conversation,
  messages,
  streaming,
  streamingFromResume,
  activeRunContinuesTurn = null,
  loading,
  currentAssistantBlocks,
  streamBlocks,
  liveInjections,
  onRecallInjection,
  recallingInjectionIds,
  composerCanAct = true,
  streamStatusLabel,
  trailingThinkingText = null,
  assistantBubbleName,
  editingUserAfterIndex,
  setEditingUserAfterIndex,
  requestRegenerate,
  requestReprocess,
  requestContinueAgent,
  streamingContinuesLastAssistant,
  showTokenUsageInChat,
  usageCurrencyDisplay,
  modelConfigSnapshot,
  usageByAssistantIdx,
  lastAssistantMessageIndex,
  contextCompressPlacement,
  toolCardViewMode,
  setToolCardMode,
  onActivateCowriterFromDoc,
  onFocusCoplannerTask,
  onSafetyDecision,
  submittingSafetyReviewId,
  onAuthorizationDecision,
  submittingAuthorizationId,
  onEditComposerBridgeReady,
  onEditComposerBridgeClear,
  onShowMessageDetails,
  onOpenSubagentView,
  onOpenConversation,
  modelLandingState,
  selectedModelLabel,
  landingLang,
  onOpenModelSettings,
  onRetryModelConfig,
  liveVoicePlayback = null,
  onStopLiveVoice = null,
}) {
  const referenceExecutorContext = useMemo(
    () => ({ executorDeviceNames: conversation?.executor_device_names }),
    [conversation?.executor_device_names],
  );
  const canContinueAgentTail =
    messages.length > 0 && messages[messages.length - 1]?.role === 'assistant';
  /** 继续生成时：不另起底部气泡，流式区段接到最后一条助手内 */
  const mergeStreamIntoLastAssistant =
    Boolean(streamingContinuesLastAssistant) &&
    streaming &&
    !conversationFetchLoading &&
    messages.length > 0 &&
    messages[messages.length - 1]?.role === 'assistant';
  const renderBlock = (
    block,
    blockIdx,
    keyPrefix,
    regenOpts = null,
    usageHint = null,
    usageHoverTitle = null,
    compressHint = null,
    onCompressClick = null,
    compressAriaLabel = null,
    cowriterFromDoc = undefined,
    deferredMarkdownOverride,
    onBlockContextMenu,
  ) => {
    if (block.type === 'text') {
      const deferredMd =
        typeof deferredMarkdownOverride === 'boolean'
          ? deferredMarkdownOverride
          : keyPrefix === 'stream' || keyPrefix === 'stream-cont'
            ? false
            : undefined;
      return (
        <div
          key={`${keyPrefix}-text-${blockIdx}`}
          className="assistant-text-block"
          onContextMenu={onBlockContextMenu}
          data-llm-index={block.llm_index != null ? block.llm_index : undefined}
        >
          <AssistantMarkdownWithRefs
            text={block.content}
            streaming={keyPrefix === 'stream' || keyPrefix === 'stream-cont'}
            unverified={Boolean(block._unverified)}
            showCopyButton={regenOpts?.showCopyButton ?? false}
            showRegenerateButton={regenOpts?.showRegenerateButton ?? false}
            onRegenerate={regenOpts?.onRegenerate}
            regenerateDisabled={regenOpts?.disabled}
            showContinueAgentButton={regenOpts?.showContinueAgentButton ?? false}
            onContinueAgent={regenOpts?.onContinueAgent}
            continueAgentDisabled={regenOpts?.continueAgentDisabled}
            audio={regenOpts?.audio}
            audioConversationId={conversationId}
            audioMessageId={regenOpts?.audioMessageId || ''}
            audioRunId={regenOpts?.audioRunId || ''}
            audioBlockIdx={regenOpts?.audioBlockIdx ?? 0}
            audioBlockCount={regenOpts?.audioBlockCount ?? 1}
            audioShowButton={regenOpts?.audioShowButton}
            audioCanSynthesize={Boolean(regenOpts?.audioCanSynthesize)}
            audioLiveStreaming={Boolean(regenOpts?.audioLiveStreaming)}
            onAudioStopLive={regenOpts?.onAudioStopLive}
            usageHint={usageHint || undefined}
            usageHoverTitle={usageHoverTitle || undefined}
            compressHint={compressHint || undefined}
            onCompressClick={typeof onCompressClick === 'function' ? onCompressClick : undefined}
            compressAriaLabel={
              typeof compressAriaLabel === 'string' && compressAriaLabel.trim()
                ? compressAriaLabel.trim()
                : undefined
            }
            deferredMarkdown={deferredMd}
          />
        </div>
      );
    }
    if (block.type === 'provider_activity') {
      return <ProviderActivity key={`${keyPrefix}-provider-${blockIdx}`} activity={block.activity} />;
    }
    if (block.type === 'thinking') {
      return (
        <ThinkingBlock
          key={`${keyPrefix}-thinking-${blockIdx}`}
          block={block}
          onContextMenu={onBlockContextMenu}
        />
      );
    }
    if (block.type === 'task_event') {
      // 穿插进当前 turn 的后台任务事件：inline 灰条，与独立触发卡同款外观
      return (
        <div key={`${keyPrefix}-taskevent-${blockIdx}`} className="task-event-inline">
          <TaskEventCard
            conversationId={conversationId}
            userId={block.user_id || conversation?.user_id}
            conversationLocked={Boolean(conversation?.locked_reason || conversation?.lockedReason)}
            taskEvent={block.task_event}
            content={block.content}
            variant="injection"
            onOpenSubagentView={onOpenSubagentView}
          onOpenConversation={onOpenConversation}
          />
        </div>
      );
    }
    if (block.type === 'user_injection') {
      // P2 用户「立刻穿插」：工作块内的内联用户消息条（区别于独立 user 气泡）
      const _uiText = injectionText(block);
      const attachments = extractInjectionAttachments(block.content, block.metadata);
      if (!_uiText && !attachments.length) return null;
      const body = <UserInjectionContent content={block.content} metadata={block.metadata} fallback={_uiText} showImages={false} showAttachments={false} />;
      const recallId = block._recallable ? String(block.client_msg_id || block.id || '') : '';
      const canRecall = Boolean(recallId && !recallId.startsWith('tmp-') && typeof onRecallInjection === 'function');
      const isRecalling = Boolean(recallId && recallingInjectionIds?.has?.(recallId));
      return (
        <div key={`${keyPrefix}-userinj-${blockIdx}`} className="user-injection-inline">
          <span className="user-injection-tag" role="img" aria-label="穿插" title="穿插">
            <ListPlus size={14} aria-hidden="true" />
          </span>
          <InjectionAttachmentIndicators attachments={attachments} />
          <div className="user-injection-text">{body}</div>
          {canRecall && (
            <UserInjectionRecallButton
              recalling={isRecalling}
              pending={Boolean(block.pending)}
              canAct={Boolean(composerCanAct)}
              onRecall={() => onRecallInjection(recallId)}
            />
          )}
          {attachments.length > 0 && <UserMessageImages images={attachments} compact />}
        </div>
      );
    }
    if (block.type === 'document_block') {
      return (
        <div key={`${keyPrefix}-doc-${blockIdx}`} className="assistant-doc-block">
          文档块
        </div>
      );
    }
    if (block.type === 'tool') {
      if (isToolPackageNav(block.tool_name)) {
        return (
          <div
            key={`${keyPrefix}-tool-nav-${blockIdx}`}
            className="tool-package-nav-line"
            onContextMenu={onBlockContextMenu}
            data-llm-index={block.llm_index != null ? block.llm_index : undefined}
          >
            <ToolPackageNavLineContent
              name={block.tool_name}
              args={block.arguments}
              result={block.result}
              status={block.status}
            />
          </div>
        );
      }
      return (
        <ToolBlockRenderer
          key={`${keyPrefix}-tool-${blockIdx}`}
          block={block}
          cardKey={`${keyPrefix}-tool-${blockIdx}`}
          conversationId={conversationId}
          toolCardViewMode={toolCardViewMode}
          setToolCardMode={setToolCardMode}
          stickyExpandVisibleByKey={{}}
          fileCardScrollRefs={{}}
          onSafetyDecision={onSafetyDecision}
          submittingSafetyReviewId={submittingSafetyReviewId}
          onAuthorizationDecision={onAuthorizationDecision}
          submittingAuthorizationId={submittingAuthorizationId}
          onActivateCowriterFromDoc={cowriterFromDoc}
          onFocusCoplannerTask={onFocusCoplannerTask}
          onOpenSubagentView={onOpenSubagentView}
          onOpenConversation={onOpenConversation}
        />
      );
    }
    return null;
  };

  return (
    <ConversationDefaultExecutorContext.Provider value={referenceExecutorContext}>
      {conversationFetchLoading && conversationId ? (
        <div className="conversation-thread-loading" aria-busy="true" aria-label="加载对话">
          <div className="conversation-thread-loading-spinner" />
          <p>加载对话…</p>
        </div>
      ) : null}
      {!conversationFetchLoading && messages.length === 0 && !streaming && (
        <div className="empty-state">
          <ChatEmptyLanding
            modelLandingState={modelLandingState}
            selectedModelLabel={selectedModelLabel}
            lang={landingLang}
            onOpenModelSettings={onOpenModelSettings}
            onRetryModelConfig={onRetryModelConfig}
          />
        </div>
      )}
      {!conversationFetchLoading && (
        <VirtualMessageList
          ref={virtualMessageListRef}
          chatMessagesScrollRef={chatMessagesScrollRef}
          messages={messages}
          messageKeyOffset={messageKeyOffset}
          conversation={conversation}
          conversationId={conversationId}
          conversationFetchLoading={conversationFetchLoading}
          lastAssistantMessageIndex={lastAssistantMessageIndex}
          contextCompressPlacement={contextCompressPlacement}
          modelConfigSnapshot={modelConfigSnapshot}
          usageByAssistantIdx={usageByAssistantIdx}
          showTokenUsageInChat={showTokenUsageInChat}
          usageCurrencyDisplay={usageCurrencyDisplay}
          onActivateCowriterFromDoc={onActivateCowriterFromDoc}
          requestRegenerate={requestRegenerate}
          requestReprocess={requestReprocess}
          requestContinueAgent={requestContinueAgent}
          loading={loading}
          streaming={streaming}
          streamingFromResume={streamingFromResume}
          activeRunContinuesTurn={activeRunContinuesTurn}
          currentAssistantBlocks={withoutPersistedInjections(currentAssistantBlocks, messages)}
          streamBlocks={withoutPersistedInjections(streamBlocks, messages)}
          liveInjections={liveInjections}
          streamStatusLabel={streamStatusLabel}
          trailingThinkingText={trailingThinkingText}
          assistantBubbleName={assistantBubbleName}
          editingUserAfterIndex={editingUserAfterIndex}
          setEditingUserAfterIndex={setEditingUserAfterIndex}
          onEditComposerBridgeReady={onEditComposerBridgeReady}
          onEditComposerBridgeClear={onEditComposerBridgeClear}
          mergeStreamIntoLastAssistant={mergeStreamIntoLastAssistant}
          canContinueAgentTail={canContinueAgentTail}
          renderBlock={renderBlock}
          onShowMessageDetails={onShowMessageDetails}
          onOpenSubagentView={onOpenSubagentView}
          onOpenConversation={onOpenConversation}
          liveVoicePlayback={liveVoicePlayback}
          onStopLiveVoice={onStopLiveVoice}
        />
      )}
      <div ref={messagesEndRef} />
    </ConversationDefaultExecutorContext.Provider>
  );
}

const ChatMessagesThread = memo(ChatMessagesThreadInner, areChatMessagesThreadPropsEqual);

export default ChatMessagesThread;

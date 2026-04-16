import { Fragment, memo } from 'react';
import {
  formatMessageTime,
  MarkdownContent,
  ToolBlockRenderer,
  ToolPackageNavLineContent,
  ContextCompressDivider,
  UserMessageContent,
} from '../flops-chat-ui';
import { formatUsageTiny, formatUsageHoverDetail } from '../utils/formatUsage.js';
import { isToolPackageNav } from '../utils/chatToolPackageNav.js';

const CONTEXT_COMPRESS_SCROLL_TO_ANCHOR_TITLE = '滚动到「摘要」位置（尽量居中）';

function areChatMessagesThreadPropsEqual(prev, next) {
  return (
    prev.messagesEndRef === next.messagesEndRef &&
    prev.conversationFetchLoading === next.conversationFetchLoading &&
    prev.conversationId === next.conversationId &&
    prev.conversation === next.conversation &&
    prev.messages === next.messages &&
    prev.streaming === next.streaming &&
    prev.streamingFromResume === next.streamingFromResume &&
    prev.loading === next.loading &&
    prev.currentAssistantBlocks === next.currentAssistantBlocks &&
    prev.streamBlocks === next.streamBlocks &&
    prev.streamStatusLabel === next.streamStatusLabel &&
    prev.assistantBubbleName === next.assistantBubbleName &&
    prev.showTokenUsageInChat === next.showTokenUsageInChat &&
    prev.usageCurrencyDisplay === next.usageCurrencyDisplay &&
    prev.modelConfigSnapshot === next.modelConfigSnapshot &&
    prev.usageByAssistantIdx === next.usageByAssistantIdx &&
    prev.contextCompressMessagePercent === next.contextCompressMessagePercent &&
    prev.lastAssistantMessageIndex === next.lastAssistantMessageIndex &&
    prev.contextCompressPlacement === next.contextCompressPlacement &&
    prev.toolCardViewMode === next.toolCardViewMode &&
    prev.requestRegenerate === next.requestRegenerate &&
    prev.scrollToContextCompressAnchor === next.scrollToContextCompressAnchor &&
    prev.setToolCardMode === next.setToolCardMode &&
    prev.onActivateCowriterFromDoc === next.onActivateCowriterFromDoc &&
    prev.onSafetyDecision === next.onSafetyDecision &&
    prev.submittingSafetyReviewId === next.submittingSafetyReviewId
  );
}

function ChatMessagesThreadInner({
  messagesEndRef,
  conversationFetchLoading,
  conversationId,
  conversation,
  messages,
  streaming,
  streamingFromResume,
  loading,
  currentAssistantBlocks,
  streamBlocks,
  streamStatusLabel,
  assistantBubbleName,
  requestRegenerate,
  showTokenUsageInChat,
  usageCurrencyDisplay,
  modelConfigSnapshot,
  usageByAssistantIdx,
  contextCompressMessagePercent,
  lastAssistantMessageIndex,
  contextCompressPlacement,
  scrollToContextCompressAnchor,
  toolCardViewMode,
  setToolCardMode,
  onActivateCowriterFromDoc,
  onSafetyDecision,
  submittingSafetyReviewId,
}) {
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
  ) => {
    if (block.type === 'text') {
      return (
        <div key={`${keyPrefix}-text-${blockIdx}`} className="assistant-text-block">
          <MarkdownContent
            text={block.content}
            showCopyButton={regenOpts?.showCopyButton ?? false}
            showRegenerateButton={regenOpts?.showRegenerateButton ?? false}
            onRegenerate={regenOpts?.onRegenerate}
            regenerateDisabled={regenOpts?.disabled}
            usageHint={usageHint || undefined}
            usageHoverTitle={usageHoverTitle || undefined}
            compressHint={compressHint || undefined}
            onCompressClick={typeof onCompressClick === 'function' ? onCompressClick : undefined}
            compressAriaLabel={
              typeof compressAriaLabel === 'string' && compressAriaLabel.trim()
                ? compressAriaLabel.trim()
                : undefined
            }
          />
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
          <div key={`${keyPrefix}-tool-nav-${blockIdx}`} className="tool-package-nav-line">
            <ToolPackageNavLineContent name={block.tool_name} args={block.arguments} />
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
          onActivateCowriterFromDoc={cowriterFromDoc}
        />
      );
    }
    return null;
  };

  return (
    <>
      {conversationFetchLoading && conversationId ? (
        <div className="conversation-thread-loading" aria-busy="true" aria-label="加载对话">
          <div className="conversation-thread-loading-spinner" />
          <p>加载对话…</p>
        </div>
      ) : null}
      {!conversationFetchLoading && messages.length === 0 && !streaming && (
        <div className="empty-state">
          <p>开始新的对话吧！</p>
        </div>
      )}
      {!conversationFetchLoading &&
        messages.map((msg, idx) => {
          if (msg.role === 'user') {
            return (
              <Fragment key={`user-${idx}`}>
                {contextCompressPlacement?.kind === 'beforeIndex' &&
                idx === contextCompressPlacement.insertBeforeIndex ? (
                  <ContextCompressDivider
                    activeSummary={contextCompressPlacement.activeSummary}
                    rawMessages={conversation?.messages}
                  />
                ) : null}
                <div className="user-bubble-wrap">
                  {msg.metadata?.timestamp && (
                    <div className="user-message-time">{formatMessageTime(msg.metadata.timestamp)}</div>
                  )}
                  <div className="bubble user-bubble">
                    <UserMessageContent content={msg.content} />
                  </div>
                </div>
              </Fragment>
            );
          }
          if (msg.role === 'assistant') {
            const isLastAssistantInThread = idx === lastAssistantMessageIndex;
            const afterUserIndex = messages.slice(0, idx).filter((m) => m.role === 'user').length - 1;
            const regenDisabled = !conversationId || loading || streaming || conversationFetchLoading;
            const onRegenerateForThis =
              afterUserIndex >= 0 ? () => requestRegenerate(afterUserIndex) : undefined;
            const canRegenerate = afterUserIndex >= 0;
            let lastTextBlockIdx = -1;
            if (msg.blocks && msg.blocks.length > 0) {
              msg.blocks.forEach((b, i) => {
                if (b.type === 'text') lastTextBlockIdx = i;
              });
            }
            const showCompressOnThisAssistant =
              showTokenUsageInChat &&
              conversationId &&
              contextCompressMessagePercent != null &&
              idx === lastAssistantMessageIndex &&
              !streaming &&
              !loading;
            const compressUsagePart = showCompressOnThisAssistant
              ? `${contextCompressMessagePercent}%已压缩`
              : '';
            const segmentTiny =
              showTokenUsageInChat && usageByAssistantIdx[idx]
                ? formatUsageTiny(usageByAssistantIdx[idx], { currencyMode: usageCurrencyDisplay })
                : '';
            const segmentUsageHoverBase =
              showTokenUsageInChat && usageByAssistantIdx[idx]
                ? formatUsageHoverDetail(usageByAssistantIdx[idx], {
                    currencyMode: usageCurrencyDisplay,
                    modelPriceReference: modelConfigSnapshot.model_price_reference,
                    selectedModelId: modelConfigSnapshot.selected_model,
                    scope: 'segment',
                  })
                : '';
            const ccPl = contextCompressPlacement;
            const ccInside = ccPl?.kind === 'insideAssistantBlocks' && ccPl.assistantMessageIndex === idx;
            const ccBlockInsert =
              ccInside && Array.isArray(msg.blocks) && msg.blocks.length > 0
                ? Math.min(ccPl.insertBeforeBlockIndex, msg.blocks.length)
                : -1;

            return (
              <Fragment key={`assistant-${idx}`}>
                <div className="assistant-bubble-wrap">
                  <div className="bubble assistant-bubble">
                    <span className="bubble-role">{assistantBubbleName}</span>
                    {msg.blocks && msg.blocks.length > 0 ? (
                      <>
                        <div className="tool-cards-wrap">
                          {msg.blocks.map((block, blockIdx) => {
                            /* 复制/重新生成：每条已落库的助手气泡都应可用（与 Desktop/Mobile 一致）；
                             * 用量/「已压缩」仍仅挂在最后一条助手消息上。 */
                            const regenOpts =
                              block.type === 'text' && blockIdx === lastTextBlockIdx
                                ? {
                                    onRegenerate: onRegenerateForThis,
                                    disabled: regenDisabled,
                                    showCopyButton: true,
                                    showRegenerateButton: canRegenerate,
                                  }
                                : null;
                            const usageHintForBlock =
                              block.type === 'text' &&
                              blockIdx === lastTextBlockIdx &&
                              isLastAssistantInThread
                                ? segmentTiny || undefined
                                : undefined;
                            const usageHoverForBlock =
                              block.type === 'text' &&
                              blockIdx === lastTextBlockIdx &&
                              isLastAssistantInThread
                                ? segmentUsageHoverBase || undefined
                                : undefined;
                            const compressHintForBlock =
                              block.type === 'text' &&
                              blockIdx === lastTextBlockIdx &&
                              showCompressOnThisAssistant
                                ? compressUsagePart || undefined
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
                                  block,
                                  blockIdx,
                                  `msg-${idx}`,
                                  regenOpts,
                                  usageHintForBlock,
                                  usageHoverForBlock,
                                  compressHintForBlock,
                                  showCompressOnThisAssistant && blockIdx === lastTextBlockIdx
                                    ? scrollToContextCompressAnchor
                                    : null,
                                  showCompressOnThisAssistant && blockIdx === lastTextBlockIdx
                                    ? CONTEXT_COMPRESS_SCROLL_TO_ANCHOR_TITLE
                                    : null,
                                  onActivateCowriterFromDoc,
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
                        {lastTextBlockIdx < 0 &&
                        canRegenerate &&
                        onRegenerateForThis &&
                        !(
                          showTokenUsageInChat &&
                          isLastAssistantInThread &&
                          (segmentTiny || compressUsagePart)
                        ) ? (
                          <div className="markdown-content-toolbar markdown-content-toolbar-end">
                            <button
                              type="button"
                              className="markdown-regenerate-btn"
                              onClick={onRegenerateForThis}
                              disabled={regenDisabled}
                              title="重新回答"
                              aria-label="重新回答"
                            >
                              <svg
                                width="16"
                                height="16"
                                viewBox="0 0 24 24"
                                fill="none"
                                stroke="currentColor"
                                strokeWidth="2"
                                strokeLinecap="round"
                                strokeLinejoin="round"
                                aria-hidden="true"
                              >
                                <path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8" />
                                <path d="M3 3v5h5" />
                              </svg>
                            </button>
                          </div>
                        ) : null}
                        {showTokenUsageInChat &&
                        isLastAssistantInThread &&
                        (segmentTiny || compressUsagePart) &&
                        lastTextBlockIdx < 0 ? (
                          <div className="assistant-text-block assistant-usage-toolbar-only">
                            <MarkdownContent
                              text=""
                              showRegenerateButton={canRegenerate}
                              onRegenerate={onRegenerateForThis}
                              regenerateDisabled={regenDisabled}
                              usageHint={segmentTiny || undefined}
                              usageHoverTitle={segmentUsageHoverBase || undefined}
                              compressHint={compressUsagePart || undefined}
                              onCompressClick={
                                showCompressOnThisAssistant ? scrollToContextCompressAnchor : undefined
                              }
                              compressAriaLabel={
                                showCompressOnThisAssistant ? CONTEXT_COMPRESS_SCROLL_TO_ANCHOR_TITLE : undefined
                              }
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
                          <MarkdownContent
                            text={msg.content || ''}
                            showCopyButton
                            showRegenerateButton={canRegenerate}
                            onRegenerate={onRegenerateForThis}
                            regenerateDisabled={regenDisabled}
                            usageHint={isLastAssistantInThread ? segmentTiny || undefined : undefined}
                            usageHoverTitle={
                              isLastAssistantInThread ? segmentUsageHoverBase || undefined : undefined
                            }
                            compressHint={isLastAssistantInThread ? compressUsagePart || undefined : undefined}
                            onCompressClick={
                              showCompressOnThisAssistant ? scrollToContextCompressAnchor : undefined
                            }
                            compressAriaLabel={
                              showCompressOnThisAssistant ? CONTEXT_COMPRESS_SCROLL_TO_ANCHOR_TITLE : undefined
                            }
                          />
                        </div>
                      </>
                    )}
                  </div>
                </div>
              </Fragment>
            );
          }
          return null;
        })}
      {!conversationFetchLoading &&
      contextCompressPlacement?.kind === 'afterLastVisible' &&
      messages.length > 0 ? (
        <ContextCompressDivider
          activeSummary={contextCompressPlacement.activeSummary}
          rawMessages={conversation?.messages}
        />
      ) : null}
      {!conversationFetchLoading &&
        messages.length > 0 &&
        (() => {
          const lastMsg = messages[messages.length - 1];
          const showNoAssistantReplyHint = !loading && !streaming && lastMsg?.role === 'user';
          const noReplyAfterUserIndex = showNoAssistantReplyHint
            ? messages.filter((m) => m.role === 'user').length - 1
            : -1;
          if (!showNoAssistantReplyHint || noReplyAfterUserIndex < 0) return null;
          const regenDisabled = !conversationId || loading || streaming || conversationFetchLoading;
          return (
            <div className="assistant-bubble-wrap" key="no-assistant-reply-hint">
              <div className="bubble assistant-bubble">
                <span className="bubble-role">{assistantBubbleName}</span>
                <div className="tool-cards-wrap">
                  <div className="assistant-text-block assistant-empty-reply-block">
                    <MarkdownContent
                      text="Flops未回复任何内容"
                      showRegenerateButton
                      onRegenerate={() => requestRegenerate(noReplyAfterUserIndex)}
                      regenerateDisabled={regenDisabled}
                    />
                  </div>
                </div>
              </div>
            </div>
          );
        })()}
      {!conversationFetchLoading && streaming
        ? (() => {
            let streamLastTextIdx = -1;
            for (let i = 0; i < streamBlocks.length; i++) {
              if (streamBlocks[i]?.type === 'text') streamLastTextIdx = i;
            }
            /* 与 FlopsMobile 一致：agent 流式/轮次执行中不在占位气泡上展示「x%已压缩」 */
            const compressOnStream = false;
            const streamCompressHint = undefined;
            return (
              <div className="assistant-bubble-wrap">
                <div className="bubble assistant-bubble">
                  <span className="bubble-role">
                    {assistantBubbleName} ({streamStatusLabel})
                  </span>
                  {streamBlocks.length > 0 ? (
                    <div className="tool-cards-wrap">
                      {streamBlocks.map((block, blockIdx) =>
                        renderBlock(
                          block,
                          blockIdx,
                          'stream',
                          null,
                          undefined,
                          undefined,
                          block.type === 'text' && blockIdx === streamLastTextIdx ? streamCompressHint : undefined,
                          compressOnStream && block.type === 'text' && blockIdx === streamLastTextIdx
                            ? scrollToContextCompressAnchor
                            : null,
                          compressOnStream && block.type === 'text' && blockIdx === streamLastTextIdx
                            ? CONTEXT_COMPRESS_SCROLL_TO_ANCHOR_TITLE
                            : null,
                          onActivateCowriterFromDoc,
                        ),
                      )}
                    </div>
                  ) : (
                    <div className="assistant-text-block">
                      <MarkdownContent
                        text={
                          currentAssistantBlocks
                            .filter((b) => b.type === 'text')
                            .map((b) => b.content)
                            .join('')
                            .trim() || (streamingFromResume ? 'Resuming…' : 'Thinking…')
                        }
                        compressHint={streamCompressHint}
                        onCompressClick={compressOnStream ? scrollToContextCompressAnchor : undefined}
                        compressAriaLabel={compressOnStream ? CONTEXT_COMPRESS_SCROLL_TO_ANCHOR_TITLE : undefined}
                      />
                    </div>
                  )}
                </div>
              </div>
            );
          })()
        : null}
      <div ref={messagesEndRef} />
    </>
  );
}

const ChatMessagesThread = memo(ChatMessagesThreadInner, areChatMessagesThreadPropsEqual);

export default ChatMessagesThread;

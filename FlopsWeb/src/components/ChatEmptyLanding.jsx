import {
  AlertCircle,
  KeyRound,
  Link2,
  Plus,
  RefreshCw,
  Settings,
  SlidersHorizontal,
  Sparkles,
} from 'lucide-react';
import { formatReadySourceCaption } from '../utils/modelLandingState.js';
import './ChatEmptyLanding.css';

export default function ChatEmptyLanding({
  modelLandingState,
  selectedModelLabel = '',
  lang = 'zh',
  onOpenModelSettings,
  onRetryModelConfig,
}) {
  const en = lang === 'en';
  const kind = modelLandingState?.kind || 'ready';

  if (kind === 'loading') {
    return (
      <div className="chat-empty-landing chat-empty-landing--minimal" data-landing-state="loading">
        <p className="chat-empty-landing__simple-prompt">
          {en ? 'Start a new conversation' : '开始新的对话吧！'}
        </p>
        <p className="chat-empty-landing__status-note" role="status" aria-live="polite">
          {en ? 'Checking available models…' : '正在检查可用模型…'}
        </p>
      </div>
    );
  }

  if (kind === 'ready') {
    const cleanModelLabel =
      selectedModelLabel && selectedModelLabel !== '模型' ? selectedModelLabel : '';
    const sourceCaption = formatReadySourceCaption(modelLandingState, lang);
    return (
      <div className="chat-empty-landing chat-empty-landing--minimal" data-landing-state="ready">
        <p className="chat-empty-landing__simple-prompt">
          {en ? 'Start a new conversation' : '开始新的对话吧！'}
        </p>
        {cleanModelLabel ? (
          <p className="chat-empty-landing__ready-meta">
            <span>{cleanModelLabel}</span>
            {sourceCaption ? (
              <>
                <span className="chat-empty-landing__dot" aria-hidden="true">·</span>
                <span>{sourceCaption}</span>
              </>
            ) : null}
          </p>
        ) : null}
      </div>
    );
  }

  if (kind === 'error') {
    return (
      <section
        className="chat-empty-landing chat-empty-landing--card-wrap"
        data-landing-state="error"
        role="alert"
        aria-labelledby="chat-empty-landing-title"
      >
        <div className="chat-empty-landing__card">
          <div className="chat-empty-landing__card-head">
            <span className="chat-empty-landing__icon-badge chat-empty-landing__icon-badge--warn" aria-hidden="true">
              <AlertCircle size={16} strokeWidth={1.9} />
            </span>
            <div className="chat-empty-landing__card-head-text">
              <h2 id="chat-empty-landing-title" className="chat-empty-landing__card-title">
                {en ? "Couldn't load model settings" : '暂时无法获取模型配置'}
              </h2>
              <p className="chat-empty-landing__card-desc">
                {en
                  ? 'Retry in a moment, or open Model Settings to check your providers.'
                  : '请稍后重试；若已有可用模型，也可直接发送或打开模型设置检查。'}
              </p>
            </div>
          </div>
          <div className="chat-empty-landing__actions">
            <button
              type="button"
              className="chat-empty-landing__btn chat-empty-landing__btn--primary"
              onClick={() => onRetryModelConfig?.()}
            >
              <RefreshCw size={14} aria-hidden="true" />
              <span>{en ? 'Retry' : '重试'}</span>
            </button>
            <button
              type="button"
              className="chat-empty-landing__btn chat-empty-landing__btn--secondary"
              onClick={() => onOpenModelSettings?.('models')}
            >
              <Settings size={14} aria-hidden="true" />
              <span>{en ? 'Model settings' : '模型设置'}</span>
            </button>
          </div>
        </div>
      </section>
    );
  }

  if (kind === 'siwc_needs_reauth') {
    return (
      <section
        className="chat-empty-landing chat-empty-landing--card-wrap"
        data-landing-state="siwc_needs_reauth"
        aria-labelledby="chat-empty-landing-title"
      >
        <div className="chat-empty-landing__card">
          <div className="chat-empty-landing__card-head">
            <span className="chat-empty-landing__icon-badge" aria-hidden="true">
              <Link2 size={16} strokeWidth={1.9} />
            </span>
            <div className="chat-empty-landing__card-head-text">
              <h2 id="chat-empty-landing-title" className="chat-empty-landing__card-title">
                {en ? 'ChatGPT authorization expired' : 'ChatGPT 订阅授权已失效'}
              </h2>
              <p className="chat-empty-landing__card-desc">
                {en
                  ? 'Reconnect ChatGPT to continue, or add another provider.'
                  : '重新授权后即可继续对话，或添加其他模型供应商。'}
              </p>
            </div>
          </div>
          <div className="chat-empty-landing__actions">
            <button
              type="button"
              className="chat-empty-landing__btn chat-empty-landing__btn--primary"
              onClick={() => onOpenModelSettings?.('siwc')}
            >
              <Link2 size={14} aria-hidden="true" />
              <span>{en ? 'Reconnect ChatGPT' : '重新授权 ChatGPT'}</span>
            </button>
            <button
              type="button"
              className="chat-empty-landing__btn chat-empty-landing__btn--secondary"
              onClick={() => onOpenModelSettings?.('add-provider')}
            >
              <Plus size={14} aria-hidden="true" />
              <span>{en ? 'Add provider' : '添加供应商'}</span>
            </button>
          </div>
        </div>
      </section>
    );
  }

  if (kind === 'configured_none_enabled') {
    const tierLabel = modelLandingState?.officialTierLabel;
    const byokLabels = modelLandingState?.configuredByokLabels || [];
    let desc;
    if (modelLandingState?.hasOfficialSubscription) {
      desc = en
        ? `Your ${tierLabel || 'official subscription'} is active, but no models are currently enabled.`
        : `你的${tierLabel || '官方订阅'}已可用，但模型列表中暂无已启用的对话模型。`;
    } else if (byokLabels.length > 0) {
      desc = en
        ? `${byokLabels.join(', ')} configured, but no models are currently enabled.`
        : `已配置 ${byokLabels.join('、')}，但当前没有已启用的对话模型。`;
    } else {
      desc = en
        ? 'A model connection is active, but no chat models are currently enabled.'
        : '已检测到模型订阅或连接，但当前没有已启用的对话模型。';
    }

    return (
      <section
        className="chat-empty-landing chat-empty-landing--card-wrap"
        data-landing-state="configured_none_enabled"
        aria-labelledby="chat-empty-landing-title"
      >
        <div className="chat-empty-landing__card">
          <div className="chat-empty-landing__card-head">
            <span className="chat-empty-landing__icon-badge" aria-hidden="true">
              <SlidersHorizontal size={16} strokeWidth={1.9} />
            </span>
            <div className="chat-empty-landing__card-head-text">
              <h2 id="chat-empty-landing-title" className="chat-empty-landing__card-title">
                {en ? 'No models enabled' : '当前没有已启用的模型'}
              </h2>
              <p className="chat-empty-landing__card-desc">{desc}</p>
            </div>
          </div>
          <div className="chat-empty-landing__actions">
            <button
              type="button"
              className="chat-empty-landing__btn chat-empty-landing__btn--primary"
              onClick={() => onOpenModelSettings?.('models')}
            >
              <Settings size={14} aria-hidden="true" />
              <span>{en ? 'Enable in Settings' : '去模型设置启用'}</span>
            </button>
            <button
              type="button"
              className="chat-empty-landing__btn chat-empty-landing__btn--secondary"
              onClick={() => onRetryModelConfig?.()}
            >
              <RefreshCw size={14} aria-hidden="true" />
              <span>{en ? 'Refresh' : '刷新状态'}</span>
            </button>
          </div>
        </div>
      </section>
    );
  }

  // `unconfigured`: brand-new user with no subscription or chat provider yet
  return (
    <section
      className="chat-empty-landing chat-empty-landing--setup"
      data-landing-state="unconfigured"
      aria-labelledby="chat-empty-landing-title"
    >
      <div className="chat-empty-landing__header">
        <div className="chat-empty-landing__brand">Flops</div>
        <h2 id="chat-empty-landing-title" className="chat-empty-landing__headline">
          {en ? 'Set up a model to start chatting' : '配置模型后即可开始对话'}
        </h2>
      </div>

      <div className="chat-empty-landing__card">
        <div className="chat-empty-landing__actions">
          <button
            type="button"
            className="chat-empty-landing__btn chat-empty-landing__btn--primary"
            onClick={() => onOpenModelSettings?.('add-provider')}
          >
            <Plus size={15} aria-hidden="true" />
            <span>{en ? 'Add model provider' : '添加模型供应商'}</span>
          </button>
          <button
            type="button"
            className="chat-empty-landing__btn chat-empty-landing__btn--secondary"
            onClick={() => onOpenModelSettings?.('models')}
          >
            <Settings size={14} aria-hidden="true" />
            <span>{en ? 'Model settings' : '模型设置'}</span>
          </button>
        </div>

        <ul
          className="chat-empty-landing__options"
          aria-label={en ? 'Supported model sources' : '支持的模型来源'}
        >
          <li className="chat-empty-landing__option">
            <span className="chat-empty-landing__option-icon" aria-hidden="true">
              <KeyRound size={14} strokeWidth={1.85} />
            </span>
            <div className="chat-empty-landing__option-body">
              <span className="chat-empty-landing__option-title">
                {en ? 'API Key (BYOK)' : 'API Key'}
              </span>
              <span className="chat-empty-landing__option-desc">
                {en
                  ? 'DeepSeek, OpenRouter, DashScope, and more'
                  : 'DeepSeek、OpenRouter、DashScope 等供应商'}
              </span>
            </div>
          </li>
          <li className="chat-empty-landing__option">
            <span className="chat-empty-landing__option-icon" aria-hidden="true">
              <Link2 size={14} strokeWidth={1.85} />
            </span>
            <div className="chat-empty-landing__option-body">
              <span className="chat-empty-landing__option-title">
                {en ? 'Subscription login' : '账号订阅直连'}
              </span>
              <span className="chat-empty-landing__option-desc">
                {en
                  ? 'Connect ChatGPT or Codex without an API key'
                  : '登录 ChatGPT 或连接 Codex，无需自管 Key'}
              </span>
            </div>
          </li>
          <li className="chat-empty-landing__option">
            <span className="chat-empty-landing__option-icon" aria-hidden="true">
              <Sparkles size={14} strokeWidth={1.85} />
            </span>
            <div className="chat-empty-landing__option-body">
              <span className="chat-empty-landing__option-title">
                {en ? 'Official subscription' : '官方订阅'}
              </span>
              <span className="chat-empty-landing__option-desc">
                {en
                  ? 'Included models appear automatically once enabled'
                  : '开通后自动解锁，无需额外配置 Key'}
              </span>
            </div>
          </li>
        </ul>
      </div>

      <p className="chat-empty-landing__footnote">
        {en
          ? 'Close Settings once configured and send your first message below.'
          : '配置完成关闭设置后，直接在下方发送第一条消息。'}
      </p>
    </section>
  );
}

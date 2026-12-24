export const DEFAULT_DRAFT_AGENT_NAME = "Flops";

export function normalizeDraftTooltipAgentName(rawName) {
  const trimmed = typeof rawName === "string" ? rawName.trim() : "";
  if (!trimmed) return DEFAULT_DRAFT_AGENT_NAME;
  const lower = trimmed.toLowerCase();
  if (lower === "default" || lower === "flops") return DEFAULT_DRAFT_AGENT_NAME;
  return trimmed;
}

export function buildCurrentSessionDraftsHelpText(agentName = "") {
  const name = normalizeDraftTooltipAgentName(agentName);
  return `${name}在本次工作中可以自由使用的临时工作区，此处创建的文档不在您的文档目录中，别的对话默认不可见（获得草稿区可见授权后可见），对话删除时也将随对话一起删除；如需将文档转正，可拖拽将文档移动到主目录中。`;
}

export const CURRENT_SESSION_DRAFTS_HELP_TEXT = buildCurrentSessionDraftsHelpText();

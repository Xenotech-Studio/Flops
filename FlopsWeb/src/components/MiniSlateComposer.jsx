import { createComposerRefLifecycle, isPendingRef, pendingRefCount } from '../flops-chat-ui/composerRefLifecycle.js';
import ComposerRefPill from '../flops-chat-ui/ComposerRefPill.jsx';
import {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { createEditor, Editor, Element, Node, Range, Text, Transforms } from 'slate';
import { Editable, ReactEditor, Slate, useSlate, withReact } from 'slate-react';
import { withHistory } from 'slate-history';
import { buildSlateDocumentFromUserMessageContent } from '../flops-chat-ui/composerHydrateFromUserMessage.js';
import { normalizeSkillPillTarget } from '../flops-chat-ui/slashSkills.js';
import { TAB_DRAG_MIMES, tabDragSession } from '../flops-chat-ui/tabDragSession.js';
import {
  resolveComposerDropPoint,
  measureComposerDropCaret,
} from '../flops-chat-ui/composerDropCaret.js';

let composerDropInstanceSeq = 1;

/**
 * 聊天输入框：替代 <textarea> 的最小富文本编辑器，支持两种 inline-void pill：
 * - skill-pill：仅出现在第一个段落首位，对应原 activeSkillToken（/slug）
 * - ref-pill：可出现在任何位置，对应一条 flops_refs 引用项
 *
 * 设计原则：
 * - 不引入新依赖：项目已用 Slate（FlowDoc Editor.jsx）。这是一个独立、可控的小编辑器。
 * - editor 是真相源：parent 不再独立持有 input/activeSkillToken/pendingRefs，发送时从这里 extract。
 * - 通过 onChange 把 { text, skillSlug, refKeys, isMultiline, isEmpty } 同步给 parent，便于 UI 谓词。
 * - 通过 imperative API 接受外部插入 ref（如附件菜单 / Cowriter 选区）；技能菜单选中也走 imperative。
 *
 * 渲染模型：
 *   value = [{ type: 'paragraph', children: [
 *     { type: 'skill-pill', slug, children: [{ text: '' }] }?,   // 至多一个，固定在首段首位
 *     { text: '...' },
 *     { type: 'ref-pill', refKey, mention, children: [{ text: '' }] },
 *     ...
 *   ] }, ...]
 *
 * Shift+Enter 在当前段落里插入一个新段落（block）；Enter 触发 onSend。
 */

const PILL_TYPES = new Set(['ref-pill', 'skill-pill', 'direct-subagent-pill']);

const EMPTY_VALUE = [
  { type: 'paragraph', children: [{ text: '' }] },
];

function isPillElement(node) {
  return Element.isElement(node) && PILL_TYPES.has(node.type);
}

function findAnyDirectSubagentPillPath(editor) {
  const value = editor.children;
  if (!Array.isArray(value)) return null;
  for (let pIdx = 0; pIdx < value.length; pIdx += 1) {
    const para = value[pIdx];
    if (!Element.isElement(para)) continue;
    const kids = para.children || [];
    for (let cIdx = 0; cIdx < kids.length; cIdx += 1) {
      const child = kids[cIdx];
      if (Element.isElement(child) && child.type === 'direct-subagent-pill') {
        return [pIdx, cIdx];
      }
    }
  }
  return null;
}

function clampSelectionAfterLeadingDirectPill(editor) {
  const first = editor.children?.[0];
  if (!Element.isElement(first)) return;
  const pillIdx = findLeadingDirectSubagentPillIndex(first);
  if (pillIdx < 0) return;
  const sel = editor.selection;
  if (!sel) return;
  const beforePill = (pt) => Array.isArray(pt?.path) && pt.path[0] === 0 && pt.path[1] <= pillIdx;
  if (!beforePill(sel.anchor) && !beforePill(sel.focus)) return;
  const afterNode = first.children?.[pillIdx + 1];
  if (!Text.isText(afterNode)) return;
  const target = { path: [0, pillIdx + 1], offset: 0 };
  if (Range.isCollapsed(sel)) {
    Transforms.select(editor, target);
  } else {
    const anchor = beforePill(sel.anchor) ? target : sel.anchor;
    const focus = beforePill(sel.focus) ? target : sel.focus;
    Transforms.select(editor, { anchor, focus });
  }
}

function withInlinesAndVoids(editor) {
  const {
    isInline,
    isVoid,
    isElementReadOnly,
    markableVoid,
    insertText,
    insertBreak,
    insertFragment,
    normalizeNode,
  } = editor;
  editor.isInline = (element) => (isPillElement(element) ? true : isInline(element));
  editor.isVoid = (element) => (isPillElement(element) ? true : isVoid(element));
  editor.isElementReadOnly = (element) => (isPillElement(element) ? true : isElementReadOnly(element));
  editor.markableVoid = (element) => (isPillElement(element) ? true : markableVoid(element));
  editor.insertText = (text) => {
    clampSelectionAfterLeadingDirectPill(editor);
    insertText(text);
  };
  editor.insertBreak = () => {
    clampSelectionAfterLeadingDirectPill(editor);
    insertBreak();
  };
  editor.insertFragment = (fragment) => {
    clampSelectionAfterLeadingDirectPill(editor);
    insertFragment(fragment);
  };
  editor.normalizeNode = (entry) => {
    const [, path] = entry;
    if (path.length === 0) {
      const pillPath = findAnyDirectSubagentPillPath(editor);
      if (pillPath) {
        const [pIdx, cIdx] = pillPath;
        if (pIdx > 0) {
          const pillNode = editor.children[pIdx].children[cIdx];
          Editor.withoutNormalizing(editor, () => {
            Transforms.removeNodes(editor, { at: pillPath });
            Transforms.insertNodes(editor, pillNode, { at: [0, 0] });
          });
          return;
        }
        const firstKids = editor.children[0]?.children || [];
        let strayBefore = '';
        for (let i = 0; i < cIdx; i += 1) {
          const ch = firstKids[i];
          if (Text.isText(ch) && ch.text) {
            strayBefore += ch.text;
          }
        }
        if (strayBefore) {
          const afterIdx = cIdx + 1;
          Editor.withoutNormalizing(editor, () => {
            for (let i = cIdx - 1; i >= 0; i -= 1) {
              const ch = firstKids[i];
              if (Text.isText(ch) && ch.text) {
                Transforms.delete(editor, {
                  at: {
                    anchor: { path: [0, i], offset: 0 },
                    focus: { path: [0, i], offset: ch.text.length },
                  },
                });
              }
            }
            if (Text.isText(editor.children[0]?.children?.[afterIdx])) {
              Transforms.insertText(editor, strayBefore, { at: { path: [0, afterIdx], offset: 0 } });
              Transforms.select(editor, { path: [0, afterIdx], offset: strayBefore.length });
            }
          });
          return;
        }
      }
    }
    normalizeNode(entry);
  };
  return editor;
}

/** 取整个编辑器的"用户可见纯文本"（pill 还原为 mention_text；skill-pill 还原为 /slug） */
function extractTextFromValue(nodes) {
  const out = [];
  let firstParagraph = true;
  for (const node of nodes) {
    if (!Element.isElement(node)) continue;
    if (!firstParagraph) out.push('\n');
    firstParagraph = false;
    walkParagraph(node, out);
  }
  return out.join('');
}

function normalizeDirectSubagentPillMode(node) {
  const hasDev = Boolean(String(node?.device_id || '').trim());
  if (!hasDev) return 'auto_resume';
  const startTitle = String(node?.session_title || node?.title || '').trim();
  if (node?.mode === 'start' && startTitle) return 'start';
  if (node?.mode === 'continue' && Boolean(String(node?.session_id || '').trim())) return 'continue';
  return 'pending_session';
}

function findLeadingDirectSubagentPillIndex(firstPara) {
  if (!Element.isElement(firstPara)) return -1;
  const kids = firstPara.children || [];
  for (let i = 0; i < kids.length; i += 1) {
    const child = kids[i];
    if (Element.isElement(child) && child.type === 'direct-subagent-pill') {
      return i;
    }
    if (Text.isText(child)) {
      if ((child.text || '').length > 0) return -1;
    } else {
      return -1;
    }
  }
  return -1;
}

function walkParagraph(paraNode, out) {
  /*
   * skill-pill 与原 activeSkillToken 行为对齐：发送给 LLM 的文本是 "/slug\n{rest}"。
   * 这里在 emit `/slug` 后无条件追加一个 `\n`；若后面没有任何字符，sendMessage 里 .trim() 会把它清掉。
   */
  for (const child of paraNode.children || []) {
    if (Text.isText(child)) {
      out.push(child.text || '');
    } else if (Element.isElement(child)) {
      if (child.type === 'skill-pill') {
        out.push(`/${String(child.slug || '').trim()}\n`);
      } else if (child.type === 'direct-subagent-pill') {
        const cmd = String(child.command || '').trim();
        const bg = child.background ? ' --background' : '';
        const dev = String(child.device_token || child.device_name || child.device_id || '').trim();
        const pillMode = normalizeDirectSubagentPillMode(child);
        if (!dev || pillMode === 'auto_resume') {
          out.push(`${cmd}${bg} `);
        } else if (pillMode === 'pending_session') {
          out.push(`${cmd}${bg} @${dev} `);
        } else {
          const startTitle = String(child.session_title || child.title || '').trim();
          const sess = pillMode === 'start' ? (startTitle ? `new:${startTitle}` : 'new') : String(child.session_id || 'session').trim();
          out.push(`${cmd}${bg} @${dev} @${sess}\n`);
        }
      } else if (child.type === 'ref-pill') {
        if (!isPendingRef(child)) out.push(String(child.mention || ''));
      }
    }
  }
}

/** 是否完全空：无文本、无 pill */
function isEditorEmpty(editor) {
  const value = editor.children;
  if (!Array.isArray(value) || value.length === 0) return true;
  if (value.length > 1) return false;
  const para = value[0];
  if (!Element.isElement(para)) return true;
  const kids = para.children || [];
  if (kids.length === 0) return true;
  for (const c of kids) {
    if (Text.isText(c)) {
      if (c.text && c.text.length > 0) return false;
    } else if (Element.isElement(c)) {
      return false;
    }
  }
  return true;
}

/** 取编辑器首段第一个 skill-pill 节点的完整目标；不存在返回 null */
function extractSkillTarget(editor) {
  const value = editor.children;
  if (!Array.isArray(value) || value.length === 0) return null;
  const first = value[0];
  if (!Element.isElement(first)) return null;
  for (const child of first.children || []) {
    if (Element.isElement(child) && child.type === 'skill-pill') {
      return normalizeSkillPillTarget(child);
    }
    if (Text.isText(child)) {
      if ((child.text || '').length > 0) return null;
    }
  }
  return null;
}

/** 取编辑器首段第一个 skill-pill 节点的 slug；不存在返回 null */
function extractSkillSlug(editor) {
  return extractSkillTarget(editor)?.slug || null;
}

/** 列出当前编辑器中所有 ref-pill 的 refKey（按文档顺序，首次出现） */
function extractRefKeys(editor) {
  const seen = new Set();
  const out = [];
  for (const [node] of Node.descendants(editor)) {
    if (Element.isElement(node) && node.type === 'ref-pill') {
      const k = String(node.refKey || '');
      if (!isPendingRef(node) && k && !seen.has(k)) {
        seen.add(k);
        out.push(k);
      }
    }
  }
  return out;
}

function extractDirectSubagentPill(editor) {
  const value = editor.children;
  if (!Array.isArray(value) || value.length === 0) return null;
  const first = value[0];
  let pillIdx = findLeadingDirectSubagentPillIndex(first);
  let child = pillIdx >= 0 ? first.children[pillIdx] : null;
  if (!child) {
    const anyPath = findAnyDirectSubagentPillPath(editor);
    if (!anyPath) return null;
    child = value[anyPath[0]]?.children?.[anyPath[1]] || null;
  }
  if (!child) return null;
  const pillMode = normalizeDirectSubagentPillMode(child);
  const hasSession = pillMode === 'start' || pillMode === 'continue';
  const startTitle = pillMode === 'start' ? String(child.session_title || child.title || '').trim() : '';
  return {
    command: String(child.command || ''),
    agent_type: String(child.agent_type || ''),
    device_id: String(child.device_id || ''),
    device_name: String(child.device_name || child.device_id || ''),
    device_display_label: String(child.device_display_label || child.device_name || child.device_id || ''),
    device_shared: Boolean(child.device_shared),
    device_token: String(child.device_token || child.device_id || ''),
    mode: pillMode,
    session_id: pillMode === 'continue' ? String(child.session_id || '') : '',
    session_title: pillMode === 'start' ? (startTitle || null) : (pillMode === 'continue' ? (child.session_title || null) : null),
    session_label: hasSession
      ? String(child.session_label || (pillMode === 'start' ? (startTitle ? `@new:${startTitle}` : '@new') : ''))
      : '',
    cwd: hasSession ? String(child.cwd || '') : '',
    background: Boolean(child.background),
  };
}

function extractDirectSubagentPrompt(editor) {
  const value = editor.children;
  if (!Array.isArray(value) || value.length === 0) return '';
  const out = [];
  let sawPill = false;
  for (let pIdx = 0; pIdx < value.length; pIdx += 1) {
    const para = value[pIdx];
    if (!Element.isElement(para)) continue;
    if (pIdx > 0) out.push('\n');
    for (const child of para.children || []) {
      if (!sawPill && pIdx === 0 && Element.isElement(child) && child.type === 'direct-subagent-pill') {
        sawPill = true;
        continue;
      }
      if (!sawPill && pIdx === 0) continue;
      if (Text.isText(child)) {
        out.push(child.text || '');
      } else if (Element.isElement(child) && child.type === 'ref-pill') {
        if (!isPendingRef(child)) out.push(String(child.mention || ''));
      }
    }
  }
  return sawPill ? out.join('') : '';
}

function getFirstParagraphCaretOffset(editor) {
  const sel = editor.selection;
  if (!sel || !Range.isCollapsed(sel)) return null;
  const pt = sel.focus;
  if (!Array.isArray(pt?.path) || pt.path[0] !== 0) return null;
  const first = editor.children?.[0];
  if (!Element.isElement(first)) return null;
  const kids = first.children || [];
  const pillIdx = findLeadingDirectSubagentPillIndex(first);
  if (pillIdx >= 0) {
    if (pt.path.length !== 2 || pt.path[1] <= pillIdx) return null;
    let offset = 0;
    for (let i = pillIdx + 1; i < kids.length; i += 1) {
      const child = kids[i];
      if (!Text.isText(child)) return null;
      if (pt.path[1] === i) {
        return offset + pt.offset;
      }
      offset += (child.text || '').length;
    }
    return null;
  }
  let offset = 0;
  for (let i = 0; i < kids.length; i += 1) {
    const child = kids[i];
    if (!Text.isText(child)) return null;
    if (pt.path.length === 2 && pt.path[1] === i) {
      return offset + pt.offset;
    }
    offset += (child.text || '').length;
  }
  return null;
}

/** 取编辑器首段开头连续的纯文本前缀（首段在第一个 element 之前的 text 字符串拼接） */
function getLeadingPlainTextOfFirstParagraph(editor) {
  const value = editor.children;
  if (!Array.isArray(value) || value.length === 0) return '';
  const first = value[0];
  if (!Element.isElement(first)) return '';
  let buf = '';
  for (const child of first.children || []) {
    if (Text.isText(child)) {
      buf += child.text || '';
    } else {
      break;
    }
  }
  return buf;
}

/** 把整个编辑器内容清空回到初始 EMPTY_VALUE，并把光标放到开头 */
function clearEditor(editor) {
  // 先取消选区，避免 unselect 后 setNodes 报错
  Transforms.deselect(editor);
  // 删掉所有顶层节点；Editor 不允许 children 为空，因此先 insertNode 再删旧的
  const childCount = editor.children.length;
  Editor.withoutNormalizing(editor, () => {
    for (let i = childCount - 1; i >= 0; i--) {
      Transforms.removeNodes(editor, { at: [i] });
    }
    Transforms.insertNodes(editor, EMPTY_VALUE[0], { at: [0] });
  });
  // 把选区放在第一段开头
  Transforms.select(editor, Editor.start(editor, [0]));
}

/** 在当前光标处插入一个 ref-pill（光标缺失则附加到末尾） */
function insertRefPillAtSelection(editor, refData) {
  const refKey = String(refData?.key || '').trim();
  const mention = String(refData?.mention_text || '').trim() || `@${String(refData?.title || '').trim()}`;
  if (!refKey || !mention) return;

  // 如已存在同 refKey 的 pill，则不再插入（去重）
  for (const [node] of Node.descendants(editor)) {
    if (Element.isElement(node) && node.type === 'ref-pill' && String(node.refKey || '') === refKey) {
      return;
    }
  }

  const pillNode = {
    type: 'ref-pill',
    refKey,
    requestId: refData.requestId || "",
    refStatus: refData.refStatus || "ready",
    refLoading: Boolean(refData.refLoading),
    mention,
    title: String(refData?.title || ''),
    kind: String(refData?.kind || ''),
    isPointer: !(typeof refData?.content_md === 'string' && refData.content_md.length > 0),
    children: [{ text: '' }],
  };

  if (!editor.selection) {
    // 没有选区：把光标移到末尾再插入
    const end = Editor.end(editor, []);
    Transforms.select(editor, end);
  } else if (Range.isExpanded(editor.selection)) {
    Transforms.collapse(editor, { edge: 'end' });
  }

  Editor.withoutNormalizing(editor, () => {
    Transforms.insertNodes(editor, [pillNode, { text: ' ' }]);
    // 把光标移到 pill 后那个空格之后
    Transforms.move(editor);
  });
}

/** 在编辑器首段开头插入 skill-pill（已存在则替换）；如果首段开头有 "/xxx" 文本前缀则连带删掉 */
function insertSkillPillFromSlash(editor, slugOrTarget) {
  const target = normalizeSkillPillTarget(slugOrTarget);
  const cleanSlug = target?.slug || '';
  if (!cleanSlug) return;

  const pillAttrs = {
    slug: cleanSlug,
    source: target?.source || undefined,
    device_id: target?.device_id || undefined,
    device_name: target?.device_name || undefined,
    skill_md_relative: target?.skill_md_relative || undefined,
  };

  Editor.withoutNormalizing(editor, () => {
    // 1) 已有 skill-pill：替换目标
    let existingPath = null;
    for (const [node, path] of Node.children(editor, [0])) {
      if (Element.isElement(node) && node.type === 'skill-pill') {
        existingPath = path;
        break;
      }
    }
    if (existingPath) {
      Transforms.setNodes(editor, pillAttrs, { at: existingPath });
      return;
    }

    // 2) 删掉首段开头匹配 /xxx 的 text 前缀
    const leading = getLeadingPlainTextOfFirstParagraph(editor);
    const m = leading.match(/^\/[^\s]*/);
    if (m) {
      const removeLen = m[0].length;
      // 删除 [0, 0] 文本节点开头的 removeLen 字符
      Transforms.delete(editor, {
        at: {
          anchor: { path: [0, 0], offset: 0 },
          focus: { path: [0, 0], offset: removeLen },
        },
      });
    }

    // 3) 在首段第 0 位插入 skill-pill
    const pillNode = {
      type: 'skill-pill',
      ...pillAttrs,
      children: [{ text: '' }],
    };
    Transforms.insertNodes(editor, pillNode, { at: [0, 0] });
    // 把光标放在 skill-pill 之后第一个文本里（Slate 会自动补一个 text 节点在 inline 之间）
    const start = Editor.start(editor, [0]);
    // start 现在指向首段开头；移到 pill 之后
    Transforms.select(editor, start);
    Transforms.move(editor); // 跳过 pill
  });
}

function clearSkillPill(editor) {
  for (const [node, path] of Node.children(editor, [0])) {
    if (Element.isElement(node) && node.type === 'skill-pill') {
      Transforms.removeNodes(editor, { at: path });
      return;
    }
  }
}

function replaceFirstParagraphRange(editor, startOffset, endOffset, replacementText) {
  const first = editor.children?.[0];
  if (!Element.isElement(first)) return;
  const pillIdx = findLeadingDirectSubagentPillIndex(first);
  const targetIdx = pillIdx >= 0 ? pillIdx + 1 : 0;
  const targetNode = first.children?.[targetIdx];
  const leading = pillIdx >= 0
    ? (Text.isText(targetNode) ? (targetNode.text || '') : '')
    : getLeadingPlainTextOfFirstParagraph(editor);
  if (!Text.isText(targetNode)) return;
  const s = Math.max(0, Math.min(Number(startOffset) || 0, leading.length));
  const e = Math.max(s, Math.min(Number(endOffset) || 0, leading.length));
  const rep = typeof replacementText === 'string' ? replacementText : '';
  Editor.withoutNormalizing(editor, () => {
    if (e > s) {
      Transforms.delete(editor, {
        at: {
          anchor: { path: [0, targetIdx], offset: s },
          focus: { path: [0, targetIdx], offset: e },
        },
      });
    }
    if (rep) {
      Transforms.insertText(editor, rep, { at: { path: [0, targetIdx], offset: s } });
    }
    Transforms.select(editor, { path: [0, targetIdx], offset: s + rep.length });
  });
}

function selectAfterLeadingDirectSubagentPill(editor, desiredOffset = 0) {
  const first = editor.children?.[0];
  if (!Element.isElement(first)) return;
  const pillIdx = findLeadingDirectSubagentPillIndex(first);
  if (pillIdx < 0) return;
  const afterNode = first.children?.[pillIdx + 1];
  if (!Text.isText(afterNode)) return;
  const maxOff = (afterNode.text || '').length;
  const clamped = Math.max(0, Math.min(Number(desiredOffset) || 0, maxOff));
  try {
    Transforms.select(editor, { path: [0, pillIdx + 1], offset: clamped });
  } catch {
    /* ignore */
  }
}

function collapsePrefixToDirectSubagentPill(editor, prefixEndOffset, pillData, opts = {}) {
  if (!pillData || !pillData.command) return;
  const pillMode = normalizeDirectSubagentPillMode(pillData);
  const hasSession = pillMode === 'start' || pillMode === 'continue';
  const startTitle = pillMode === 'start' ? String(pillData.session_title || pillData.title || '').trim() : '';
  const pillProps = {
    type: 'direct-subagent-pill',
    command: String(pillData.command || ''),
    agent_type: String(pillData.agent_type || ''),
    device_id: String(pillData.device_id || ''),
    device_name: String(pillData.device_name || pillData.device_id || ''),
    device_display_label: String(pillData.device_display_label || pillData.device_name || pillData.device_id || ''),
    device_shared: Boolean(pillData.device_shared),
    device_token: String(pillData.device_token || pillData.device_id || ''),
    mode: pillMode,
    session_id: pillMode === 'continue' ? String(pillData.session_id || '') : '',
    session_title: pillMode === 'start' ? (startTitle || null) : (pillMode === 'continue' ? (pillData.session_title || null) : null),
    session_label: hasSession
      ? String(pillData.session_label || (pillMode === 'start' ? (startTitle ? `@new:${startTitle}` : '@new') : ''))
      : '',
    cwd: hasSession ? String(pillData.cwd || '') : '',
    background: Boolean(pillData.background),
  };
  const pillNode = {
    ...pillProps,
    children: [{ text: '' }],
  };

  let existingPillPath = null;
  let existingSkillPath = null;
  for (const [node, path] of Node.children(editor, [0])) {
    if (Element.isElement(node) && node.type === 'direct-subagent-pill') {
      existingPillPath = path;
      break;
    }
    if (Element.isElement(node) && node.type === 'skill-pill') {
      existingSkillPath = path;
      break;
    }
  }

  // In-place auto-resume recovery: preserves ALL existing `ref-pill` nodes and multiline structure!
  if (typeof opts?.prependToExistingPrompt === 'string') {
    const prepend = opts.prependToExistingPrompt;
    if (existingPillPath) {
      const afterIdx = existingPillPath[1] + 1;
      Editor.withoutNormalizing(editor, () => {
        Transforms.setNodes(editor, pillProps, { at: existingPillPath });
        if (prepend && Text.isText(editor.children?.[0]?.children?.[afterIdx])) {
          Transforms.insertText(editor, prepend, { at: { path: [0, afterIdx], offset: 0 } });
        }
      });
      selectAfterLeadingDirectSubagentPill(editor, opts?.caretOffsetAfterPill ?? 1);
      return;
    }
    if (!isEditorEmpty(editor)) {
      const leading = getLeadingPlainTextOfFirstParagraph(editor);
      const leadMatch = leading.match(/^\/(?:codex|cc|cursor|agy)(?:[ \t]+(?:--background|--bg))?[ \t]+/i);
      const removeLen = leadMatch ? leadMatch[0].length : 0;
      Editor.withoutNormalizing(editor, () => {
        if (existingSkillPath) {
          Transforms.removeNodes(editor, { at: existingSkillPath });
        }
        if (removeLen > 0) {
          Transforms.delete(editor, {
            at: {
              anchor: { path: [0, 0], offset: 0 },
              focus: { path: [0, 0], offset: removeLen },
            },
          });
        }
        if (prepend) {
          Transforms.insertText(editor, prepend, { at: { path: [0, 0], offset: 0 } });
        }
        Transforms.insertNodes(editor, pillNode, { at: [0, 0] });
      });
      selectAfterLeadingDirectSubagentPill(editor, opts?.caretOffsetAfterPill ?? 1);
      return;
    }
    const fb = typeof opts?.fallbackPromptText === 'string' ? opts.fallbackPromptText : prepend;
    const lines = fb.length === 0 ? [''] : fb.split('\n');
    const paras = lines.map((line, idx) =>
      idx === 0
        ? { type: 'paragraph', children: [{ text: '' }, pillNode, { text: line }] }
        : { type: 'paragraph', children: [{ text: line }] },
    );
    Transforms.deselect(editor);
    const childCount = editor.children.length;
    Editor.withoutNormalizing(editor, () => {
      for (let i = childCount - 1; i >= 0; i -= 1) {
        Transforms.removeNodes(editor, { at: [i] });
      }
      Transforms.insertNodes(editor, paras, { at: [0] });
    });
    selectAfterLeadingDirectSubagentPill(editor, opts?.caretOffsetAfterPill ?? 1);
    return;
  }

  if (typeof opts?.setPromptText === 'string') {
    const lines = opts.setPromptText.length === 0 ? [''] : opts.setPromptText.split('\n');
    const paras = lines.map((line, idx) =>
      idx === 0
        ? { type: 'paragraph', children: [{ text: '' }, pillNode, { text: line }] }
        : { type: 'paragraph', children: [{ text: line }] },
    );
    Transforms.deselect(editor);
    const childCount = editor.children.length;
    Editor.withoutNormalizing(editor, () => {
      for (let i = childCount - 1; i >= 0; i -= 1) {
        Transforms.removeNodes(editor, { at: [i] });
      }
      Transforms.insertNodes(editor, paras, { at: [0] });
    });
    selectAfterLeadingDirectSubagentPill(editor, opts?.caretOffsetAfterPill ?? 0);
    return;
  }

  if (existingPillPath && (opts?.updateExistingPill || opts?.replacePillOnly)) {
    const afterRange = opts?.replaceAfterRange || null;
    Editor.withoutNormalizing(editor, () => {
      Transforms.setNodes(editor, pillProps, { at: existingPillPath });
      const afterIdx = existingPillPath[1] + 1;
      if (afterRange) {
        const afterNode = editor.children?.[0]?.children?.[afterIdx];
        if (Text.isText(afterNode)) {
          const curText = afterNode.text || '';
          const s = Math.max(0, Math.min(Number(afterRange.start) || 0, curText.length));
          const e = Math.max(s, Math.min(Number(afterRange.end) || 0, curText.length));
          const rep = typeof afterRange.text === 'string' ? afterRange.text : '';
          if (e > s) {
            Transforms.delete(editor, {
              at: {
                anchor: { path: [0, afterIdx], offset: s },
                focus: { path: [0, afterIdx], offset: e },
              },
            });
          }
          if (rep) {
            Transforms.insertText(editor, rep, { at: { path: [0, afterIdx], offset: s } });
          }
          if (opts?.splitAfterReplacementToNextLine) {
            Transforms.splitNodes(editor, {
              at: { path: [0, afterIdx], offset: s + rep.length },
              always: true,
            });
            Transforms.setNodes(editor, { type: 'paragraph' }, { at: [1] });
          }
        }
      }
      if (opts?.mergeNextLine && editor.children.length > 1) {
        Transforms.mergeNodes(editor, { at: [1] });
      }
    });
    if (typeof opts?.caretOffsetAfterPill === 'number') {
      selectAfterLeadingDirectSubagentPill(editor, opts.caretOffsetAfterPill);
    } else if (afterRange) {
      const s = Math.max(0, Number(afterRange.start) || 0);
      const repLen = typeof afterRange.text === 'string' ? afterRange.text.length : 0;
      selectAfterLeadingDirectSubagentPill(editor, s + repLen);
    }
    return;
  }

  const prevCaret = getFirstParagraphCaretOffset(editor);
  const leading = getLeadingPlainTextOfFirstParagraph(editor);
  const removeLen = Math.max(0, Math.min(Number(prefixEndOffset) || 0, leading.length));

  Editor.withoutNormalizing(editor, () => {
    if (existingPillPath) {
      Transforms.removeNodes(editor, { at: existingPillPath });
    } else if (existingSkillPath) {
      Transforms.removeNodes(editor, { at: existingSkillPath });
    }
    if (removeLen > 0) {
      Transforms.delete(editor, {
        at: {
          anchor: { path: [0, 0], offset: 0 },
          focus: { path: [0, 0], offset: removeLen },
        },
      });
    }
    Transforms.insertNodes(editor, pillNode, { at: [0, 0] });
  });

  let desiredCaret = 0;
  if (typeof opts?.caretOffsetAfterPill === 'number') {
    desiredCaret = opts.caretOffsetAfterPill;
  } else if (opts?.preserveCaret && typeof prevCaret === 'number' && prevCaret >= removeLen) {
    desiredCaret = prevCaret - removeLen;
  }
  selectAfterLeadingDirectSubagentPill(editor, desiredCaret);
}

function unwrapDirectSubagentPillToText(editor, replacementText = '', opts = {}) {
  let pillPath = null;
  for (const [node, path] of Node.children(editor, [0])) {
    if (Element.isElement(node) && node.type === 'direct-subagent-pill') {
      pillPath = path;
      break;
    }
  }
  if (!pillPath) return;
  const rep = typeof replacementText === 'string' ? replacementText : '';
  Editor.withoutNormalizing(editor, () => {
    Transforms.removeNodes(editor, { at: pillPath });
    if (rep) {
      Transforms.insertText(editor, rep, { at: { path: [0, 0], offset: 0 } });
      Transforms.select(editor, { path: [0, 0], offset: rep.length });
    } else if (opts?.caretAtStart) {
      Transforms.select(editor, Editor.start(editor, [0]));
    } else if (opts?.keepPrompt) {
      Transforms.select(editor, Editor.end(editor, []));
    } else {
      Transforms.select(editor, Editor.start(editor, [0]));
    }
  });
}

function removeRefByKey(editor, key) {
  const target = String(key || '');
  if (!target) return;
  // 反向收集后删除，避免路径在删除过程中位移
  const matches = [];
  for (const [node, path] of Node.descendants(editor)) {
    if (Element.isElement(node) && node.type === 'ref-pill' && String(node.refKey || '') === target) {
      matches.push(path);
    }
  }
  for (let i = matches.length - 1; i >= 0; i--) {
    Transforms.removeNodes(editor, { at: matches[i] });
  }
}

/**
 * 用 text 替换听写锚点区间 [startRef, endRef]，并把 endRef 重新锚定到新文本末尾。
 * pending=true 时给文本打 asrPending 标记（renderLeaf 灰显）；定稿时落普通文本。
 * 锚点用 Editor.pointRef 表达，用户在区间外的并发编辑会被 Slate 自动位移吸收。
 */
function replaceDictationRange(editor, anchor, text, pending) {
  let start = anchor.startRef.current;
  const end = anchor.endRef.current;
  // 自愈：空 composer 起听写时，首帧插入后 Slate 规范化会删掉前导空文本节点，
  // 使 startRef 失效为 null（endRef 仍指向听写文字末尾，有效）。此时用 end 反推
  // 重建 startRef——听写文字独占该文本节点，其 offset 0 即听写起点——而不是静默
  // 丢弃后续所有 dictationUpdate。
  if (!start && end) {
    try {
      anchor.startRef.unref();
    } catch {
      /* 已释放 */
    }
    start = { path: end.path, offset: 0 };
    anchor.startRef = Editor.pointRef(editor, start, { affinity: 'backward' });
  }
  if (!start || !end) return;
  Editor.withoutNormalizing(editor, () => {
    const range = { anchor: start, focus: end };
    Transforms.select(editor, range);
    if (Range.isExpanded(range)) Transforms.delete(editor);
    if (text) {
      Transforms.insertNodes(editor, pending ? { text, asrPending: true } : { text });
    }
    anchor.endRef.unref();
    const sel = editor.selection;
    const newEnd = sel ? Range.end(sel) : anchor.startRef.current;
    anchor.endRef = Editor.pointRef(editor, newEnd, { affinity: 'forward' });
  });
}

function releaseDictationAnchor(anchorRef) {
  const a = anchorRef.current;
  if (!a) return;
  try {
    a.startRef.unref();
    a.endRef.unref();
  } catch {
    /* 已释放 */
  }
  anchorRef.current = null;
}

/** 深拷贝后替换整篇文档（用于从历史消息还原编辑态） */
function replaceEditorChildren(editor, paragraphNodes) {
  const frag =
    Array.isArray(paragraphNodes) && paragraphNodes.length > 0
      ? paragraphNodes.map((p) => JSON.parse(JSON.stringify(p)))
      : [{ type: 'paragraph', children: [{ text: '' }] }];
  Transforms.deselect(editor);
  Editor.withoutNormalizing(editor, () => {
    while (editor.children.length > 0) {
      Transforms.removeNodes(editor, { at: [0] });
    }
    for (let i = 0; i < frag.length; i += 1) {
      Transforms.insertNodes(editor, frag[i], { at: [i] });
    }
  });
  Transforms.select(editor, Editor.end(editor, []));
}

const MULTILINE_INNER_TO_LINE_RATIO = 1.48;

function hasMultipleParagraphs(children) {
  return Array.isArray(children) && children.length > 1;
}

function getEditableDomNode(editor, containerEl) {
  try {
    return ReactEditor.toDOMNode(editor, editor);
  } catch {
    return containerEl?.querySelector?.('[data-slate-editor="true"]') || null;
  }
}

/** 衡量 Editable 真实排版是否多行；容器不可见/未排版（宽或高为 0）时返回 null 避免误判。 */
function measureIsMultilineFromDom(containerEl, editableEl = null, observerEntry = null) {
  const targetEl = editableEl || containerEl;
  if (!targetEl || typeof getComputedStyle !== 'function') return null;

  let inlineSize = 0;
  let blockSize = 0;
  const entryMatchesTarget = Boolean(observerEntry && observerEntry.target === targetEl);

  if (entryMatchesTarget) {
    const rawBox = observerEntry.contentBoxSize;
    const box = rawBox ? (Array.isArray(rawBox) ? rawBox[0] : rawBox) : null;
    if (box && typeof box.inlineSize === 'number' && typeof box.blockSize === 'number') {
      inlineSize = box.inlineSize;
      blockSize = box.blockSize;
    } else if (observerEntry.contentRect) {
      inlineSize = observerEntry.contentRect.width;
      blockSize = observerEntry.contentRect.height;
    }
  } else if (typeof targetEl.getBoundingClientRect === 'function') {
    const rect = targetEl.getBoundingClientRect();
    inlineSize = rect.width;
    blockSize = rect.height;
  }

  if (!(inlineSize > 0) || !(blockSize > 0)) return null;

  const cs = getComputedStyle(targetEl);
  const lh = parseFloat(cs.lineHeight);
  const fs = parseFloat(cs.fontSize);
  const linePx = Number.isFinite(lh) && lh > 0 ? lh : (Number.isFinite(fs) && fs > 0 ? fs * 1.45 : 22);
  const pt = parseFloat(cs.paddingTop) || 0;
  const pb = parseFloat(cs.paddingBottom) || 0;
  const pl = parseFloat(cs.paddingLeft) || 0;
  const pr = parseFloat(cs.paddingRight) || 0;
  const contentInlineSize = entryMatchesTarget ? inlineSize : Math.max(0, inlineSize - pl - pr);
  const contentBlockSize = entryMatchesTarget ? blockSize : Math.max(0, blockSize - pt - pb);
  if (!(contentInlineSize > 0) || !(contentBlockSize > 0)) return null;

  const scrollInner = Math.max(0, (Number(targetEl.scrollHeight) || 0) - pt - pb);
  const inner = Math.max(contentBlockSize, scrollInner);
  return inner > linePx * MULTILINE_INNER_TO_LINE_RATIO;
}

function SlateMultilineSync({ pendingMeasureRef, onSyncMeasure }) {
  useSlate();
  useLayoutEffect(() => {
    if (!pendingMeasureRef.current) return;
    pendingMeasureRef.current = false;
    onSyncMeasure();
  });
  return null;
}

const DefaultElement = (props) => {
  const { attributes, children } = props;
  return (
    <p
      {...attributes}
      style={{
        margin: 0,
        padding: 0,
        whiteSpace: 'pre-wrap',
        wordBreak: 'break-word',
      }}
    >
      {children}
    </p>
  );
};

const SkillPillElement = (props) => {
  const { attributes, children, element } = props;
  const isLocal = element.source === 'local' && Boolean(String(element.device_id || '').trim());
  const deviceLabel = isLocal
    ? String(element.device_name || element.device_id || '').trim()
    : '';
  const titleText = isLocal
    ? `/${element.slug} @ ${deviceLabel} (${element.device_id})`
    : `/${element.slug}`;
  return (
    <span {...attributes}>
      <span
        contentEditable={false}
        className="composer-skill-token composer-skill-token--inline"
        data-slash-skill-source={element.source || undefined}
        data-slash-skill-device-id={isLocal ? element.device_id : undefined}
        title={titleText}
        style={{ userSelect: 'none' }}
      >
        <svg
          className="composer-skill-token__icon"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth="2"
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden="true"
        >
          <path d="M13 2 3 14h9l-1 8 10-12h-9l1-8z" />
        </svg>
        <span className="composer-skill-token__slug">/{element.slug}</span>
        {deviceLabel ? (
          <span className="composer-skill-token__device">· {deviceLabel}</span>
        ) : null}
      </span>
      {children}
    </span>
  );
};

const DirectSubagentPillElement = (props) => {
  const { attributes, children, element } = props;
  const pillMode = normalizeDirectSubagentPillMode(element);
  const hasDevice = Boolean(String(element.device_id || '').trim());
  const hasSession = pillMode === 'start' || pillMode === 'continue';
  const pillStage = hasDevice && hasSession ? 'ready' : hasDevice ? 'session' : 'command';
  const devLabel = hasDevice
    ? (element.device_display_label || element.device_name || element.device_id || '')
    : '';
  const sessLabel = hasSession
    ? (element.session_label ||
        (pillMode === 'start'
          ? (element.session_title ? `@new:${element.session_title}` : '@new')
          : `@${element.session_id || ''}`))
    : '';
  const titleParts = [
    element.command,
    devLabel ? `@${devLabel}` : '续接上一轮或输入 @ 指定设备',
    sessLabel,
    element.background ? '--background（后台异步）' : '前台执行',
    element.device_id ? `device_id: ${element.device_id}` : '',
    element.cwd ? `cwd: ${element.cwd}` : '',
  ].filter(Boolean);
  return (
    <span {...attributes}>
      <span
        contentEditable={false}
        className="composer-direct-token"
        data-direct-subagent-pill="true"
        data-direct-stage={pillStage}
        data-direct-complete={hasDevice && hasSession ? 'true' : 'false'}
        data-direct-command={element.command || ''}
        data-direct-device-id={element.device_id || ''}
        data-direct-mode={pillMode}
        data-direct-background={element.background ? 'true' : 'false'}
        title={titleParts.join(' · ')}
        style={{ userSelect: 'none' }}
      >
        <span className="composer-direct-token__cmd">{element.command}</span>
        {devLabel ? (
          <>
            <span className="composer-direct-token__sep" aria-hidden="true">·</span>
            <span className="composer-direct-token__device">@{devLabel}</span>
          </>
        ) : null}
        {sessLabel ? (
          <>
            <span className="composer-direct-token__sep" aria-hidden="true">·</span>
            <span className="composer-direct-token__session">{sessLabel}</span>
          </>
        ) : null}
        {element.background ? (
          <span className="composer-direct-token__bg">--background</span>
        ) : null}
      </span>
      {children}
    </span>
  );
};

const RefPillElement = ComposerRefPill;

function renderElement(props) {
  switch (props.element.type) {
    case 'skill-pill':
      return <SkillPillElement {...props} />;
    case 'direct-subagent-pill':
      return <DirectSubagentPillElement {...props} />;
    case 'ref-pill':
      return <RefPillElement {...props} />;
    default:
      return <DefaultElement {...props} />;
  }
}

function renderLeaf({ attributes, children, leaf }) {
  if (leaf.asrPending) {
    // 语音听写中尚未定稿的文本:灰显,定稿(commit)后转为普通文本
    return (
      <span {...attributes} style={{ opacity: 0.5 }}>
        {children}
      </span>
    );
  }
  return <span {...attributes}>{children}</span>;
}

/** 中文等 IME 组合输入中：勿把 Enter 当成发送 / 勿强插换行（候选栏回车选字依赖默认行为） */
function isEventDuringImeComposition(reactKeyboardEvent, imeComposingRef) {
  const ne = reactKeyboardEvent.nativeEvent;
  if (imeComposingRef?.current) return true;
  if (typeof ne.isComposing === 'boolean' && ne.isComposing) return true;
  if (ne.keyCode === 229) return true;
  if (reactKeyboardEvent.key === 'Process') return true;
  return false;
}

const MiniSlateComposer = forwardRef(function MiniSlateComposer(
  {
    disabled = false,
    placeholder = '',
    onChange,
    onMultilineChange,
    onSend,
    onKeyDown: onKeyDownProp,
    /**
     * 粘贴拦截器：拿到剪贴板纯文本前置过滤。返回真值（含 Promise）则视为已吃掉这条 paste，
     * MiniSlateComposer 调 preventDefault 让 Slate 跳过；返回假值则放行 Slate 处理。
     * 当前用法：FlowDoc URL → 转 ref-pill；不命中则正常贴文本。
     */
    onPasteText,
    onDropTabRef,
  },
  ref,
) {
  const editor = useMemo(() => withInlinesAndVoids(withReact(withHistory(createEditor()))), []);
  const editableContainerRef = useRef(null);
  const imeComposingRef = useRef(false);
  /** 听写会话锚点:{ startRef, endRef }(Editor.pointRef,随编辑自动位移);null = 无会话 */
  const dictationAnchorRef = useRef(null);
  const composerDropIdRef = useRef(`web-composer-drop-${composerDropInstanceSeq++}`);
  const dropPointRef = useRef(null);
  const [dropCaretRect, setDropCaretRect] = useState(null);

  const clearDropCaret = useCallback(() => {
    dropPointRef.current = null;
    setDropCaretRect(null);
  }, []);

  useEffect(() => {
    const id = composerDropIdRef.current;
    return () => {
      tabDragSession.deactivateComposer(id);
    };
  }, []);

  const canAcceptTabDrop = !disabled && typeof onDropTabRef === 'function';

  const resolveDropHost = useCallback((el) => {
    const base = el || editableContainerRef.current;
    return base?.closest?.('.composer-pill') || base || null;
  }, []);

  const handleTabDragOver = useCallback(
    (e, containerEl = null) => {
      if (!canAcceptTabDrop || !tabDragSession.canDropIntoComposer()) return false;
      e.preventDefault();
      e.stopPropagation();
      if (e.dataTransfer) {
        try {
          e.dataTransfer.dropEffect = 'copy';
        } catch {
          /* ignore */
        }
      }
      const fieldEl = editableContainerRef.current;
      let editableEl = null;
      try {
        editableEl = ReactEditor.toDOMNode(editor, editor);
      } catch {
        editableEl = fieldEl;
      }
      if (!editableEl || !fieldEl) return true;
      const point = resolveComposerDropPoint(editor, ReactEditor, editableEl, e.clientX, e.clientY);
      if (!point) return true;
      dropPointRef.current = point;
      const rect = measureComposerDropCaret(editor, ReactEditor, editableEl, fieldEl, point);
      tabDragSession.activateComposer(composerDropIdRef.current, {
        containerEl: resolveDropHost(containerEl || fieldEl),
        onForceClear: clearDropCaret,
      });
      setDropCaretRect((prev) =>
        prev && rect && prev.left === rect.left && prev.top === rect.top && prev.height === rect.height
          ? prev
          : rect,
      );
      return true;
    },
    [canAcceptTabDrop, editor, clearDropCaret, resolveDropHost],
  );

  const handleTabDragLeave = useCallback(
    (e, containerEl = null) => {
      const host = resolveDropHost(containerEl || e?.currentTarget);
      const rt = e?.relatedTarget;
      if (rt && host && typeof host.contains === 'function' && host.contains(rt)) return;
      tabDragSession.deactivateComposer(composerDropIdRef.current);
    },
    [resolveDropHost],
  );

  const isKnownTabDragEvent = useCallback((e) => {
    const types = e?.dataTransfer?.types;
    if (!types) return false;
    const list = Array.from(types);
    return Object.values(TAB_DRAG_MIMES).some((m) => list.includes(m));
  }, []);

  const handleTabDrop = useCallback(
    (e) => {
      if (!canAcceptTabDrop || !tabDragSession.canDropIntoComposer()) {
        if (isKnownTabDragEvent(e)) {
          e.preventDefault();
          return true;
        }
        return false;
      }
      e.preventDefault();
      e.stopPropagation();
      let editableEl = null;
      try {
        editableEl = ReactEditor.toDOMNode(editor, editor);
      } catch {
        editableEl = editableContainerRef.current;
      }
      const point =
        dropPointRef.current ||
        (editableEl ? resolveComposerDropPoint(editor, ReactEditor, editableEl, e.clientX, e.clientY) : null);
      const refDescriptor = tabDragSession.consumeForComposer(composerDropIdRef.current);
      clearDropCaret();
      if (!refDescriptor) return true;
      if (point) {
        try {
          Transforms.select(editor, point);
        } catch {
          /* ignore */
        }
      }
      onDropTabRef(refDescriptor);
      return true;
    },
    [canAcceptTabDrop, editor, clearDropCaret, onDropTabRef, isKnownTabDragEvent],
  );
  // Slate 0.115：Slate 组件的 value 仅作为 initial value；后续状态由 editor 内部维护。
  const [initialValue] = useState(() => EMPTY_VALUE);

  /** 同步上报 onChange 快照，避免每次 keystroke 都让 parent re-derive */
  const isMultilineRef = useRef(null);
  const lastReportedMultilineRef = useRef(false);
  const pendingLayoutMeasureRef = useRef(false);
  const onMultilineChangeRef = useRef(onMultilineChange);
  onMultilineChangeRef.current = onMultilineChange;

  const changeRef = useRef(() => {});
  const syncMultilineRef = useRef(() => null);
  const [refNotice, setRefNotice] = useState('');
  const refLifecycle = useMemo(() => createComposerRefLifecycle(editor, {
    insert: (ref) => {
      pendingLayoutMeasureRef.current = true;
      insertRefPillAtSelection(editor, ref);
    },
    changed: () => {
      pendingLayoutMeasureRef.current = true;
      changeRef.current();
    },
    notify: setRefNotice,
  }), [editor]);
  useEffect(() => () => refLifecycle.cancelAll(), [refLifecycle]);
  useEffect(() => {
    if (!refNotice) return undefined;
    const timer = setTimeout(() => setRefNotice(''), 4000);
    return () => clearTimeout(timer);
  }, [refNotice]);

  const emitLayoutMultiline = useCallback(
    (nextIsMultiline) => {
      const normalized = Boolean(nextIsMultiline);
      if (lastReportedMultilineRef.current === normalized) return;
      lastReportedMultilineRef.current = normalized;
      if (typeof onMultilineChangeRef.current === 'function') {
        onMultilineChangeRef.current(normalized);
        return;
      }
      if (typeof onChange !== 'function') return;
      const empty = isEditorEmpty(editor);
      const text = extractTextFromValue(editor.children);
      const skillSlug = extractSkillSlug(editor);
      const directSubagentPill = extractDirectSubagentPill(editor);
      const directSubagentPrompt = directSubagentPill ? extractDirectSubagentPrompt(editor) : '';
      const firstParagraphCaretOffset = getFirstParagraphCaretOffset(editor);
      const refKeys = extractRefKeys(editor);
      onChange({
        text,
        skillSlug,
        directSubagentPill,
        directSubagentPrompt,
        firstParagraphCaretOffset,
        refKeys,
        pendingRefCount: pendingRefCount(editor),
        isMultiline: empty ? false : normalized,
        isEmpty: empty,
      });
    },
    [editor, onChange],
  );

  const syncMultilineFromDom = useCallback(
    (observerEntry = null) => {
      const empty = isEditorEmpty(editor);
      if (empty) {
        isMultilineRef.current = false;
        emitLayoutMultiline(false);
        return false;
      }
      if (hasMultipleParagraphs(editor.children)) {
        isMultilineRef.current = true;
        emitLayoutMultiline(true);
        return true;
      }
      const containerEl = editableContainerRef.current;
      const editableEl = getEditableDomNode(editor, containerEl);
      const measured = measureIsMultilineFromDom(containerEl, editableEl, observerEntry);
      if (measured === null) return null;
      isMultilineRef.current = measured;
      emitLayoutMultiline(measured);
      return measured;
    },
    [editor, emitLayoutMultiline],
  );
  syncMultilineRef.current = syncMultilineFromDom;

  useEffect(() => {
    const containerEl = editableContainerRef.current;
    if (!containerEl || typeof ResizeObserver === 'undefined') return undefined;
    const editableEl = getEditableDomNode(editor, containerEl);
    const ro = new ResizeObserver((entries) => {
      if (!entries || entries.length === 0) return;
      const currentEditable = getEditableDomNode(editor, containerEl);
      const preferredEntry =
        (currentEditable && entries.find((entry) => entry.target === currentEditable)) ||
        entries[entries.length - 1];
      syncMultilineRef.current(preferredEntry);
    });
    ro.observe(containerEl);
    if (editableEl && editableEl !== containerEl) {
      ro.observe(editableEl);
    }
    return () => ro.disconnect();
  }, [editor]);

  useEffect(() => {
    const fontSet = typeof document !== 'undefined' ? document.fonts : null;
    if (!fontSet) return undefined;
    let cancelled = false;
    const handleFontsSettled = () => {
      if (cancelled) return;
      syncMultilineRef.current(null);
    };
    if (typeof fontSet.addEventListener === 'function') {
      fontSet.addEventListener('loadingdone', handleFontsSettled);
    }
    if (fontSet.ready && typeof fontSet.ready.then === 'function') {
      fontSet.ready.then(handleFontsSettled).catch(() => {});
    }
    return () => {
      cancelled = true;
      if (typeof fontSet.removeEventListener === 'function') {
        fontSet.removeEventListener('loadingdone', handleFontsSettled);
      }
    };
  }, []);

  const reportChange = useCallback(() => {
    refLifecycle.reconcile();
    const empty = isEditorEmpty(editor);
    if (empty) isMultilineRef.current = false;
    if (typeof onChange !== 'function') return;
    const text = extractTextFromValue(editor.children);
    const skillTarget = extractSkillTarget(editor);
    const skillSlug = skillTarget?.slug || null;
    const directSubagentPill = extractDirectSubagentPill(editor);
    const directSubagentPrompt = directSubagentPill ? extractDirectSubagentPrompt(editor) : '';
    const firstParagraphCaretOffset = getFirstParagraphCaretOffset(editor);
    const refKeys = extractRefKeys(editor);
    let isMultiline;
    if (empty) {
      isMultiline = false;
    } else if (hasMultipleParagraphs(editor.children)) {
      isMultiline = true;
      isMultilineRef.current = true;
    } else if (isMultilineRef.current !== null) {
      isMultiline = isMultilineRef.current;
    } else if (pendingLayoutMeasureRef.current) {
      isMultiline = false;
    } else {
      const containerEl = editableContainerRef.current;
      const measured = measureIsMultilineFromDom(containerEl, getEditableDomNode(editor, containerEl));
      if (measured !== null) isMultilineRef.current = measured;
      isMultiline = Boolean(measured);
    }
    lastReportedMultilineRef.current = isMultiline;
    onChange({
      text,
      skillSlug,
      skillTarget,
      directSubagentPill,
      directSubagentPrompt,
      firstParagraphCaretOffset,
      refKeys,
      pendingRefCount: pendingRefCount(editor),
      isMultiline,
      isEmpty: empty,
    });
  }, [editor, onChange, refLifecycle]);
  changeRef.current = reportChange;

  // 初始化时同步一次（empty + 0 行）
  useEffect(() => {
    reportChange();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useImperativeHandle(
    ref,
    () => ({
      focus: () => {
        try {
          ReactEditor.focus(editor);
        } catch {
          /* 编辑器未挂载时无副作用 */
        }
      },
      isEmpty: () => isEditorEmpty(editor),
      getText: () => extractTextFromValue(editor.children),
      getSkillSlug: () => extractSkillSlug(editor),
      getSkillTarget: () => extractSkillTarget(editor),
      getDirectSubagentPill: () => extractDirectSubagentPill(editor),
      getDirectSubagentPrompt: () => extractDirectSubagentPrompt(editor),
      getRefKeys: () => extractRefKeys(editor),
      hasPendingRefs: () => pendingRefCount(editor) > 0,
      beginRefPill: refLifecycle.begin,
      cancelPendingRefs: () => { refLifecycle.cancelAll(); reportChange(); },
      clear: () => {
        refLifecycle.cancelAll();
        pendingLayoutMeasureRef.current = false;
        isMultilineRef.current = false;
        clearEditor(editor);
        // clear() 不会触发 Slate 的 onChange；我们手动同步快照
        reportChange();
      },
      syncMultilineLayout: () => syncMultilineFromDom(null),
      insertRefPill: (refData) => {
        pendingLayoutMeasureRef.current = true;
        refLifecycle.begin(refData)?.resolve(refData);
      },
      removeRefByKey: (key) => {
        pendingLayoutMeasureRef.current = true;
        removeRefByKey(editor, key);
        reportChange();
      },
      insertSkillPillFromSlash: (slug) => {
        pendingLayoutMeasureRef.current = true;
        insertSkillPillFromSlash(editor, slug);
        reportChange();
      },
      clearSkillPill: () => {
        pendingLayoutMeasureRef.current = true;
        clearSkillPill(editor);
        reportChange();
      },
      replaceFirstParagraphRange: (startOffset, endOffset, replacementText) => {
        pendingLayoutMeasureRef.current = true;
        replaceFirstParagraphRange(editor, startOffset, endOffset, replacementText);
        reportChange();
      },
      collapsePrefixToDirectSubagentPill: (prefixEndOffset, pillData, opts) => {
        if (opts?.skipIfComposing && imeComposingRef.current) return;
        pendingLayoutMeasureRef.current = true;
        collapsePrefixToDirectSubagentPill(editor, prefixEndOffset, pillData, opts);
        reportChange();
      },
      unwrapDirectSubagentPillToText: (replacementText, opts) => {
        pendingLayoutMeasureRef.current = true;
        unwrapDirectSubagentPillToText(editor, replacementText, opts);
        reportChange();
      },
      setTextWithFirstParagraphCaret: (text, caretOffset) => {
        const str = typeof text === 'string' ? text : '';
        const lines = str.length === 0 ? [''] : str.split('\n');
        const paras = lines.map((line) => ({
          type: 'paragraph',
          children: [{ text: line }],
        }));
        isMultilineRef.current = null;
        pendingLayoutMeasureRef.current = true;
        replaceEditorChildren(editor, paras);
        const maxOff = (lines[0] || '').length;
        const clamped = Math.max(0, Math.min(Number(caretOffset) || 0, maxOff));
        try {
          Transforms.select(editor, { path: [0, 0], offset: clamped });
        } catch {
          /* ignore */
        }
        reportChange();
      },
      /** 开始一段语音听写:在当前光标处建立锚点(选区展开时先收拢到末端) */
      dictationBegin: () => {
        try {
          ReactEditor.focus(editor);
        } catch {
          /* ignore */
        }
        if (!editor.selection) {
          Transforms.select(editor, Editor.end(editor, []));
        } else if (Range.isExpanded(editor.selection)) {
          Transforms.collapse(editor, { edge: 'end' });
        }
        releaseDictationAnchor(dictationAnchorRef);
        const pt = Range.start(editor.selection);
        dictationAnchorRef.current = {
          startRef: Editor.pointRef(editor, pt, { affinity: 'backward' }),
          endRef: Editor.pointRef(editor, pt, { affinity: 'forward' }),
        };
      },
      /** 听写增量:用最新全量文本替换锚点区间(灰显待定态) */
      dictationUpdate: (text) => {
        if (!dictationAnchorRef.current) return;
        pendingLayoutMeasureRef.current = true;
        replaceDictationRange(editor, dictationAnchorRef.current, String(text || ''), true);
      },
      /** 听写定稿:落普通文本并释放锚点 */
      dictationCommit: (text) => {
        if (!dictationAnchorRef.current) return;
        pendingLayoutMeasureRef.current = true;
        replaceDictationRange(editor, dictationAnchorRef.current, String(text || ''), false);
        releaseDictationAnchor(dictationAnchorRef);
        reportChange();
      },
      /** 听写取消:清掉待定文本并释放锚点 */
      dictationCancel: () => {
        if (!dictationAnchorRef.current) return;
        pendingLayoutMeasureRef.current = true;
        replaceDictationRange(editor, dictationAnchorRef.current, '', false);
        releaseDictationAnchor(dictationAnchorRef);
        reportChange();
      },
      hydrateWithUserMessageContent: (content, flopsRefs, options) => {
        try {
          ReactEditor.focus(editor);
        } catch {
          /* ignore */
        }
        const doc = buildSlateDocumentFromUserMessageContent(content, flopsRefs, options);
        isMultilineRef.current = null;
        pendingLayoutMeasureRef.current = true;
        replaceEditorChildren(editor, doc);
        reportChange();
      },
      handleTabDragOver,
      handleTabDragLeave,
      handleTabDrop,
    }),
    [editor, reportChange, syncMultilineFromDom, refLifecycle, handleTabDragOver, handleTabDragLeave, handleTabDrop],
  );

  const onSlateChange = useCallback(() => {
    reportChange();
  }, [reportChange]);

  const handlePaste = useCallback(
    (e) => {
      if (typeof onPasteText !== 'function') return;
      // 只看纯文本：剪贴板里若有图片/文件，交给 Chat 页 chat-main onPaste 处理附件流程；
      // 同时也避免把图文混合的 HTML paste 误吞为 URL。
      const cd = e.clipboardData;
      if (!cd) return;
      const files = cd.files;
      if (files && files.length > 0) return;
      const text = cd.getData?.('text/plain') || '';
      if (!text) return;
      pendingLayoutMeasureRef.current = true;
      const consumed = onPasteText(text, e);
      if (consumed) e.preventDefault();
    },
    [onPasteText],
  );

  const handleKeyDown = useCallback(
    (e) => {
      if (isEventDuringImeComposition(e, imeComposingRef)) return;
      if (typeof onKeyDownProp === 'function') {
        onKeyDownProp(e);
        if (e.defaultPrevented) return;
      }

      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        if (typeof onSend === 'function') onSend();
        return;
      }
      if (e.key === 'Enter' && e.shiftKey) {
        e.preventDefault();
        // 在当前位置插入一个新段落（块）；与 textarea 的 Shift+Enter 加换行等价
        clampSelectionAfterLeadingDirectPill(editor);
        Transforms.splitNodes(editor, { always: true });
        Transforms.setNodes(editor, { type: 'paragraph' });
        return;
      }
    },
    [editor, onKeyDownProp, onSend],
  );

  return (
    <Slate editor={editor} initialValue={initialValue} onChange={onSlateChange}>
      {refNotice ? <div className="composer-ref-notice" role="status">{refNotice}</div> : null}
      <div
        ref={editableContainerRef}
        className="composer-field composer-field--slate"
        onDragOver={(e) => handleTabDragOver(e, editableContainerRef.current)}
        onDragLeave={(e) => handleTabDragLeave(e, editableContainerRef.current)}
        onDrop={handleTabDrop}
      >
        <Editable
          readOnly={disabled}
          placeholder={placeholder}
          renderElement={renderElement}
          renderLeaf={renderLeaf}
          onCompositionStart={() => {
            imeComposingRef.current = true;
          }}
          onCompositionEnd={() => {
            imeComposingRef.current = false;
            changeRef.current();
            queueMicrotask(() => {
              if (!imeComposingRef.current) changeRef.current();
            });
          }}
          onKeyDown={handleKeyDown}
          onPaste={handlePaste}
          onDragOver={(e) => handleTabDragOver(e, editableContainerRef.current)}
          onDrop={handleTabDrop}
          spellCheck={false}
          // 不要加 autoCorrect="off"：较新 Chrome 的 autocorrect 处理会与中文 IME 冲突，
          // 吞掉中文标点这类"一次成字"单发组合的首次按键（表现为标点要打两次）。详见排查结论。
          // 禁掉浏览器原生的拖拽 placeholder，避免 Slate 报警
          suppressContentEditableWarning
          style={{ outline: 'none', minHeight: 24, lineHeight: '22px' }}
        />
        <SlateMultilineSync
          pendingMeasureRef={pendingLayoutMeasureRef}
          onSyncMeasure={syncMultilineFromDom}
        />
        {dropCaretRect ? (
          <span
            className="composer-drop-caret"
            data-composer-drop-caret="true"
            style={{
              left: dropCaretRect.left,
              top: dropCaretRect.top,
              height: dropCaretRect.height,
            }}
            aria-hidden="true"
          />
        ) : null}
      </div>
    </Slate>
  );
});

export default MiniSlateComposer;

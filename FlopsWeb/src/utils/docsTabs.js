import { createElement as h, useCallback, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import { normalizeDocsContainers } from './remarkDocsCallouts.js';

/**
 * Split documentation Markdown into plain-markdown segments and `:::: tabs` blocks.
 *
 * Syntax:
 *   :::: tabs [Accessible label]
 *   ::: tab Tab Title
 *   Markdown content (code fences, tables, lists, callouts supported)
 *   :::
 *   ::::
 *
 * Literal containers inside fenced code blocks (``` or ~~~) are never parsed.
 * Unclosed or empty tab blocks fall back to plain markdown so authoring typos
 * never swallow the rest of a page.
 */
export function splitDocsTabs(markdown) {
  const source = String(markdown || '').replace(/^\uFEFF/, '').replace(/\r\n?/g, '\n');
  if (!source.includes('::::')) {
    return [{ type: 'markdown', content: source }];
  }

  const lines = source.split('\n');
  const segments = [];
  let plainLines = [];
  let fence = null;

  const flushPlain = () => {
    if (!plainLines.length) return;
    const text = plainLines.join('\n');
    if (text.trim() || segments.length === 0) {
      segments.push({ type: 'markdown', content: text });
    }
    plainLines = [];
  };

  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i];
    const fenceMatch = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(line);
    if (fence) {
      if (
        fenceMatch &&
        fenceMatch[1][0] === fence[0] &&
        fenceMatch[1].length >= fence.length &&
        !fenceMatch[2].trim()
      ) {
        fence = null;
      }
      plainLines.push(line);
      continue;
    }
    if (fenceMatch) {
      fence = fenceMatch[1];
      plainLines.push(line);
      continue;
    }

    const tabsOpen = /^::::\s*tabs(?:\s+(.*))?$/.exec(line);
    if (!tabsOpen) {
      plainLines.push(line);
      continue;
    }

    // Parse forward until matching closing `::::` outside code fences.
    const label = (tabsOpen[1] || '').trim() || '选项';
    const items = [];
    let currentTab = null;
    let innerFence = null;
    let innerCallout = false;
    let closedAt = -1;

    for (let j = i + 1; j < lines.length; j += 1) {
      const inner = lines[j];
      const innerFenceMatch = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(inner);
      if (innerFence) {
        if (
          innerFenceMatch &&
          innerFenceMatch[1][0] === innerFence[0] &&
          innerFenceMatch[1].length >= innerFence.length &&
          !innerFenceMatch[2].trim()
        ) {
          innerFence = null;
        }
        if (currentTab) currentTab.lines.push(inner);
        continue;
      }
      if (innerFenceMatch) {
        innerFence = innerFenceMatch[1];
        if (currentTab) currentTab.lines.push(inner);
        continue;
      }

      if (!currentTab && /^::::\s*$/.test(inner)) {
        closedAt = j;
        break;
      }

      if (!currentTab) {
        const tabOpen = /^:::\s*tab\s+(.+)$/.exec(inner);
        if (tabOpen && tabOpen[1].trim()) {
          currentTab = { title: tabOpen[1].trim(), lines: [] };
        }
        continue;
      }

      // Inside a tab item: allow nested `::: tip/warning/...` callouts without closing the tab.
      if (!innerCallout && /^:::\s*([A-Za-z]+)(?:\s+.*)?$/.test(inner)) {
        innerCallout = true;
        currentTab.lines.push(inner);
        continue;
      }
      if (innerCallout && /^:::\s*$/.test(inner)) {
        innerCallout = false;
        currentTab.lines.push(inner);
        continue;
      }
      if (!innerCallout && /^:::\s*$/.test(inner)) {
        items.push({ title: currentTab.title, content: currentTab.lines.join('\n').trim() });
        currentTab = null;
        continue;
      }
      if (!innerCallout && /^::::\s*$/.test(inner)) {
        items.push({ title: currentTab.title, content: currentTab.lines.join('\n').trim() });
        currentTab = null;
        closedAt = j;
        break;
      }
      currentTab.lines.push(inner);
    }

    if (closedAt !== -1 && items.length > 0) {
      flushPlain();
      segments.push({ type: 'tabs', label, items });
      i = closedAt;
    } else {
      plainLines.push(line);
    }
  }

  flushPlain();
  return segments.length ? segments : [{ type: 'markdown', content: '' }];
}

export function nextTabIndex(current, key, count) {
  if (!count) return 0;
  if (key === 'ArrowRight') return (current + 1) % count;
  if (key === 'ArrowLeft') return (current - 1 + count) % count;
  if (key === 'Home') return 0;
  if (key === 'End') return count - 1;
  return null;
}

export function DocsTabs({
  groupId,
  label,
  items,
  remarkPlugins,
  rehypePlugins,
  components,
}) {
  const [activeIndex, setActiveIndex] = useState(0);
  const safeIndex = activeIndex < items.length ? activeIndex : 0;

  const onKeyDown = useCallback((event, index) => {
    const next = nextTabIndex(index, event.key, items.length);
    if (next === null) return;
    event.preventDefault();
    setActiveIndex(next);
    const list = event.currentTarget?.closest?.('[role="tablist"]');
    list?.querySelectorAll?.('[role="tab"]')?.[next]?.focus?.();
  }, [items.length]);

  return h(
    'div',
    { className: 'docs-tabs', 'data-docs-tabs': groupId },
    h(
      'div',
      {
        className: 'docs-tabs-list',
        role: 'tablist',
        'aria-label': label || '选项',
      },
      items.map((item, idx) => {
        const selected = idx === safeIndex;
        const tabId = `docs-tabs-${groupId}-tab-${idx}`;
        const panelId = `docs-tabs-${groupId}-panel-${idx}`;
        return h(
          'button',
          {
            key: tabId,
            type: 'button',
            role: 'tab',
            id: tabId,
            className: `docs-tabs-tab${selected ? ' is-active' : ''}`,
            'aria-selected': selected,
            'aria-controls': panelId,
            tabIndex: selected ? 0 : -1,
            onClick: () => setActiveIndex(idx),
            onKeyDown: (event) => onKeyDown(event, idx),
          },
          item.title,
        );
      }),
    ),
    items.map((item, idx) => {
      const selected = idx === safeIndex;
      const tabId = `docs-tabs-${groupId}-tab-${idx}`;
      const panelId = `docs-tabs-${groupId}-panel-${idx}`;
      return h(
        'div',
        {
          key: panelId,
          role: 'tabpanel',
          id: panelId,
          className: 'docs-tabs-panel',
          'aria-labelledby': tabId,
          tabIndex: 0,
          hidden: !selected,
        },
        h(
          ReactMarkdown,
          {
            skipHtml: true,
            remarkPlugins,
            rehypePlugins,
            components,
          },
          normalizeDocsContainers(item.content),
        ),
      );
    }),
  );
}

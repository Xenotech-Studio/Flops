const KINDS = { tip: 'tip', note: 'note', info: 'note', warning: 'warning', danger: 'danger', important: 'important', details: 'note' };
const TITLES = { tip: '提示', note: '说明', warning: '注意', danger: '警告', important: '重要' };

// 将文档的 ::: 容器转换为引用块；代码围栏里的示例与 :::: tabs 区块保持原样。
export function normalizeDocsContainers(markdown) {
  let fence = null;
  let inCallout = false;
  let inTabs = false;
  let inTabItem = false;
  const quote = (line) => inCallout ? (line ? `> ${line}` : '>') : line;

  return markdown.split('\n').map((line) => {
    const marker = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(line);
    if (fence) {
      if (marker && marker[1][0] === fence[0] && marker[1].length >= fence.length && !marker[2].trim()) {
        fence = null;
      }
      return quote(line);
    }
    if (marker) {
      fence = marker[1];
      return quote(line);
    }

    if (!inCallout && !inTabs && /^::::\s*tabs(?:\s+.*)?$/.test(line)) {
      inTabs = true;
      return line;
    }
    if (!inCallout && inTabs && /^::::\s*$/.test(line)) {
      inTabs = false;
      inTabItem = false;
      return line;
    }
    if (!inCallout && inTabs && !inTabItem && /^:::\s*tab\s+.+$/.test(line)) {
      inTabItem = true;
      return line;
    }
    if (!inCallout && inTabs && inTabItem && /^:::\s*$/.test(line)) {
      inTabItem = false;
      return line;
    }

    const open = /^:::\s*([A-Za-z]+)\s*(.*)$/.exec(line);
    if (!inCallout && open) {
      const kind = KINDS[open[1].toLowerCase()] || 'note';
      const title = open[2].trim() || TITLES[kind];
      inCallout = true;
      return `> [!${kind.toUpperCase()}] ${title}\n>`;
    }
    if (inCallout && /^:::\s*$/.test(line)) {
      inCallout = false;
      return '';
    }
    return quote(line);
  }).join('\n');
}

function textOf(node) {
  if (node.type === 'text' || node.type === 'inlineCode') return node.value;
  return (node.children || []).map(textOf).join('');
}

export default function remarkDocsCallouts() {
  return function transform(tree) {
    function visit(node) {
      if (node.type === 'blockquote' && node.children?.[0]?.type === 'paragraph') {
        const marker = /^\[!([A-Za-z]+)\]\s*(.*)$/.exec(textOf(node.children[0]).trim());
        if (marker) {
          const kind = KINDS[marker[1].toLowerCase()] || 'note';
          const title = marker[2].trim() || TITLES[kind];
          node.data = {
            hName: 'aside',
            hProperties: { className: `docs-callout docs-callout--${kind}`, 'aria-label': title },
          };
          node.children[0] = {
            type: 'paragraph',
            data: { hProperties: { className: 'docs-callout-title' } },
            children: [{ type: 'text', value: title }],
          };
        }
      }
      node.children?.forEach(visit);
    }
    visit(tree);
  };
}

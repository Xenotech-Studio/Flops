import { useLayoutEffect, useRef, useState } from 'react';
import { fitComposerTextarea } from './fitComposerTextarea.js';

/**
 * 输入框多行布局：一旦出现过多行（折行或换行），在内容非空前保持 stacked；
 * 仅当 trim 后为空时回到单行，避免删回一行时布局来回跳。
 * （与 FlopsDesktop `useComposerStackedLayout` 一致）
 */
export function useComposerStackedLayout(messageInput, textareaRef) {
  const [composerStacked, setComposerStacked] = useState(false);
  const stickyMultilineRef = useRef(false);

  useLayoutEffect(() => {
    const ta = textareaRef.current;
    if (!ta) return;

    const trimmedEmpty = !messageInput.trim();
    if (trimmedEmpty) {
      stickyMultilineRef.current = false;
    }

    const r = fitComposerTextarea(ta, {
      layoutStacked: trimmedEmpty ? false : composerStacked,
    });
    if (!r) return;

    if (!trimmedEmpty && r.isMultiline) {
      stickyMultilineRef.current = true;
    }

    const nextStacked = !trimmedEmpty && stickyMultilineRef.current;

    fitComposerTextarea(ta, { layoutStacked: nextStacked });

    setComposerStacked((prev) => (prev !== nextStacked ? nextStacked : prev));
  }, [messageInput, composerStacked]);

  return composerStacked;
}

import React from 'react';
import { createRoot } from 'react-dom/client';
import PlyPreview from './PlyPreview.jsx';
import './preview.css';

const root = createRoot(document.getElementById('root'));

root.render(<p role="status">正在等待附件…</p>);
let selection = 0;
window.addEventListener('message', event => {
  if (event.source !== window.parent || (window.parent === window && event.origin !== location.origin) ||
      event.data?.type !== 'flops-ply-model' || typeof event.data.url !== 'string') return;
  try {
    const url = new URL(event.data.url);
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) {
      throw new Error('Unsupported URL');
    }
    root.render(<PlyPreview key={++selection} url={url.href} />);
  } catch {
    root.render(<p role="alert">附件地址无效，无法预览。</p>);
  }
});

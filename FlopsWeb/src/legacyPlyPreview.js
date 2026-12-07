import { KIRI_VIEWER_URL, kiriPreviewUrl } from './flowdoc-editor-core/plyAttachment.js';

const viewerOrigin = new URL(KIRI_VIEWER_URL).origin;

function openAttachment(event) {
  if (event.source !== window.parent || (window.parent === window && event.origin !== location.origin) ||
      event.data?.type !== 'flops-ply-model' || typeof event.data.url !== 'string') return;

  let url;
  try {
    const source = new URL(event.data.url);
    if (!['http:', 'https:'].includes(source.protocol) || source.username || source.password) throw new Error();
    url = source.href;
  } catch {
    const error = document.createElement('p');
    error.setAttribute('role', 'alert');
    error.textContent = '附件地址无效，无法预览。';
    document.body.replaceChildren(error);
    return;
  }

  const viewer = document.createElement('iframe');
  const src = kiriPreviewUrl(url, true);
  viewer.title = 'KIRI 附件预览';
  viewer.allow = 'fullscreen; xr-spatial-tracking';
  viewer.referrerPolicy = 'no-referrer';
  if (src === KIRI_VIEWER_URL) {
    viewer.addEventListener('load', () => {
      viewer.contentWindow?.postMessage({ type: 'flops-viewer-model', url, ply: true }, viewerOrigin);
    }, { once: true });
  }
  // Keep the outer URL stable for older clients that restrict WebView navigation.
  viewer.src = src;
  document.body.replaceChildren(viewer);
}

window.addEventListener('message', openAttachment);

'use strict';

// Real, isolated Chromium navigation through Electron's openExternal permission
// boundary. Deny BEFORE OS dispatch; never launch WeChat or the Desktop app.
// Run from the repo root (existing Electron installation, private Xvfb display):
// profile=$(mktemp -d /tmp/flops-probe-weixin.XXXXXX)
// FLOPS_BROWSER_TEST_ORIGIN=https://flops.xenotech.studio xvfb-run -a \
//   FlopsDesktop/node_modules/.bin/electron FlopsWeb/scripts/browser-test-external.cjs \
//   --user-data-dir="$profile" --disable-gpu --no-sandbox
const assert = require('node:assert/strict');
const path = require('node:path');
const { app, BrowserWindow, nativeTheme, session } = require('electron');

assert.ok(path.basename(app.commandLine.getSwitchValue('user-data-dir')).startsWith('flops-probe-weixin.'),
  'An explicit isolated /tmp/flops-probe-weixin.* userData is required');
const origin = process.env.FLOPS_BROWSER_TEST_ORIGIN;
const target = origin ? new URL('/_dev/browser-test/', origin).href :
  require('node:url').pathToFileURL(path.resolve(__dirname, '../public/_dev/browser-test/index.html')).href;
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
async function until(predicate) {
  const end = Date.now() + 5000;
  while (!predicate()) { if (Date.now() > end) throw Error('External navigation was not observed'); await wait(25); }
}

app.whenReady().then(async () => {
  const requests = [], popups = [];
  const ses = session.fromPartition(`browser-test-weixin-${process.pid}`);
  ses.setPermissionRequestHandler((_wc, permission, callback, details) => {
    requests.push({ permission, url: details.externalURL });
    callback(false); // This is the system-dispatch interception, not a DOM click stub.
  });
  const win = new BrowserWindow({ show: false, width: 1100, height: 900,
    webPreferences: { session: ses, sandbox: true, contextIsolation: true, nodeIntegration: false, offscreen: true } });
  const wc = win.webContents;
  wc.setWindowOpenHandler(details => { popups.push(details.url); return { action: 'deny' }; });
  try {
    for (const theme of ['light', 'dark']) {
      nativeTheme.themeSource = theme;
      requests.length = 0;
      await wc.loadURL(target);
      await wait(150);
      assert.deepEqual(requests, [], 'Loading the page must never request an external app');
      assert.equal(await wc.executeJavaScript("document.getElementById('wait-duration').value"), '100');
      assert.match(await wc.executeJavaScript("document.getElementById('wait-result').textContent"),
        /请在支持新版回执的 CoBrowser 中打开/);
      assert.equal(await wc.executeJavaScript("document.getElementById('event-log').children.length"), 0);
      assert.equal(await wc.executeJavaScript("matchMedia('(prefers-color-scheme: dark)').matches"), theme === 'dark');
      const point = await wc.executeJavaScript(`(() => {
        const link = document.getElementById('wechat-link');
        link.scrollIntoView({block: 'center'});
        window.probeTrustedClick = false;
        link.addEventListener('click', event => { window.probeTrustedClick = event.isTrusted; }, {once: true});
        const rect = link.getBoundingClientRect();
        return {href: link.getAttribute('href'), x: Math.round(rect.x + rect.width / 2), y: Math.round(rect.y + rect.height / 2)};
      })()`);
      assert.equal(point.href, 'weixin://');
      wc.sendInputEvent({ type: 'mouseDown', x: point.x, y: point.y, button: 'left', clickCount: 1 });
      wc.sendInputEvent({ type: 'mouseUp', x: point.x, y: point.y, button: 'left', clickCount: 1 });
      await until(() => requests.length > 0);
      await wait(150);
      assert.deepEqual(requests, [{ permission: 'openExternal', url: 'weixin://' }]);
      assert.deepEqual(popups, []);
      assert.equal(wc.getURL(), target);
      assert.equal(await wc.executeJavaScript('window.probeTrustedClick'), true);
      const result = await wc.executeJavaScript("document.getElementById('wechat-result').textContent");
      assert.match(result, /仅记录请求，无法判断确认结果或微信是否实际打开/);
      assert.equal(await wc.executeJavaScript("document.getElementById('event-log').children.length"), 1);
      assert.equal(await wc.executeJavaScript("document.getElementById('html-modal').hidden"), true);
      console.log(`PASS ${theme}: trusted click → openExternal(weixin://) → denied before OS; no success claimed`);
    }
    console.log(`PASS Electron ${process.versions.electron}: no automatic launch, no popup, no real app dispatch`);
  } finally { win.destroy(); }
}).then(() => app.exit(0), error => { console.error(error); app.exit(1); });

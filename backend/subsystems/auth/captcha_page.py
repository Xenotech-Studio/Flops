"""承载腾讯云验证码的静态页，专供移动端 WebView 加载。

**为什么需要服务端出这一页**：腾讯云 Captcha 的 JS SDK 必须动态从
turing.captcha.qcloud.com 加载，且要求页面有一个真实的 https 源。
RN 端如果用 `WebView source={{ html }}` 内联，页面源是 about:blank / file://，
风控会把设备判为异常，验证码要么不出、要么必现拦截。所以由后端在
https://<域名>/api/auth/captcha.html 提供这一页，WebView 用 URL 方式加载。

**回传方式**：验证通过后调 window.ReactNativeWebView.postMessage(JSON)，
RN 侧 onMessage 收到后关闭 WebView 并把 ticket/randstr 交给发码请求。

消息协议（全部是 JSON 字符串）：
    {"type":"ready"}                                  SDK 就绪，RN 可以显形（避免白屏闪烁）
    {"type":"success","ticket":"...","randstr":"..."} 验证通过
    {"type":"cancel"}                                 用户主动关闭（ret=2）
    {"type":"error","code":...,"message":"..."}       加载失败 / SDK 异常

页面本身不含任何机密：CaptchaAppId 是公开的前端 ID（Web 端也经
/api/auth/config 下发），真正的 AppSecretKey 只在服务端校验时使用。
"""

from __future__ import annotations

from typing import Any

# SDK 地址与 Web 端 (FlopsWeb/src/utils/captcha.js) 保持一致：验证码 2.0。
# 官方明确要求动态加载，不可自行下载内联，否则无法更新对抗策略。
CAPTCHA_SDK_URL = "https://turing.captcha.qcloud.com/TJCaptcha.js"

# 用 %s 占位而不是 f-string / format：页面里全是 JS 的花括号，
# 用格式化语法会被迫到处转义 {{ }}，可读性极差。
_CAPTCHA_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
<title>安全验证</title>
<style>
  html, body {
    margin: 0; padding: 0; height: 100%;
    background: transparent;
    -webkit-user-select: none; user-select: none;
    -webkit-tap-highlight-color: transparent;
  }
  #tip {
    position: absolute; left: 0; right: 0; top: 50%;
    transform: translateY(-50%);
    text-align: center; font-size: 14px; color: #888;
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Helvetica Neue", sans-serif;
  }
</style>
</head>
<body>
<div id="tip">正在加载安全验证…</div>
<script>
(function () {
  var APP_ID = "__CAPTCHA_APP_ID__";
  var posted = false;

  function post(payload) {
    // 只回传一次：验证码回调在某些异常路径下可能重入
    if (posted) return;
    posted = true;
    var msg = JSON.stringify(payload);
    if (window.ReactNativeWebView && window.ReactNativeWebView.postMessage) {
      window.ReactNativeWebView.postMessage(msg);
    } else {
      // 直接用浏览器打开这一页时的兜底，方便人工排查
      document.getElementById("tip").textContent = msg;
    }
  }

  function notifyReady() {
    var msg = JSON.stringify({ type: "ready" });
    if (window.ReactNativeWebView && window.ReactNativeWebView.postMessage) {
      window.ReactNativeWebView.postMessage(msg);
    }
  }

  function onCaptchaResult(res) {
    // ret: 0 = 验证通过；2 = 用户主动关闭；其余为异常
    if (res && res.ret === 0 && res.ticket && res.randstr) {
      post({ type: "success", ticket: res.ticket, randstr: res.randstr });
      return;
    }
    if (res && res.ret === 2) {
      post({ type: "cancel" });
      return;
    }
    post({
      type: "error",
      code: (res && res.errorCode) || -1,
      message: (res && res.errorMessage) || "验证码加载失败"
    });
  }

  function boot() {
    if (typeof window.TencentCaptcha !== "function") {
      post({ type: "error", code: -2, message: "验证码组件未就绪" });
      return;
    }
    try {
      var captcha = new window.TencentCaptcha(APP_ID, onCaptchaResult, {});
      document.getElementById("tip").textContent = "";
      notifyReady();
      captcha.show();
    } catch (e) {
      post({ type: "error", code: -3, message: String((e && e.message) || e) });
    }
  }

  var s = document.createElement("script");
  s.src = "__CAPTCHA_SDK_URL__";
  s.async = true;
  s.onload = boot;
  s.onerror = function () {
    post({ type: "error", code: -4, message: "验证码组件加载失败，请检查网络" });
  };
  document.head.appendChild(s);

  // 兜底超时：SDK 域名被墙 / 网络极慢时，别让用户对着"正在加载"干等
  setTimeout(function () {
    if (typeof window.TencentCaptcha !== "function") {
      post({ type: "error", code: -5, message: "验证码加载超时，请检查网络后重试" });
    }
  }, 15000);
})();
</script>
</body>
</html>
"""


def render_captcha_page(captcha_app_id: Any) -> str:
    """把 CaptchaAppId 注入模板。app_id 来自 config，是纯数字的公开 ID。"""
    # 强制成数字字符串：既是格式校验，也顺手杜绝了往 JS 字符串里注入引号的可能
    app_id = str(captcha_app_id or "").strip()
    if not app_id.isdigit():
        raise ValueError(f"captcha_app_id 必须是纯数字，收到: {captcha_app_id!r}")
    return (
        _CAPTCHA_HTML_TEMPLATE
        .replace("__CAPTCHA_APP_ID__", app_id)
        .replace("__CAPTCHA_SDK_URL__", CAPTCHA_SDK_URL)
    )


__all__ = ["render_captcha_page", "CAPTCHA_SDK_URL"]

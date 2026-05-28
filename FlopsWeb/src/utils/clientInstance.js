/**
 * 浏览器标签页级别的稳定 id：用 sessionStorage 持久化，所以同一标签页内刷新沿用，
 * 不同标签页 / 不同窗口 / 关掉再开都是不同的 id。
 *
 * 服务端 sidebar_refresh 等广播会回带本次写请求的 X-Client-Instance-Id 作为
 * origin_client_instance_id；前端收到时与本地这个 id 比对，自己发起的就 skip，
 * 不再触发自家本来就完成了的列表 / 项目 / 文件夹 silent-refresh。
 *
 * 与 FlowTask apis/mutationMeta.js 同 idea：那边解的是多 user / 多设备协作，
 * 这边解的是同 user 同设备多标签的自回显问题。
 */

const KEY = "flops_client_instance_id";

function generate() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `cid_${Date.now()}_${Math.random().toString(16).slice(2)}`;
}

let memFallback = null;

export function getFlopsClientInstanceId() {
  try {
    const cached = sessionStorage.getItem(KEY);
    if (cached) return cached;
    const id = generate();
    sessionStorage.setItem(KEY, id);
    return id;
  } catch {
    if (!memFallback) memFallback = generate();
    return memFallback;
  }
}

/**
 * 往 fetch headers 上加一份本标签 id；接受现有 headers（含 Authorization / Content-Type 等）。
 * 仅 POST/PUT/PATCH/DELETE 等写请求需要带，纯 GET 加上也无害。
 */
export function withClientInstanceHeader(headers) {
  return { ...(headers || {}), "X-Client-Instance-Id": getFlopsClientInstanceId() };
}

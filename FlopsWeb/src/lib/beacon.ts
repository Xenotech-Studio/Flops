/**
 * Beacon presence API 客户端（Web）。
 *
 * 「有 session 即上报」：BeaconReporter 每 ~30s POST /api/beacon/ping 续 75s TTL，记录
 * 还活着 == 本 tab 在线。Web 与 API 同源，baseUrl 缺省即打相对路径 /api/beacon/*；
 * token 用 session 的 access_token 走 Bearer 鉴权。
 */

export interface BeaconPingArgs {
  /** API base（Web 同源留空即可）；带尾斜杠会被削掉。 */
  baseUrl?: string;
  /** access_token；缺省则不带鉴权头（服务端会 401）。 */
  token?: string;
  /** `{platform}_{uuid}`，本例为 `web_<uuid>`。 */
  deviceId: string;
  platform: string;
  deviceName?: string;
  state?: string;
}

export interface BeaconLeaveArgs {
  baseUrl?: string;
  token?: string;
  deviceId: string;
}

function beaconUrl(baseUrl: string | undefined, path: string): string {
  const base = String(baseUrl || "").trim().replace(/\/+$/, "");
  return `${base}${path}`;
}

function authHeaders(token: string | undefined): Record<string, string> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  const tok = String(token || "").trim();
  if (tok) headers.Authorization = `Bearer ${tok}`;
  return headers;
}

/** upsert 一条设备记录并续 TTL。返回 fetch Promise（调用方 .catch 吞掉网络抖动即可）。 */
export function beaconPing({
  baseUrl,
  token,
  deviceId,
  platform,
  deviceName = "",
  state = "",
}: BeaconPingArgs): Promise<Response> {
  return fetch(beaconUrl(baseUrl, "/api/beacon/ping"), {
    method: "POST",
    headers: authHeaders(token),
    // keepalive：临关页前打的最后一拍也能发出去（body 很小，远低于 64KB 上限）。
    keepalive: true,
    body: JSON.stringify({
      device_id: deviceId,
      platform,
      device_name: deviceName,
      state,
    }),
  });
}

/** 干净下线：删记录。best-effort（服务端也有 75s TTL 兜底）。 */
export function beaconLeave({ baseUrl, token, deviceId }: BeaconLeaveArgs): Promise<Response> {
  return fetch(beaconUrl(baseUrl, "/api/beacon/leave"), {
    method: "POST",
    headers: authHeaders(token),
    keepalive: true,
    body: JSON.stringify({ device_id: deviceId }),
  });
}

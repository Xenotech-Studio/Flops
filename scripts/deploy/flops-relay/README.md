# Flops 专用回源

公网中继终止客户端 HTTPS。本机独立的 Nginx 回源站点在专用监听上校验来源地址、mTLS 客户端证书、SNI 与 Host，过滤跨源环境 Cookie，拦截内部与开发路径，并直接回源到由 `start.sh` 在 `screen` 内正常启动的 Flops Uvicorn（`127.0.0.1:9994`）。中继链路不以保留终端客户端真实 IP 为设计目标，原有常规站点与本地回环任务保持不变。

## 配置参数

部署前按环境填写以下参数，并同步 Nginx 站点与测试配置。随附的模板含具体默认值，部署者应先审阅这些值是否适用。

| 参数 | 通用示例或选择依据 |
| --- | --- |
| 公网中继域名、回源 SNI 和 HTTP Host | `flops-relay.xenotech.studio`，与回源证书 SAN 一致 |
| 私有回源地址与端口 | `172.16.16.15:18443`，使用实际受控接口和专用端口 |
| 中继固定出口 | `198.51.100.20/32`，在防火墙与 `identity.conf` 中同时限制，禁止放行 `127.0.0.1` / `::1` |
| 应用 TCP 地址、端口及常规站点 Host | `start.sh` 正常启动 Uvicorn 监听 `0.0.0.0:9994`，仅信任 `127.0.0.1` 代理头；常规站点保持独立 |
| 静态文件根及证书路径 | 部署者显式配置，确保服务端证书链与专用客户端 CA 隔离保管 |

## 信任边界

- 网络层（如 `nftables`）与回源 Nginx `identity.conf` 双重限制专用回源监听仅接受中继固定出口，并校验专用客户端 CA 签发的 mTLS 客户端证书；同时校验 SNI 与 HTTP `Host` 均为中继域名。
- 中继链路不再解析或透传终端客户端真实 IP：Nginx 直接清空 `X-Flops-Relay-Client-IP`、`X-Flops-Verified-Client-IP` 与 `Forwarded`，并用经验证的非回环中继对端地址 `$remote_addr` 覆盖 `X-Forwarded-For` 与 `X-Real-IP`，同时拒绝 `127.0.0.1` / `::1` 进入回源站点。
- Flops 通过 `start.sh` 在 `screen`（会话名 `flops`）内正常启动单 worker Uvicorn（`--proxy-headers --forwarded-allow-ips 127.0.0.1`）。来自本机回源 Nginx 的请求会被 Uvicorn 识别为 `https` / `wss` 且 `client` 为中继对端地址（永不为 `127.0.0.1` / `::1`），从而保持 `/internal/*` 的本机回环隔离；非回环直连 TCP 请求的伪造代理头会被 Uvicorn 忽略。
- 同源登录可使用会话 Cookie。跨源普通 API 使用显式 Bearer，浏览器使用 `credentials: "omit"`。回源 Nginx 过滤跨源与 `same-site`/`cross-site` 环境 Cookie 并隐藏 `Access-Control-Allow-Credentials`，保留应用的 Origin 检查。中继转发授权头、Origin、Fetch Metadata、WebSocket Upgrade 与流式响应（SSE / `file_to_url`），不记录凭据日志。认证、权限和账号配额继续由应用执行。
- 回源仅提供已构建的 Web、公开 API、WebSocket 与受鉴权的私有端口转发会话（`/portfwd/v1/session`）。`/internal` 与 `/_dev` 路径在 Nginx 侧直接返回 404。由于不再保留终端真实 IP，会员代理 `/api/ws/member-proxy/v1` 与 `/api/member-proxy/v1/status` 在回源侧采用按中继对端聚合的限流桶，常规入口保留独立限流桶，应用层账号配额与权限校验仍共用。

## 验收与上线

1. 使用仓库的 `backend/tests/flops_relay_nginx_harness.py` 在隔离回环网络命名空间与临时沙箱数据库内验证真实 `server:app` + 标准 Uvicorn + 真实 Nginx 配置（覆盖 mTLS、来源限制、SNI/Host 固定、代理头覆盖与反伪造、`/internal` 与 `/_dev` 拦截、登录与 SRP、同源/跨源 Cookie 与权限、会员代理 WSS 数据回环与限流、SSE 流式及常规入口回归）。
2. 在部署机核查现役 `screen`、监听端口与活跃连接，备份现役 Nginx 配置后，切换 Flops 到 `start.sh`（`screen -dmS flops`），更新 `/etc/nginx/flops-relay/identity.conf` 与 `/etc/nginx/conf.d/flops-relay-origin.conf`，执行 `nginx -t` 并 graceful reload。
3. 核验常规入口与中继入口的 HTTP、鉴权、WebSocket、流式响应与防火墙/mTLS 拒绝策略。

## 回退和运行影响

先保留原配置备份；如回源站点异常，恢复备份的 `/etc/nginx/conf.d/flops-relay-origin.conf` 与 `/etc/nginx/flops-relay/identity.conf` 并执行 `nginx -t && systemctl reload nginx`。新旧入口共享单 worker 后端和会员桥容量，切换重启进程会中断当前长连接，客户端将自动重连。

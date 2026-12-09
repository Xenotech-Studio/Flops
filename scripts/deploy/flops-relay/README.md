# Flops 专用回源

Dele 在公网终止 `flops-relay.xenotech.studio` 的 HTTPS，所有公网访客可访问。Flops Nginx 在专用私网地址和端口终止回源 mTLS，按 Dele 重写的公网客户端 IP 限流，并通过专用 Unix socket 转发到同一 Flops worker。应用入口根据监听类型验证回源身份。TCP 9994 继续服务现有调用者。常规入口继续使用现网 `nginx.conf`，该文件由服务器保管且在 Git 中忽略。本目录的文件需显式安装后才生效。

## Dele 与 Flops 的交接

- Dele 必须从公网连接的可信传输层取得对端地址。如果公网入口前还有一层代理，先在 Dele 单独核对其信任范围。删除访客提交的所有 `X-Flops-Relay-Client-IP`（包括重复头），再设置唯一、一枚、纯 IPv4 或 IPv6 文本。无地址时拒绝请求。使用固定回源目标，校验服务端证书链以及 `flops-relay.xenotech.studio` 的 SAN，同时固定 SNI 和 HTTP Host 为该域名。上游保留请求 URI、Origin、Fetch Metadata、授权、Cookie、WebSocket Upgrade 及流式传输。
- 回源端只使用 Dele 的固定私网地址（或专用隧道地址）作为 `set_real_ip_from`，只信任专门签发 Dele 回源证书的客户端 CA。禁止共享通用客户端 CA。任何可经该私网身份使用该客户端证书的进程都能代报公网 IP。使用专用凭据、限制读取权限并规划吊销和轮换。
- 回源 Nginx 删除入站来源头并从已验证地址重新生成专用应用头。`ingress.py` 关闭 Uvicorn 自动代理头处理，只在受文件权限保护的 Unix socket 上消费该头，校验唯一公网地址、Host 和路径，再为 Flops 构造 HTTPS/WSS 及来源。TCP 9994 拒绝 relay Host，忽略远程直连提交的转发身份，保留本机调用和既有 Nginx 转发。既有 Nginx 的 XFF 以最后一项为准，常规会员路径仅接受常规域名的回环代理声明。会员 WSS、状态、资格和管理员鉴权仍由 Flops 处理，会员隧道仍走现有 Unix 桥。WS 与状态使用各自的限流区，也与原域名分开。同一用户切换入口会获得各自的入口突发额度，Flops 用户级会员配额继续共用。
- 公开 API 沿用应用的 CORS 与路由级 Origin 检查。回源入口去掉跨源请求中的环境 Cookie，并隐藏 `Access-Control-Allow-Credentials`。普通跨源 API 客户端使用显式 Bearer 和浏览器 `credentials: "omit"`。同源登录与父域 SSO Cookie 保持可用，所以 Dele 是可见授权、会话 Cookie 和内容的受信服务。会员订阅接口仍检查同源，会员 WSS 仍拒绝浏览器 Origin。禁止 Dele 缓存鉴权响应、记录凭据或绕过这些检查。
- 该入口服务当前 FlopsWeb 构建、`/api/` 和 `/portfwd/v1/session`。开发入口和 `/internal` 被拒绝。源码中固定到旧域名的 Web 跳转和第三方端点仍会走各自地址。回源方案不改变客户端配置或外部 OAuth/CAPTCHA 域名白名单。

## 生产只读盘点

2026-12-08 盘点时，腾讯云广州实例 `ins-arc0foh6` 的元数据显示公网地址 `114.132.240.173`，关联安全组 `sg-i4rhoqlj`（default）。元数据只提供关联信息，入站策略和规则命中须通过授权的控制台或 VPC DescribeSecurityGroupPolicies 核对。Dele 已实测公网 TCP 9994 可达。本机 Uvicorn 0.32.1 由 screen 启动，监听 `0.0.0.0:9994`，开启 `--reload`。本机 INPUT 默认接受，未观察到 9994 显式封堵。

监听侧多次抽样只见 35 至 43 条本机 Nginx 连接。eth0 的 30 秒 TCP 头部采样未见发往 9994 的流量。生产配置确认 `flops.xenotech.studio` 和 `dad2026.xenotech.studio` 都使用回环 9994。仓库另有回环 dream tick、账户窗口健康检查与编排的依赖记录，抽样时未发现配置在 root/ubuntu crontab 的 9994 任务。抽样无法识别休眠客户端、历史直连或未触发的任务。

## 隔离验收

在独立克隆安装 CI 依赖。从主机复制 Flops 和 dad2026 的现网 Nginx 配置为 `canonical-nginx.conf` 与 `dad-nginx.conf`，无需复制证书、密钥、配置凭据或生产数据。下面命令只在新建网络命名空间加回环地址，测试进程以当前账户运行。

```sh
sudo unshare -n sh -c '
  ip link set lo up &&
  ip addr add 93.184.216.34/32 dev lo &&
  ip addr add 9.9.9.9/32 dev lo &&
  sysctl -qw net.ipv4.ip_unprivileged_port_start=0 &&
  runuser -u "$1" -- .venv/bin/python backend/tests/flops_relay_nginx_harness.py canonical-nginx.conf dad-nginx.conf
' sh "$(id -un)"
```

验收使用真实 `server:app` 和一次性 TestSandbox 数据库，关闭全局应用生命周期，由测试绑定本地 Redis。在隔离网络中运行自己的 Nginx、Uvicorn、Unix CONNECT 桥与回环目标。它验证公网 TCP 直连仍能登录和读取资格，伪造 Host、来源、TLS 或 loopback 权限均得不到回源权限。并验证回环任务、常规入口和 dad2026 代理依然可用。Nginx 测试覆盖无证书、其他 CA、错误 SNI/Host、错误来源节点和非公网来源声明，记录进入 ASGI 的 IPv4/IPv6 与协议以验证覆写。同时验证 Flops 登录、权限、WSS 经桥传数据及两条会员路径的限流。正式 Dele 配置、真实目标网络、生产出站防火墙、DNS、CDN 行为和浏览器完整工作流需在联调阶段验证。

## 上线顺序

1. 保持 Dele 公网路由关闭。核对私网回源地址、端口、专用客户端 CA、证书 SAN 和防火墙来源。让腾讯云有权限的运营方只读复核安全组规则，继续接受现状中的 TCP 9994 可达性。观察正常业务周期内的直接访问，特别是固定依赖来源头的客户。本方案无需封端口。
2. 在单独维护窗口准备受保护的运行目录。现网 Nginx 和 Flops 都使用 `ubuntu`。由运营方安装 `tmpfiles.conf.example` 为 `/etc/tmpfiles.d/flops-relay.conf`，通过 tmpfiles 创建 `/run/flops-relay`。目录必须由同一用户持有且模式为 0700，socket 模式为 0600。该凭据边界信任本机 root 和能以该 Unix 用户运行的进程。未来若拆分用户，先重新设计文件权限和隔离范围。
3. 在现有启动环境中将 Uvicorn 命令替换为 `python3.10 scripts/deploy/flops-relay/ingress.py --socket /run/flops-relay/origin.sock --host 0.0.0.0 --port 9994 --reload`。保留其它现有环境和数据库配置。只启动一个 Flops worker，确认生产与通过验收的 Uvicorn 版本及 HTTP/WS 协议实现一致。验证原 TCP 入口、localhost 任务、两个 Nginx 站点和现有客户端。启动切换会使单 worker 的在途请求或长连接重连，应纳入维护窗口。目录或 socket 异常须先确认进程与文件归属。
4. 将 `identity.conf.example` 实例化为 `/etc/nginx/flops-relay/identity.conf`，填专用绑定地址和 Dele 精确来源，通过证书管理流程安装回源服务端证书、私钥与专用客户端 CA。将 `origin.conf` 安装为 `/etc/nginx/conf.d/flops-relay-origin.conf`。核查整个配置及并发改动，执行 `sudo nginx -t` 并协调 graceful reload。
5. 通过真实 Dele 私网链路先做受控验收。验证无有效证书时无法回源，客户端重复来源头被替换，直连 9994 伪造相同请求头仍无法获得回源身份。用两条真实来源及测试账号核对来源、限流、同源 SSO、权限、会员桥、上传/SSE 和长连接。保留直接访问与旧站回归的结果，再由用户与 Dele 协调开启公网路由及 DNS。

## 回退与运行风险

先在 Dele 停止接入与回源，必要时主动关闭其 relay WSS。把 `flops-relay-origin.conf` 移出 Nginx include 目录，执行 `sudo nginx -t` 后 graceful reload，再撤销专用网络放行。保留证书供故障调查或按流程撤销。仅撤回源时双入口 launcher 可继续服务原 TCP 客户端。若要回退应用入口，先撤回源配置，再在维护窗口恢复旧命令，原转发头风险也随之恢复。Nginx gracefully 退出的旧 worker 可能继续承载长连接，撤入口和停止转发应优先在 Dele 完成。同一 Nginx master 服务多个站点，reload 前需检查并发配置变动，避免顺带加载未批准的变更。

新增公网入口与原域共享 Uvicorn、Redis、日志、会员桥及文件资源。即使入口限流独立，过多长连接和大上传仍会增加共享负载。源 IP 受 Dele 信任边界约束，NAT 用户共享同一限流桶，公网 IPv6 可用多地址。真实链路容量与运维指标在联调时核对。

TCP 9994 仍公开承载原有直连 API，原有明文传输和资源消耗风险仍在。主站回环代理仍沿用既有常规头信任。应用只将唯一专用 Unix listener 视为回源，该条件依赖 Uvicorn 在无代理头改写时报告的传输地址。升级 Uvicorn、改变协议实现、加本机转发器或更换监听布局时，需重新通过直连与 Unix 两侧验收。

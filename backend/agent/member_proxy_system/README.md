# Flops 受管个人会员代理 v1

- Windows Core 固定监听 `127.0.0.1:17890`，接受 HTTP/1.1 CONNECT，仅允许目标端口 443。端口占用则报告失败，不换端口、不绑定外网接口。每个本机 CONNECT 创建一条到 Flops 的 `wss://<Flops 公网域名>/api/ws/member-proxy/v1`，本地代理可由同一 OS 用户下的 AGY 或其他进程使用，TCP 回环本身也不提供 OS 用户身份校验。客户端不启用 PAC / DIRECT 回退，AGY 授权由用户自行负责，并遵守供应商政策。
- 无独立 HTTP API。禁止含 Origin 的浏览器握手。TLS 由现有可信网关终止，ASGI 必须从可信网关获得 wss scheme。认证取首条 JSON `{"type":"hello","version":1,"access_token":"…","host":"example.com","port":443}`，10 秒内提交，UTF-8 最多 4096 字节。token 走现有账号校验，不通过 URL、HTTP CONNECT 头或端口转发授权传送。账号必须具备 `member_proxy` 权益。无需额外自报设备身份。
- 收到 `{"type":"ready","window":262144}` 后才能向本地 CONNECT 返回 HTTP 200。每条 WS 仅一条流。双向二进制沿用 relay 的 `0x01 | uint32_be(1) | 1..32768 bytes`，每方向初始信用 262144 字节。收到数据并写入对应 TCP、完成背压等待后才能回 `{"type":"credit","bytes":N}`，累计信用不得超过初始窗口。任何结束均关闭双向流，不支持半关闭。WS 心跳由传输处理。
- JSON `{"type":"error","code":"…"}` 后关闭。策略及协议错误用 1008，临时基础设施或出口失败用 1013，正常 EOF 用 1000。握手被拒时可能只收到 HTTP 403。错误：`bad_hello`、`hello_timeout`、`invalid_token`、`membership_required`、`target_denied`、`quota_exceeded`、`upstream_unavailable`、`service_unavailable`、`protocol_error`、`revoked`、`session_expired`。客户端可将授权/策略失败映射 403，格式失败映射 400，超额映射 429，其他连接故障映射 502。HTTP 200 后遇错直接关闭 TCP。
- 会员桥应用层不设置连接数上限，实际并发仍受系统和上游容量约束。 旧版容量错误 `busy` 已停用；`upstream_unavailable` 仍表示出口失败。单条最多一小时，每账号 UTC 日双向合计 1 GiB，使用 Redis 原子计费。约每 10 秒复核原 token 及会员代理权益，撤权或无法复核时断开；暂时无法计量时拒绝转发。各限制均由服务端执行，部署单 ASGI worker。
- 只允许公网 IPv4 出口 443。域名一次解析，任何 IPv4 非公网地址或特殊目的地址导致拒绝。成员代理向一个明确配置、专用、受信任的私有 HTTP CONNECT 上游提交经过校验的数字 IPv4，避免上游再次解析用户域名。拒绝私网、本机、链路本地、共享地址、组播、平台 metadata 地址和运维配置的附加禁止网段。上游必须按数字地址直连最终目的地，禁止透明映射、私网回路或自动重新解析，并用出口 ACL 屏蔽服务器自身和组织内部公网段。客户端仍用原目标名称校验站点 TLS。服务停用、DNS/上游失败时关闭，不回退直连。
- 部署参数 `FLOPS_MEMBER_PROXY_UPSTREAM_URL` 支持专用 Unix socket（见下文）和 `http://<专用回环IPv4>:<port>`。回环 HTTP URL 禁止端口 7890，且没有默认出口。可用 `FLOPS_MEMBER_PROXY_DENY_CIDRS` 追加禁止的 IPv4 CIDR（逗号分隔）。公网只开放 TLS WS 网关，禁止直接访问 ASGI 和专用出口；限制握手速率和 WS 消息大小，沿用现有 WS Upgrade 配置。关闭参数后重载时撤下服务。应用只保存账号日用量及临时会话状态，日志不记录 token、目的地或流量。

## 上线检查

1. 在隔离环境提供专用回环 CONNECT 上游，仅允许数字 IPv4 的 TCP 443，用出口防火墙拒绝宿主机和 Flops 公网地址、组织内部网段及平台基础设施地址。验证上游对数字地址按原值连接、拒绝私有地址并禁用透明重写。现有 7890 和普通端口转发无配置变更。
2. 在公网 TLS vhost 为 `/api/ws/member-proxy/v1` 添加与现有 `/api/ws/` 一致的 Upgrade 代理。入口覆盖 `X-Forwarded-Proto` 为 TLS 网关实际协议，Uvicorn 只信任该网关的地址，后端监听不可从外网访问。在 Upgrade 前限制来源握手速率，ASGI 限制 WebSocket 接收队列及消息大小。成员代理仅接受 32,773 字节的二进制消息和 4,096 字节的控制消息。如果 ASGI 消息上限与其他路由共用，需先验证兼容性。关闭代理与网关的目标、令牌和请求体日志。
3. 用合成账号和专用测试上游验证 WSS、CONNECT、撤权和超额提示，再与 Windows Core 的固定回环端口联调。每账号限额保存在现有用户 Redis，仅保留 UTC 当日累计字节数。计量在转发前扣除，传输中断可能包含已计量但未送达的字节。回滚时先停用专用环境变量并在计划窗口重载服务，公网网关仍可拒绝握手。

## 客户端资格查询

`GET /api/member-proxy/v1/status` 使用同一 Flops HTTPS 源和 `Authorization: Bearer` 账号 token。200 返回布尔字段 `eligible`、`configured`，无账号 ID 或档位。每次请求读取订阅权益映射和该账号的官方订阅，响应含 `Cache-Control: no-store`。无效或过期 token 返回 401，资格存储故障返回 503。 `configured` 仅表示出口配置通过静态校验。客户端可在启动监听及切换账号时预检，每条 CONNECT 仍以 WSS 的 `ready` 为准，已有流仍由服务端周期复核。不可用时停止接受新流，禁止直接连接目标作为回退。网关同时为此 HTTPS GET 路径覆盖可信 `X-Forwarded-Proto`，对请求限速并排除认证头日志。

### 订阅权益迁移与管理

1. 在部署新版后端前，通过现有安全连接参数连接服务配置的 **用户 Redis 数据库**。确认它启用了符合部署要求的持久化与备份，并执行一次下面的命令。返回 `OK` 表示创建成功，空值表示已有配置。重复执行保留管理员修改。
   ```redis
   SET user_entitlements:subscription_mapping:v1 '{"shareholder":["member_proxy"],"founder":["member_proxy"]}' NX
   ```
2. 发布新版后端与 Web Admin。同源 Admin 网关须保留公开的 Host 并提供可信的 HTTPS scheme，供 Cookie 写入校验。通过「数据表 → 订阅权益」确认两档的初始配置，用已知的测试账号调用 `GET /api/me/entitlements` 和原有 status 接口核对结果。所有服务进程都切到新版后再调整映射。运行旧版的进程仍按官方订阅放行。
3. 管理端接口为 `GET /api/admin/subscription-entitlements` 和 `PUT /api/admin/subscription-entitlements/{tier}`，写入请求体为 `{"entitlements":["member_proxy"]}` 或 `{"entitlements":[]}`。配置变更立即用于后续查询与握手，运行中隧道在下一次复查时关闭（正常每 10 秒，另加存储调用时间）。

现有官方订阅每账号只有一个有效档位；既有无到期时间、管理员可撤销和历史活跃记录归入股东的语义继续沿用。无订阅账号的权益列表为空。配置缺失、损坏或 Redis 读取失败时拒绝代理授权。误删配置时从备份恢复最近的映射，以保留已经作出的撤权决定。


## 独立本地 CONNECT 出口

部署模板在 `deploy/`。桥只接收 Unix socket 上的标准 HTTP CONNECT，没有网络监听端口。将 socket 组仅授予 API 服务进程，例如通过该服务的 `SupplementaryGroups=flops-member-proxy`，桥使用单独的非特权账号。API 设置 `FLOPS_MEMBER_PROXY_UPSTREAM_URL=unix:///run/flops-member-proxy/connect.sock` 后，通过 socket 发送校验后的数值地址。桥复核规范 IPv4、443 和匹配的 Host，以 `AI_NUMERICHOST` 建立 TCP 并检查 socket 对端。它没有 DNS 查询、上游转发或自动回退路径。

模板预设独立、无外网路由的网络命名空间。上线时提供受管 egress namespace，在宿主侧出口及转发路径验证最终目的地址的 ACL，并使用 systemd cgroup 地址过滤作为第二层保护。最终 ACL 应允许公网 IPv4 TCP 443，拦截特殊、内部、部署自己的公网地址和组织前缀，禁用目的地址重写。用 `FLOPS_MEMBER_PROXY_DENY_CIDRS` 把额外前缀同时注入 API 和桥。验收必须在隔离环境验证允许目标的完整 TLS 流和拒绝目标不会产生出口流量，再开启生产入口；内核无法启用过滤或无法检查最终出口时保持停用。现有回环 TCP 上游配置只适用于同样有可验证最终 ACL 的专用出口。

现役 7890 的单次数字 CONNECT 成功只证明协议兼容性，无法证明所有流遵循相同路由、没有重新映射，或远端代理对最终目的地执行了等价 ACL。仅在 7890 的真实最终出口可验证、且针对会员流有强制隔离时才可另行评估复用。独立本地桥默认没有连接 7890 的代码路径。

评估会员桥按共享 7890 规则分流时，Clash 规则命中的 `DIRECT` 仍经 7890 入口。桥的拒绝、超时和断连都必须关闭隧道。普通 HTTP CONNECT 可以携带域名，会员桥则先校验全部 A 记录并只提交固定的数字 IPv4，不应为命中域名规则而把域名交给上游重新解析。即使客户端随后发送原域名的 TLS SNI，也不能假定两种 CONNECT 会命中同一规则。

使用 `python backend/tests/member_proxy_shared_clash_lab.py /path/to/clash /path/to/Country.mmdb`，在只含回环接口的临时命名空间运行真实 Clash。实验使用公开的 GeoIP 数据和合成目标，验证同一 7890 入口的数字地址直连、数字地址代理、域名规则、拒绝和超时。实验还复现了合成 SOCKS 最终拨号器接收已校验的公网数字地址后实际连接私网的情况。要上线共享入口模式，需先在实际最终拨号处验证地址及端口守恒和拒绝策略。

隔离测试可运行 `python backend/tests/member_proxy_namespace_harness.py`。它要求 Linux 允许非特权 user/network namespace，在仅有回环接口的临时命名空间里测试真实 TCP 套接字，公网上的同名地址不会收到请求。它不替代部署环境的 namespace、cgroup 与最终出口 ACL 验收。

## 7890 协议联调沙箱

在隔离 checkout、Linux 用户与网络命名空间可用的环境中，用测试 venv 启动：

```sh
state="$(mktemp -d /tmp/flops-member-wss.XXXXXX)/lab"
python backend/tests/member_proxy_wss_lab.py serve "$state"
```

从另一 shell 使用程序输出的状态目录执行 `python backend/tests/member_proxy_wss_lab.py check /tmp/.../lab`。它验证 HTTPS 资格、WSS 策略拒绝、经过 Unix socket 桥与 fake 7890 的目标 TLS 握手及 HTTP 响应。fake 7890 使用独立网络命名空间中的回环监听，仅允许测试目标 `93.184.216.34:443`。该地址只配置在临时命名空间的回环接口上，目标使用测试 CA 签发的证书，命名空间没有任何外网接口或路由。入口 socket 预先绑定宿主 `127.0.0.1` 的动态端口，然后由沙箱继承。

Windows 可通过获授权的跨机转发能力把客户端回环端口转到服务端打印的回环端口。WSS 路径沿用 `/api/ws/member-proxy/v1`。从状态目录通过已授权的 SSH 通道复制公开的 `ca.pem` 和所需的合成账号凭证 `shareholder.token` 或 `none.token`，仅给测试进程信任此 CA。凭证自动生成，来自单次沙箱 Redis，24 小时后失效。由本机代理发出 `https://93.184.216.34/probe` 请求并验证响应体 `flops-member-proxy-lab`。保持目标证书校验，禁止客户端代理绕过规则和直连回退。

沙箱中的转发桥可连接同一命名空间中的 fake 7890。这个接线专用于测试，生产桥的默认拨号实现仍只连接经过校验的数字地址。只隔离桥进程无法约束另一个命名空间中的共享 Clash 或其远端代理。生产复用需由最终拨号进程执行公网 IPv4 TCP 443 ACL，验证实际对端与签核的数字地址一致，并在最终出口验证未发生 DNAT、透明转发或内部路由回流。若上游使用远端节点，这些约束也必须在远端最终拨号处强制执行。无法对共享 7890 形成这套证据时，生产接入保持停用。独立受管代理实例可作为新出口项目评估，与复用现有 7890 的要求分别验收。

## 最终出口 ACL 验收

`deploy/member-proxy-egress.nft` 仅用于最终 TCP 拨号进程的专用网络命名空间。现有生产主机、共享 Clash 或其他服务不得加载该表。模板初始无批准地址，默认拒绝。经审核后在 `approved_pairs` 只装入形如 `A . A` 的等值 IPv4 对，并在 `denied_ipv4` 加入组织网段、宿主公网地址及平台保留地址。更换地址集应使用单一 nft 事务，未批准的 DNS 变化应失败关闭。出口规则在目的 NAT 之后执行，拒绝 conntrack 标记的 DNAT，并要求当前目的地址、原始目的地址和端口均与已批准的目标一致。连接回复还须匹配已建立流。代理进程无需具备修改网络策略的能力。

模板也拒绝最终拨号命名空间的本地目的路由及回环出口，即使该地址为已批准的公网 IPv4。部署时还需在宿主转发边界验证对宿主自身、其他命名空间和组织网络的拦截，并覆盖公网入口经 NAT 回流的路径。

使用测试 venv 执行 `python backend/tests/member_proxy_egress_acl_harness.py`。脚本创建两个临时网络命名空间和一对 veth，在合成 TLS 目标与专用拨号进程之间实测模板。它验证空批准集、非批准公众地址、私网和错误端口均被拒绝，也验证从一个获批公网地址重写到另一个获批地址、到 metadata 地址以及 conntrack 之后的非 NAT 目的地址改写被拦截。对端 SYN 计数独立验证拒绝连接未出网。另验证了跳转到私网的 HTTPS 302 只通过现有隧道传回，代理拒绝客户端后续对该私网的 CONNECT。测试仅对自己创建的命名空间加载规则。

复用现役 7890 的生产准入条件：

1. 取得代理部署方授权并识别实际执行最终 TCP `connect()` 的节点。若共享 Clash 委托远端节点，宿主只能验证至该节点的传输，最终目的地证明须由远端提供。仅能访问一条现役共享 CONNECT 入口时，保留停用。
2. 将该最终拨号节点置于可独立审核的 namespace 或专用实例。维护者须能确认出口策略在最后一次目的地址修改之后生效，并确认后续宿主转发、容器网关及节点出口没有其他未受控的重写。核验该节点的 IPv4 地址集、拒绝网段、路由和 conntrack 计数。模板约束的是当前及原始 IP 元组，不能替代更早或更晚路径上的配置审计。
3. 在授权的隔离预生产环境记录同一请求的网关固定 IP、最终节点实际连接和出口规则计数。验证批准目标可通过端到端 TLS，模拟重写、未批准目标及私网拒绝均有对应计数，且目标未收到连接。完成证据核对后才允许接入会员网关。若必须保留现役 Clash 配置且它没有已受约束入口，则需要一个独立受管实例或由现有上游运营者提供最终出口控制。无需转交订阅密钥用于验收。

若部署另外限制 AGY 官方域名，应由运营者核验官方地址清单和 DNS 变更，每次授权固定并校验最终 IPv4，拒绝公私混合 IPv4 解析，IPv6 维持关闭。CONNECT 桥不处理 HTTP 重定向，客户端必须将新目标重新交给同一受控代理。IP ACL 无法在共享 CDN 地址上鉴别 TLS 应用域名，域名限制不可用来代替最终出口 ACL。

## 单次连接关联

WSS v1 的 `hello` 可选 `attempt_id`。支持该字段的 Core 为每条 WSS 连接生成独立的 128 位随机值，编码为 32 个小写十六进制字符。服务端在鉴权成功后使用合法值。旧版省略或格式不符时，服务端生成随机值。该字段仅用于诊断，响应和鉴权协议保持原格式。

Unix 桥接受可选的 `X-Flops-Attempt-ID` CONNECT 请求头。WSS 服务默认使用旧版 CONNECT 格式。确认同一 Unix socket 上的桥已支持该头后，才在 WSS 服务环境中启用 `FLOPS_MEMBER_PROXY_UNIX_ATTEMPT_ID=1`。回环 HTTP 上游仍使用原格式。升级可先独立启动支持新旧请求的 Unix 桥，通过已验证的 socket 切换流程让已有连接自然结束。启用 WSS 透传须另行安排可保留在途会话的 ASGI 交接。

后端随常规 worker 部署启用观测，沿用 `logs/device-attribution.jsonl` 的路径配置及轮转策略。用随机 `worker_id` 关联 `worker_started`、`worker_stopped` 和同代会员 WSS。用随机 `connection` 配对 `member_wss_connected`、`member_wss_ready` 和 `member_wss_terminated`。终止记录含最后阶段、固定结果、关闭码及其来源。鉴权完成后用 `attempt_id` 对照 Unix 桥日志。新增事件只记录诊断所需的标识和状态。

`1012` 表示观察到 service restart 关闭码。结合相同 `worker_id` 停止和下一代启动事件核实是否伴随 worker 换代，并用部署记录区分热更新和手动重启。`1006` 表示异常关闭，`1005` 表示未获得关闭状态，具体原因可未知。`resolve`、`unix_dial`、`proxy_dial` 和 `upstream_connect` 用于区分建立隧道时失败的阶段。强制结束进程时可能缺少终止或停止事件。

现有 Clash 连接匹配使用桥到 Clash 的临时源端口，仅在进程内判断。若取得 tracker，桥以同一关联号记录匹配结果。跟踪缺失时，现有 Clash 日志仍无法与该号直接配对。会员 WSS 目前写入 `task_attribution=unknown`。任务与隧道的确定归属需要执行端识别发起 CONNECT 的任务，并把任务与尝试 ID 的映射写入可对照的诊断记录。


## Codex 受限认证解析

Unix 上游部署可设置 `FLOPS_MEMBER_PROXY_AUTHENTICATED_CODEX_DNS=1`。该选项默认关闭，只覆盖 Core 内置的两个 Codex 预检入口。启用后，解析请求经同一 Unix CONNECT 桥连接固定公网解析服务，并严格校验解析服务证书链和名称。仅接受对应查询的完整 A 响应，候选 IPv4 仍需通过已有的全部公网和拒绝网段检查，业务连接仍向 Unix 桥提交数字地址并由设备校验目标 TLS。

解析服务不可用、回复格式异常或候选地址违反策略时失败关闭。启用和关闭均需替换 ASGI worker。上线前以隔离环境验证受信和拒绝场景，生产验收使用脱敏的固定结果及随机尝试 ID。此选项不修改 Clash 选线。

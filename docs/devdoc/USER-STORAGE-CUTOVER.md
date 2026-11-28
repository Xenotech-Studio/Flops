# 用户存储切换

当前 Flops 的用户资料、邮箱和手机索引走 Redis。SQLite 的 users 和 access_tokens 是历史导入及尽力双写的结果。对话存储用 SQLite 事务并通过 `infra.sqlite.after_commit` 发布 Redis 索引。用户存储需要额外处理进程在提交后退出、多个发布者交错以及邻接服务继续直写 Redis。

## 现有行为与接入范围

- Flops 的 `auth_system/api.py` 处理注册、邮箱和手机换绑、找回密码。通用 `user_system/user_apis.py` 处理资料、旧登录、改密、删除与设备令牌。SRP 通过 `auth_system/session_store.py` 接入 Flops，找回密码还直接调用 `set_srp_credentials`。
- `admin_system/api.py` 包含建号、用户列表和多种直接资料读写。`server.py` 也直接读用户记录。四个在运行的邻接服务 FlowDoc、FlowDrive、FlowTask、GitDoc 各自注册了通用用户路由，本地版本有资料、旧密码和删除写入。运行目录、路由注册和用户 Redis 配置已确认。五个服务使用相同的本机 Redis 逻辑库 7。FlowTask 主入口还在 DB 7 直接查资料，另有 `alt.py` 旧写入口，需确认它的挂载状态。GitDoc 的 Git 业务入口还在 DB 17 使用同形资料键，ACL 设计须兼容该路径。Flops 发布子系统和执行器共享也直接读资料。上线前还须核定反代路由和其余脚本写入者。
- 当前删除执行业务钩子，移除活记录及其列表成员，并保留 `user_deleted:{id}`。这段删除代码不清理邮箱、手机索引或令牌。存档与活记录可同时存在。保留当前注册、重注册、查找和钩子行为需要为这些历史状态建立用例，并明确哪些索引占用必须延续。
- 令牌校验查 Redis 主令牌键，反查键须由主键确认。切换期间保持现有令牌存储和 TTL。历史 SQL 令牌行不得用于回填、缓存重建或回滚恢复会话。

## 实现要求

`auth_system/data/user_mutation.py` 提供事务、资料版本、删除存档和持久发布待办，目前供隔离验证。上线前须实现联系方式占用、历史删除存档导入、联系方式索引发布和跨服务调用接入。

1. 四个邻接服务和 Flops 的所有资料写入汇聚到由 Flops 提供的受认证内部入口。入口执行创建、更新、绑定、凭据变更及删除等操作，并校验调用方与操作范围。外部路由保留契约。切换后通过独立 Redis 身份和 ACL 禁止其他身份改资料键、删除存档、列表及联系方式索引，包含事务和脚本路径。公共入口暴露范围或授权行为有冲突时，切换前单独确认。
2. SQLite 使用独立版本号和事务化迁移。资料、规范化联系方式的唯一占用、删除存档及待发布版本在同一 `BEGIN IMMEDIATE` 事务内更新。注册用 INSERT 保证竞争下只有一个成功，资料更新在事务内重读并应用字段变更。改密和 SRP 校验携带读到的凭据版本，避免旧证明在并发改密后通过。保留原始密钥封装、字段缺失与显式 null 的区别。
3. SQLite 提交后用持久待发布记录重试。Redis 在同一次原子发布内比较记录版本，并设置或删除资料、列表和相关索引。联系方式转移还需校验索引版本及旧所有者，晚到的发布不得覆盖新所有者。Redis 恢复或重建时从 SQL 重新生成兼容镜像，并清理已删除键。Flops 认证与唯一性读取使用 SQL，兼容读取方在切换前迁到能识别镜像延迟的服务入口。单靠提交回调无法恢复提交后崩溃。
4. 钩子逐个核对副作用和可重试性。事务失败时不得发布镜像。提交成功、Redis 发布失败时保留待发布记录，重启后补发。对删除与重注册分别验证钩子顺序、索引占用、旧令牌与会话行为。
5. 干跑使用受限快照。以 `user_storage_preflight.inspect_user_storage` 比较 SQLite 文件和 Redis 快照客户端，只返回计数。活 Redis 的 SCAN 结果只能用于初查。仅 Redis、仅 SQL、密钥或资料冲突、删除存档、索引冲突均须逐项裁决。脱离工单的汇总不得含账号、联系方式或令牌。令牌报告只比较主键覆盖范围。

## 生产切换与回滚

由部署协调方核对各运行版本、写入通道和冻结窗口。备份 SQLite 一致性快照及相关 Redis 状态，用受限账户和目录、权限 0600、受控密钥加密，实际验证解密和隔离恢复。保留原始冲突记录，避免把旧密钥封装覆盖到当前活账号。

先验证全部调用方版本、路由、写入权限及回滚版本。协调方冻结相关写入并排空在途请求后重新取快照，执行干跑，核对经审批的差异清单及版本。再由协调方执行事务迁移，校验资料及索引，发布镜像并逐项验收注册、登录、SRP/改密、管理员创建与列表、资料更新、删除与重注册、邮箱手机换绑及四服务读取，最后恢复写入。验证旧身份写入被拒绝，Redis 不可用时 SQL 读写和恢复路径符合新契约。恢复写入前须确认没有未裁决差异和无法发布的版本。

开放写入前可回到切换前一致状态。开放后先冻结并排空队列，将切换期间 SQL 中新增和改动的资料、删除和索引变更按版本反映到 Redis，校验后才恢复旧服务入口。回滚时保留当前 Redis 令牌状态和有效期，禁止用旧快照复活已撤销会话。存在无法反向转换的记录或队列未收敛时保持冻结，由协调方裁决。

## 路由接入与运行端口

认证路由可通过 `register_auth_verify_routes(..., sqlite_accounts=True)` 注入 SQLite，用于隔离验收。覆盖自助建号、邮箱及手机归属查询与绑定、找回密码。管理员创建可由隔离应用设置 `app.state.sqlite_accounts`，管理员列表本来读取 SQLite。SRP 用 `SQLiteSessionStore` 注入现有路由，挑战仍在 Redis，校验与资料更新检查版本。令牌继续走当前 Redis 签发和校验逻辑。生产应用尚未启用这些接线。

联系人归属有独立的 SQLite 唯一键。换绑只释放该账号持有的旧索引，删除保留旧索引占用，和现行重注册约束相容。Redis 联系人发布从当前 SQL 所有者生成，失败保留待发布行。迁移前需逐项导入已裁决的索引占用，包括无活资料的历史索引。禁止用资料字段推导并覆盖已存在的归属。启用 SQL 模式时，启动并持续调度 Redis 镜像重放。

已核运行端口 FlowDoc 9993、Flops 9994、FlowDrive 9995、GitDoc 9996、FlowTask 9999。五个服务均以 reload 运行。本机无代理只读请求通过各实例的 OpenAPI 和 OPTIONS 验证了资料更新、旧改密、删除和 SRP 路由确实挂载。兄弟仓现有未提交工作仍在生产检出中。

收口需要逐个服务保留原路由和钩子，并让变更请求通过受认证内部调用提交到 Flops。仅在反代重定向路径无法约束直接调用后端端口或服务内写入。应先以隔离服务实例联调转发和失败，再按账号键及 Redis 身份拒绝旧写路径，同时验证 GitDoc DB 17 业务同名键。生产授权切换由部署协调方执行。

通用路由通过 `register_user_apis` 的可选 `profile_store` 协议接入 SQL。隔离测试用 `SQLiteSessionStore` 提供资料、列表、旧登录、旧改密和删除实现，并保留旧删除钩子、存档和 Redis 令牌行为。账号接线需整组启用。`server.py` 默认保持原路径，`FLOPS_SQLITE_ACCOUNTS=1` 为整组接线的切换开关。只有在联系人及资料导入完成、所有旧写入收口、发布与回滚验收完成后才部署该设置。现有业务直接读 Redis 的路径需要迁移到统一读入口或明确接受镜像延迟。

生产 Redis 实测为 6.0.16，抽查时 DB 7 连接均使用默认身份。按键分别给读写权限是 Redis 7.0 功能，见 [Redis ACL 文档](https://redis.io/docs/latest/management/security/acl/)。现有版本可以保留，但须拆出账号只读连接和业务写连接，后者用明确允许的业务键空间，账号键只给统一写入身份。GitDoc 的 DB 17 同形键需先改命名空间或拆到隔离实例。换身份之后先验证默认连接、事务、脚本和临时运维入口均无法写账号键。

`import_approved_accounts` 接收带预期旧值的资料和联系人决策，校验任一不符则回滚整批，提交后再镜像。隔离演练覆盖提交前撤销、重放和 Redis 会话 TTL 保持。历史删除存档也需单独审批，可随同导入。完整切换还需开放写入后的逆向回滚工具。

FlowDoc 和 FlowDrive 的通用路由未注册用户变更钩子。FlowTask 建号、资料更新后创建个人项目并写 `user_projects:`，这个业务写入应留在业务连接。GitDoc 建号与资料更新也初始化个人项目，删除钩子在删账号前清理 DB 17 的仓库数据。因此跨服务接线应保留请求来源和钩子顺序，先在隔离环境验证故障重试与幂等行为，再调整路由。Redis 6 拆分身份已用隔离 Redis 验证，账号只读连接仍可查询资料，业务写连接仍可更新业务键，直接或事务修改账号键均被拒绝。

## 兄弟服务写入口与回滚门槛

`account_peer_router` 提供独立的内部写入口。凭据按服务绑定，监听端须限制为本机内部访问。现有公开路由的认证与密码处理应留在所属服务。更新可携带 SQLite 版本，失配时拒绝覆盖。删除先由中央入口在 SQL 写锁下运行来源服务的删除前钩子，钩子失败时保留账号。建号或更新提交后可运行来源服务的初始化钩子。生产尚未挂载内部端点、发放凭据或改接公开路由。

四个服务当前固定的旧用户系统版本与 Flops 存在真实协议差异。兄弟服务的通用资料写入口保留明文密码路径，Flops 的同名入口会派生 SRP。旧版本的资料响应屏蔽字段和 SRP 响应也存在差异。接线时须保留每个服务原来的公开处理逻辑，在其完成校验、字段转换后调用内部存储入口。直接代理到 Flops 同名公开路由会改变这些行为。

Redis ACL 能拒绝旧路由的共享资料写入，但 GitDoc 的旧删除路由会先执行 DB 17 的仓库清理，再尝试删除账号键。因此 GitDoc 必须先在应用路由层停用旧写路径，随后再下发 Redis 权限。GitDoc 的仓库键与账号键同以 `user:` 开头，Redis ACL 的键规则跨逻辑库。须改仓库键命名空间或使用独立 Redis 实例，才能对允许冒号的历史通用账号 ID 提供可靠约束。

开放写入后的回滚用当前 SQLite 修订重放 Redis 镜像，再调用 `verify_rollback_image` 验证整个已对账目录。它检查资料、存档、列表和联系人归属，发现未裁决的目录成员、修订待发布或镜像偏差即阻止切换。隔离验收包含切换后新建和删除、镜像回放、会话 TTL 保留及已撤销会话继续缺失。真实回滚之前由部署协调方排空写入和镜像任务，验收通过后再让旧路径取得写权限。

## 写路由接线与部署配置

四个兄弟服务的 `account_transport` 固定同一桥接模块版本，各自原有 `user_system` 固定版本保持独立。配置 `FLOPS_ACCOUNT_PEER_URL` 后，原公开路由仍完成请求校验、密码处理及响应序列化。桥接仅把资料读取和资料变更传给中心，旧 Redis 会话仍走原命名空间。SRP 挑战绑定资料版本并单次消费，切换时未完成的旧挑战须重新发起。资料写入使用 SQLite 版本比较，服务间竞争时旧版本得到 409。

Flops 使用 `FLOPS_SQLITE_ACCOUNTS=1`、具名 `FLOPS_USER_REDIS_URL` 和 `FLOPS_ACCOUNT_PEERS` JSON 对象启用内部端点。具名连接用于账号镜像与已有 Redis 运行态。键为 `flowdoc`、`flowdrive`、`flowtask`、`gitdoc`，各项提供 `secret`，GitDoc 项另提供 `cleanup_url` 和 `cleanup_secret`。URL 指向仅本机可访问的 GitDoc `/internal/account-resource-cleanup`，两个凭据独立。兄弟服务配置 `FLOPS_ACCOUNT_PEER_SECRET`、`FLOPS_ACCOUNT_READER_REDIS_URL`、`FLOPS_ACCOUNT_SESSION_REDIS_URL` 和各自的业务 Redis URL。账号读身份只读资料，令牌身份可更新令牌和挑战键，业务身份仅写其原有业务键。FlowDrive 会话连接还承担原有根目录映射和上传进度键，按实际使用模式授予权限。生产默认保持原路径。

GitDoc 桥接模式的公开删除要求有效的本人 Bearer 会话。Flops 在提交墓碑及待清理记录后才调用 GitDoc。未清理完成时拒绝重建同 ID，后台可重试。GitDoc 在一个 Redis 事务内删除仓库键并记清理版本，回调迟到或确认丢失时同版本不再执行。GitDoc 的仓库写入保留获准时的账号版本。Redis 清理版本拒绝删除前已经获准但迟到的写入，活动计数让清理与扫描期间的新写入冲突时重试。业务身份需访问 `account_cleanup_revision:*` 和 `account_resource_activity:*`，并允许事务内的 `INCRBY`。GitDoc 业务数据保留原 DB 17 键形，通过独立 Redis 实例隔开，启动校验比较 Redis 实例身份。生产须先准备独立实例和经裁决的业务快照，再配置 `GITDOC_BUSINESS_REDIS_URL`。回切保留该业务连接，关闭 `FLOPS_ACCOUNT_PEER_URL` 并设置指向原 DB 7 的具名 `FLOPS_LEGACY_ACCOUNT_REDIS_URL`。GitDoc 在桥接和具名回切启动时都校验业务实例与账号实例的 Redis 实例标识。

`scripts/account_peer_harness.py` 对四个隔离克隆分别跑真实 HTTP 与 Redis ACL 验收。脚本使用独立 SQLite、账号 Redis，并为 GitDoc 启动第二个临时 Redis。它验证资料创建与修改、真实 SRP 登录和改密、删除、直接 Redis 写入被拒绝、仓库清理失败重试及回滚镜像。开放写入回切前，须通过目录与待清理队列检查，并保留当前 Redis 会话状态。


Flops 和 GitDoc 上述具名 Redis URL 支持对应的 `_FILE` 环境变量。部署可通过受保护的运行时凭据文件传递 URL。每个设置只选环境值或文件路径之一，凭据不放入命令行、仓库或验收日志。回切时由部署方继续封住 GitDoc 的旧公开删除口，直到删除路径的授权和仓库清理策略获准。

`scripts/named_account_authority_harness.py` 验证真实 Flops 入口在默认身份无写权限时通过具名身份生成镜像。`scripts/account_peer_harness.py` 的 GitDoc 场景通过实际启动配置回切，保留 ACL、独立业务 Redis 与旧会话。


FlowDoc、FlowDrive 与 FlowTask 的具名回切同样关闭 `FLOPS_ACCOUNT_PEER_URL`，保留各业务 Redis URL，通过 `FLOPS_LEGACY_ACCOUNT_REDIS_URL_FILE` 选择原 DB 7 账号与会话。FlowDrive 的旧根目录映射也使用该具名连接，需给原 `user_root:*` 和实际上传进度键授权。FlowTask 的业务写和账号查询继续走各自连接。回切不得通过恢复默认身份的写权限实现。

隔离验收由 `scripts/full_authority_acl_harness.py` 执行完整 Flops lifespan，并使用真实具名 Redis ACL；它阻断 TCP 外联，验证本地账号、会话、对话、ChatV2 运行登记和启动工作器。URL 选择 DB 7 的具名身份需要 `SELECT`。该测试角色用于隔离验收，不能作为生产键白名单。双服务公开并发探针为 `scripts/cross_service_account_harness.py`。四服务探针还验证原会话在回切后真实重新认证，以及 GitDoc 独立业务 Redis 的持久化恢复。GitDoc 演练以 AOF 测试崩溃后的数据、ACL 与清理回执，生产原共享 Redis 的 RDB 仍受快照恢复点约束。

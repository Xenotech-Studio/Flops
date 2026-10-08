# Flops 全局 LLM 性能统计系统 — 技术规划

> 状态：待用户确认。本文只做规划，不含实现代码。
> 目标：一套**全局**（跨所有用户/对话）的 LLM 性能指标统计系统，支持两条更新路径——
> ① 实时增量 worker（独立线程，不阻塞主循环/agent run）；② 手动触发的全量重算（消除累积误差）。
> 核心约束：统计**算法**与**采集/入库/合并框架**彻底解耦，加新指标只“注册”不改框架。

---

## 0. 关键调研结论（决定架构的事实）

| 事实 | 出处 | 对设计的影响 |
|---|---|---|
| 每步 LLM meta 已成型：model / prompt_tokens / completion_tokens / **cached_tokens** / **cache_hit_rate** / **time_to_first_token_ms** / thinking_time_ms / text_generation_ms / finish_reason / duration_ms / **step(1-based)** | `backend/agent/usage_system/metering.py:189` `build_llm_call_meta()` | 我们要的原始量**已全部现成**，不必新采集。TTFT 与 cache 命中都在 meta 里。 |
| meta 挂到 assistant 消息 `metadata.llm` | `flops_runner.py:1193` `_assistant_with_reasoning()` / `run_finalize.py:92` | 每步观测天然落库、可回溯。 |
| run 结束点，run 内**全部**步骤的 meta 仍在作用域 | `flops_runner.py:1625` `_finish_run()`（由 `on_loop_end()@3179` 调用） | **生产者（入队）唯一最佳挂点**：这里能一次拿到整 run 的 N 步 meta + `usage_session.to_dict()`。 |
| `metadata.llm` 在加密对话里也是**明文**（SQLite `messages.metadata_json`，不加密；加密的只有 content/tool_calls/reasoning） | `backend/agent/conversation_system/data/message.py` / `message_crypto.py` | **全量重算无需 K_conv、无需解密**，纯 `SELECT metadata_json ...` 扫描即可。这是全量重算可行的前提。 |
| 消息有 `run_id`、`msg_index`、`created_at`(float epoch，已建索引 `idx_msg_created`) | `backend/agent/conversation_system/data/message.py` / `hybrid_store.py` | 重算能按 run 分组、按时间切割、按序识别“首步 vs 非首步”。 |
| 服务器**单进程**：`uvicorn server:app --reload`，无 `--workers` | `start.sh:8` | 用户设想的“内存队列 + 独立线程”**成立**，无多进程写竞争。 |
| SQLite 连接**按线程隔离**：`threading.local()` + `check_same_thread=False` + autocommit，另有 `transaction` 助手 | `backend/infra/sqlite.py:26,42,55` | worker 线程调用 `get_conn()` 自动拿到**自己的**连接；原子换表用 `transaction`。零跨线程连接隐患。 |
| 现成的独立后台消费者范式 | `backend/subsystems/tts_system/audio_broker.py:336/345`（asyncio.Queue+worker）、`backend/flops_agent/src/flops_agent/seams/inbox.py`（producer/consumer） | worker 线程主循环可照抄这套“取一个→处理→异常不外溢”骨架。 |
| Admin 路由 late-bound 注入 + 鉴权转发桩；改前必跑校验 | `backend/subsystems/admin_system/api.py`（`register_admin_routes()`）、`scripts/check_admin_deps.py`、注入点 `server.py:15174` | 新增 `GET/POST /api/admin/llm_stats*` 按此范式，`ADMIN_USER_IDS` 校验。 |
| 前端 Admin 页 + 现成 echarts 图表组件 | `FlopsWeb/src/pages/Admin.jsx`（tab 体系 3294-3392 / loaderByTab 1637）、`FlopsWeb/src/flowdoc-editor-core/flowbase/ChartRenderer.jsx`（echarts bar/line/pie） | 新 tab + 折线图直接复用；记得 changelog + `yarn build`。 |

---

## 1. 架构总览（文字架构图）

```
                          [ agent run 主循环 / 事件循环 —— 绝不阻塞 ]
                                          │
  run 结束: _finish_run()  flops_runner.py:1625
      └─ 从 final_messages(filter run_id) 抽取整 run 的步骤 meta
         + 请求开始时算好的 cooldown_seconds
         └─ 构造 RunStatsEvent（纯数据、极小）
            └─ stats_queue.put_nowait(event)   ← O(1)、线程安全、非阻塞
                                          │
   ─────────────────────────────────────┼─────────────────────────────────────
                                          ▼
              [ 独立 daemon 线程：StatsWorker（唯一写者）]
   queue.Queue (thread-safe, 单消费者 ⇒ 天然串行化“多对话不同时读写”)
      loop: ev = q.get()
        ├─ 普通事件:  for spec in REGISTRY:  obs = spec.extract(ev)
        │                 for o in obs: live_agg[spec.key][o.dims].observe(o.value)
        │             周期性/批量 write-through → SQLite 表 llm_stat_agg
        ├─ 控制消息 RECOMPUTE_START(T):  进入 tee 模式，另存 A_new（≥T 的 run）
        └─ 控制消息 RECOMPUTE_INSTALL(A_hist):
                 final = A_hist ⊕ A_new   （幺半群合并，精确）
                 事务内原子换表覆盖 llm_stat_agg，退出 tee 模式
                                          │
   ─────────────────────────────────────┼─────────────────────────────────────
        [ 全量重算任务（后台，只读扫描，自带 SQLite 连接）]
   Admin POST 触发 → 记 T=now → 向 queue 投 RECOMPUTE_START(T)
      → SELECT metadata_json,run_id,role,created_at FROM messages WHERE created_at<T
        按 run_id 分组 → 复用同一套 spec.extract() 聚合成 A_hist
      → 向 queue 投 RECOMPUTE_INSTALL(A_hist)（worker 完成合并+换表）
                                          │
   ─────────────────────────────────────┼─────────────────────────────────────
        [ Admin 读侧 ]  GET /api/admin/llm_stats?days=N
   SELECT ... WHERE date∈范围 → 按非 date 维度合并 accumulator → summarize()
      → FlopsWeb Admin “LLM 性能统计” tab：per-model TTFT 时序 + cooldown 命中率曲线
```

**要点**
- 生产者（run 结束挂点）只做一次内存 `put_nowait`，绝不碰 Redis/SQLite/网络 → **主循环零额外延迟**。
- 消费者是**唯一写者**，队列串行化 ⇒ 用户说的“确保多个对话不会同时读写”自动满足，无需额外锁。
- 增量路径与全量重算路径**共用同一份 `spec.extract()` + accumulator 代码**，只是“驱动源”不同（一个来自队列单 run，一个来自 SQLite 全表）。⇒ 全量重算天然是增量路径的**对照校验**，这正是“消除累积误差”的意义。

---

## 2. 数据结构

### 2.1 生产者事件 `RunStatsEvent`（内存对象，仅在进程内传递）
```
RunStatsEvent = {
  run_id: str,
  finished_at: float,          # epoch
  gap_seconds: float | None,   # “距上一次工作的时间”= 本 run 开始 - 上一次活动(见 §5)
  model_default: str,
  steps: [                     # 按 run 内顺序
    { idx: int,                # 0=首步
      model: str,
      ttft_ms: int | None,
      prompt_tokens: int,
      cached_tokens: int,
      cache_hit_rate: float | None,
      thinking_time_ms: int | None,
      finish_reason: str | None },
    ...
  ]
}
```
> 只搬**统计所需标量**，不搬消息正文；事件极小，入队开销可忽略。

### 2.2 可合并聚合体（accumulator）——统一为**幺半群** monoid
所有指标的聚合表示都实现同一接口：`identity()` / `observe(acc, value)` / `merge(a, b)` / `summarize(acc)->dict`。
合并必须**满足结合律+交换律+有单位元**——这是增量合并与全量重算结果一致的数学保证。

| 类型 | 内部字段 | observe | merge | summarize |
|---|---|---|---|---|
| `Counter` | `{n}` | n+=1 | n1+n2 | {count} |
| `RateCounter`（命中率/miss 率） | `{num, den}` | den+=1; num+=v(0/1) | 逐项相加 | {rate=num/den, num, den} |
| `Welford`（均值/方差，即用户说的“总数-平均数”，附带方差） | `{n, mean, M2}` | Welford 单点更新 | Chan 并行合并公式 | {count, mean, std} |
| `Histogram`（分位数 P50/P90/P99） | `{edges 固定, buckets[], under, over, n}` | 落桶 +1 | **逐桶相加** | {p50,p90,p99,count}（桶内插值） |

**分位数选型建议：固定边界的对数刻度直方图（log-scale histogram）**，理由：
- 逐桶相加 ⇒ **精确可合并**、**精确可重算**（满足幺半群，和均值不同，分位数无法从“总数-平均数”合并）；
- 零外部依赖、可人肉查看、可长期存；
- TTFT 跨度大（几十 ms ~ 几十 s），用对数桶（如 5ms 起、公比 ~1.15，~60 个桶到 300s）在关心的低延迟段分辨率足够。
- 备选：**DDSketch**（相对误差有界，本质就是带误差保证的对数桶直方图）——若未来要严格的尾部分位数精度再升级；**t-digest** 也可合并但实现更重、可解释性差，暂不建议。

### 2.3 入库表（SQLite，新表，与 messages 同库便于重算读）
```
CREATE TABLE llm_stat_agg (
  metric_key TEXT NOT NULL,     -- 指标注册表 key，如 'first_ttft'
  dims       TEXT NOT NULL,     -- 规范化 JSON 维度，如 {"model":"...","date":"2026-08-30"}
  agg_type   TEXT NOT NULL,     -- 'histogram'|'welford'|'rate'|'counter'
  agg_json   TEXT NOT NULL,     -- 序列化的 accumulator
  updated_at REAL NOT NULL,
  PRIMARY KEY (metric_key, dims)
);
-- 换表用同结构 llm_stat_agg_staging，重算完成后事务内 DELETE+INSERT 交换
```
**存储选型：SQLite 新表（主）**，而非 Redis。理由：
- 全局聚合数据量**很小**（指标数 × 模型数 × 天数 × 桶维度 ≈ 数千行小对象）；
- 查询是“近 N 天按模型”有界扫描，SQL 天然合适；
- 全量重算要求**原子覆盖**——SQLite 事务内 staging 换表一步到位，Redis 多 key 换入无原子性；
- 与 `messages`（重算数据源）同库，重算零跨库；
- 服务重启后干净持久（见风险 §7 的 `--reload` 丢队列问题——落库频繁即可）。
- （可选）把最近若干天的 summarize 结果镜像一份到 Redis 供 Admin 秒开，非必需。

### 2.4 维度（dims）约定
- 通用维度：`model`、`date`（YYYY-MM-DD，UTC）。按 `date` 分桶 ⇒ 读侧既能出时序、又能跨天 rollup 出总量；也便于保留策略。
- cooldown 指标额外维度：`cooldown_bucket`（见 §3）。
- 读侧 rollup：把 `date` 之外的维度做 accumulator 合并即得区间总量。

---

## 3. 指标体系与解耦（注册表设计）

### 3.1 MetricSpec（注册即扩展的核心）
```
MetricSpec = {
  key: str,                       # 唯一标识，同时是存储 metric_key
  agg_type: 'histogram'|'welford'|'rate'|'counter',
  histogram_edges?: [...],        # 直方图类需给桶边界
  extract(ev: RunStatsEvent) -> list[Observation],
}
Observation = { dims: dict, value: number }
```
框架（worker + 重算 + 读侧）**完全泛型**地遍历 `REGISTRY`：调 `extract` 拿观测 → 按 dims 找 accumulator → `observe` → 落库/合并/summarize。
**加新指标 = 往 REGISTRY 追加一个 MetricSpec**，框架、存储、重算、Admin 读侧全部零改动。

### 3.2 首批三个指标（覆盖用户明确需求）
| key | agg_type | extract 逻辑 | dims | 含义 |
|---|---|---|---|---|
| `first_ttft` | histogram + welford* | 取 `steps[0].ttft_ms` | {model, date} | 一轮工作**首个回复**的 TTFT（大概率 cache miss 的延迟画像） |
| `nonfirst_ttft` | histogram + welford* | 取 `steps[1:]` 每步 `ttft_ms` | {model, date} | 非首次调用的 TTFT（大概率 cache hit 的延迟画像） |
| `cache_miss_by_cooldown` | rate | 首步：`value = 1 if steps[0].cached_tokens==0 and prompt_tokens>0 else 0` | {model, date, cooldown_bucket} | 不同“距上次工作时间”对应的 cache miss 率（TTL 衰减曲线） |

> \* 一个逻辑指标可绑定**多个 accumulator**（直方图出分位数、Welford 出均值/方差）；实现上可为 `first_ttft` 注册两条 spec（`first_ttft.hist` / `first_ttft.mean`）或让一个 spec 挂多 accumulator。建议前者，保持 accumulator 与 metric_key 一一对应，最简单。

**关于 cache miss 判定的重要澄清**：用户原话“首个回复 TTFT ≈ cache miss、非首次 ≈ cache hit”是**延迟侧的经验推断**。但 meta 里**已有 provider 上报的 `cached_tokens`/`cache_hit_rate`**，所以 `cache_miss_by_cooldown` 直接用真实 cache 命中数据判定（比 TTFT 反推更可靠）。两者是**正交**的：TTFT 直方图刻画“延迟”，cache-miss-rate 刻画“命中”。注意部分 provider 不上报 cache 字段 → 该指标只在有 cache 统计的模型上有效，需按 model 分段并在 summarize 标注样本量。

### 3.3 cooldown 分桶（对数近似）
`<1min, 1–5min, 5–15min, 15–60min, 1–6h, 6–24h, >24h`（7 桶）——覆盖各家 prefix cache TTL（分钟级）到“完全冷启动”（小时级）的衰减区间。桶边界作为常量，增量与重算共用。

---

## 4. 全量重算流程（消除累积误差）

**触发**：Admin 后台按钮 → `POST /api/admin/llm_stats/recompute`。记 `T = now`，状态置 `running`（存进度）。

**队列即同步原语**（无需额外锁，因 worker 是唯一写者、串行处理）：
1. 向 `stats_queue` 投 `RECOMPUTE_START(T)`。worker 收到后进入 **tee 模式**：此后凡 run 完成事件，除正常并入 live_agg 外，另并入独立的 `A_new`，并记录其 `run_id` 入 `covered_since_T`。
2. 重算任务（独立协程/线程，自带 SQLite 连接，**只读**）：
   `SELECT run_id, role, created_at, metadata_json FROM messages WHERE created_at < T ORDER BY run_id, msg_index`
   → 按 `run_id` 分组，每组组装成与 §2.1 同构的“伪 RunStatsEvent” → **复用 `spec.extract()`** 聚合出 `A_hist`。
3. 重算完成 → 向 `stats_queue` 投 `RECOMPUTE_INSTALL(A_hist)`。worker 在**同一线程内**顺序处理该消息：`final = A_hist ⊕ A_new`（幺半群精确合并）→ `transaction`（`backend/infra/sqlite.py`）内 `DELETE FROM llm_stat_agg; INSERT ... FROM staging` 原子换表 → 退出 tee 模式、清 `A_new`/`covered_since_T`、状态置 `done`。

**为什么用队列的两条控制消息**：`RECOMPUTE_START` 与 `RECOMPUTE_INSTALL` 都进同一条单消费者队列，天然与普通事件**保序**。tee 窗口 `[T, INSTALL]` 内新完成的 run 落在 `A_new`，历史（`<T`）落在 `A_hist`，合并即全量，**换表在 worker 自己线程里做 ⇒ 零跨线程竞态**。这精确实现用户说的“通知 worker 副本一份更新期间的新记录 / 结束后与其间新数据合并 / 最后覆盖旧记录”。

**边界与去重**：以 `run_id` 为切割单元。重算只并入 `max(created_at) < T` 的 run；tee 只并入 `≥T` 完成的 run。二者理论上互斥。残留毫秒级边界（某 run 末条消息 `<T` 但完成事件 `≥T`）可致个别 run 双计/漏计——鉴于重算是**低频维护操作、建议低峰触发**，单 run 误差在噪声内且下次重算自愈；如需绝对严格，可用 worker 上报的 `covered_since_T` 让重算显式排除这些 run_id（作为可选加固）。

---

## 5. cooldown（“距上次工作时间”）取数

- 定义：本 run 开始时刻 − 该对话上一次活动时刻。
- 取数时机**必须在请求开始时**捕获，早于本 run 把 `updated_at` 刷新（否则算成 0）。可用 `flops_runner` 请求起始处已有的 `request_start_time`（`flops_runner.py:2067`）与 `session.meta` 里的上一次 `updated_at`（`conversation["updated_at"]`，`flops_runner.py:1577` 处会被本 run 覆盖，故须在覆盖前读取并暂存到 runner 实例上，`_finish_run` 组装事件时读用）。
- 首个 run（无历史活动）标 `gap_seconds=None` → 归入 `>24h` 或单列“cold”桶。

---

## 6. 关键代码挂点汇总（现有 file:line）

| 用途 | 位置 | 说明 |
|---|---|---|
| 每步 meta 生成 | `backend/agent/usage_system/metering.py:189` `build_llm_call_meta()` | 原始量来源，无需改 |
| meta 落消息 | `flops_runner.py:1193` `_assistant_with_reasoning()` / `run_finalize.py:92` | 观测天然入库 |
| **生产者挂点** | `flops_runner.py:1625` `_finish_run()`（`on_loop_end()@3179` 后亦可） | 组装 RunStatsEvent 并 `put_nowait` |
| run 内步序/首步判定 | `messages[*].run_id` + `msg_index`；步计数 `runner.py:92 self.step` | 首步=该 run_id 首条 assistant |
| cooldown 取数 | `flops_runner.py:2067`(start ts) / `:1577`(updated_at 覆盖前读) | §5 |
| 逐 run 用量快照（可参考/旁挂） | `flops_runner.py:1749` `usage_session.to_dict()`，`usage_runs` append | 已有 run 级聚合，可复用其时机 |
| 独立 worker 范式 | `backend/subsystems/tts_system/audio_broker.py:336/345`；`seams/inbox.py` | 抄消费循环骨架 |
| SQLite 连接/事务 | `backend/infra/sqlite.py:42/55` `get_conn`/`transaction` | worker 线程自动独立连接；原子换表 |
| 全量重算数据源 | `messages.metadata_json`（明文）、`idx_msg_created`、`hybrid_store.get_conv_messages`/直接 SQL | 无需解密 |
| Admin 路由注入 | `backend/subsystems/admin_system/api.py` `register_admin_routes()`；注入点 `server.py:15174`；`scripts/check_admin_deps.py` | 新端点按此，提交前跑校验 |
| Admin 鉴权 | `admin.py` `get_current_user_id` 转发 + `ADMIN_USER_IDS` 校验 | 照抄现有端点 |
| 前端 Admin tab/加载 | `FlopsWeb/src/pages/Admin.jsx:3294`(tab)/`1637`(loaderByTab) | 加 “LLM 性能统计” tab |
| 前端图表 | `FlopsWeb/src/flowdoc-editor-core/flowbase/ChartRenderer.jsx`（echarts） | 折线/柱状复用 |
| 前端发版 | `FlopsWeb/changelog.json` + `yarn build`（nvm v20） | 别忘 |

**新增文件（建议）**：`backend/agent/usage_system/perf_stats/`（`accumulators.py` 幺半群、`registry.py` MetricSpec+首批指标、`worker.py` 线程+队列+控制消息、`store.py` SQLite 读写+换表、`recompute.py` 全量扫描）。与 metering 解耦、便于按需加指标。

---

## 7. 风险点

1. **`--reload` 丢队列/丢线程**（`start.sh:8`）：代码热重载会重建进程内内存队列与 daemon 线程，重载瞬间在途事件丢失。缓解：worker 高频 write-through（丢的只是极少数在途 run，全量重算可修）；避免长时间只攒不落。
2. **单进程假设**：当前 `uvicorn` 单进程成立；若将来加 `--workers>1`，多进程各自持内存队列+线程 ⇒ 多写者竞争 SQLite。缓解方向（届时再做）：队列换成 Redis list（LPUSH/BRPOP，跨进程+可持久），用 Redis 锁选举单一消费者。**本期按单进程内存队列实现，代码把“队列”抽象成接口，便于日后替换。**
3. **worker 线程内用同步 redis / SQLite**：SQLite 已线程安全（§0）；如需读 Redis，用 `redis_client_user`（`server.py:3093`，同步客户端）在**本 worker 线程**内直接调即可（同步 redis 只在 asyncio 事件循环里才会钉住 loop；worker 是独立 OS 线程，无此问题）。切勿从事件循环协程里同步调它。
4. **历史 meta 不完整**：早于 metering 上线的老消息可能无 `metadata.llm`，或某些 provider 无 `ttft`/`cached_tokens`。`extract()` 必须 null-safe，缺字段**跳过该观测**而非计 0；summarize 附样本量，避免“0ms/0% 假象”。
5. **cache 字段的 provider 差异**：`cache_miss_by_cooldown` 仅在上报 cache 统计的模型有效，须按 model 分段并标注覆盖度；勿把“无 cache 上报”当成“miss”。
6. **cooldown 取数时序**：必须在 `updated_at` 被本 run 覆盖**前**捕获上一次活动时间（§5），否则恒为 0。
7. **重算读放大**：全量扫 `messages` 是大表全读；`metadata_json` 明文可只 SELECT 需要列、按 `created_at` 索引分批/流式游标，避免一次性 load。重算限低峰、加进度上报与并发单例锁（防重复触发）。
8. **重算边界双计**：见 §4，低频维护操作可接受、下次自愈；需严格时用 `covered_since_T` 排除。
9. **admin 依赖注入**：新端点引用的 server 侧符号必须进 `register_admin_routes(**deps)`，提交前跑 `scripts/check_admin_deps.py`（否则运行期 NameError/503）。

---

## 8. 落地拆分（分阶段可独立交付）

### Phase 1 — 采集 + 队列 + worker + 基础指标（后端闭环）
- accumulators（Counter/RateCounter/Welford/Histogram）+ 幺半群接口 + 单测（合并结合律/交换律/单位元）。
- MetricSpec 注册表 + 首批 3 指标（`first_ttft` / `nonfirst_ttft` / `cache_miss_by_cooldown`）。
- SQLite `llm_stat_agg` 表 + store 读写。
- 生产者挂点（`_finish_run` 组装事件 `put_nowait`）+ cooldown 取数。
- StatsWorker 线程（启动、消费、批量 write-through、异常隔离）。
- 只读 `GET /api/admin/llm_stats?days=N`（返回 JSON，先不做前端）。
- **验收**：跑几轮真实对话 → 查库/查接口见到 per-model TTFT 分位数与 cooldown miss 率。
- **工作量估计**：~2–3 人日。

### Phase 2 — 全量重算 + Admin 触发
- `recompute.py`：SQLite 全表扫描、按 run_id 分组、复用 extract、产 `A_hist`。
- worker 控制消息 `RECOMPUTE_START` / `RECOMPUTE_INSTALL` + tee 模式 + staging 原子换表。
- `POST /api/admin/llm_stats/recompute` + 状态/进度查询端点 + 单例防重入锁。
- **验收**：造一批带已知 meta 的历史消息 → 增量结果与重算结果**逐 accumulator 一致**（这本身就是校验器）。
- **工作量估计**：~1.5–2 人日。

### Phase 3 — FlopsWeb Admin 展示页
- 新 tab “LLM 性能统计”：loaderByTab 接 `GET`，per-model TTFT 时序折线（echarts，复用 ChartRenderer 范式）、cooldown 分桶 cache-miss 曲线、首/非首 TTFT 分位数表；“重新计算”按钮接 `POST` + 进度回显。
- changelog.json + `yarn build`。
- **工作量估计**：~1.5–2 人日。

### （可选）Phase 4 — 加固
- 队列接口抽象化落地 Redis-list + 锁选举（为多进程/持久化铺路）；Redis 热读镜像；保留/清理策略（按 date 维度过期旧桶）。
- **工作量估计**：~1–2 人日。

---

## 9. 待用户确认的决策点
1. **存储**：采用 **SQLite 新表**为主（推荐），是否同意？（备选 Redis，见 §2.3 取舍）
2. **分位数表示**：采用**对数刻度固定桶直方图**（推荐，零依赖、精确可合并/重算），还是要 DDSketch/t-digest？
3. **cache miss 判定**：优先用 provider 真实 `cached_tokens`（推荐），TTFT 仅作延迟画像——认可这个正交划分吗？
4. **重算边界**：接受“低峰触发 + 个别 run 毫秒级边界误差、下次自愈”的务实方案，还是要 `covered_since_T` 严格去重？
5. **cooldown 分桶**边界（§3.3 的 7 桶）是否合适？
6. 是否按 Phase 1→2→3 顺序推进，先交付后端闭环再上前端？
```

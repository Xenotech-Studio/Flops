# 交接：flops_agent 重构现状

写于 2026-07-22。给接手的下一位（人或 agent）。读完这份 + `RUN_UNIFICATION.md`
就能直接开工，不必重新推导。

---

## 一句话现状

**内核有两代，生产跑的是第一代。** 第二代（白皮书那套实体）已建好、测试齐全、
示例可运行，**但一行没接进生产** —— 这就是 `chat_stream` 还有 1457 行、看起来不像
白皮书伪代码的原因。

```
第一代（生产在跑）    AgentLoop(llm, executor, hooks=…)
                     + _FlopsAgentHooks     1012 行  ┐
                     + _FlopsRunHooks        355 行  │ 产品逻辑塞在 ctx.scratch
                     + _build_chatv2_driver  840 行  │ 字典里，钩子按名取用
                     + ChatV2Run（产品自己实现的执行/订阅分离）┘

第二代（建好未接）    Runtime → Run → Runner + Session / Query / Agent / Database
                     17 个 e2e 用例 + docs/sample_product.py 可直接运行
```

## 数字（诚实版）

| | 重构前 | 现在 |
|---|---|---|
| `server.py` | 22617 行 | 15300 行 |
| `chat_stream` | 4370 行 | 1457 行 |

**但要分清三段**：

1. **4370 → ~1530**：删掉 2416 行内联 agent 循环、换成 `AgentLoop.run()`。最大的一刀，
   逐帧对拍零漂移。
2. **1534 → 1457**（2026-07-22 这一天，23 个 commit）：只减 77 行。这天搬的是 server.py
   的**其它部分**（执行端 ~950 行、技能安装、API 端点、记忆系统），不是 `chat_stream`。
3. **剩下的 1457 行**：大部分是产品在手工做 `Runtime`/`Session`/`Runner` 本该做的事。
   **不会因为再搬几个 helper 出去而变短** —— 必须换驱动方式。

---

## 下一步（唯一重要的事）

按 `RUN_UNIFICATION.md` 的九步走。前五步已完成（3~5 于 2026-07-22 下午）：

- ✅ 1. `FlopsRunner` 接上 13 个覆写点，原样委托现有钩子（`bc4e60b`）
- ✅ 2. Flops 专用 run 实现搬出内核包（`46d3ba3`）
- ✅ 3. 产品实现内核 `Database` 协议（`c46aaa3`）——
      `conversation_system/flops_database.py` + store.py 三个细粒度写原语
      （append/truncate/replace，共用 `_persist_one_message` 保证与全量重写
      单条写字节一致，O(改动条数) 不退化）。startup 已注入 `_kernel_database`，
      切换前 chat_v2 不经过它。坑已埋钉：`patch_meta` 必须剥离加密哨兵字段，
      否则 meta 回环会销毁 title 密文（见 `test_flops_database.py`）。
- ✅ 4. `ChatV2StreamCoalescer` 即内核 `Coalescer`（`2d57fd0`）—— 零改码，
      feed/flush 本就契合；`test_coalescer_kernel_protocol.py` 钉死游标按合并
      日志计、段边界重放不重不漏（防有人在它之外再合一层）。
- ✅ 5. Redis 取消意愿 → `run.stop()`（`5bf796a`）——
      `conversation_system/cancel_bridge.py`；探测异常不算取消（失败方向）。
      切换后在 chat_stream 里 `start_cancel_bridge(run, lambda: is_conversation_cancelled(...))` 即用。
- ✅ 6. `chat_stream` 换 `runtime.start()` + `run.subscribe(from_cursor)`（`7ab9675`，
      2026-07-22 下午）—— 执行/投递由内核 Run 承载：过渡期管道 Runner 把
      generate_response 的序列化帧 emit 进内核 run（内层 AgentLoop 原样保留，
      第 8 步再换真内核步循环）；`_v2_worker` / `ChatV2Run` 的 buffer+subscribers
      退出服务路径。产品外围收在 `conversation_system/kernel_chatv2.py`
      （`KernelChatV2Run`：is_active / worker_task / interrupted / from_redis /
      finish 落 store 标记 + v2_buffer_cursor 尾帧；`PersistingChatV2Coalescer`：
      合并单点 + Redis 落盘，内核 log 与跨进程 buffer 同源同游标）。内核 Runtime
      新增 `run_class` 注入点。取消双入口：run.stop() + Redis 键直读。
- ✅ 7. golden 11 场景逐帧一致；订阅侧另有新旧 Run 四路逐字节对拍
      （`test_kernel_chatv2_run.py`）。生产已热重载实跑本路径。
- 🔶 8. **大部完成（2026-07-22 晚，批次 1~9，`328e10f`..`2d07a4c`）**。
      步循环本体已移植进 `FlopsRunner.run_events()`（AgentLoop.run 忠实移植，
      生产由它驱动，server.py 不再 import AgentLoop）；`_FlopsRunHooks` 13 条
      驱动钩子体 + `_FlopsAgentHooks` 大部（帧发射 6 条、门禁/整形、finalize、
      on_turn_end、before_step Phase-5.C 双桥接、after_execute 兜底、_block_wait、
      build_assistant_message）全部搬成 FlopsRunner `_h_*` 方法体并从钩子类删除；
      随迁搬家：finalize_exec_terminal_result → common.terminal_normalize、
      CHAT_INTERRUPT_MARK / pending_tool_calls_key / executor-resume contextvars /
      _format_ask_answers_for_subagent → flops_runner（server 旧名重绑同一对象，
      **contextvar 读写必须同源**）。测试从 AST 抽取逐个改指真模块。
      **还剩**：
      - ✅ build_request 已迁（`d3c81dc`，_build_completion_kw）；三依赖簇已按簇
        搬入 llm_system（`a4ed17d`：request_log / vision_caps 读写同模块 / wire_prep）。
      - `generate_response` 内嵌 `_assistant_with_reasoning` 闭包与
        `_h_build_assistant_message` 语义重合——emit 翻转时一并收敛。
      - ✅ 两 staging 助手已迁 + **两钩子类整体退役**（`4558aad`）：
        stage_ask_user_question / stage_safety_review 为 flops_runner 模块函数；
        随迁 PUI 四原语→interrupt_helpers、spawn_push→push_apns；挂起落库
        store 经 set_conversation_store 注入；测试的 AST 抽取装载器退役。
      - ✅ **driver 战役打完（`4c68ac4` + `f1b4140`）**：复查发现 73 名里大半
        早已模块化，真搬的是 ~600 行小簇 —— tools/chat_toolset（工具目录/开包
        计划 12 成员）、tools/chat_dispatch（execute_tool + 三内核 seam 实例，
        router/litellm 客户端 setter 注入，harness 桩点随迁）、
        conversation_system/task_events（drain 双函数）、common/json_repair、
        prompts 两常量、misc 归位。**工厂本体已移入 flops_runner**（25 模块
        import 按 server 原绑定自动解析；store=get_run_store、侧栏刷新 setter）。
      - 🔶 闭包溶解进行中：Phase A（`1d2a40a`）14 驱动闭包挂 `runner.drv_*`；
        chat 端点闭包拆解（`17d5dae`；曾短拆皮/体两函数，用户定界无意义，
        `f9f9714` 合回单 `chat_stream`，内部起 run 直呼传 http_request=None
        + x_flops_device_id=None）——wire 剥离三件套/SSE builder/
        metadata 格式化归模块（6 工厂参消失）、assistant/try_continue 真捕获
        迁工厂、计时四闭包 → `RunTimeline` 对象。generate_response 只剩
        pre-loop 帧 + 循环驱动 + 错误归类。
      - ✅ Phase B（`6bfc8ae`）：87 个 scratch 字符串键溶为 Runner 实例属性
        （`_init_chat_state()` 一处声明；staging 函数带 runner 参；三处
        `_ks.update` 展开；`_block_wait` 动态键改 getattr + presence 默认）。
        scratch 仅剩 dispatch 适配器共享三键（acc_partial/_tool_started_at/
        tool_domains_current），随 emit 翻转溶解。
      - ✅ 闭包转正（`1f9007f` Stage 1 + `734e34d` Stage 2）：工厂参数全部
        挂为 runner 属性（35 个，messages 因基类同名视图改 chat_messages）；
        13 闭包 + 3 SSE builder 整体提升为类方法（drv_* 直接是方法名，调用点
        guard 不变；裸 runner 单测以实例属性 None 遮蔽驱动层）；
        `_build_chatv2_driver` 消亡，剩 `attach_chat_request` 纯参数装配。
      - ✅ emit 翻转（`9714584` 双点基准 + `120fbef` 翻转）：generate_response
        整体迁为 `FlopsRunner._generate_events()`；管道壳 loop 逐句等价迁为
        `FlopsRunner.loop()`（accept_query/finalize no-op）；runtime.start 经
        runner 工厂注入（构造+attach 同步段，_krun_ref 退役）；旧版直连改
        `_legacy_runner._generate_events()`。双点 golden（主采样 + 订阅出口）
        逐帧一致。chat_stream 454 行。
      - ✅ registry 退役：运行中问内核池，回放问 store（latest 索引 +
        from_redis 重建）；_chat_v2_runs/_latest_run/_lock/_cleanup 全删。
      - ✅ pre-loop 装配吸收（`eaeeda7`）：逻辑 agent 解析 / 估算与 repair /
        RunLifecycleHooks 构造 / 入口 drain / llm_messages 投影全段迁入
        `_generate_events` 顶部；两个估算器随迁（server 回导）；hooks 晚绑定
        ref 机制退役；attach 再收 9 参。**有意语义变化**：装配移入 run 驱动
        任务，SSE 流先建立、硬上限压缩排空在流内进行。chat_stream 342 行。
      - ✅ scratch 归零（`3664867`）：_FlopsExecAdapter 收编为
        `_execute_tool_slot`，最后三键溶 self；97 键全部类型化。
      - ✅ 历史 ChatV2Run 类退役：行为快照冻结为 LEGACY_* 字面量基准，
        chatv2_run.py 只剩 run store 注入点。第 9 步删除清单全清。
      - ✅ chat v1 退役（`5c7f3c0`，用户定夺）：/chat 老端点（路由早已错挂
        断路、零流量）连同 is_chat_v2 全链删除——legacy 直连出口、ChatRequest
        字段、classify v1 语义、runner 守卫、坏挂装饰器全清。chat_stream 321 行。
      - ✅ 贡献分派+执行上提（`9cd2316` + `dee5c09`，用户定界）：
        apply_contribution 解体，chat_stream 按意图显式分派；regenerate 支
        进一步展开为会话实体操作序列（resolve_regenerate_anchor →
        session.truncate_after（内核 id 寻址、in-place）→ apply_regenerate_edit
        → persist_rewound_history），session.messages 与 conversation 历史
        保持同一份。方向：其余支也逐步翻成 session 词汇。
        **剩（可选收尾）**：run_events 仍是 loop() 内的 pull 生成器（三层生成器
        链）——最后收敛是步循环改 emit-native、_generate_events 融入 drive 流程；
        continue/resume 支的 list() 防御拷贝与 session 身份统一。
      - ✅ 周边收编（`f1ca0f2`）：chat_stream 885→667 行 —— 密钥解包整段 →
        `request_keys.unwrap_request_keys`；flowdoc 凭证/client_context 两段
        meta patch → store；入口 drain → task_events；SSE 出口三处 →
        `_sse_response`；active-run meta / stale 标记 / prelude 帧 / 会话日志
        四个命名 helper；RunTimeline 别名块删除。余下大头 = generate_response
        ~370 行（死期在 emit 翻转）。
- 🔶 9. ✅ 两个钩子类已删（`4558aad`）；剩 `_build_chatv2_driver`（840 行闭包态
      挪 Runner `self`）+ `ChatV2Run` 类本体（已不在服务路径）+ emit 翻转。

---

## 终态形状（用户 2026-07-22 确认）与逐行现状

`chat_stream` 最终塌缩成白皮书伪代码 —— 全内核词汇、零平铺逻辑：

```python
session = runtime.load_session(conversation_id, owner_id=user_id, keys=request_keys)
intent = classify(request, is_chat_v2=True, message_nonempty=...)
if not intent.starts_execution:
    run = runtime.runs.find(session.session_id)
    return sse(run.subscribe(from_cursor=replay_from))
run = runtime.start(session, Query(content=message, by=Contributor.USER))
return sse(run.subscribe())
```

| 伪代码行 | 现状 | 差什么 |
|---|---|---|
| `load_session(keys=…)` | ✅ **已落地**（`6f39784`）：前奏装载 = `runtime.load_session(cid, owner_id, keys={"k_conv": …})`，真实 Session 流入 `runtime.start` 与 FlopsRunner | 前奏其余编排（门/regenerate 准备/注入 drain/部署耦合件）仍在端点，按件收敛 |
| `classify(...)` | ✅ **已吞并解析与校验**（`7e22bac`）：`parse_chat_request` → ChatRequest（归一化+七意图+六组互斥 400+入站日志），端点 160 行 → 3 个调用 + 解包块 | 解包块随下游收敛消失 |
| 接流分支 `run.subscribe(from_cursor)` | ✅ 内核语义已生效（第 6 步） | 表皮仍叫 `_chat_v2_subscribe_stream`；`runtime.runs.find` 替代 `_chat_v2_runs` 需先安置 from_redis 跨进程回退 |
| `runtime.start(session, query)` | ✅ **五个实参全真**（`6b2bb3b`）：contribution 产出内核 Query（仅 NEW_MESSAGE），管道 Runner accept_query 过渡期 no-op 防双落位 | emit 翻转时贡献落位迁入 accept_query；Runtime.recover() 已解锁可做 |
| `sse(...)` 出口序列化 | 仍在宿主 `_sse_serialize`（golden 采样点） | 搬迁期故意不动；翻 emit 时一并收进订阅出口 |

## 跑什么来验证

```bash
# 帧序回归（生产 11 个场景逐帧比对）—— 每次改完必跑
python3 backend/tests/server_golden_harness.py --check

# 未定义全局名（symtable + 真实导入比对）—— 搬迁之后必跑，**两边都要扫**
python3 scripts/check_undefined_globals.py server.py
python3 scripts/check_undefined_globals.py backend/<搬到的模块>.py

# admin.py 专用（它走晚绑定注入，上面那个脚本会误报，已 SKIP）
python3 scripts/check_admin_deps.py

# 内核契约（__all__ 自洽、无同名覆盖）
python3 backend/tests/test_kernel_contract.py

# 示例产品（内核契约的第一个真实使用者，必须一直能跑）
python3 backend/flops_agent/docs/sample_product.py

# 全部单测
for f in backend/tests/test_*.py; do python3 "$f" 2>&1 | tail -1; done
```

`server_golden_harness.py --kernel` **必须配 `--check`**（有守卫）—— 曾经用它写坏过
golden 基准。

---

## 这一天踩过的坑（会再犯的那种）

**1. 搬迁之后要扫的是两边。** 两次生产 NameError 都是「函数搬进新模块，忘了在 import
列表里加上它」或反过来「行为搬走而它读写的状态留在原地」。`py_compile` 查不出（语法没
问题）、`import` 查不出（函数没被调）、单测查不出（没覆盖那条路径）——只能等用户点到。
`check_undefined_globals.py` 就是为此写的，全 backend 扫过一遍，当时干净。

**2. 长回合末尾不要继续搬迁。** 两次事故都出在这个位置。

**3. 失败方向是这个代码库的系统性问题。** 一天里修了 5 处方向反了的守卫：

| 位置 | 原本 | 后果 |
|---|---|---|
| task_snapshot 差集 | 读不懂 = 判死全部任务 | ⏳ 提前熄灯，结果全丢，不可恢复 |
| 技能安装围墙 | 先 strip 再判首段 | `/skills/x` 过墙，zip 解到文件系统根 |
| 记忆保留字 | 文件含 "ALL" 时 old_string="ALL" | 整层记忆被替换，返回 ok:true |
| 记忆加密守卫 ×2 | `except: pass` = 判定失败即放行 | 可能重演 28KB 记忆被顶掉的事故 |
| 对话加密判定 | 读 meta 失败 = 当成未加密 | 明文写进加密对话，不可逆 |

**规律**：`except Exception: pass` 出现在守卫里，几乎总是方向反的。改动这类代码时先问
「判定不出来时它做了什么」。

**4. 布尔式重构要穷举对拍。** 请求意图那个五项布尔式，用 256 组组合与原式逐一比对，
并把对拍固化成测试。抽查用例正好会漏掉没人想过的组合，而那正是出错的地方。

**5. 死代码会伪装成功能。** 「投影后解密」探针调的函数在整个代码库里不存在 —— 一打开
就 AttributeError，从没跑过。搬它之前先确认它活着。

---

## 内核现状

`backend/flops_agent/`：17 个模块，61 个导出实体。

- `session.py` / `query.py` / `execution.py`（`Run`/`RunPool`/`Delivery`/`Coalescer`）
- `runner.py`（~15 个覆写点，基类实现是能用的默认而非空占位）/ `runtime.py`
- `agent.py`（人设 + 记忆 + 工具集 + 模型；`Memory` 协议）
- `database.py`（**细粒度**协议 + `InMemoryDatabase` + `sync_session`）
- `safety.py`（机制在内核，尺度在产品；`fallback_decision` 固化「审核不可用 = 要求确认」）
- `interaction.py` / `hooks.py`（**过渡期**，钩子退役后删）/ `loop.py`（第一代循环）

**已知过渡态**：`hooks.StepPlan`（`.proceed/.skip_llm/.stop`）与
`interaction.StepPlan`（`.call_llm/.dispatch/.finish`）同名不同 API。契约只导出后者；
转换收在 `conversation_system/flops_runner._to_step_plan` 一处。
`test_kernel_contract.py` 的 `KNOWN_COLLISIONS` 登记着它与到期条件，另有一条测试确保
问题解决后清单条目被清理（否则清单本身会盖住复发）。

---

## 未决 / 未做

- **本地执行端归属**：用户 2026-07-22 明确「先不管，无论走 flops_agent 还是开发者按协议
  自行实现都是未来的事」。今天建的 9 个执行端模块全在 `backend/tools/`（产品层）。
- **安全层**：用户确认「现在确实没有，未来计划要加，不是今天的任务」。
- **install_skill 编排重构**：`_flops_prepare_local_install_skill`(268) /
  `_flops_prepare_github_skill_install`(166) 已是独立函数，缺的是内部拆解。
- **`chat_stream` 前置 890 行**：解密、历史装载、压缩投影、模型解析等，尚无测试覆盖。
  动它之前先补覆盖。
- **SSE 序列化**：白皮书记为欠账 —— 内核尚无默认实现，仍在宿主侧。

---

## 用户的工作偏好（今天确认过的）

- 提交一波 = commit + push
- 不加 `Co-Authored-By: Claude` trailer
- 用户可见中文文案不用「」方括号
- 小修小补优先 amend，不堆小 commit
- 讨论架构时不要动代码；架构要从原理含义出发，不是给现有代码改名
- 「少跟我确认直接做」—— 但**方向性决策**（如绑定机离线要不要改投）仍要问
- 行为变更如果只是「顺手改」，记录为已知局限，不在结构重构里夹带

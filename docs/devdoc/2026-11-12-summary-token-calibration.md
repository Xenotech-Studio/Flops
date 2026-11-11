> 提交范围更新：本次仅调整 CJK 1.5 字/token 和安全系数 1.25；非 CJK 继续沿用原有 4 字/token，未扩展汉字识别范围。下文记录的是先前实验，其他 Unicode 2 tokens/码点、U+20000 分类及相关测量不代表最终提交实现。最终回归中 emoji 与 U+20000 各 1,000 字符均估算为 313 tokens。

**A + B 实施与验证报告（2026-11-12）**

A 已通过真实压缩与续聊验证。B 已完成按字符类别的保守校准，两份框架 checkout 同步、测试通过。但“误差从 1.74× 收窄到 ≤1.15×”没有达成，不能据此宣称估算器已经解决所有超窗风险。下面分别给出协议修复、安全预算和实际误差的证据。

**改动范围**

- `backend/agent/conversation_system/compress.py`：保留完整路由 kwargs，使用主对话同一个 `responses_backend.backend_for_completion_kwargs` 选择协议；移除内部 sentinel 后，Responses 经 `chat_body_from_completion_kwargs` 和 `collect_chat_completion` 聚合正文，Chat 路径继续使用同步 LiteLLM。没有导入 `server.py`，没有修改主对话 seam。缺失主模型的辅助模型回退也重新解析完整路由，保留后端标记。产品默认 CJK 比例、安全系数同步更新。
- 两份 `flops_agent/src/flops_agent/engine/compaction.py`：只修改估算函数及相关常量，不改接口签名。CJK 由 1.7 字/token 调为 1.5 字/token；ASCII 保持 4 字/token；其余 Unicode 按 2 tokens/码点；安全系数由 1.15 调为 1.25；补充扩展汉字范围。图片仍为 1500，标注待实测 TODO。
- `config_sample.py` 和本地忽略文件 `config.py`：同步两个参数，避免产品配置覆盖新的框架默认值。分发时不能仅更新框架而漏掉现有部署配置。
- 新增产品路由回归测试 `backend/tests/test_compress_backend_routing.py`，两份框架各新增 `tests/test_token_calibration.py`。
- 未 commit、未 push、未切换或新建分支。未修改用户列出的 WIP，以及原来已修改的 Responses 实现、路由实现和 `server.py`。没有读取 `backend/secrets/`。

**A：真实压缩证据**

凭据仅从指定 Redis db=7 的指定字段只读获取，保存在进程内存，不写入脚本、报告、测试数据或临时文件。产品数据库在读取凭据之后由根 `conftest.py` 的 `TestSandbox` 安装隔离；测试用户为人工构造的 `probe-ab`，全部会话内容为人工构造。

成功验证的路径：`_run_compaction_worker_sync` → 从临时 SQLite 读取会话 → 真实路由与摘要 → 原有质量门 → 摘要持久化 → `build_llm_messages_with_context_projection` → 同一 Responses 后端真实续聊。没有运行完整 HTTP/UI 端到端对话，这里的“产品链路”指上述真实产品组件。

| 项目 | 结果 |
| --- | --- |
| 模型 | GLM-5.3，zhipu-coding |
| 压缩前历史 | 860 条，965,994 字符 |
| 压缩前估算 | 804,332 tokens；旧算法同一历史 652,740 |
| 软触发线 / 硬线 | 660,000 / 950,000 tokens |
| 摘要请求实际 URL | `https://open.bigmodel.cn/api/v1/responses` |
| worker 返回 | `ok:new_id=cs-cba513a9305f covers_exclusive_end=595` |
| 摘要 | 3,440 字符，通过未修改的质量门，active 指针持久化核验成功 |
| 压缩后投影 | 251,628 tokens、302,401 字符；其中摘要注入 2,815 tokens |
| 发给模型的消息数 | 860 → 266（追加续聊问题前） |
| 原始历史 | 临时 SQLite 中仍为 860 条，不删除 canonical messages |
| 续聊实际 URL | `https://open.bigmodel.cn/api/v1/responses` |
| 续聊 usage | input 176,219；output 322；total 176,541 |
| 续聊结果 | 成功用中文说明系统目标及会话存储、权限、摘要、工具配对等模块 |
| 压缩后再次规划 | 不触发新压缩 |

Responses 非流式结果已有实现：`collect_chat_completion` 内部消费 SSE，聚合文本后返回普通 completion。摘要只取 `message.content`，不把 reasoning 混进摘要。新测试覆盖了多片正文聚合、reasoning 排除、未知后端 fail-closed、Chat 附加 headers 保留和辅助模型回退。

注意：摘要 prompt 并非固定几百 token。生产代码会附加 transcript，默认截取上限 80,000 字符，另有提示和截断标记。本次没有降低该上限或绕过质量门。

探索阶段的稀疏重复文本请求也确实到达 Responses，生成 2,402 字符摘要，但被原有语言比例质量门拒绝（transcript CJK 0.90、summary 0.58）。这是仍然存在的摘要质量门边界，不能把所有失败都归因于协议。另一次探测因临时 fixture 未先创建父会话，消息写入遭外键拒绝；已按用户→父会话→消息顺序修正 fixture，成功验证没有该错误。以上失败不计作成功证据。

**B：先测量、后改参数**

三档均使用同一段中文项目说明重复至指定长度，追加“请只回复收到。”；GLM-5.3 `/api/v1/responses` 返回 HTTP 200、`response.completed`。usage 包含指令和协议开销，下面未将其伪装成精确的纯文本 tokenizer 测量。未减去空请求基线，因此小样本比率略高。

| 中文正文字符数 | 上游 input_tokens | input_tokens / 字符 |
| --- | --- | --- |
| 1,000 | 613 | 0.61300 |
| 10,000 | 5,979 | 0.59790 |
| 100,000 | 59,632 | 0.59632 |

实测支持该样本约 0.60 token/字符。最终选择 2/3 token/CJK 字符并乘 1.25，符合用户要求的保守方向；这些实测数值已写进框架常量注释。1.25 是所建议范围的低端：相对旧值，纯 ASCII 预算只增加约 8.7%，纯 CJK 预算增加约 23.2%。它不是经过跨模型统计验证的最优系数，也不是 token 上界。

| 文本 | 字符数 | 旧估算 | 新估算 |
| --- | --- | --- | --- |
| `中` × 1,000 | 1,000 | 677 | 834 |
| `a` × 1,000 | 1,000 | 288 | 313 |
| `中文text` × 1,000 | 6,000 | 2,503 | 2,917 |
| ` x` × 1,000 | 2,000 | 575 | 625 |
| `😀` × 1,000 | 1,000 | 288 | 2,500 |
| 扩展汉字 U+20000 × 1,000 | 1,000 | 288 | 834 |

该表已纳入框架测试。旧数值来自修改前的估算公式；新数值来自实际函数。另测量结果确认中文三档不会被低估，图片预算不变，显式参数配置仍生效。

**调用面**

| 调用面 | 如何使用估算器 / 本次影响 |
| --- | --- |
| 压缩触发与切分 | 框架 `ProjectionConfig.projection_char_weight(..., unit="token")`、`CompactionPolicy` 与产品 `_plan_new_compaction` 统一使用新预算；摘要注入也计入 |
| 硬线上排空与裁剪规划 | `await_context_compaction_if_past_hard_limit` 的合计、框架投影尾部选点使用新预算 |
| 最终 wire 紧急裁剪 | `flops_runner.py` 先通过 `build_final_wire_token_estimate` 判断是否要执行 `emergency_trim_wire_messages`，裁剪后重新计量；裁剪函数本身的字符限额未修改 |
| 本地安全闸 | runner 对最终 wire 估算与 `hard × 0.895` 比较，超过时拦截；采用新估算，闸值逻辑未改 |
| system / tools | runner 在真实系统文本、tools JSON 上调用 `estimate_tokens`，系统分层统计同步变化 |
| API 与前端环形提示 | `build_context_projection_l1_for_api` 返回 `total_projection_tokens`；Web `src/utils/formatUsage.js` 使用这个字段和硬线计算比例，未另改前端换算 |
| 最终 wire 分层统计 | `context_token_telemetry.py` 对消息、reasoning、工具调用、JSON 包装估算，并保留真实上游 usage 为独立指标 |
| 仅有字符数的回退 | `approx_tokens_from_chars` 仍按 ASCII 比例折算，只继承新安全系数；没有原文时仍可能低估中文，未扩大本次范围改接口 |

**正常长度与触发行**

下表使用成功探测的同一中文项目对话，改变轮数，通过产品真实规划函数比较，而非仅比较数学公式。软线为 660,000 tokens。

| 轮数 | 字符数 | 旧估算 / 触发 | 新估算 / 触发 |
| --- | --- | --- | --- |
| 50 | 112,232 | 75,900 / 否 | 93,450 / 否 |
| 150 | 336,834 | 227,700 / 否 | 280,452 / 否 |
| 250 | 561,534 | 379,500 / 否 | 467,552 / 否 |
| 350 | 786,234 | 531,300 / 否 | 654,652 / 否 |
| 400 | 898,584 | 607,200 / 否 | 748,202 / 是 |
| 430 | 965,994 | 652,740 / 否 | 804,332 / 是 |

这些样本在 50–350 轮均不触发，400/430 轮提前触发，成功摘要后也没有立即再次压缩。以纯字符模型推算，CJK 触发点从约 975,652 字提前至 792,000 字，ASCII 从约 2,295,652 字提前至 2,112,000 字。保留原来的阈值滞后和最小尾部机制，没有改压缩策略。该验证只能证明所测长度没有频繁重复压缩，不能保证所有语言或文体都不会过度压缩。

**组合误差：未达到请求中的 ≤1.15× 指标**

| 同一输入的比较 | 上游 usage | 旧估算 | 新估算 | 偏差 |
| --- | --- | --- | --- | --- |
| 成功压缩后的中文续聊，正文估算 | 176,219 | 204,107 | 251,648 | 估算/usage：1.158× → 1.428×（高估增加） |
| 同次续聊，完整 wire 估算 | 176,219 | 未重跑旧 wire telemetry | 254,090 | 估算/usage：1.442× |
| 新测 ASCII ` x` × 10,000 | 10,018 | 5,750 | 6,250 | usage/估算：1.742× → 1.603×（仍低估） |

ASCII 行是新增真实 Responses 校准，HTTP 200、`response.completed`。这重现了约 1.74× 的低估，但其来源是 ASCII 重复内容，不是本次中文样本。保持 ASCII 4 字/token 且安全系数限定 1.25–1.3 时，该输入的误差不可能达到 ≤1.15×：约 0.5 token/字符的内容，在安全系数 1.25 时仅估成 0.3125 token/字符，比例约 1.6；即使升至 1.3 仍约 1.54。若只改全局系数，至少约 1.74 才能把这种低估压至 1.15 内，但会明显加剧普通中文高估。

因此本次没有擅自改变 ASCII 4 字/token 的约束、增加重复检测或重构 tokenizer。A 的协议回归已修复；B 完成所要求的保守分段与参数调整，但原始 ASCII 超窗风险仍未解决，组合误差验收未通过。后续若要满足误差目标，需要允许改变 ASCII/代码估算方法或引入模型 tokenizer/基于真实 usage 的校正，不能靠当前常量同时满足两个目标。

**测试与一致性**

- 两份框架分别明确设置 `PYTHONPATH` 指向各自 `src` 后运行全量 pytest：各 **204 passed**。没有依赖默认 editable install 来冒充第二份 checkout 的验证。
- 产品路由 + 框架/产品一致性：首次 **34 passed**；补充辅助模型回退后，路由专测 **4 passed**。框架测试与产品测试分开运行，避免混合根目录收集造成 SQLite 隔离环境冲突。
- 全仓修改前：**21 failed, 1550 passed, 6 skipped, 2 errors**；修改后：**21 failed, 1553 passed, 6 skipped, 2 errors**。失败/错误摘要 **23 行逐行完全一致**。修改后全仓运行包含最初新增的 3 个路由测试，第 4 个回退测试随后单独通过。
- `./scripts/check_strict_types.sh`：**0 errors, 0 warnings, 0 informations**。
- `python scripts/check_layers.py`：313 个文件，**硬违规 0**；软规则计数未当作错误隐藏。
- Steward golden：**CHECK PASSED**。
- Server golden：10 个场景各有 frame/sub-point drift，共 20 条；用仅在临时导入路径中替换本次修改前 compress/compaction 和两个配置数值的基线重跑，20 条漂移项目一致。这里只核对了漂移项目清单，未证明生成帧字节完全相同；估算 telemetry 数值变化是本次修改预期之一。未重录或修改 tracked golden。
- 两份框架 HEAD 均为 `86d3c2dc1f98ca75ef761bfe35434e32b2c62d9c`；修改的 `compaction.py` 与新增测试分别逐字节 `cmp` 一致；各自 `git status` 均只有这两个本次文件。没有变更 submodule commit 指针。
- 本次文件的 `git diff --check` 通过。没有暂存任何文件。

**遗留与风险**

1. ≤1.15× 误差目标未达成，尤其 ASCII 重复内容仍可被低估；不能用此改动担保本地安全闸不再放行超窗请求。
2. 中文实测以项目说明文和重复内容为主，不能外推到所有中文、日韩文、代码、罕见字或 emoji；其它 Unicode 的 2 tokens/码点也是保守启发式，不是严格上界。
3. 中文预算比旧值提高约 23%，本次续聊高估约 43%；压缩将更早发生，可能增加摘要调用与信息损失。正常长度和无立即重压缩的证据见上表，没有宣称该代价为零。
4. Responses 修复不会消除现有语言比例/长度质量门的拒绝；已观察到真实拒绝案例，未放宽质量门。
5. 图片固定 1500 未实测，保持原值并留 TODO；仅字符数的回退仍非 CJK-aware。
6. 本地 `config.py` 被 Git 忽略，实际部署必须保留这两个配置数值的更新；仅更新 `config_sample.py` 不会改变已有部署。

**可复查证据文件（均不含密钥）**

- `/tmp/flops_ab_calibration.json`：三档中文校准与原始 usage。
- `/tmp/flops_ab_ascii_calibration.json`：ASCII 重复单元的新校准。
- `/tmp/flops_ab_live_worker_result.json`：成功 worker 的实际 URL、摘要、前后投影、续聊正文和 usage。
- `/tmp/flops_ab_trigger_comparison.json`：真实规划函数的各长度比较。
- `/tmp/flops_ab_baseline.txt`、`/tmp/flops_ab_after.txt`、`/tmp/flops_ab_failure_comparison.txt`：全仓结果与逐行对照。
- `/tmp/flops_ab_framework1.txt`、`/tmp/flops_ab_framework2.txt`、`/tmp/flops_ab_targeted.txt`、`/tmp/flops_ab_routing_tests.txt`：测试结果。
- `/tmp/flops_ab_pyright.txt`、`/tmp/flops_ab_layers.txt`、`/tmp/flops_ab_server_golden_baseline.txt`、`/tmp/flops_ab_server_golden.txt`、`/tmp/flops_ab_steward_golden.txt`：质量检查。

**全仓未变的失败清单**

```text
FAILED backend/tests/test_conversation_attachment_persist.py::test_append_survives_next_step_meta_refresh
FAILED backend/tests/test_conversation_attachment_persist.py::test_append_dedups_by_url
FAILED backend/tests/test_date_filter.py::test_parse_datetime - Failed: async...
FAILED backend/tests/test_date_filter.py::test_date_filter - Failed: async de...
FAILED backend/tests/test_date_filter.py::test_real_data - Failed: async def ...
FAILED backend/tests/test_flops_database.py::test_protocol_parity_with_inmemory
FAILED backend/tests/test_flops_database.py::test_append_does_not_rewrite_existing_bodies
FAILED backend/tests/test_flops_database.py::test_truncate_touches_no_message_bodies_and_keeps_orphans
FAILED backend/tests/test_flops_database.py::test_replace_rewrites_exactly_one_body_and_keeps_identity
FAILED backend/tests/test_flops_database.py::test_encrypted_roundtrip_via_keys
FAILED backend/tests/test_flops_database.py::test_patch_meta_sentinel_roundtrip_keeps_title_ciphertext
FAILED backend/tests/test_flops_database.py::test_kernel_sync_session_appends_only_tail
FAILED backend/tests/test_flops_refs_write_gate.py::test_default_gate_is_closed_and_preserves_legacy_refs
FAILED backend/tests/test_flops_refs_write_gate.py::test_actual_storage_does_not_upgrade_new_refs_or_downgrade_existing_refs
FAILED backend/tests/test_input_presentation_http.py::test_idle_busy_failed_presentation_over_real_http
FAILED backend/tests/test_kernel_chatv2_run.py::test_runtime_shutdown_sweeps_shared_pool
FAILED backend/tests/test_queue_cancel_desktop_http.py::test_electron_queue_cancellation_receipts
FAILED backend/tests/test_resume_ask_user_question_dangling.py::test_resume_first_step_wire_contains_answered_not_filler
FAILED backend/tests/test_tools.py::test_flowtask_server_connection - Failed:...
FAILED backend/tests/test_tools.py::test_get_current_time - Failed: async def...
FAILED backend/tests/test_tools.py::test_get_moon_phase - Failed: async def f...
ERROR backend/tests/test_tools.py::test_get_tasks_from_flowtask
ERROR backend/tests/test_tools.py::test_get_tasks_handler
```

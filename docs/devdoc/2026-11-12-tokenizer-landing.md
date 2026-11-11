> 当前状态：用户已决定回退 tokenizer 方案。两份 checkout 已恢复上一轮 CJK 启发式（CJK 1.5 字/token、ASCII 4 字/token、安全系数 1.25）；词表、tokenizers 依赖、打包配置及 tokenizer 专用 JSON/测试已移除。下文仅保留当时实验的历史记录，不代表当前实现。

**Tokenizer 候选落地验证（2026-11-12）**

代码、词表和测试已同步到两份 checkout；许可决定待确认，不能宣称 Apache-2.0 要求已满足。未暂存、提交、推送、创建分支或重录 golden。全部产品层既有 tracked diff 与开始时逐字节一致。

**落地范围**

两份路径：`backend/flops_agent` 与 `/home/ubuntu/flowseries/flops-agent`。

- `src/flops_agent/engine/compaction.py`：叠加候选 ASCII GLM tokenizer 计数及 10% 余量；CJK 1.5 字/token、1.25 安全系数及其他 Unicode 逻辑保留，公开接口签名不变。相对候选新增 `tokenizers` 惰性导入并置于异常保护内。
- `pyproject.toml`：`tokenizers>=0.22,<0.23`；打包 gzip 词表及许可文件。
- `MANIFEST.in`：测试 JSON 纳入 sdist，避免分发包缺少校准 fixture。
- `src/flops_agent/data/glm53_tokenizer.json.gz`：候选资源原样复制。
- `tests/test_token_calibration.py`：候选测试加缺依赖、读资源失败、解压失败、encode 失败及纯 CJK 不加载词表测试。
- `tests/calibration_glm53.json`：候选的 23 组固定真实 usage 样本，454,185 字节。

ASCII 加载/计数失败回退每字符 1 token，再乘既有安全系数（默认最终 1.25 token/字符）。词表仅首次需要 ASCII 时本地加载，失败结果缓存，无运行时下载。纯 CJK 不加载词表。显式配置旋钮沿用候选相对校准语义。

**两份各自 git diff --stat**

注意普通 `git diff --stat` 不显示未跟踪的新资源和测试；新增文件已在上方单列。

`backend/flops_agent`：

```text
 MANIFEST.in                          |  2 +-
 pyproject.toml                       |  3 +-
 src/flops_agent/engine/compaction.py | 71 +++++++++++++++++++++++++++++++-----
 3 files changed, 64 insertions(+), 12 deletions(-)
```

`/home/ubuntu/flowseries/flops-agent`：

```text
 MANIFEST.in                          |  2 +-
 pyproject.toml                       |  3 +-
 src/flops_agent/engine/compaction.py | 71 +++++++++++++++++++++++++++++++-----
 3 files changed, 64 insertions(+), 12 deletions(-)
```

**词表来源与许可待决**

资源位于两份 checkout 的 `src/flops_agent/data/glm53_tokenizer.json.gz`。

- 上游：`zai-org/GLM-5.3-BF16`。
- 固定 revision：`abf42e6c0e53bc29a875511301e7b7fcd220315b`。
- 压缩大小：2,993,466 bytes；SHA-256：`505f282bc81045d507bfc61ade93f768bf2527d920311ba18d11574cfa80751c`。
- 解压大小：20,217,442 bytes；SHA-256：`19e773648cb4e65de8660ea6365e10acca112d42a854923df93db4a6f333a82d`。
- 候选许可与重新下载的固定版本上游 LICENSE 逐字节一致，实际名称为 **GLM-5.3 License**，不是 Apache-2.0。原件保存在 `/tmp/flops_tokenizer_landed/GLM53-LICENSE.txt`，SHA-256：`96e1622099fc9d6b70c9760f007d99e66d7497eec636b63c60fe208401e9170c`。
- 未把自定义许可伪标为 Apache，正式许可文件入包待用户选择：接受真实许可，或改用满足 Apache 要求的词表并重验。

**四类内容偏差**

沿用候选真实 Responses usage；比值为估算 / 上游完整 input_tokens，包含协议开销。此次复测为落地代码对相同文本的离线重算，没有新的上游请求。

| 类别 | 样本 | 上游 usage | 落地估算 | 比值 |
| --- | --- | ---: | ---: | ---: |
| 英文 | english（本轮抽测） | 3,777 | 4,138 | 1.0956 |
| 中文 | chinese（本轮抽测） | 6,216 | 8,667 | 1.3943 |
| 重复 ASCII | ascii_x | 10,017 | 11,001 | 1.0982 |
| 代码/结构化文本 | python（本轮抽测） | 5,536 | 6,072 | 1.0968 |
| 代码/结构化文本 | json | 9,978 | 10,959 | 1.0983 |
| 代码/结构化文本 | markdown | 5,968 | 6,548 | 1.0972 |

混合文本为 1.2073，中文仍高估约 39%；不宣称所有内容误差均 ≤15%。纯空格样本为 36/49=0.7347，49 包含约 17 协议 tokens，扣除后为 36/32=1.125；文本估算不应与完整请求预算混淆。

**触发行复测**

复用候选相同文本及产品真实投影、规划函数，软线 660,000 tokens。四行全部字段与候选逐行一致。

| 内容 | 轮数 | 估算 tokens | 触发 |
| --- | ---: | ---: | --- |
| 中文 | 350 | 644,350 | 否 |
| 中文 | 600 | 1,104,600 | 是 |
| 英文 | 1000 | 412,000 | 否 |
| 英文 | 1800 | 741,600 | 是 |

**质量门**

- 两份六个落地文件分别运行 `cmp`：逐字节一致。
- 两份框架分别显式使用各自 `src` 路径，全量 pytest：各 **232 passed**。
- 严格类型、全仓 pytest 最终结果见本报告补充结果。
- 分层：313 个文件，硬违规 **0**；软规则统计深 import 368、非 data 层碰 infra 45。
- Steward golden：**CHECK PASSED**。
- Server golden：退出码 1，10 场景的 frame/sub-point 共 **20 条漂移**，与 `/tmp/flops_ab_server_golden_baseline.txt` 的清单逐行一致；未重录。这不代表生成帧字节一致。
- 两份框架 `git diff --check` 通过。
- 所有回归使用既有根 conftest/standalone harness 的临时数据库隔离；未读取 backend/secrets，未使用真实用户，未清理无关进程。

**当前全部未提交改动组与建议 commit 划分**

以下只列建议，不执行；共享文件按 hunk 切分，不能整文件跨组暂存。框架两份是同一逻辑改动，应最终同步到同一 commit，随后更新产品 submodule 指针。

| 建议提交 | 文件 / hunk |
| --- | --- |
| 1. Web 模型 owner 查询修复 | `FlopsWeb/src/pages/Chat.jsx`：`marketIdOf` 导入与查询 key |
| 2. Responses 三缺陷修复 | `backend/agent/llm_system/responses_backend.py`：显式 none effort、HTTP 200 业务错误、重复错误事件；`backend/tests/test_responses_backend.py` 对应三个测试组及 opaque negative call_id 回归（已有能力的测试） |
| 3. 智谱 Coding Responses 接入与 thinking 配套 | `backend/agent/llm_system/zhipu_responses.py`（新增）、`auxiliary_model.py`、`thinking_config.py`（当前全部 4 行属于智谱 always-on 配套）、`server.py` 注释；`backend/tests/test_responses_backend.py` 的智谱路由与 profile 测试 hunk |
| 4. 既有 Chat 入口 sentinel 清理及说明 | `backend/agent/memory_system/dream.py`、`steward.py`、`backend/subsystems/admin_system/api.py`、`backend/agent/llm_system/README.md`；这些是既有 Responses 适配残留，独立于 tokenizer |
| 5. A 摘要路由 | `backend/agent/conversation_system/compress.py` 的 import 与 `_call_summary_llm` hunk；`backend/tests/test_compress_backend_routing.py`（新增） |
| 6. B CJK 校准（框架 commit） | 两份 `src/flops_agent/engine/compaction.py` 的 CJK 范围、默认比例、Unicode、安全系数 hunk；`tests/test_token_calibration.py` 的 CJK 初始版本。初始快照仍在 `/tmp/flops_b/compaction_before.py`、`/tmp/flops_b/test_token_calibration_before.py`，用于切分 |
| 7. tokenizer 词表（框架 commit，依赖 6） | 两份 `compaction.py` 的惰性 ASCII tokenizer hunk；`pyproject.toml`、`MANIFEST.in`、gzip 资源、待决定的实际许可/来源文件、测试文件后续 hunk、`tests/calibration_glm53.json` |
| 8. 产品 B 参数与框架指针、报告 | `compress.py` 的两个默认参数 hunk、`config_sample.py`、`backend/flops_agent` 指针、`docs/devdoc/2026-11-12-summary-token-calibration.md` 与本报告。本地被忽略的 `config.py` 已为 1.5/1.25，不进入 commit |
| 9. 既有 server golden 改动，暂缓 | `backend/tests/golden/server/llm_error.frames.txt`、`llm_error.sub.frames.txt`：本轮开始前已有 input/prefill 帧变化，保持原样；不混入本轮，也不当作本轮重录结果 |
| 10. 既有 Desktop/共享模块指针同步，暂缓独立确认 | 主仓 `FlopsDesktop` 从 `a14212f7` 到 `3c41ef56`；Desktop 内四个共享 submodule 指针见下表。本轮未修改；要提交须先选定同一版本并同步 Web/Desktop |

| 共享模块 | Web 当前 / Desktop 记录 | Desktop 当前 |
| --- | --- | --- |
| cocoder-ui-core | `85551729` | `a99a3b87` |
| flops-chat-ui | `81ab8679` | `6c0b47b9` |
| flowdoc-editor-core | `43d6e382` | `5b728620` |
| flowtask-core | `34ac7826` | `6d9626a3` |

递归 submodule status 未发现其他未提交内容。框架 gitlink HEAD 本轮未移动。未暂存任何内容。

原始证据目录：`/tmp/flops_tokenizer_landed/`，包括两份 framework 日志/diff/stat、backend 全量日志、strict/layers/steward/server 日志、server_comparison.json、trigger_comparison.json、spot_checks.json 和本轮前 diff/status 快照。候选完整误差数据仍在 `/tmp/flops_b/candidate_comparison.json`。

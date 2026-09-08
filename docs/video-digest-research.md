# Video Digest 调研笔记

> 写于 2026-05-18。目标:为 Flops 增加"给一条视频 URL/本地文件 → 自动出结构化总结/笔记"的能力,先把社区现状、技术路线、成本边界搞清楚,再决定 Flops 自己的落地形态。
>
> 本笔记只做调研与建议,不做实现。最终 SKILL.md 与工具包结构以单独 PR 为准。

---

## 1. 目标场景

- 用户在 Flops 对话里贴一条视频 URL(YouTube / B站 / X / TikTok / 播客 / 本地 COS),或说"帮我看一下这视频"
- 期望产出:
  - 一句话总览
  - 按章节/时间段切分的要点(每条带 `[mm:ss]` 时间戳,方便跳读)
  - 金句 / 数据 / 名词表
  - 待办或疑问(供后续追问)
- 结果**落地到 FlowDoc**(参考 [paper-digest 的三步走](../backend/agent/skill_system/native_skills/paper-digest/SKILL.md)),而不是只在对话里回一段文字 — 视频笔记的复看价值远超过聊天上下文

非目标:本地剪辑(交给 FlowCut)、长视频字幕翻译、视频生成。

---

## 2. 社区现状:已有的 Claude Code skill / Plugin

| Skill | 形态 | 关键栈 | 备注 |
|---|---|---|---|
| [liang121/video-summarizer](https://github.com/liang121/video-summarizer) | Claude Code skill | yt-dlp + faster-whisper(本地)+ silence-split 并行转录 | 输出 mp4/mp3/vtt/txt/md 一整套;覆盖 1800+ 平台 |
| [bradautomates/claude-video](https://github.com/bradautomates/claude-video) | `/watch` 命令 + scripts/ | yt-dlp + ffmpeg 抽帧(auto-fps,≤100 帧)+ Groq/OpenAI Whisper | 帧 + 转录同时喂回 Claude,>10 分钟降级稀疏扫描 |
| [jordanrendric/claude-video-vision](https://github.com/jordanrendric/claude-video-vision) | Plugin | ffmpeg 帧 + Gemini/Whisper/OpenAI 三选一 ASR | 多 ASR 后端切换 |
| [jftuga/transcript-critic](https://github.com/jftuga/transcript-critic) | `/transcribe` skill | whisper.cpp 本地 | 主打"批判性分析"(逻辑谬误、证据、欠展开点) |
| [BibiGPT bibigpt-skill](https://bibigpt.co/en/blog/posts/claude-code-skills-bibigpt-skill-ai-video-summary-guide-2026) | 远端 API + 一行命令 | 服务端黑盒 | B站/小红书/抖音/YouTube/播客;省心但要钱 |
| [feiskyer youtube-transcribe-skill](https://www.claudepluginhub.com/skills/feiskyer-claude-code-settings/youtube-transcribe-skill) / [michalparkola/youtube-transcript](https://mcpservers.org/agent-skills/michalparkola/youtube-transcript) | 纯字幕 | yt-dlp `--write-auto-subs` | 最轻,只覆盖有字幕的视频 |

**几个共识 / 教训(从这些 skill 的代码与 README 里读出来)**:

1. **几乎都用 yt-dlp**。不存在比它更全面的下载层 — 直接用,不要造轮子。
2. **字幕优先 → ASR 回退**几乎是标配。能拿到原生/auto 字幕就别下音频,省 90% 时间。
3. **抽帧不是默认**。多数 skill 默认只靠转录;`/watch` 这种"看画面"的形态属于进阶 depth,且都加了**短视频上限**(<10 min 才喂全部帧,长视频降级)。
4. **输出结构高度趋同**:文件夹 `downloads/<title>/{video, audio, subtitle, transcript, summary}`。这个目录约定对 Flops 不一定合适(我们要写 FlowDoc),但对**临时工作目录**仍然好用。

---

## 3. 技术拆解

### 3.1 下载层:yt-dlp

- **覆盖**:[yt-dlp](https://github.com/yt-dlp/yt-dlp) 支持 1000+ 站点,YouTube / B站 / X / TikTok / Instagram / Vimeo / Twitch 全部覆盖;Bilibili 字幕处理在 [#14463](https://github.com/yt-dlp/yt-dlp/issues/14463) 里被吐槽过(auto-subs 和真人字幕没区分),但**能拿到**
- **关键参数**:
  - `--write-subs --write-auto-subs --sub-langs "zh.*,en.*"` 拉字幕
  - `--skip-download` 只要字幕不要视频
  - `-f bestaudio -x --audio-format mp3` 只要音频(给 ASR 用)
  - `--cookies-from-browser` / `--cookies` 处理年龄限制 + B站 1080P+ 登录
- **当前环境**:`/usr/bin/ffmpeg` 已装,**`yt-dlp` 未装** — 实施时 `pip install yt-dlp` 即可
- **失败模式**:
  - 直播流(.m3u8 持续流)— 默认拒
  - 付费墙(B站大会员、付费课程)— 提示登录或退出
  - 年龄限制 YouTube — 需 cookies
  - X / TikTok 抖动 — yt-dlp 经常追平,但偶发 7~14 天断流期

### 3.2 转录层

**优先级链**:原生人工字幕 > auto subtitle > ASR(下音频转录)。

ASR 选项对比(2026):

| 方案 | 优势 | 劣势 | 适用 |
|---|---|---|---|
| **Dashscope Paraformer / Qwen3-ASR** | 中文 SOTA,价格便宜,直接走百炼 API([Qwen3-ASR](https://qwen-image-2512.com/blog/qwen3-asr-1.7b-complete-guide-en) 中文 WER 优于 Whisper-large-v3) | 国内 API,海外延迟略高;有上传体积限制 | **Flops 默认推荐**(已经通过 [auxiliary_model.py](../backend/agent/llm_system/auxiliary_model.py) 接百炼) |
| **OpenAI Whisper API** | 多语种覆盖最广,生态成熟 | 中文比 Qwen3-ASR 略差;按分钟计费 | 海外语种 fallback |
| **Groq Whisper-large-v3** | 极快(API 端,几秒返回数分钟音频) | 仅英文+主要语种 | 英文短视频快速通道 |
| **faster-whisper 本地** | 零成本,可控,断网可用([RTX 4070 ~12× realtime, CPU ~0.4×](https://www.promptquorum.com/power-local-llm/local-whisper-stt-comparison-2026)) | 服务器若是 CPU,1 小时音频要跑 2.5 小时,不可接受 | 仅当 Flops 服务器有 GPU 才考虑 |

> Flops 服务器目前**不太可能有 GPU 富余给 ASR**(主进程已经是 13K 行 FastAPI),所以**默认走 Dashscope ASR**,不本地跑 Whisper。等以后接 ResourceNode 本地执行器,本机有 GPU 的用户再开 faster-whisper 路径。

### 3.3 视觉层(可选 depth):看画面

视频里有信息但音频/字幕拿不到的场景:PPT 演示、白板推导、纯演示无旁白、表情/动作。

两条路线:

**路线 1:抽帧 + 多模态 LLM**(`/watch` 模型)
- ffmpeg 按 scene-detect 或 auto-fps 抽 ≤100 帧
- 给每帧加 `t=MM:SS` 标签,与转录一起喂多模态 LLM(qwen-vl-max / claude-opus-4.7)
- 优点:控制抽帧密度,token 可估;缺点:**采样错过快速画面变化**

**路线 2:Gemini 原生视频**([官方文档](https://ai.google.dev/gemini-api/docs/video-understanding))
- File API 上传整段视频(每个文件 ≤2GB,90 min~2 h 视频长度上限随 1M / 2M 上下文窗口)
- Gemini 内部 1 FPS 采样 + 32 tokens/s 音频 → **约 300 tokens 每秒视频**
- 一次推理同时拿到画面+音频+时间戳
- 缺点:国内调用要走代理;长视频 token 成本陡升(10 分钟视频 ≈ 18 万 tokens 输入)

**建议**:
- `depth=quick`(默认)→ 不看画面,纯文本通路
- `depth=visual` → 路线 1(抽帧 + qwen-vl-max),便宜可控
- `depth=full` → 路线 2(Gemini File API),给"必须看画面"的演示/教程视频用,但要前置一个**预算提示**

### 3.4 总结层:长视频策略

短视频(<10 min)— stuff 全文一次过即可。

中长视频(10 min ~ 2 h)— **map-reduce**([Galileo 综述](https://galileo.ai/blog/llm-summarization-strategies)):

1. **切片优先级**:
   - **章节切**(YouTube chapters / B站分 P / 视频自带 timestamps)— 最自然
   - 没有章节 → **语义切**(按转录段落 + 时间戳,目标每片 ~2000 token,10% 重叠)
   - 兜底 → 固定 5~8 min 一片
2. **Map**:每片生成 `{summary, key_points[], quotes[], unknowns[]}` 结构化 JSON
3. **Reduce**:合并 + 去重 + 排序,产出最终笔记

超长视频(>2 h,如讲座、播客全集)— **两轮 reduce** 或先做"主题聚类"再 reduce,避免单 reduce 上下文爆炸。2026 [IEEE 那篇](https://ieeexplore.ieee.org/iel8/11206581/11206746/11206896.pdf)测了语义切 vs 滑窗 vs 递归,语义切在长文摘要上稳定最优。

### 3.5 缓存与幂等

同一 URL 反复处理是真实场景(用户改 depth、改 prompt 重看)。
- **指纹键**:`sha1(canonical_url + depth)` → Redis db21
- **存什么**:转录文本(贵,慢)+ 章节切分元数据;**摘要不缓**(prompt 可能变)
- 24~72 h TTL 足够;音频/视频原文件 30 min 内自动清

---

## 4. 成本 / 延迟参考

以 30 分钟的 YouTube 演讲视频估算(中文 + 英文夹杂):

| 路径 | 大致耗时 | 大致成本(人民币) |
|---|---|---|
| 字幕 + LLM 摘要(map-reduce,qwen-plus) | 15~30 s | <0.1 元 |
| Dashscope ASR + LLM 摘要 | 60~120 s(主要 ASR) | 0.3~0.6 元 |
| ASR + 抽帧(20 帧)+ qwen-vl-max | 90~180 s | 0.8~1.5 元 |
| Gemini File API 原生视频 + summary | 60~120 s(看上传带宽) | 1.5~3 元(30 min × 300 tok/s × 0.075¥/1k 估) |

> 结论:**字幕通路便宜到可忽略**,这就是为什么 BibiGPT 们都把字幕走通了再说。

---

## 5. Flops 落地建议

### 5.1 新增 `backend/agent/tool_system/video_digest/`(与 [web_reading](../backend/agent/tool_system/web_reading/) 平级)

```
backend/agent/tool_system/video_digest/
├── __init__.py
├── ytdlp_client.py       # yt-dlp 包装:拿元数据+字幕+音频
├── transcribe.py         # ASR 调度(默认 Dashscope,可切 Whisper API)
├── chapter_chunker.py    # 章节/语义切分
├── digest_pipeline.py    # map-reduce 主流程
├── tools.py              # 暴露给 LLM 的工具签名
└── cache.py              # Redis db21 指纹缓存
```

工具签名(暴露给 LLM):

| 工具名 | 入参 | 出参 | 说明 |
|---|---|---|---|
| `video_fetch` | `url, prefer_subtitle=True` | `{title, duration, chapters, subtitle_text, audio_url}` | 拿元数据 + 优先字幕 |
| `video_transcribe` | `audio_url, lang?` | `[{t, text}]` 带时间戳 | 字幕缺失时调 |
| `video_digest_to_flowdoc` | `source_url, parent_id?, depth="quick"` | `{doc_id}` | 主入口,内部 orchestrate 上面两步 + map-reduce + 写 FlowDoc |

把 `video_digest` 加入 [navigation.py](../backend/agent/tool_system/navigation.py) 的工具包列表,按需开启。

### 5.2 SKILL.md(放在 `backend/agent/skill_system/native_skills/video-digest/SKILL.md`)

参照 paper-digest 的三步走 + 强约束写法。完整草稿见笔记末尾 §8。

### 5.3 实施分期

| 阶段 | 范围 | 交付 |
|---|---|---|
| **MVP**(1~2 天) | yt-dlp + 字幕优先 + Dashscope ASR + map-reduce 文本摘要 + 写 FlowDoc | `depth=quick` 通路打通,YouTube/B站 各跑通一条 |
| **进阶**(3~5 天) | Redis 缓存、SSE 进度事件、章节切分、错误降级(无字幕/付费墙提示) | `depth=quick` 生产可用 |
| **可选**(后续) | `depth=visual` 抽帧 + qwen-vl-max;`depth=full` Gemini File API | 给 PPT/演示类视频补画面 |

### 5.4 风险与边界

- **直播流 / 实时弹幕** — 第一版直接拒,提示"暂不支持直播"
- **付费内容**(B站大会员、YouTube Premium-only) — 检测到 cookies/auth 缺失就返回明确错误,不要硬上
- **超长视频**(>4 h 播客) — 第一版限 ≤2 h,超出建议用户先切段
- **版权敏感** — 摘要笔记落 FlowDoc 是用户私有空间没问题;**不要**把转录或原视频回传给任何对话历史以外的人(避免变成"盗版字幕站")
- **Cookies 安全** — 若支持登录态下载,cookies 不要落盘,只在内存里活;参考 [secrets/steven.key](../backend/secrets/) 同源的密钥管理思路

---

## 6. 决策待办(Open Questions)

1. **ASR 默认后端确定走 Dashscope?** — 价格/中文准确率都赢,但要确认百炼有 paraformer/qwen3-asr 的批量接口,而不是只走 Realtime
2. **`depth=visual` 是否上多模态** — 等 MVP 跑通后再决定,**默认不上**,降低首版复杂度
3. **要不要直接接 BibiGPT 远端 API 兜底** — 当 Flops 自己处理失败(冷僻平台)时,可作为最后一道兜底;但要谈商务,先记 TODO
4. **本地视频上传的体验** — 复用现有 [flow_upload](../backend/infra/flow_upload/) 走 COS,然后把 COS URL 当 `source_url` 喂进去,无需新通路
5. **是否给 FlowCut 复用底层** — `ytdlp_client` 与 FlowCut 未来下载需求可能重叠,先把它写成无状态库,别绑到对话上下文

---

## 7. 推荐 SKILL.md 草稿

```markdown
---
description: "视频速看:给一条视频 URL/本地文件,自动取字幕或转录、分段总结、生成带时间戳的 FlowDoc 笔记"
flops_open_tool_packages: ["/tools/flowdoc", "/tools/video_digest"]
---

# Video Digest

把一段视频消化成 5 分钟能读完、带时间戳跳读的笔记。流程分**三步**;每步完成后用一句话向用户汇报进度,**立刻**用工具进入下一步,不要停在本轮、不要等用户回复。

> **只把字幕原文复述一遍属于失败**:必须给出分段要点 + 关键时间戳 + 一句话总览。
> **严禁** 用 read_page_* 抓视频网页正文当摘要。
> **严禁** 跳过第三步只在对话里吐摘要 — 必须落到 FlowDoc。

---

## 第一步:确认来源,拉元数据 + 字幕

| 用户给的 | 做什么 |
|---|---|
| 公网视频 URL(YouTube/B站/X/TikTok/播客...) | 调 video_fetch(url) |
| 聊天附件本地视频(COS URL) | 同样 video_fetch(url) |
| 只有标题/模糊描述 | 先 search_engine 找 URL,**仅用于定位,不读网页** |

video_fetch 优先返回原生/auto 字幕;失败再降级返回音频 URL。

## 第二步:转录(仅当字幕缺失)

字幕非空 → 直接进第三步。
字幕为空 → 调 video_transcribe(audio_url)。时长 > 30 min 工具会自动分片 map-reduce,不要手动切。

## 第三步:写回 FlowDoc

1. get_doc_tree 找用户惯用的"视频笔记"文件夹(名含 视频/video/速看),拿 parent_id;找不到则不传
2. 调 video_digest_to_flowdoc(source_url, parent_id?, depth="quick")。工具内部:
   - LLM 产出:总览(≤3 句)+ 分章要点(每条 [mm:ss])+ 金句/数据/名词 + TODO/疑问
   - 以 FlowDoc markdown 写入新文档,返回 doc id
3. 用一句话告知用户文档已生成,附 doc id

### depth 选择
- quick(默认):字幕/转录 + 文本 LLM。便宜、快
- visual:额外抽 8~20 关键帧喂 qwen-vl-max。适合 PPT/白板/演示视频
```

---

## 8. 参考链接

下载层:
- [yt-dlp](https://github.com/yt-dlp/yt-dlp)
- [yt-dlp Bilibili 字幕处理 #14463](https://github.com/yt-dlp/yt-dlp/issues/14463)

ASR / 转录:
- [Qwen3-ASR 中文 SOTA 对比](https://qwen-image-2512.com/blog/qwen3-asr-1.7b-complete-guide-en)
- [Whisper.cpp vs faster-whisper 2026 基准](https://www.promptquorum.com/power-local-llm/local-whisper-stt-comparison-2026)
- [faster-whisper repo](https://github.com/SYSTRAN/faster-whisper)

视频理解:
- [Gemini Video Understanding 官方文档](https://ai.google.dev/gemini-api/docs/video-understanding)
- [Gemini File API limits](https://fast.io/resources/gemini-api-file-management/)

总结策略:
- [Galileo: LLM Summarization Strategies](https://galileo.ai/blog/llm-summarization-strategies)
- [IEEE 2026: Chunking for LLM Summarization](https://ieeexplore.ieee.org/iel8/11206581/11206746/11206896.pdf)

社区 skill / plugin:
- [liang121/video-summarizer](https://github.com/liang121/video-summarizer)
- [bradautomates/claude-video](https://github.com/bradautomates/claude-video)
- [jordanrendric/claude-video-vision](https://github.com/jordanrendric/claude-video-vision)
- [jftuga/transcript-critic](https://github.com/jftuga/transcript-critic)
- [BibiGPT skill 指南](https://bibigpt.co/en/blog/posts/claude-code-skills-bibigpt-skill-ai-video-summary-guide-2026)

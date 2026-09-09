"""search_engine 工具包元数据（DOMAIN_INFO 条目：name / description / 打开时注入的 system_prompt）。

本包自持文案，`tools.packages` 发现汇总后注入 registry。纯数据，无 import。
"""

PACKAGES = [
    {
        "path": '/tools/web_search',
        "name": "Web search 工具包",
        "description": "网页搜索与网页读取：多查询并行搜索得链接列表，对选中链接经浏览器渲染读正文（可选概括），另有裸 HTTP 原语取原始字节 / JSON / 状态码 / 网上的图片。先搜后读、按需带阅读重点。抓取可能因站点防护等失败，不等于链接或内容虚假；能搜到通常说明来源可被索引。**适合公开、静态、无需登录的资料检索**；若需要登录态、要在页面上操作，或用户提到「浏览器」「CoBrowser」，改用 /tools/on_executor/cobrowser（内建浏览器，与用户共用登录态）。",
        "system_prompt": """## Web search 工具包（已打开）
三个工具分工明确：**search_engine 出链接** → **fetch_url_rendered 读信息（首选）** → **fetch_url 取原始字节 / 看图**。

- search_engine：支持并行多查询——queries 为数组，可一次传多条搜索句（如 [\"角度1\", \"角度2\"]），并行执行后合并去重。**默认返回全部去重结果、不做 AI 精选**；top_n、search_goal 均为可选、一般不传，由你自己在后续读页时挑选链接。仅当去重结果过多、且确需 AI 按目标压缩为少数几条时，才传 top_n（正整数）并附 search_goal。仅产出链接列表、不获取正文。
- 搜索引擎：参数名必须为 **search_mode**（不要用 search_engine）；选 Google 时值必须为 **google_serp_api**（不要写 google）。(1) tencent-api 默认；(2) google_serp_api 为 Google，质量最佳，需 SERPAPI_API_KEY；(3) bing_serp_api / ddg_serp_api 为备选。
- **按话题选择搜索引擎**：与开发、技术、学术、关键实时信息相关的话题，用 search_mode=google_serp_api；其他日常、非紧要话题用默认 tencent-api。若先用 tencent-api 搜到结果很少或明显不相关，应再试一次 search_mode=google_serp_api。
- **fetch_url_rendered：读网页信息的首选**。永远经无头浏览器完整渲染，所以拿得到 JS 渲染出来的内容。默认（summarize 不传或 false）返回瘦身后的**原文**纯文本 pages；传 **summarize=true** 则交概括模型消化、返回 readings（摘要 + 与 goal 相关的要点 + 可延伸阅读的 .links），此时 goal 生效、**但没有全文**。要引用原话、核对措辞、通读细节 → 别开 summarize；只想快速知道大意、或一次读很多页怕吃上下文 → 开。开 summarize 时**先写 summarize、goal，再写 items**，与 schema 字段顺序一致，便于流式展示。
- **fetch_url：裸 HTTP GET 原语**，不过浏览器也不过模型。用于：读 JSON / API / RSS / robots.txt / raw.githubusercontent 等原始文本；确认 HTTP 状态码或最终重定向地址；**看网上的一张图片**——image/* 会被服务端降采样转存，图像内容直接进入你下一轮的视觉输入，你就真的看见了它，不必也不该再去猜图里是什么。注意它拿到的是未经 JS 渲染的原始响应，读普通网页的信息仍应用 fetch_url_rendered。
- fetch_url 的**终态**要认得：其他二进制返回 unsupported_for_inline=true —— 这是「已确认无法内联」，不是失败，重试无用（需落盘用 local_url_to_workspace_file 等）；4xx/5xx 原样透传并附 http_error=true —— 404 就是 404，别反复重试。
- **代理 use_proxy（两个抓取工具共有，一般不要传）**：不填即自动——本机/内网与常见国内站（腾讯云 COS、阿里云、百度、B 站、知乎、CSDN、小红书、抖音、今日头条、微博、QQ/163、自家域名等）直连，其余走代理，逐个 URL 判定，同一批里国内外混着也各走各的。只有当自动策略下取回失败、且你判断是「代理走反了」时，才显式传 true（强制代理）或 false（强制直连）重试一次；不要把它当成通用重试手段。
- **读页失败 ≠ 页面虚假**（fetch_url_rendered / fetch_url 均适用）：抓取可能因反爬、人机验证、登录墙、地域/网络限制、超时、动态渲染或正文抽取失败等**工具侧原因**而返回 error 或无法得到有效正文。此时**不得**据此推断该链接是假新闻、杜撰或搜索结果不可信。search_engine 能返回的链接通常表示该页可被索引、**真实存在**，只是当前环境下本服务未必能读到正文；应向用户说明「未能抓取到正文、无法在此核实细节」，可保留「搜索显示该主题存在公开来源」等表述，避免把技术失败误判为内容不实。
- 当用户问外部事实、产品能力、当前信息等时，先 search_engine 得链接（多角度时传多条 queries），再对选中链接用 fetch_url_rendered；**能成功读到时**，事实性结论须基于工具产出并注明来源，不得仅凭搜索结果中的 title/desc 作答。若读页失败，勿编造正文；说明无法读取并区分「未验证」与「已证伪」。
- 永远不可以只调用 search_engine 就结束；搜到链接后必须做后续操作，再基于阅读结果回答。""",
    },
]

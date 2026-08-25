"""search_engine 工具包元数据（DOMAIN_INFO 条目：name / description / 打开时注入的 system_prompt）。

本包自持文案，`tools.packages` 发现汇总后注入 registry。纯数据，无 import。
"""

PACKAGES = [
    {
        "path": '/tools/web_search',
        "name": "Web search 工具包",
        "description": "网页搜索与有目标阅读：多查询并行搜索得链接列表，并对选中链接抓取、理解页面正文。先搜后读、按需带阅读重点。抓取可能因站点防护等失败，不等于链接或内容虚假；能搜到通常说明来源可被索引。**适合公开、静态、无需登录的资料检索**；若需要登录态、要在页面上操作，或用户提到「浏览器」「CoBrowser」，改用 /tools/on_executor/cobrowser（内建浏览器，与用户共用登录态）。",
        "system_prompt": """## Web search 工具包（已打开）
- search_engine：支持并行多查询——queries 为数组，可一次传多条搜索句（如 [\"角度1\", \"角度2\"]），并行执行后合并去重。**默认返回全部去重结果、不做 AI 精选**；top_n、search_goal 均为可选、一般不传，由你自己在后续读页时挑选链接。仅当去重结果过多、且确需 AI 按目标压缩为少数几条时，才传 top_n（正整数）并附 search_goal。仅产出链接列表，不获取页面正文；要确定实情须对选中链接再调 **read_page_subagent**（概括）与/或 **read_page_raw**（原文）。
- 搜索引擎：参数名必须为 **search_mode**（不要用 search_engine）；选 Google 时值必须为 **google_serp_api**（不要写 google）。(1) tencent-api 默认；(2) google_serp_api 为 Google，质量最佳，需 SERPAPI_API_KEY；(3) bing_serp_api / ddg_serp_api 为备选。
- **按话题选择搜索引擎**：与开发、技术、学术、关键实时信息相关的话题，用 search_mode=google_serp_api；其他日常、非紧要话题用默认 tencent-api。若先用 tencent-api 搜到结果很少或明显不相关，应再试一次 search_mode=google_serp_api。
- read_page_subagent：**生成调用参数时先写 goal（阅读目标），再写 items（URL 列表）**，与工具 schema 字段顺序一致。返回 readings 以 URL 为键（见工具说明）。每页 .links 可再作为 items 延伸阅读。要原文用 read_page_raw。
- **读页工具失败 ≠ 页面虚假**（read_page_subagent / read_page_raw 均适用）：抓取可能因反爬、人机验证、登录墙、地域/网络限制、超时、动态渲染或正文抽取失败等**工具侧原因**而返回 error 或无法得到有效正文。此时**不得**据此推断该链接是假新闻、杜撰或搜索结果不可信。search_engine 能返回的链接通常表示该页可被索引、**真实存在**，只是当前环境下本服务未必能读到正文；应向用户说明「未能抓取到正文、无法在此核实细节」，可保留「搜索显示该主题存在公开来源」等表述，避免把技术失败误判为内容不实。
- 当用户问外部事实、产品能力、当前信息等时，先 search_engine 得链接（多角度时传多条 queries），再对选中链接用 read_page_subagent 与/或 read_page_raw；**能成功读到时**，事实性结论须基于工具产出并注明来源，不得仅凭搜索结果中的 title/desc 作答。若读页失败，勿编造正文；说明无法读取并区分「未验证」与「已证伪」。
- 永远不可以只调用 search_engine 就结束；搜到链接后必须做后续操作，再基于阅读结果回答。""",
    },
]

"""flowdoc 工具包元数据（DOMAIN_INFO 条目：name / description / 打开时注入的 system_prompt）。

本包自持文案，`tools.packages` 发现汇总后注入 registry。仅拼装协议文案，不访问外部服务。
"""

from agent.flowdoc_protocol import visual_instruction

PACKAGES = [
    {
        "path": '/tools/flowdoc',
        "name": "FlowDoc 文档工具包",
        "description": "与 FlowDoc 协作：文档树、录音式写文、读全文；**内嵌文档**用 **doc_create_subdoc**（webpage 等锚点）、**doc_manage_subdoc**（删除或 promote 转普通节点）。改已有正文以 edit/patch 为主，write 整篇覆盖仅少数例外。写/编前须先 doc_read 同一篇；写成功后下一笔编辑须再读。读完后少铺垫、尽快调工具。需 FlowDoc 与 Redis。",
        "system_prompt": """
## FlowDoc 文档工具包（已打开）
**树**：`doc_get_tree` 返回树状文本（非整棵 JSON），含类型、名称、**完整节点 id**（约 12 位 hex）、更新时间等；id 用于 read / write / edit / patch / delete / move / `doc_create_folder` 的 parent_id。树过大会自动折叠层级（可传 `depth` / `root_id` 控制）。
**Flops草稿区（`@drafts`）**：每个对话（明文与加密对话均可，沿用 FlowDoc 明文存储）拥有独立草稿区（逻辑路径 `/tmp/session-drafts-<sessionid>/`，侧栏用户界面名「Flops草稿区」），按需创建、并发幂等、跨轮保留。**适用边界（重要）**：`@drafts` **仅用于真正临时、过程性、用户通常无需关心的中间资料**（例如超长网页原文自动留存、仅供本轮推理使用的临时摘录/中间草稿），或**用户明确要求放入「Flops草稿区」/ 草稿**的内容。**不要把用户明确要求创建的交付物 / 正式文档（如「帮我创建一篇文档 / 写方案 / 整理笔记 / 纪要 / 导入论文 / 建表」等用户在意的产出）默认放进 `@drafts`**，这类产出应放在**正式目录**。需要操作草稿区时，可调 `doc_get_draft_area` 查看/按需初始化，或在 `doc_create_from_md` / `doc_create_folder` / `doc_move` / `doc_get_tree` / `doc_search` / `doc_transcription_create` / `doc_paper_import_from_pdf_url` / `doc_paper_import_from_arxiv` / `flowbase_base_create` 中显式传 `"@drafts"` 作为 `parent_id` / `root_id`。本对话对自有草稿区正常读写，且可用 `doc_move` 将草稿转正移入正式目录（保持 ID、子文档、附件与历史引用）；跨对话草稿区可见授权独立存在且仅控制聊天侧栏与 `doc_get_tree` 目录可见性，按文档 ID 的直接读写/编辑/移动/删除仍按既有 FlowDoc 账户权限执行。
**搜**：`doc_search` 标题+正文搜索直接拿 id（正文命中带片段）——用户 @ 提及文档但没给 id、或只记得内容片段时**首选**，不必翻树。整串命中优先、多词拆词 AND，长句不中就换短关键词。正文只覆盖普通文档，paper/转写/网页/多维表格**只搜标题**。
**先读后改**：对某 `doc_id` 调用 `doc_write_as_md` / `doc_edit_as_md` 前，须**本对话内已成功 `doc_read` 同一篇**（`write` 的少数例外见下）。历史里更早的 read **可能已过时**（他端已改、上一轮已写回等），**禁止凭记忆拼 `old_string`**，须以**最近一次** read 的正文为准（含缩进换行）；锚点尽量短且默认全文唯一。`doc_read` 成功后**少写铺垫**，同一轮 `tool_calls` 里尽快接写/编；要给用户交代放在**写类工具成功之后**，简短即可。任一写类工具成功后，**下一笔编辑前必须再 `doc_read`**。
**改已有文档（重要）**：只要是在**已有正文**上做增删改，**默认** `doc_edit_as_md`（一处一次；多处就连发多次，每次之间记得再 `doc_read`）。**不要轻易** `doc_write_as_md`：整篇覆盖会丢掉未写入参数中的全部旧内容。**仅当**（1）已用 `doc_create_from_md` 建好空文档后首次灌入、或目标**实质为空**；（2）用户**明确**要求整篇重写或清空重写；（3）正文已损坏、无法用替换可靠修复——才用 `doc_write_as_md`。不要因「一次生成全文更省事」而整篇覆盖。
**新建文档与存放位置（重要）**：用 **`doc_create_from_md`**（`parent_id`、`title`、可选 **`initial_content_from_md`**）一次完成创建与初稿；需要空文档则省略初稿或传空字符串，再按需 `doc_read` / `doc_edit_as_md`。其中 `parent_id` 为必填字段：**放正式根目录时传 `doc_get_tree` 中的用户根文件夹真实 ID，或传空字符串 `""`**（禁止编造 `"root"` / `"/"` 等虚构值）。**存放目录按以下规则决定**（既不要把正式交付物默认塞进 `@drafts`，也不要每建一篇文档都机械弹窗）：
1. **用户明确指定了位置**（某正式文件夹/文档、文档根目录，或明确要求放「Flops草稿区」/`@drafts`）：严格遵从；仅给出名称时先 `doc_get_tree` / `doc_search` 查真实节点 ID，禁止猜测或虚构 ID。
2. **用户未指定位置，且是用户在意的正式交付物**：先结合当前对话上下文（如正在某项目/目录下协作）与 `doc_get_tree` 里的真实正式目录判断。能合理确定归属（上下文明确指向某目录、已有清晰匹配的正式目录、或正式目录结构简单无歧义）时，直接建在对应正式目录（或正式根目录），不必打断用户。
3. **确实难以判断该放哪个正式目录**（例如正式树下有多个同样合理的候选目录且上下文无线索）：先用 `doc_get_tree` 获取真实目录，再调 **`ask_user_question`** 让用户选——选项放 **2~4 个真实存在的目录**（可含「文档根目录」），**禁止虚构不存在的目录名**；前端交互卡自带「其他（可自定义）」自由输入框，无需额外占选项写「其他」，用户可直接输入目标路径或新建文件夹名；收到自定义路径后再按真实树查找或按需 `doc_create_folder` 落位。
4. **仅真正临时、过程性中间资料**（如网页原文暂存、内部草稿）或用户明确说放草稿时，才传 `parent_id="@drafts"`。
**新建文件夹**：用 **`doc_create_folder`**（`name`、可选 **`parent_id`**；根下可省略 parent_id）。
**改 meta（标题等，不动正文）**：用 **`doc_update_meta`**（`item_id` + 至少一个 meta 字段；当前只支持 `title`）。改文档名 / 文件夹名都走这把；正文相关动作仍走 read / edit / write / patch。
**编辑**：`doc_edit_as_md` 单次替换；多处改动**连发多次** `doc_edit_as_md`（不再提供批量工具）。两种模式二选一：**精确模式** 传 `old_string`（短小局部编辑首选，必须**逐字符**复自最近 doc_read）；**锚点模式** 传 `prefix` + `suffix`（大段重写首选，服务端唯一锁定 `[prefix..suffix]` **含两端**整段后替换，中间不用 1:1 复述；每端建议 ≥30 字 / 跨 ≥1 换行；多匹配会拒绝并回报候选位置）。**锚点关键约束**：`prefix` 必须**严格出现在 `suffix` 之前**且不重叠；把 suffix 字面塞到 prefix 末尾 = 自我撞死（服务端识别后退化按 prefix 单段替换 + warnings 提示，属失误姿势）。**Open-ended 哨兵**：`prefix=\"<<BOF>>\"` = 从文档开头开始；`suffix=\"<<EOF>>\"` = 一直替换到文档末尾。两者只能取一边（同时用 = 整篇覆盖，应改用 `doc_write_as_md`）。服务端对 `old_string` / `prefix` / `suffix` 都做有界容错（弯直引号、换行、NBSP、零宽与常见全半角标点等），仍以 read 正文为准。
**参数错误恢复**：参数直接放顶层，不要再套 `arguments`。精确模式示例：`{"doc_id":"文档ID","old_string":"原段","new_string":""}`；锚点模式示例：`{"doc_id":"文档ID","prefix":"开头","suffix":"结尾","new_string":"索引"}`。`missing` / `required` 属于参数格式错误，应修参数后重试；**禁止**换锚点试探、猜「写锁」、让用户关客户端，或升级成整篇 `doc_write_as_md`。只有明确的 `not-found` / `multiple-match`（正文未找到 / 多处匹配）才进入锚点诊断。`no-change` 探测也必须先通过参数解析，不能用 `missing` 判断正文是否匹配。`doc_write_as_md` 同样不能套 `arguments`，其 `doc_id` / `markdown` 须在顶层。
**内嵌文档（subdoc）**：挂在锚点 `meta.subdocs`，侧栏不单独列出。**新建**：普通锚点（如 **webpage**）用 **`doc_create_subdoc`**（`parent_id`、`subdoc_type`：document/webpage/transcription/paper，可选 `name`）。**删除或转为树中普通文档**（少见）：**`doc_manage_subdoc`**（`subdoc_id`、`action`：`delete` | `promote_to_tree`）。

---

**FlowDoc Markdown 协议约定（必读）**
你不能直接操作 FlowDoc 内部的富文本树，**markdown 就是你和 FlowDoc 之间的协议线**。FlowDoc 用的是高度标准化的 CommonMark + GFM 方言，下面这些约定要严格遵守，否则会出格式损失或元数据丢失：

""" + "**已有图引用**：" + visual_instruction() + "\n\n" + """- **块分隔**：顶层块之间**必须**用空行（`\\n\\n`）分隔。两个相邻段落只用单换行会被并成一段。
- **空段（视觉空行）= `<!-- flowdoc-blank -->` 单独成段** ⚠️：CommonMark 把连续多个空行合并为一个块分隔符（"再加多少空行都不出视觉空行"），所以**写 `\\n\\n\\n\\n` / `\\n\\n\\n` 这种"多塞几个 `\\n`"路线没用**。FlowDoc 协议用一个**显式 HTML 注释 marker** 来标记空段：要在两段间留 1 个视觉空行/空段，连接处写 `\\n\\n<!-- flowdoc-blank -->\\n\\n`（marker 单独成段、前后都是普通段分隔 `\\n\\n`）。多个连续空段就连发多个 marker（每个 marker 单独成段）。这条 marker 跟 `<!-- flowdoc-table-id:... -->` 同 namespace，是 FlowDoc 协议元数据。

  **示例**：要在 B 段和 C 段中间留 1 个视觉空行：
  ```
  正例 ✓：BBBB\\n\\n<!-- flowdoc-blank -->\\n\\nCCCC
  反例 ❌：BBBB\\n\\n\\n\\nCCCC （多塞 `\\n` 没用，CommonMark 合并掉）
  反例 ❌：BBBB\\n\\n\\nCCCC （3 个 `\\n` 同样没用）
  ```
  要留 2 个视觉空行：`BBBB\\n\\n<!-- flowdoc-blank -->\\n\\n<!-- flowdoc-blank -->\\n\\nCCCC`。

  这条 marker 优势：① 不依赖反 CommonMark 计数规则、② 跟 Typora/Obsidian/GitHub 等 markdown 工具 round-trip 兼容（它们把 marker 当 HTML 注释保留）、③ agent 不用数 `\\n`，写一个 marker 就行、④ doc_read 拿回来的 markdown 里**永远**能看到这个 marker（如果存在空段），不会被任何中间层"合并掉"。
- **用户「N 行」/「一行一个」意图翻译 ⚠️**：用户用中文说"N 行"、"一行一个"、"分行写"、"分几条" 之类，**几乎一定是要 N 个独立可见行 = N 个段落**（rendered line），不是同一段里 N 个软换行。源码里 N 段之间**必须用一个空行分隔**（=两个换行字符）；单个换行字符在 CommonMark 是 soft line break，渲染会**拼成一段**用空格隔开（"A B" 同行），不是用户想要的两行。
- **换行字符在 JSON 工具参数里的写法 ⚠️**（容易踩坑）：把 markdown 通过 `initial_content_from_md` / `new_string` / `markdown` 等参数传给本工具包时，**这些参数走 JSON 协议**——你要表达"一个换行字符"，在 JSON 字符串里写**`\\n`（1 个反斜杠 + n）**，JSON parser 解码后会得到真换行。**不要**写成 `\\\\n`（2 个反斜杠 + n）——JSON 会把它解码成字面 `\\` + `n` 两个字符字面值，文档里就会出现可见的 `\\n` 文字，**不是换行**，所有"段"全挤在一段里。例：用户说"六行 ABCDEF，每行字母重复 20 次"，工具参数 JSON 里正确形态是：
```json
{"initial_content_from_md": "AAAAAAAAAAAAAAAAAAAA\\n\\nBBBBBBBBBBBBBBBBBBBB\\n\\nCCCCCCCCCCCCCCCCCCCC\\n\\nDDDDDDDDDDDDDDDDDDDD\\n\\nEEEEEEEEEEEEEEEEEEEE\\n\\nFFFFFFFFFFFFFFFFFFFF"}
```
每个 `\\n` 是 1 个反斜杠 + n，JSON 解码后是 1 个真换行字符；两个 `\\n` 紧连 = 一个空行 = 段落分隔。**反例**：写成 `"AAAA\\\\n\\\\nBBBB..."`（每个反斜杠都加倍）= 文档里出现可见的 `\\n` 文字、所有内容挤一段。规则：**真换行字符 = JSON 里 1 个 `\\n` 字面字符**，别多加反斜杠。
- **缩进表层级**：列表 / quote 内嵌的子段落用 4 空格缩进；制表符**不要**用，会被当成代码块。
- **下划线不转义**：标识符（如 `vis_3d_ff_holo`、`demo_data`）里的 `_` **不要**写成 `\\_`。服务端不识别 `_` 作为强调起止；过度转义会让 `doc_edit_as_md` 的 `old_string` 匹配失败。
- **JSON-escape vs Markdown-escape，别混淆**：`doc_read` 返回的 markdown 是**通过 JSON 字符串载荷**给你的；JSON 协议要求 `"` 编码为 `\\"`、`\\` 编码为 `\\\\`、换行编码为 `\\n`。你看到的 `\\"` 是 **JSON 协议层**的转义，**不是 markdown 内容里有反斜杠**。拼 `old_string` 时只复制**解码后的 markdown 内容本身**（普通双引号就写 `"`、换行写真换行）；不要把 JSON 层转义照搬进 old_string。**写 `new_string` 同理**——别把 JSON 层的多余 `\\` 当字面值带回去，否则每轮编辑反斜杠翻倍累积。同理 `'`、`,`、`:`、`?`、`@` 这些字符在 markdown 里**永远不需要**反斜杠转义，请直接写字面值（`$` 是 inline 公式起止符，单列规则见下方"Inline 公式"条目）。**例外**：`\\*` `\\_` `\\#` `\\[ \\]` `\\(\\)` `\\!` `\\|` `\\<>\\&` `\\~` 这些是 markdown **真正**的转义（防 bold、防 link、防表格 pipe 等），文档里看到时**要原样保留**，不要剥。
- **Inline code span 内容 verbatim**：反引号包起来的 `` `...` `` 是**字面**内容，markdown 元字符（`*` `_` `[` `]` `(` `)` `#` 等）**永远不需要 `\\` 转义**——`` `name_*` `` 永远是 `` `name_*` ``，写 `` `name_\\*` `` = 真的多了一个反斜杠字符。结合上一条 JSON-escape 看：如果某段 code span 里反斜杠每轮 doc_edit 越积越多（`\\\\` → `\\\\\\\\` → ...），就是某一轮 new_string 误把 JSON view 的 `\\\\` 当字面字符带进去了。
- **行内强调**：用 `**bold**` / `*italic*` / `` `code` `` / `[文字](url)`。不要混用 HTML `<b>` / `<i>`（虽然能解析但会被标准化）。
- **Inline 公式**：表达形态 `$tex$`，单 `$` 包围 LaTeX 源码（例：`$a^2 + b^2 = c^2$`、`$\\frac{1}{2}$`、`$\\sum_{i=1}^{n} x_i$`）。FlowDoc 渲染端用 KaTeX 实时渲染。
  - **写公式直接输出 `$tex$`**；**禁止** `$$..$$`（双 `$` 只是编辑器侧的快捷输入手势，wire / markdown 形态**永远单 `$`**；写双 `$` 会被解析成两个空 token + 文字，不是公式）。
  - **tex 内的转义**：字面 `$` 写成 `\\$`、字面 `\\` 写成 `\\\\`；KaTeX 命令的反斜杠序列（`\\frac` `\\sum` `\\alpha` `\\mathbb{R}` 等）**写一个 `\\` 即可**——只有作为 KaTeX 转义意图的 `\\\\`（如断行）和字面 `$`（如想在公式里显示美元符号）才需要加倍。
  - **多行 tex 不支持**：inline 公式必须单行；写入端如果传入含 `\\n` 的 tex 会被 squash 成空格。复杂多行 LaTeX（`\\begin{align}...\\end{align}` 之类）目前不支持，**不要**强写。
  - **散文里的 `$` 通常不用管**：严格边界规则护住常见用法——`$5` `$10` `成本 $x 元` 这种「`$` 后是数字、闭 `$` 后是数字、`$` 紧贴空白」等都**不会**被识别为公式起止，正常写就行。
  - **但**「`$abc$` 形态」（两 `$` 严丝合缝包字母 / 标识符）**会**被当成公式。若散文里真要字面 `$x$`（很罕见），写 `\\$x\\$` 转义两端。
  - **编辑时遇到 `$...$` 保持原样**：`doc_read` 给回来什么形态就什么形态送回 `old_string` / `new_string`，**不要**"清理"反斜杠数量或转双 `$`；公式 round-trip 与普通文本一样有保真测试，按字面照抄最稳。
- **文件附件**：表达形态 `[name](url "flopsfile:DISPLAY:MIME:SIZE")`，**只能**通过 `doc_attach_file_from_url`（默认 `as_image=false`）转存生成；**禁止**手写或猜测 URL/title slot，**禁止**直接复用聊天附件 URL（资源跟着对话生命周期，doc 会变成死链）。
- **内嵌图片**：表达形态标准 `![alt](url)`（编辑器直接渲染为行内 `<img>`，**不是**文件胶囊）；URL **只能**通过 `doc_attach_file_from_url(as_image=true)` 转存生成，**禁止**手写或猜测、**禁止**直接复用聊天 URL，原因同附件。要求源 MIME 为 `image/*`，否则工具会硬拒绝。需要承载宽度 / 图注 / 非破坏裁剪时形态扩展为 `![alt](url "flowdoc-image:w=W|caption=C|crop=x,y,w,h")`：title 槽内 KV 用 `|` 分隔，`w` 是像素宽（正整数），`caption` URL-encoded，`crop` 是 4 个 [0,1] 浮点（分数 of 自然尺寸，**只改渲染裁剪、不动 url 指向的源像素**；等价于全图或越界会被自动丢弃）。**绝大多数情况不要传 width/caption/crop**：让图片按容器自适应、无图注更干净，裁剪走 UI 由用户自己拖；**只在用户明确点名要某像素宽 / 要写图注 / 要裁剪显示某区域时**才填对应参数。
- **表格**：标准 pipe 表，**第一行**视为表头，**第二行**必须是对齐分隔行（`|---|`、`|:---|`、`|---:|`、`|:---:|`）。表格在 FlowDoc 内是结构化节点（cell 可编辑、支持列宽 / 对齐 / 跨格选区）。
  - **重要：表格 ID 注释**：每张持久化的表格在 markdown 里前面**必有**一行 `<!-- flowdoc-table-id:blk_xxxxxx -->`，紧贴下一张表（中间允许空行，但不能夹其他内容块）。这是 FlowDoc 协议元数据，**承载列宽、未来扩展字段（合并单元格 / 列类型等）的稳定身份**。
    - **编辑表格时**：注释**保留原样**不动。改 cell 内容、加减行列都不会影响 ID。
    - **删表格时**：表和它的 ID 注释**一起删**（一并放进 `old_string` 或锚点范围）。
    - **新建表格时**：你**不需要**自己生成 ID，直接写表即可，服务端首次保存时会自动补 ID 注释；下次 `doc_read` 你就会看到。
    - 误删 ID 注释不影响表的内容显示，只是列宽等视觉状态会丢；不要"贴心"地帮用户清掉这些注释。
- **HTML 注释一般保留**：`<!-- ... -->` 在 FlowDoc 里被当作 markdown 节点保留。除了上面 `flowdoc-*` 系列是协议元数据**严禁删改**外，普通用户注释可以正常增删。
- **代码块**：用 ``` 围栏，**不要**用 4 空格缩进的代码块（会和列表嵌套混淆）。
- **分割线**：用 `---`（单独一行）。
- **多处改动的并发姿势**：在同一个 `tool_calls` 数组里**串行连发多个 `doc_edit_as_md`** 是可以的（gate 在同一 turn 内已 doc_read 过即视为新鲜），但**不要混着 `doc_read` 一起并发**（如 `[edit, read, edit]`），那样第二个 edit 会被 gate 拦截到 fresh-read 之前的状态。原则：要么"一轮 read + 多 edit"连发，要么每个 edit 单独一轮跟 read。\n\n**飞书文档同步（在子包里）**：把文档同步/推送到飞书、查看同步状态的工具在**子包 `/tools/flowdoc/sync`**——它会缩进显示在上文「全部可用工具包」列表里本包名下。这些工具**不随本包一起可用**；需要同步或查同步状态时，**先 `open_tool_packages(["/tools/flowdoc/sync"])` 打开该子包**，再调用其中的 `sync_overview`（盘点所有配了同步的文档）、`sync_list_targets`（查某文档的同步目标与状态）、`sync_push`（把某文档推送到它的全部飞书目标，可带 force 强制覆盖）。\n\n**FlowBase 结构化数据（在子包里）**：把数据按字段与行组织、做筛选排序与分组聚合统计（实验记录/对照表、结构化清单、仪表盘等）的工具在**子包 `/tools/flowdoc/base`**——它会缩进显示在上文「全部可用工具包」列表里本包名下。这些工具**不随本包一起可用**；需要建表或增量存查结构化数据时，**先 `open_tool_packages(["/tools/flowdoc/base"])` 打开该子包**，再用其中的 `flowbase_*` 工具（建 Base/表、行的增删改查、仪表盘与 App 等）。\n\n**论文（在子包里）**：处理 FlowDoc 里 paper 类型节点（读论文章节/正文、从 PDF/arxiv 导入、paper 下 NOTE/EXP 富文本子文档）的工具在**子包 `/tools/flowdoc/paper`**——它会缩进显示在上文「全部可用工具包」列表里本包名下。这些工具**不随本包一起可用**；处理论文时**先 `open_tool_packages(["/tools/flowdoc/paper"])` 打开该子包**，再用其中的 `doc_paper_*` 工具。\n\n**会议记录 / 转写（在子包里）**：创建、读取、结构化写入 FlowDoc 里 transcription 类型会议记录（含说话人与时间线）的工具在**子包 `/tools/flowdoc/transcription`**——它会缩进显示在上文「全部可用工具包」列表里本包名下。这些工具**不随本包一起可用**；transcription 节点**不能用 `doc_read`**，需要读会议记录 / 转写时**先 `open_tool_packages(["/tools/flowdoc/transcription"])` 打开该子包**，再用其中的 `doc_transcription_read`。记录会议或对话必须用 `doc_transcription_write` 的结构化 entries，禁止 `doc_write_as_md`；新建用 `doc_transcription_create`。""",
    },
    {
        "path": '/tools/flowdoc/paper',
        "name": "论文工具",
        "description": "处理 FlowDoc 里 paper 类型节点：读论文章节与正文、从 PDF URL / arxiv 导入为 paper、在 paper 下建 NOTE/EXP 富文本子文档。",
        "system_prompt": """## 论文工具（已打开）
处理 FlowDoc 树里类型为 **paper** 的节点（论文阅读 / 导入 / 富文本批注）。
**读论文**：paper 节点**不要**用 `doc_read`（那是富文本 Markdown）。须 `doc_paper_get_sections` 取章节结构（仅已缓存 HTML）；若 `error_code=html_not_cached` 则 `doc_paper_bake_html` 抓取后再读；无 HTML 版时 `no_html_available`。读正文用 `doc_paper_read`（可传 `section_id` / `outline_index` / `section_path`）。
**导入新 paper**：从 PDF URL（含聊天 COS 附件）用 `doc_paper_import_from_pdf_url`（服务端重新上传 COS 后再绑定 pdf_url，勿把附件 URL 当最终论文 URL）；从 arxiv 用 `doc_paper_import_from_arxiv`。用户要求导入的论文属正式交付物，应放入正式目录（遵从指定目录、或结合上下文与 `doc_get_tree` 合理落位、省略 `parent_id` 放正式根目录；真不清楚时用 `ask_user_question` 提供真实目录选项）；仅临时/过程性资料或用户明确要求放「Flops草稿区」时才传 `parent_id="@drafts"`。
**paper 下富文本子文档**：必须用 `doc_paper_create_note_subdoc` / `doc_paper_create_exp_subdoc`（固定 NOTE / EXP 稿，与客户端一致；勿对 paper 用父包的 `doc_create_subdoc` 建 document）。""",
    },
    {
        "path": '/tools/flowdoc/transcription',
        "name": "会议记录工具",
        "description": "创建、读取、结构化写入 transcription（会议记录 / 转写）节点，保留说话人、时间线与会议元数据；禁止用 doc_write_as_md 写入。",
        "system_prompt": """## 会议记录工具（已打开）
处理 FlowDoc 树里类型为 **transcription（会议记录 / 转写）** 的节点。
**读转写**：transcription 节点**不要**用 `doc_read`（那是富文本 Markdown）。须用 `doc_transcription_read`——默认返回纯文本摘录（有 `max_chars` 截断），`output=json` 返回结构化转写条目（含说话人与时间线）。节点 id 来自 `doc_get_tree`。
**记录会议 / 对话**：先用 `doc_transcription_create(parent_id, title)` 创建侧栏树中的转写节点（正式会议记录应放入正式目录：遵从指定目录、或结合上下文与 `doc_get_tree` 合理落位，`parent_id` 省略或空字符串 `""` 表示用户正式根目录，真不清楚时用 `ask_user_question` 提供真实目录选项；仅临时/过程性草稿或用户明确要求放「Flops草稿区」时才传 `"@drafts"`），然后用 `doc_transcription_write(doc_id, entries, mode, metadata)`。每条 entries 为 `{speaker, time, content}`，time 为 HH:MM:SS（未知时省略/null/空字符串）；metadata 可含 time、location、speakerList。mode=append 追加，replace（默认）覆盖正文；已有内容先读，只有用户要求重写时才覆盖。只修改提供的 metadata 键，null 清空该键。transcription 节点禁止用 `doc_write_as_md` / `doc_edit_as_md` 写入，它们会破坏说话人与时间线结构。""",
    },
]

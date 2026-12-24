"""flowbase 工具包元数据（DOMAIN_INFO 条目：name / description / 打开时注入的 system_prompt）。

本包自持文案，`tools.packages` 发现汇总后注入 registry。纯数据，无 import。
"""

PACKAGES = [
    {
        "path": '/tools/flowdoc/base',
        "name": "FlowBase 结构化数据工具包",
        "description": "轻量结构化数据库（Base → Table → 行，字段有类型）。**当用户/任务需要把数据按字段与行组织、并做筛选排序或分组聚合统计时优先打开**：实验记录与对照（如按日期分组统计 PSNR 均值）、结构化清单、可增量插入与查询的表格数据。支持字段类型 text/number/date/select/link 等，link 跨表引用；建 Base 会在 FlowDoc 树挂一个指针节点。数据存独立 flowbase.db，与文档正文/聊天隔离。",
        "system_prompt": """## FlowBase 结构化数据工具包（已打开）
轻量结构化数据库：**Base（容器）→ Table（有 schema 的数据表）→ 行**。数据存独立 `flowbase.db`，与 FlowDoc 正文 / 聊天隔离。建 Base 时会在 FlowDoc 树里挂一个 flowbase 指针节点。

**何时用**：需要把数据**按字段与行**组织、可增量插入、可筛选/排序/分页、可**分组聚合统计**（sum/avg/count/min/max）时。典型：实验记录与对照（按日期分组统计 PSNR 均值）、结构化清单、多次运行结果的累积表。**别**拿它当自由文本笔记（那用 FlowDoc）。

**字段类型**：text / long_text / number / checkbox / select / multi_select / date / datetime / url / email / **link** / **formula**。
- 字段 id 由系统分配（`field_NNN`），**行数据以 field id 为键**，不是显示名——插入/查询/更新都用 field id。建表后先看返回的 schema 拿 field id。
- **link**：`options.table_id` 指向**同一 Base 内另一张表**，值存被引用行的 `row_id`。被引用行删除时，引用它的 link 格会**自动清空**（级联置空）。
- **formula**：`options.formula_expression` 以 `{字段名}` 引用其它字段，支持 + - * / 括号与 SUM/AVG/COUNT/MIN/MAX；值由系统物化、只读。

**工具（17 个，命名即层级 `flowbase_<实体>_<动作>`）**：
- **Base**：`flowbase_base_create`（建 Base，返回 base_id + 挂 FlowDoc 指针节点；用户要求创建的正式数据表/Base 放正式目录，仅临时/过程性中间表或用户明说放「Flops草稿区」时才传 `parent_id="@drafts"`）
- **发现**：Base 就是 FlowDoc 树上的一种文档节点，用 `doc_get_tree` 找它（按名字/位置）；拿到的树节点 id 可**直接**传给下面任何 `base_id` 参数，无需换算。
  - `flowbase_content_list(base_id)`：列出**某个 Base** 内全部条目（表/仪表盘/内嵌文档混排；`base_id` 接受 Base id 或其 FlowDoc 树节点 id）。每条带 `kind`，其值即下一步工具前缀：`table`→`flowbase_table_*`（条目直接带回该表 schema）、`dashboard`→`flowbase_dashboard_*`、`subdoc`→FlowDoc 工具
- **Table**：`flowbase_table_create`（建表含初始 schema）/ `flowbase_table_delete` / `flowbase_table_alter_schema`（add/rename/update/delete/reorder 字段；op 粒度，rename 保数据+改公式、delete 拦截被依赖字段）
- **行数据**：`flowbase_table_rows_insert`（批量，每行 {field_id: value}）/ `flowbase_table_rows_query`（filters + order_by + 分页 + fields 投影；**给 group_by/aggregate 转聚合**返回 groups）/ `flowbase_table_rows_update`（{field_id: value}，null 清空）/ `flowbase_table_rows_delete`（row_ids 或 filters，空 filters 拒绝防误删）
- **Dashboard**：`flowbase_dashboard_create`（给 components 即可，后端自动排版网格）/ `flowbase_dashboard_read`（一次返回配置 + 各组件算好的聚合数据）/ `flowbase_dashboard_edit`（改名 / 整块替换 components）/ `flowbase_dashboard_delete`
- **App（自定义应用页面）**：`flowbase_app_create`（写 HTML+CSS+JS，前端放进锁死沙箱 iframe 渲染；可传单文件 `source` 或多文件 `sources` map——后者用 ESM import/export 拆文件、后端 esbuild 打包成单份 HTML）/ `flowbase_app_read`（单文件返回 source，多文件默认返回文件树、`paths=[…]` 取指定文件全文；均附本 Base 全部表 schema）/ `flowbase_app_edit`（单文件用 source/old_string+new_string；多文件用 `edits` 文件级操作或 `sources` 整替，改完自动重打包）/ `flowbase_app_delete`

**App 是什么、什么时候用**：仪表盘（图表/指标卡）满足不了的**定制交互界面**——自定义布局、表单式浏览、多表拼装的小工具等。你写的是一段普通网页源码；它跑在 **opaque-origin 沙箱 iframe**（`sandbox=allow-scripts`、无 same-origin、CSP 封网），**不能自己碰后端、不能联网**。所有数据都只能走父页注入的受控桥 `window.FlowBaseSDK`（v1）：

**React 创作**：需要组件化界面时，`flowbase_app_create` 传 `runtime:"react-v1"` 和 `sources`。入口固定为 `main.jsx`（不写 `index.html`），系统生成带 `#root` 的 HTML 外壳；用 `ReactDOM.createRoot(document.getElementById('root')).render(<App />)` 挂载。支持 `.jsx/.tsx`、普通 CSS import、CSS Modules、SVG/常见图片 import（内联 data URL）。平台固定预置 React/React DOM 19.2；允许的 bare import 只有 `react`、`react-dom`、`react-dom/client`、`react/jsx-runtime`，其他包（如 lodash/echarts）仍禁止。组件和相对模块可自由拆文件。编辑仍用 `edits`，系统自动重打包；不要写 package.json、Vite 配置、CDN 或网络请求。
- `FlowBaseSDK.baseId`（本 Base id，别硬编码）
- `FlowBaseSDK.table(名).list()` → {schema,row_count}（拿 field id）
- `FlowBaseSDK.table(名).query({filter,order_by,limit,offset,fields,group_by,aggregate,having})` → {rows,...} 或 {groups,...}（语义同 `flowbase_table_rows_query`）。**注意：行字段在 `.data` 内**——`rows[0].field_002` 是 undefined，须 `rows[0].data.field_002` 取值。
- `FlowBaseSDK.table(名).getRow(rowId)` — 返回同嵌套格式，取值同样走 `.data.field_id`。
- `FlowBaseSDK.table(名).insert(rows)` — 批量插入 `{field_id: value}` 行数组。
- `FlowBaseSDK.table(名).update(rowId, values, {base_version?})` — 更新一行。
- `FlowBaseSDK.table(名).delete(rowIds)` — 按明确 row id 批量删除。
- `FlowBaseSDK.dashboard(名).list()` / `.results()`（读仪表盘配置 + 算好的聚合）
表名/仪表盘名由父页锁定在本 Base 内解析，跨 Base 无法访问。写操作仅允许该 app `tables_declared` 中声明的表（表名或 id）；缺少声明的既有 app 保持只读。查询用 field id（先 `list()` 或 `flowbase_app_read` 拿）。iframe 高度自动测量。

**设备与安全区**：沙箱内 `env(safe-area-inset-*)` 恒 0、`window.devicePixelRatio` 不可信，别用。父页分三层投递设备/安全区信息：①CSS 变量 `--fb-*`（`--fb-safe-area-top/right/bottom/left`、`--fb-status-bar-height`、`--fb-home-indicator-height`、`--fb-keyboard-height`、`--fb-pixel-ratio`、`--fb-env`），CSS 里用 `var(--fb-safe-area-bottom, 0px)`；②JS `FlowBaseSDK.device`（`.get()` 同步取快照、`.onChange(cb)` 订阅变化）；③**默认已自动给 `<html>` 贴上下安全区 padding**——状态栏 / home indicator 免手动处理，多数竖屏 app 什么都不用写就已避让，`<body>` 不动、视觉自由。想要全出血 / 自定义留白的 app 一行 CSS 即可解除：`html { padding: 0 !important; }` 或 `:root { --fb-safe-area-top: 0px !important; --fb-safe-area-bottom: 0px !important; }`。**左右安全区、键盘高度不自动处理**，需要时自己读 `--fb-safe-area-left/right`、`--fb-keyboard-height` 适配；一律别硬编码像素；`--fb-env` 仅供调试，勿据它分两套布局。**右上角胶囊**（微信小程序菜单按钮）位置经 `--fb-capsule-top/height/left/right`（及 `FlowBaseSDK.device.capsule = {top,height,left,right,width}`，无胶囊宿主为 null / 变量为 0）给出；坐标基线与安全区一致——**`--fb-capsule-top` 从安全区顶量起、`--fb-capsule-left/right` 是距屏幕左沿的 x**（即"上下安全区已内缩后"的内容盒坐标系，常规流直接用；`position:fixed` 元素需自补 `calc(var(--fb-safe-area-top) + var(--fb-capsule-top))`）。做自定义顶栏时用它避让胶囊（如标题 `max-width: var(--fb-capsule-left)`）。

**典型闭环**：`base_create` → `table_create` → `table_rows_insert` → `table_rows_query`（查/聚合）→ `dashboard_create`（把聚合做成看板）或 `app_create`（做定制界面）。要知道某 Base 里有什么就 `content_list`；要找是哪个 Base 就用 `doc_get_tree` 在树里按名字找，拿到的节点 id 直接传给 `base_id`。

**配额**：单 Base 最多 50 张表、单表最多 10 万行、单 Base 最多 50 个仪表盘、50 个 app，超出会明确报错。""",
    },
]

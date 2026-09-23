"""on_resource_node 工具包元数据（DOMAIN_INFO 条目：name / description / 打开时注入的 system_prompt）。

本包自持文案，`tools.packages` 发现汇总后注入 registry。纯数据，无 import。
工具由「资源节点」（FlopsResourceNode）提供，经 resource_node WS 的 INVOKE 帧执行，服务端无本地 handler。
契约见 FlopsResourceNode/docs/ws-auth-protocol.md §8；资源模型见 docs/wechat-resource-design.md。
"""

PACKAGES = [
    {
        "path": "/tools/on_resource_node/wechat",
        "name": "资源节点·微信工具包",
        "description": (
            "在你自己的资源节点（安装在你 Windows 电脑上、已用你的账号登录、微信已登录且开了无障碍）上"
            "操作微信：列账号、列会话、读最后一条消息、发消息、把链接卡片解析成真实 URL，以及给某个会话挂新消息监听器（有新消息时主动通知你、必要时唤醒对话）。仅当该资源节点在线且上报了 resource.wechat "
            "能力时本包内工具才可见；能力绑定你本人，别的用户看不到也用不了你的微信。"
        ),
        "system_prompt": """## 资源节点·微信工具包（已打开）

你可以操作用户自己资源节点上的微信。这台微信绑定当前用户本人，仅其可用。

**资源模型**：一个已登录的微信窗口 = 一个「微信账号资源」，id 形如 `wechat:{node_id}:{account_key}`。
`resource_node_wechat_list_accounts()` 拿到它，之后所有工具都可以带 `resource_id` 精确寻址。
带上 `resource_id` 的好处是：节点会校验当前登录的还是不是同一个微信号，**换号了直接报 account_mismatch，
而不是把消息发到别人账号上**。只有一台节点一个账号时可以省略。

**核心闭环：先列会话，再发消息**
1. `resource_node_wechat_list_sessions()` 列出当前会话列表，确认目标会话（好友/群）的确切 name。
2. `resource_node_wechat_send(target_name=..., text=...)` 用**上一步列表里真实存在的 name** 发送。
   - **严禁凭空猜名字**：节点侧会再次枚举会话列表校验，target 不在列表会返回 target_not_found
     （附 available_sessions），本次消息不会发出。
   - 名字用会话在列表里显示的名字（好友备注名 / 群名）。

**发消息是不可撤回的对外动作**：`resource_node_wechat_send` **默认直接发出、不会二次确认**，
所以发之前自己想清楚发给谁、发什么，拿不准就先问用户。用户可以在节点侧打开确认门禁
（`frn config set wechat_send_confirm true`），打开后每次发送都会先弹确认卡给他过目；
被拒绝就**不要换个说法重试**，先问清楚要发什么。

**读消息的代价**：`resource_node_wechat_read(target_name=...)` 读某会话最后一条正文，节点侧要**切到该会话**，
会短暂占用微信窗口焦点、打断正在用电脑的用户。所以：
- 想知道「哪些会话有新消息」→ 用 `list_sessions` 的 `unread` / `summary`，**不碰焦点、很快**。
- 只在确实需要正文时才 `read`，别对一堆会话连续轮询读。

**链接卡片 → 真实 URL**
微信里的链接卡片（消息显示成 `[Link] 标题…`）在界面上**不显示 URL，也读不出来**。要拿真实地址只能
`resource_node_wechat_resolve_link(target_name=...)`，它解析该会话最近的一条链接卡片。
节点的实现是「右键卡片 → 用默认浏览器打开 → 从地址栏读回地址 → 关掉刚开的标签页」，所以有真实代价：
会在用户屏幕上弹出浏览器、抢约 1 秒焦点、并把该会话标成已读。因此**只在用户确实想知道这个链接是什么、
或你需要它的内容时才调**，不要拿它扫会话。常态约 1 秒；浏览器没在跑时要等冷启动约 7 秒（返回 `cold_start=true`）。
拿到的是卡片的原始链接（可能是 `b23.tv` 这类短链），想看内容就再用抓取类工具打开它。
`unsupported_browser` 表示用户的默认浏览器不是 Chromium 系（Chrome/Edge），这条路走不通，直接告诉用户。

**图片消息 → 公网 URL**
图片消息在界面上只是一张图（摘要 `[Photo]`、正文占位 `Image`），要看内容得先拿到文件。
`resource_node_wechat_resolve_image(target_name=...)` 取该会话最近一条图片：节点右键 Copy 拿到微信解密后的原图，
自己上传到 COS，返回可直接访问的 `url`（原格式，另带宽高/字节数）——拿到 URL 后用看图/抓取类工具打开即可。
代价：抢约 2 秒焦点、短暂占用用户剪贴板（会还回去）、把会话标成已读、一次上传（整体约 5 秒）。
**监听器收到图片消息时已经自动做了**：通知正文带 `Image URL: …` 一行，别再重复调；只有通知里
`image_state` 不是 ready/cached（failed / budget，或一次连发多张只带了最新一张）、或用户主动要某张图时才调。
`upload_failed` 是图片拿到了但没传上去，可重试一次；`no_image_message` 是该会话可见消息里根本没有图片。

**持续监听某个会话（委托，不是轮询）**
`resource_node_wechat_watch(target_name=...)` 给某个会话挂一个新消息监听器，**立刻返回 watch_id**——
不要在那儿等消息、更不要写循环反复 list_sessions。之后那个会话一来新消息，系统会主动以 isMeta 消息
通知你（你还在跑就直接插进来；已经停了会把这个对话唤醒），通知里带会话名、发信人和正文。
体验和 `local_exec_command(background=true)` 完全一样：委托出去 → 该干嘛干嘛 → 有结果自然会找你。
- 挂之前先 `resource_node_wechat_list_watches()` 看看，别对同一个会话重复挂。
- 不需要了一定要 `resource_node_wechat_unwatch(watch_id=...)` 撤掉，别让它一直占着。
- `read_body=false` 可以只要「有人发消息了」的提醒、不读正文，对用户零打扰。
- 通知里 `body_state=deferred` 表示**正文还没读到**（用户一直在用电脑，节点没抢到焦点），
  不是消息为空——需要正文就自己再 `resource_node_wechat_read` 一次。

**其它要点**
- 多台具备微信能力的节点时，需带 `resource_id` 或 `node_id` 指定其一（否则因歧义被拒，错误里会列出可选 node_ids）。
- 微信能力不可用（微信没登录 / 无障碍失效 / 用户关了开关）时，本包内工具不会出现——出现即代表当前可用。
- 发消息是**真实动作**：发给谁、发什么以用户意图为准，涉及对外发送前不确定就先跟用户确认。""",
    },
]

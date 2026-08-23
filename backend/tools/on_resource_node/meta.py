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
            "操作微信：列账号、列会话、读最后一条消息、发消息。仅当该资源节点在线且上报了 resource.wechat "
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

**发消息要过用户确认**：`resource_node_wechat_send` 默认会先弹确认卡给用户过目——这是不可撤回的对外动作。
用户放行后才真的发出；被拒绝就**不要换个说法重试**，先问清楚要发什么。（用户可以在节点侧关掉该门禁，
关掉后直发，无卡片。）

**读消息的代价**：`resource_node_wechat_read(target_name=...)` 读某会话最后一条正文，节点侧要**切到该会话**，
会短暂占用微信窗口焦点、打断正在用电脑的用户。所以：
- 想知道「哪些会话有新消息」→ 用 `list_sessions` 的 `unread` / `summary`，**不碰焦点、很快**。
- 只在确实需要正文时才 `read`，别对一堆会话连续轮询读。

**其它要点**
- 多台具备微信能力的节点时，需带 `resource_id` 或 `node_id` 指定其一（否则因歧义被拒，错误里会列出可选 node_ids）。
- 微信能力不可用（微信没登录 / 无障碍失效 / 用户关了开关）时，本包内工具不会出现——出现即代表当前可用。
- 发消息是**真实动作**：发给谁、发什么以用户意图为准，涉及对外发送前不确定就先跟用户确认。""",
    },
]

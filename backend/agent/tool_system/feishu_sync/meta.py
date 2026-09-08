"""feishu_sync 工具包元数据（DOMAIN_INFO 条目：name / description / 打开时注入的 system_prompt）。

本包自持文案，`tools.packages` 发现汇总后注入 registry。纯数据，无 import。
"""

PACKAGES = [
    {
        "path": '/tools/flowdoc/sync',
        "name": "文档同步",
        "description": "将 FlowDoc 同步到第三方平台文档，当前支持飞书云文档。",
        "system_prompt": """## 文档同步（已打开）
当前支持飞书云文档，未来可扩展至其他平台。
把当前 FlowDoc 文档单向同步到飞书云文档（单向 FlowDoc → 飞书，增量优先、必要时全量覆盖）。
- sync_list_targets(doc_id)：列出该文档配置的飞书同步目标与状态（推送前先看）。
- sync_push(doc_id, force?)：把该文档最新正文推送到它的全部飞书目标；正文由服务端自动导出，无需手动给；飞书端被改过(feishu_drift)时传 force=true 强制覆盖。
- sync_overview()：盘点所有配置了同步的文档。
同步目标的添加/授权在 FlowDoc 前端「同步管理」里做，工具侧只做查看与推送。""",
    },
]

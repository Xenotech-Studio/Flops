"""可视化工具包（show_visual）：把 SVG/HTML 渲染成对话里的一张可视化卡片。

纯展示工具——不执行任何外部任务、不改任何状态，只把 agent 给的代码原样交给前端
工具卡渲染（Web/Desktop 共享的 VisualWidgetCard，iframe sandbox 隔离）。

**绝不返回 requires_double_check**：本工具不进敏感确认流程（产品决策）。

回注：mode='html' 的卡片里可调 sendPrompt(text)，宿主会把它作为一条新的用户消息
发回本对话，并带 `【图卡·{title}】` 前缀，agent 据此关联到自己画的是哪张卡。
"""

# 与前端 VisualWidgetCard 的约定：单卡代码上限 200KB（按 UTF-8 字节计）
_WIDGET_CODE_MAX = 200 * 1024

# 标题只用于展示与回注溯源前缀，过长无意义（前端 formatWidgetEcho 亦按 60 截断）
_TITLE_MAX = 60


SHOW_VISUAL_TOOL = {
    "type": "function",
    "function": {
        "name": "show_visual",
        "description": (
            "在对话里渲染一张可视化卡片（SVG 或 HTML），给用户直观呈现信息。"
            "此工具不执行外部任务、不改任何状态，只负责展示。"
            "title 务必唯一且可读；SVG 建议固定 viewBox 宽度 680（坐标即像素）；用系统字体；"
            "深浅色适配：卡片会把宿主主题写在 iframe 的 <html data-theme=\"light|dark\"> 上，"
            "用 [data-theme=\"dark\"] 选择器最准（prefers-color-scheme 跟的是系统、未必等于应用主题）；"
            "勿用 display:none/大面积渐变以免流式抖动。"
            "交互回注：mode='html' 时可调用全局 sendPrompt(text) 把一段文字作为新的用户消息发回本对话"
            "（例如用户点了图里某个数据点/按钮）。它是这张卡与外界通信的唯一出口，只能发文本、不能发网络请求。"
            "回注的消息会带【图卡·<你给的 title>】前缀，你据此识别它来自你之前画的哪张卡。仅在确有交互价值时用；纯展示不要调用。"
            "code 上限 200KB。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "卡片标题；也是回注消息的溯源标识，务必唯一且可读",
                },
                "mode": {
                    "type": "string",
                    "enum": ["svg", "html"],
                    "description": "svg=静态；html=可交互",
                },
                "code": {
                    "type": "string",
                    "description": "SVG 源码，或单文件 HTML 的 <body> 内容",
                },
            },
            "required": ["title", "mode", "code"],
        },
    },
}


async def show_visual_handler(title=None, mode=None, code=None, **kwargs):
    """校验参数后原样把代码交回前端渲染。

    返回体即端到端契约：{success, widget_mode, widget_title, widget_code}。
    注意不要套 truncate_tool_output —— 它 20000 字符就把正文换成摘要，会把图卡代码吃掉。
    """
    title_str = str(title or "").strip()[:_TITLE_MAX] or "可视化"
    mode_str = str(mode or "").strip().lower()
    if mode_str not in ("svg", "html"):
        return {"success": False, "error": "mode 必须是 'svg' 或 'html'"}
    if not isinstance(code, str) or not code.strip():
        return {"success": False, "error": "code 不能为空"}
    if len(code.encode("utf-8")) > _WIDGET_CODE_MAX:
        return {"success": False, "error": "code 超过 200KB 上限"}
    # 绝不返回 requires_double_check —— 纯展示工具不进敏感确认流程
    return {
        "success": True,
        "widget_mode": mode_str,
        "widget_title": title_str,
        "widget_code": code,
    }

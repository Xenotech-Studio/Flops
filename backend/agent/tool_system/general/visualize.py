"""可视化工具包（show_visual / get_visual）：把 SVG/HTML 渲染成对话里的一张可视化卡片。

展示部分是纯的——不执行任何外部任务、不碰外部系统，只把 agent 给的代码交给前端工具卡
渲染（Web/Desktop 共享的 VisualWidgetCard，iframe sandbox 隔离）。

**绝不返回 requires_double_check**：本工具不进敏感确认流程（产品决策）。

**身份（visual_id）.** 每张图都会落库拿到一个稳定的 ``vis_xxx`` ID（见
``database/visual_data.py``）。这不是锦上添花——``common/visual_widget_wire.py`` 会把
widget_code 从所有发往模型的投影里剥掉（源码太占上下文），所以 agent 画完图下一轮就看不
见自己的源码了。有了 ID 才谈得上：
  - 带同一个 visual_id 再调 show_visual = 更新这张图（ID 不变，rev 前进）
  - get_visual(visual_id) = 把源码读回来做增量修改
  - 在 FlowDoc 里用 ```flowdoc-visual id=vis_xxx 引用，不必复述整份源码

owner_id 由 ``Flops/server.py`` 里注册的 unified handler 从 ctx.user_id 注入——
通用的 kwargs_adapter 只注入 stream_sink，拿不到用户身份。

回注：mode='html' 的卡片里可调 sendPrompt(text)，宿主会把它作为一条新的用户消息
发回本对话，并带 `【图卡·{title}】` 前缀，agent 据此关联到自己画的是哪张卡。
"""

import logging
from typing import Any, Dict, Optional, Tuple

from agent.tool_system.general import data as visual_data

logger = logging.getLogger(__name__)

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
            "\n"
            "【visual_id】每次调用都会返回一个 vis_ 开头的稳定 ID。**改一张已经画过的图时，"
            "务必带上它原来的 visual_id**——那会把这张图更新到新版本（ID 不变），而不是新增一张无关的图。"
            "不带 visual_id = 新建一张。想在改之前看回源码（你的上下文里没有留），用 get_visual(visual_id)。"
            "要把画过的图插进 FlowDoc 文档时，用 ```flowdoc-visual id=<visual_id> 引用即可，不必复述整份源码。"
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
                "visual_id": {
                    "type": "string",
                    "description": (
                        "可选。传入之前某次 show_visual 返回的 vis_xxx，表示**更新那张图**"
                        "（ID 不变、版本前进）；留空则新建一张。"
                    ),
                },
            },
            "required": ["title", "mode", "code"],
        },
    },
}


GET_VISUAL_TOOL = {
    "type": "function",
    "function": {
        "name": "get_visual",
        "description": (
            "按 visual_id 读回一张图卡的源码。"
            "你画过的图，其源码不会留在你的上下文里（太占地方已被剥掉），要基于现有的图做**增量修改**就得先用本工具读回来。"
            "**返回的源码会完整进入上下文，可能很长——只在确实要改图时调用。**"
            "改完后用同一个 visual_id 调 show_visual 提交新版本。"
            "只是想把图插进文档、不改内容的话，直接用 ```flowdoc-visual id=<visual_id> 引用即可，不要调本工具。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "visual_id": {
                    "type": "string",
                    "description": "show_visual 返回的 vis_ 开头的 ID",
                },
                "rev": {
                    "type": "string",
                    "description": "可选。指定某个历史版本；留空取当前版本",
                },
            },
            "required": ["visual_id"],
        },
    },
}


def _validate(
    title: Any, mode: Any, code: Any
) -> Tuple[Optional[str], Optional[str], Optional[Dict[str, Any]]]:
    """返回 (title, mode, error_dict)。error_dict 非 None 时直接作为工具结果返回。"""
    mode_str = str(mode or "").strip().lower()
    if mode_str not in ("svg", "html"):
        return None, None, {"success": False, "error": "mode 必须是 'svg' 或 'html'"}
    if not isinstance(code, str) or not code.strip():
        return None, None, {"success": False, "error": "code 不能为空"}
    if len(code.encode("utf-8")) > _WIDGET_CODE_MAX:
        return None, None, {"success": False, "error": "code 超过 200KB 上限"}
    title_str = str(title or "").strip()[:_TITLE_MAX] or "可视化"
    return title_str, mode_str, None


async def show_visual_handler(
    title: Any = None,
    mode: Any = None,
    code: Any = None,
    visual_id: Any = None,
    owner_id: str = "",
    **kwargs: Any,
) -> Dict[str, Any]:
    """校验参数 → 落库拿/推进 visual_id → 把代码交回前端渲染。

    返回体即端到端契约：
      {success, visual_id, rev, png_url, widget_mode, widget_title, widget_code}
    注意不要套 truncate_tool_output —— 它 20000 字符就把正文换成摘要，会把图卡代码吃掉。

    **落库失败不阻断出图**（新建路径）：这是个展示工具，因为一次 DB 写失败就不给用户画图
    是错误的取舍。降级时 visual_id 为 None 并附 store_error，agent 知道这张图这次没拿到 ID。
    但**更新路径**（传了 visual_id）失败必须显式报错——否则 agent 会以为改成功了。
    """
    title_str, mode_str, err = _validate(title, mode, code)
    if err is not None:
        return err

    requested_id = str(visual_id or "").strip()
    owner = str(owner_id or "")

    record = None
    store_error = ""
    try:
        record, _created = visual_data.upsert_visual(requested_id or None, owner, title_str, mode_str, code)
    except visual_data.VisualNotFound:
        return {
            "success": False,
            "error": f"visual_id {requested_id} 不存在（可能已被回收）。不带 visual_id 重新调用即可新建一张。",
        }
    except visual_data.VisualForbidden:
        return {
            "success": False,
            "error": f"visual_id {requested_id} 不属于当前用户，无法更新。不带 visual_id 重新调用可新建一张属于你的。",
        }
    except ValueError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:  # noqa: BLE001 — 存储故障不该让展示工具整个失败
        if requested_id:
            logger.error("show_visual 更新 %s 落库失败: %s", requested_id, e)
            return {
                "success": False,
                "error": f"更新 visual {requested_id} 时存储出错：{e}",
            }
        logger.warning("show_visual 落库失败，降级为无 ID 出图: %s", e)
        store_error = str(e)

    # 绝不返回 requires_double_check —— 纯展示工具不进敏感确认流程
    out: Dict[str, Any] = {
        "success": True,
        "visual_id": record["id"] if record else None,
        "rev": record["rev"] if record else None,
        # PNG 镜像由 flowdoc-server 的渲染服务产出（DOC_VISUALS/<id>/<rev>.png）。
        # 渲染链路接上之前一律为 None——宁可没有，也不能给一个 404 的 URL 让它流进文档。
        "png_url": None,
        "widget_mode": mode_str,
        "widget_title": title_str,
        "widget_code": code,
    }
    if store_error:
        out["store_error"] = store_error
        out["note"] = "本次未能分配 visual_id（存储故障），图已正常渲染但无法后续引用/编辑。"
    return out


async def get_visual_handler(
    visual_id: Any = None, rev: Any = None, requester_id: str = "", **kwargs: Any
) -> Dict[str, Any]:
    """按 ID 读回源码。

    ⚠️ 源码字段必须叫 ``code`` 而**不能**叫 ``widget_code``——
    ``common/visual_widget_wire.py`` 是**按键名形状**识别并剥离 widget_code 的
    （不依赖 tool_name 反查），叫那个名字会让本工具的返回被当场剥空、彻底失效。
    """
    vid = str(visual_id or "").strip()
    if not vid:
        return {"success": False, "error": "visual_id 不能为空"}

    try:
        record = visual_data.get_visual(vid, str(requester_id or "") or None, str(rev or "").strip() or None)
    except visual_data.VisualNotFound as e:
        return {"success": False, "error": str(e)}
    except visual_data.VisualForbidden:
        return {"success": False, "error": f"visual {vid} 不属于当前用户"}
    except Exception as e:  # noqa: BLE001
        logger.error("get_visual 读取 %s 失败: %s", vid, e)
        return {"success": False, "error": f"读取 visual 失败：{e}"}

    return {
        "success": True,
        "visual_id": record["id"],
        "rev": record["rev"],
        "is_current": record.get("is_current", True),
        "mode": record["mode"],
        "title": record["title"],
        "code": record["code"],
        "updated_at": record["updated_at"],
        # 只给元数据不给各版本源码——一次把历史全倒进上下文毫无意义
        "revs": [r["rev"] for r in record.get("revs", [])],
    }

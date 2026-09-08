"""
Mini agent：评估一个技能的 SKILL.md 是否为「纯提示词技能」。

纯提示词 = 仅凭 LLM 能力与通用 AI 工具（web search、时间查询等不依赖用户设备的工具）
即可执行，不依赖：
  - 本地脚本或 shell 命令（bash / python / npm / git 等需要在用户设备上运行）
  - 本地文件系统读写
  - 特定本地软件、服务或进程
  - 需要访问用户本机环境的任何能力

返回 {is_pure_prompt, confidence, reasoning, detected_local_dependencies, model_used, error?}
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any, Dict, List, Optional, cast

import litellm

from agent.llm_system.auxiliary_model import temperature_kwargs

if TYPE_CHECKING:
    from litellm import Choices, ModelResponse

logger = logging.getLogger(__name__)

# 默认用较快、便宜的模型做评估
_DEFAULT_EVAL_MODEL = "anthropic/claude-haiku-3-5"
_MAX_CONTENT_CHARS = 8000

_SYSTEM_PROMPT = """\
你是一个 AI 技能包「纯提示词」判定助手。你的任务是阅读一个 AI 助手技能包的 SKILL.md 内容，判断该技能是否为「纯提示词技能」。

## 纯提示词技能的定义

该技能仅通过自然语言提示词（指导 AI 的规程/知识/流程说明）发挥作用，不依赖：
- 本地脚本、命令行程序（bash、python、npm、git、docker、make、curl 本地执行等需要在用户设备上执行的命令）
- 本地文件系统读写（读取用户本机文件、写入本地磁盘）
- 特定本地软件或工具（VSCode 插件、数据库客户端、特定 IDE、本机服务进程等）
- 依赖执行端（executor）特有工具（如 local_exec_command、local_write_file 等 local_* 系列工具）

## 可接受的依赖（不影响「纯提示词」判定）

- 通用 AI 工具（web_search、read_page、时间/天气查询等，不依赖特定用户设备）
- 仅凭 LLM 推理完成的任务
- 调用外部公开 API（不需要在用户本地安装任何东西）
- 查阅文档、做分析、写作等纯认知类任务

## 响应格式

只返回一个 JSON 对象，字段如下：
- is_pure_prompt: boolean
- confidence: "high" | "medium" | "low"
- reasoning: string（简短说明，中文，≤150字）
- detected_local_dependencies: list[string]（若有本地依赖，列关键词/工具名，最多5项；纯提示词则为空数组）

不要输出 JSON 以外的任何内容。\
"""


async def evaluate_skill_purity(
    skill_md: str,
    *,
    model: Optional[str] = None,
    timeout_seconds: float = 45.0,
) -> Dict[str, Any]:
    """
    评估 SKILL.md 文本，判断是否为纯提示词技能。
    返回 dict 包含 is_pure_prompt, confidence, reasoning, detected_local_dependencies, model_used
    以及可选 error 字段（发生错误时）。
    """
    m = str(model or _DEFAULT_EVAL_MODEL).strip()
    content = str(skill_md or "").strip()

    if not content:
        return _error_result(m, "empty_content", "SKILL.md 内容为空，无法评估。")

    # 截断防止超出 token 限制
    preview = content[:_MAX_CONTENT_CHARS]

    def _call() -> "ModelResponse":
        return cast(
            "ModelResponse",
            litellm.completion(  # pyright: ignore[reportUnknownMemberType] —— litellm 未传 stream，运行时恒为 ModelResponse
                model=m,
                messages=[
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {
                        "role": "user",
                        "content": f"请评估以下 SKILL.md 内容：\n\n```markdown\n{preview}\n```",
                    },
                ],
                **temperature_kwargs(m, 0.1),
                max_tokens=512,
                response_format={"type": "json_object"},
            ),
        )

    try:
        resp = await asyncio.wait_for(asyncio.to_thread(_call), timeout=timeout_seconds)
        raw_text = cast("Choices", resp.choices[0]).message.content or ""
        parsed: Any = json.loads(raw_text)
    except asyncio.TimeoutError:
        return _error_result(m, "timeout", "评估超时，请稍后重试。")
    except json.JSONDecodeError as e:
        return _error_result(m, "json_parse_error", f"模型返回格式异常：{e}")
    except Exception as e:
        logger.error("skill_purity_eval failed: %s", e)
        return _error_result(m, "llm_error", f"评估调用失败：{e}")

    deps_raw: List[Any] = parsed.get("detected_local_dependencies") or []
    deps: List[str] = [str(x) for x in deps_raw][:5]

    result: Dict[str, Any] = {
        "is_pure_prompt": bool(parsed.get("is_pure_prompt", False)),
        "confidence": str(parsed.get("confidence", "medium")),
        "reasoning": str(parsed.get("reasoning", ""))[:500],
        "detected_local_dependencies": deps,
        "model_used": m,
    }
    logger.info(
        "skill_purity_eval done is_pure=%s confidence=%s deps=%s",
        result["is_pure_prompt"],
        result["confidence"],
        deps,
    )
    return result


def _error_result(model: str, error_code: str, reasoning: str) -> Dict[str, Any]:
    return {
        "is_pure_prompt": False,
        "confidence": "low",
        "reasoning": reasoning,
        "detected_local_dependencies": [],
        "model_used": model,
        "error": error_code,
    }

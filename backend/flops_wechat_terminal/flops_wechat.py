from typing import Any, Optional, cast

from wechat_auto import WeChat  # pyright: ignore[reportAttributeAccessIssue, reportUnknownVariableType] —— wechat_auto 为 Windows 桌面自动化子模块，无类型信息且 Linux 检查环境未检出


def my_reply_handler(target_name: str, message: str) -> Optional[str]:
    """
    自定义回复函数。

    :param target_name: 会话名称
    :param message: 接收到的消息
    :return: 回复内容，如果返回 None 则不回复
    """
    # 示例：如果消息中包含"段然" -> 回复"傻逼"
    if "段然" in message:
        return "傻逼"
    # 否则 -> 回复"对对对。"
    return "对对对。"


if __name__ == "__main__":
    # 示例：同时对所有会话保持响应（当前聊天窗口也会继续响应）
    wc: Any = cast(Any, WeChat)()
    # 注册自定义回复函数
    wc.register_reply_handler(my_reply_handler)
    # 开始自动回复
    wc.start_auto()
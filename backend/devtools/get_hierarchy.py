from pathlib import Path
from typing import Any, cast

from pywinauto import Application  # pyright: ignore[reportMissingImports, reportUnknownVariableType] —— Windows-only 三方库，Linux 检查环境未安装且无类型桩


def dump_wechat_hierarchy(output_path: str | Path = "devtools/hierarchy.txt") -> None:
    """
    连接到正在运行的微信客户端窗口，并将控件树写入到指定文件。

    :param output_path: 控件树输出文件路径，会覆盖已有内容。
    """
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # 1. 连接到运行中的应用（假设窗口标题里包含“微信”）
    app: Any = cast(Any, Application)(backend="uia").connect(title_re="微信")
    # 获取精确窗口title并打印
    # 取第一个匹配的窗口句柄
    wechat_hwnd: Any = app.windows()[0].handle if app.windows() else None
    if wechat_hwnd:
        title: Any = app.windows()[0].window_text()
        print(f"准确title: {title}")

    # 2. 获取主窗口
    dlg: Any = app.window(title_re=".*微信.*")

    # 3. 将控件树写入文件（覆盖写入）
    # pywinauto 的 print_control_identifiers 支持 filename 参数
    dlg.print_control_identifiers(filename=str(output_path))

    print(f"控件树已写入到 {output_path}")


if __name__ == "__main__":
    # 直接作为脚本运行时，输出到 devtools/hierarchy.txt
    dump_wechat_hierarchy()
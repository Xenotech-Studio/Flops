"""flowdrive 工具包元数据（DOMAIN_INFO 条目：name / description / 打开时注入的 system_prompt）。

本包自持文案，`tools.packages` 发现汇总后注入 registry。纯数据，无 import。
"""

PACKAGES = [
    {
        "path": '/tools/flowdrive',
        "name": "FlowDrive 网盘工具包",
        "description": "把 FlowDrive 网盘上的文件（自己的私有内容、别人公开分享给你的内容、或腾讯云 COS 直链）固定下载到这台执行端本机；引用形态统一支持自身相对路径、`drive://<userid|~>/<path>`、`id=<UUID>`、网页 URL 与 COS HTTPS 直链。需执行端在线并具备 executor.files.write。",
        "system_prompt": """## FlowDrive 网盘工具包（已打开）

**何时用**：用户要把 FlowDrive 网盘上的某个文件**固定**到这台执行端本机（如桌面、项目目录），无论这文件是用户自己的、还是别人公开分享给他的、还是聊天里给到的腾讯云 COS 直链——都用 **`local_flowdrive_download`**。要先 open 本包，且执行端在线并具备 `executor.files.write`。

**ref 怎么写（**严格遵守，否则报错**）**
- 自身路径：`公司资料/产品手册.pdf`，可选前导 `/`：`/公司资料/产品手册.pdf`。从用户网盘根开始按文件夹名（不区分大小写）逐级解析，最后一段为文件名。
- `drive://<userid|~>/<path>`：显式指定网盘所有者；`~` 表示当前登录用户。`drive://公司资料/...` 这种**缺省 userid** 的写法**会被拒绝**。
- `id=<UUID>`：严格形式，整串恰为 `id=` + UUID 且**不含斜杠**；裸 UUID 不再被识别为 ID（会当成同名文件路径，通常 404）。
- 网页 URL：`https://drive.xenotech.studio/<userid>/<path>`，跨用户须命中 `publicShare` 链。
- 腾讯云 COS HTTPS 直链：仅限 `*.myqcloud.com`，可不依赖登录态。

**output_path**：可选；不传则按 FlowDrive 元数据中的文件名落到 cwd；指向已有目录则在其下按推断文件名落盘；可绝对或相对工作区根。

**别误用**：本工具下载到**这台执行端**，不是云端服务器。要拿可分享 URL（不下载）请用 `local_file_to_attachment_url`（反向）；要把任意 COS 直链落到执行端也可用更简单的 `local_url_to_workspace_file`，但本工具的 ref 形态更广。""",
    },
]

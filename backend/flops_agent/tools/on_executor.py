"""框架自带的执行端工具包 ``/tools/on_executor`` —— 工具跑在用户机器上的那一组基础能力。

工具**名字与 schema 是契约**（server 拼请求、执行端按名分发，两端是两个仓库），所以这里
只有定义：没有 handler，全部登记为 ``route=ROUTE_EXECUTOR``，dispatch 经产品层注入的
``ToolRouter`` 投递到执行端（协议见 ``flops_agent.executor``）。执行端要实现同名工具；
最小示例见 ``docs/sample_product/local_executor.py``。

两个包：

* ``/tools/on_executor``：分组包，本身不带工具，是各执行端子包的入口与索引；
* ``/tools/on_executor/basic``：本模块的九个工具 —— 跑命令（含后台模式）、列目录、全文检索、
  读 / 写 / 精确替换文件、后台任务的列 / 停 / 等。

产品层往同一路径追加自己的工具（``register_tool("/tools/on_executor/basic", …, route=ROUTE_EXECUTOR)``）
或挂兄弟子包（``/tools/on_executor/<自己的包>``）即可，不必改这里。包文案：产品层**先**用自己的
文案登记了这两个包，本模块不覆盖；没登记的用框架默认文案。

每个工具的 ``requires`` 是**执行端在报到（auth）时自报的能力标签**（``executor.files.read`` …），
产品层把在线执行端的能力集并进 ``Runner.available_capabilities()`` 后，缺能力的工具自动不可见；
包级 ``requires`` 默认 ``executor:online``，是产品层自定义的「有执行端在线」标签。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, cast

from .registry import DEFAULT_REGISTRY, ROUTE_EXECUTOR, ToolRegistry

PACKAGE_PATH = "/tools/on_executor"
BASIC_PATH = "/tools/on_executor/basic"

DEFAULT_GROUP_NAME = "执行端本机能力"
DEFAULT_GROUP_DESCRIPTION = (
    "用户已连接设备上的本机能力总入口。打开本包会露出各执行端子包（basic：读写本机文件、列目录、跑命令）。"
    "需有在线执行端。"
)
DEFAULT_GROUP_PROMPT = """## 执行端本机能力（已打开）

这里是用户**那台设备本机**的能力。子包的工具不随本包一起可用 —— 先 `open_tool_packages(["<子包路径>"])`
打开对应子包，再调用其中的工具。`/tools/on_executor/basic`：读写本机文件、列目录、全文检索、
跑一次性命令（含 background 长跑模式）与后台任务管理。"""

DEFAULT_BASIC_NAME = "执行端基础工具包"
DEFAULT_BASIC_DESCRIPTION = (
    "在已连接执行端上读 / 写 / 精确替换文件、列目录、全文检索、跑命令（含后台模式：dev server、watcher 等"
    "不会自然结束的进程用 background 参数开，进程结束会回一条【后台任务完成】消息）以及后台任务的列 / 停 / 等。"
    "需有在线执行端且打开本包后可用。"
)
DEFAULT_BASIC_PROMPT = """## 执行端基础工具包（已打开）

- 路径参数为相对工作区根目录或绝对路径；文件类工具支持 path 或 file_path（二选一）。
- local_read_file 支持 offset/limit 分页续读；local_edit_file 为精确替换，old_string 必须在文件内唯一，
  不唯一会报错并回报命中次数，此时补更多周边上下文或传 replace_all=true。
- 不会自然结束的命令（dev server、watcher、tail -f）用 `local_exec_command(background=true)`，立即返回
  {task_id, pid, log_path}；中途看输出用 local_read_file 读 log_path，停用 local_task_stop，显式等用 local_task_wait。
  短时一次性命令不要开后台。
- local_exec_command 的 stdin 是关闭的、也不保留跨命令状态；每次都是新进程。
- 多机在线时在调用里带 device_id 指定目标设备。"""


BASIC_TOOLS: List[Dict[str, Any]] = [{'type': 'function',
  'function': {'name': 'local_exec_command',
               'description': '在本地执行端上执行命令行命令。适合 git clone、安装依赖、运行构建/测试命令。返回 exit_code/stdout/stderr。调用时请先输出 '
                              'description（目的描述），再输出 command 等其余字段，便于界面流式展示。可选传 device_id 指定在哪台设备执行。**要在 conda/venv '
                              '环境里跑命令，就传 `conda_env`/`conda_prefix`/`venv` 三选一，别把 `conda run` / `conda activate` 写进 '
                              'command**——服务端会包装（三者如何取舍、`LD_LIBRARY_PATH` 注入等详见基础工具包说明）。**`tmp/` 免审核**：若 `cwd` '
                              '设为工作区相对路径 `tmp/` 或 `tmp/子路径`，则 `rm`、`mv` '
                              '等敏感操作自动放行，无需等待用户确认弹窗——适合构建产物清理、临时文件操作等。**WSL2 透明执行**：当执行端具备 `executor.command.wsl` '
                              '能力（仅 Windows + 已装 WSL 发行版）时，可传 `use_wsl=true` 把命令送入 WSL2 默认发行版的 bash 执行，而非原生 '
                              'PowerShell；适合 grep/sed/awk/curl 等 Linux 工具更顺手的场景；Unix 执行端忽略此字段。**后台模式**：传 '
                              '`background=true` 时立即返回 `{task_id, pid, log_path}`，进程脱离父对话独立跑（stdout/stderr 合并到 log '
                              '文件）；适合可视化进程、dev server、watcher 等不会自然结束的长跑任务，**不要**对短时一次性命令开后台。后台任务进程结束时会以 isMeta '
                              '消息把状态自动告诉你；想中途查看输出用 `local_read_file` 读 log_path；想中止用 '
                              '`local_task_stop(task_id)`；想看本机当前所有后台任务用 `local_task_list`。后台模式下 timeout_seconds '
                              '不生效。**本工具的 stdin 是关闭的**：跑不了任何需要输入的程序（交互提问、密码、REPL、ssh '
                              '会话都不行——它们会直接失败或干等到超时），**也不保留任何跨命令状态**（每次都是新进程，上一条的 `cd` / `export` / `conda activate` '
                              '到下一条就没了，所以环境要靠 conda_env/venv 参数而不是自己敲 activate）。这两类需求请改用 `local_terminal_open` '
                              '开一个真交互式终端。',
               'parameters': {'type': 'object',
                              'properties': {'description': {'type': 'string',
                                                             'description': '该命令的极简短目的描述（几个字），用于界面展示，例如：列出目录、安装依赖、运行测试。请优先输出此字段。不填则界面显示为「终端命令」。'},
                                             'command': {'type': 'string',
                                                         'description': '命令字符串，例如 git clone https://...'},
                                             'cwd': {'type': 'string', 'description': '可选。工作目录（相对本地工作区根目录或绝对路径）'},
                                             'timeout_seconds': {'type': 'integer',
                                                                 'description': '可选。命令最长运行秒数，上限86400（24h）。短时任务建议180；较久构建/下载建议3600。若模型不填此字段，系统会默认3600。background=true '
                                                                                '时本参数被忽略。'},
                                             'background': {'type': 'boolean',
                                                            'description': '可选。true 表示开后台模式：进程脱离对话独立跑，工具立即返回 '
                                                                           '{task_id, pid, log_path}，结束时自动 isMeta '
                                                                           '通知。仅对**预期长跑且不需要立即拿 stdout 的命令**使用（dev '
                                                                           'server、可视化进程、watcher '
                                                                           '等）。短命令、需要看输出立即决策的命令，不要开。'},
                                             'use_wsl': {'type': 'boolean',
                                                         'description': '可选，默认 false。仅当目标执行端具备 '
                                                                        '`executor.command.wsl` 能力时有效（Windows + 已装 '
                                                                        'WSL2 发行版）：true 时把命令透明送入 WSL2 默认发行版的 bash '
                                                                        '执行，而非原生 PowerShell；适合 '
                                                                        'grep/sed/awk/curl/find 等在 Linux 下更顺手的命令、需 '
                                                                        'Linux 子系统的脚本/工具链等。Unix '
                                                                        '执行端忽略此字段。注意：use_wsl=true 时命令应使用 bash 语法、路径用 '
                                                                        'Linux 风格（PowerShell 语法不会生效）。'},
                                             'device_id': {'type': 'string',
                                                           'description': '可选。目标执行端ID（device_id）。不填则使用当前会话绑定的设备。'},
                                             'conda_env': {'type': 'string',
                                                           'description': 'conda 环境**名**（如 `torch2`，须在 conda 默认 '
                                                                          'envs_dirs 里）。与 conda_prefix/venv '
                                                                          '互斥；用法详见基础工具包说明。'},
                                             'conda_prefix': {'type': 'string',
                                                              'description': 'conda 环境目录的**绝对路径**（环境不在默认 '
                                                                             'envs_dirs、按名找不到时用它）。与 conda_env/venv '
                                                                             '互斥；用法详见基础工具包说明。'},
                                             'venv': {'type': 'string',
                                                      'description': 'Python venv 目录路径。与 conda_env/conda_prefix '
                                                                     '互斥；用法详见基础工具包说明。'}},
                              'required': ['command']}}},
 {'type': 'function',
  'function': {'name': 'local_list_files',
               'description': '列出本地工作区目录内容，适合查看项目结构。',
               'parameters': {'type': 'object',
                              'properties': {'device_id': {'type': 'string',
                                                           'description': '可选。目标执行端ID（device_id）。不填则使用当前会话绑定的设备。'},
                                             'path': {'type': 'string', 'description': '目录路径（相对工作区根目录或绝对路径）'},
                                             'max_depth': {'type': 'integer', 'description': '可选。递归深度，默认2'}},
                              'required': []}}},
 {'type': 'function',
  'function': {'name': 'local_search_files',
               'description': '在本地执行端目录树内全文检索（等价 grep -rn，纯 Python 引擎）。默认按**字面量**匹配且大小写不敏感；is_regex=true 时 query 按 '
                              'Python re 语法解释（非法正则返回 ok:false + error，不会中断会话）。默认跳过 '
                              '.git/node_modules/__pycache__/.venv/dist/build/release/target 等依赖/产物目录与 '
                              'package-lock.json/*.min.js 等锁文件/压缩产物（可用 exclude_patterns 覆盖，传 [] 则全不排除）、非文本扩展名文件与超 '
                              '1.5MB 的大文件；include_patterns 可把范围限定到某些文件/目录（如 ["src/", "*.py"]）。最多返回 200 个匹配行、总耗时上限 10 '
                              '秒；结果 truncated=true 表示被截断，此时应缩小 path 范围或换更精确的关键词再搜。返回 files:[{path(相对起始目录), '
                              'matches:[{line,col,text}]}] + total_matches/files_scanned。找「某段代码在哪」优先用本工具，别用 '
                              'local_exec_command 跑 grep。',
               'parameters': {'type': 'object',
                              'properties': {'device_id': {'type': 'string',
                                                           'description': '可选。目标执行端ID（device_id）。不填则使用当前会话绑定的设备。'},
                                             'query': {'type': 'string',
                                                       'description': '搜索内容。默认按字面量子串匹配；is_regex=true 时按 Python 正则解释'},
                                             'path': {'type': 'string',
                                                      'description': '可选。起始目录（相对工作区根目录或绝对路径），默认工作区根目录。已知项目位置时尽量传子目录，更快也更少噪音'},
                                             'is_regex': {'type': 'boolean',
                                                          'description': '可选，默认 false（字面量匹配）。true 时 query 按 Python '
                                                                         're 语法解释'},
                                             'case_sensitive': {'type': 'boolean',
                                                                'description': '可选，默认 false（大小写不敏感）'},
                                             'max_results': {'type': 'integer',
                                                             'description': '可选。最多返回的匹配行数，默认与硬上限均为 200'},
                                             'include_patterns': {'type': 'array',
                                                                  'items': {'type': 'string'},
                                                                  'description': '可选。只搜命中这些规则的文件（files to '
                                                                                 'include），语法同 '
                                                                                 'exclude_patterns（gitignore '
                                                                                 '子集）、语义对偶：src/ 表示任意层级 src '
                                                                                 '目录下的全部文件；*.py 表示所有 .py '
                                                                                 '文件；/dist、dist/assets/ '
                                                                                 '表示起始目录下该路径之下的文件。不传或空列表 = 不限制。与 '
                                                                                 'exclude_patterns 同时生效：结果 = 匹配 '
                                                                                 'include 且不匹配 exclude'},
                                             'exclude_patterns': {'type': 'array',
                                                                  'items': {'type': 'string'},
                                                                  'description': '可选。排除规则列表，gitignore '
                                                                                 '子集语法：纯目录名精确剪枝任意层级（node_modules）；名称 '
                                                                                 'glob 同时匹配文件和目录（*.lock、test_*）；尾 / '
                                                                                 '只匹配目录（build/、test_*/）；含 / '
                                                                                 '锚定起始目录下的路径（/dist、dist/assets）。不支持 '
                                                                                 '! 取反与 '
                                                                                 '**。不传用默认排除列表（.git/node_modules 等目录 '
                                                                                 '+ package-lock.json/*.min.js '
                                                                                 '等文件）；显式传值则完全按传入的算，传 [] 表示不排除任何东西'},
                                             'exclude_dirs': {'type': 'array',
                                                              'items': {'type': 'string'},
                                                              'description': 'Legacy，新代码用 '
                                                                             'exclude_patterns。要排除的目录名列表（按名字精确剪枝，任意层级生效）；显式传了优先于 '
                                                                             'exclude_patterns'}},
                              'required': ['query']}}},
 {'type': 'function',
  'function': {'name': 'local_read_file',
               'description': '读取本地文件内容,**包括图片**——本工具就是 agent 看图的入口。\n'
                              '\n'
                              '【文本】.md/.py/.json/.txt/.log/源码/配置文件等:返回 content 字符串;大文件 offset/limit 分页续读。\n'
                              '\n'
                              '【图片】.png/.jpg/.jpeg/.gif/.webp:**直接调一次,下一轮你就能看到图像内容**(截图/拍照/示意图/UI mock 都行)。\n'
                              '严禁以下错误姿势:\n'
                              '  ✗ 跟用户说"我无法直接看图"/"我是文本模型"/"没有视觉工具"——你**有**,就是本工具;\n'
                              '  ✗ 让用户"把图发到聊天里"或"上传给你"——他给你路径就是要你自己读;\n'
                              '  ✗ fallback 到 sips/file/exiftool/identify/`open` 等元数据命令替代;\n'
                              '  ✗ 用 local_file_to_attachment_url 给用户返一个下载链接当作"答复";\n'
                              '  ✗ 在 thinking 里凭脑补判断"这工具大概会返二进制乱码"——它不会,**你先调再说**。\n'
                              '服务端会在本轮 tool_result 之后自动把图片以视觉形态喂给下一轮 LLM call,你那时直接描述/分析画面就行。\n'
                              '\n'
                              '参数:path 或 file_path(二选一,相对工作区或绝对路径)。',
               'parameters': {'type': 'object',
                              'properties': {'device_id': {'type': 'string',
                                                           'description': '可选。目标执行端ID（device_id）。不填则使用当前会话绑定的设备。'},
                                             'path': {'type': 'string', 'description': '文件路径（相对工作区根目录或绝对路径）'},
                                             'file_path': {'type': 'string', 'description': '与 path 同义，二选一即可'},
                                             'max_bytes': {'type': 'integer', 'description': '可选。最多读取字节数，默认200000'},
                                             'offset': {'type': 'integer',
                                                        'description': '可选。从第几行开始读（1-based），用于大文件分页续读'},
                                             'limit': {'type': 'integer', 'description': '可选。单次最多返回行数，用于控制单次读取长度'}},
                              'required': []}}},
 {'type': 'function',
  'function': {'name': 'local_write_file',
               'description': '在本地工作区创建或覆盖写入整个文件。路径用 path 或 file_path（二选一）；content 为要写入的完整内容。',
               'parameters': {'type': 'object',
                              'properties': {'device_id': {'type': 'string',
                                                           'description': '可选。目标执行端ID（device_id）。不填则使用当前会话绑定的设备。'},
                                             'path': {'type': 'string', 'description': '文件路径（相对工作区根目录或绝对路径）'},
                                             'file_path': {'type': 'string', 'description': '与 path 同义，二选一即可'},
                                             'content': {'type': 'string', 'description': '要写入的完整文件内容（整文件覆盖）'}},
                              'required': ['content']}}},
 {'type': 'function',
  'function': {'name': 'local_edit_file',
               'description': '对本地文件做精确替换：在文件中找到与 old_string/oldText 完全一致的一段文本，替换为 new_string/newText。用于小范围修改。路径用 '
                              'path 或 file_path；old 与 new 可用 old_string/new_string 或 oldText/newText。new '
                              '可为空表示删除该段。**old_string 必须在文件内唯一**——若出现多次会直接报错（回报命中次数），此时应在 old_string '
                              '里加上更多周边上下文使其唯一，或传 replace_all=true 替换全部。new_string 不得与 old_string 完全相同。成功返回里带 '
                              'replaced_count / match_lines（命中行号）/ diff（unified diff），据此确认改动是否落在预期位置。',
               'parameters': {'type': 'object',
                              'properties': {'device_id': {'type': 'string',
                                                           'description': '可选。目标执行端ID（device_id）。不填则使用当前会话绑定的设备。'},
                                             'path': {'type': 'string', 'description': '文件路径（相对工作区根目录或绝对路径）'},
                                             'file_path': {'type': 'string', 'description': '与 path 同义，二选一即可'},
                                             'old_string': {'type': 'string',
                                                            'description': '要替换的精确原文（必须与文件内连续片段完全一致，且在文件内唯一；不唯一会报错）'},
                                             'oldText': {'type': 'string', 'description': '与 old_string 同义，二选一即可'},
                                             'new_string': {'type': 'string',
                                                            'description': '替换后的内容，可为空表示删除该段；不得与 old_string 完全相同'},
                                             'newText': {'type': 'string', 'description': '与 new_string 同义，二选一即可'},
                                             'replace_all': {'type': 'boolean',
                                                             'description': '默认 false。为 true 时替换文件内 old_string '
                                                                            '的全部出现；用于批量改名等场景。false 时若 old_string '
                                                                            '不唯一会报错。'}},
                              'required': []}}},
 {'type': 'function',
  'function': {'name': 'local_task_list',
               'description': '列出本机执行端当前内存中所有后台任务（local_exec_command 以 background=true 启动的进程），含 running / exited / '
                              'killed 状态。**注册表在执行端本机内存里维护，执行端进程重启会清空**（不代表进程没了，只代表 Flops 看不到了）。可选 running_only '
                              '只看仍在跑的。',
               'parameters': {'type': 'object',
                              'properties': {'device_id': {'type': 'string',
                                                           'description': '可选。目标执行端ID。不填则使用当前会话绑定的设备。'},
                                             'running_only': {'type': 'boolean',
                                                              'description': '可选。true 表示只返回 status=running 的任务，默认 '
                                                                             'false 全部返回。'}},
                              'required': []}}},
 {'type': 'function',
  'function': {'name': 'local_task_stop',
               'description': '中止本机执行端上的一个后台任务。先 SIGTERM 整个进程组、等 grace_seconds 仍活就 SIGKILL（Windows 走 taskkill /F '
                              '/T）。**优先使用本工具**而非自己写 `kill <pid>`——后者杀不掉孙进程。',
               'parameters': {'type': 'object',
                              'properties': {'device_id': {'type': 'string',
                                                           'description': '可选。目标执行端ID。不填则使用当前会话绑定的设备。'},
                                             'task_id': {'type': 'string',
                                                         'description': '要中止的后台任务 ID（local_exec_command background '
                                                                        '返回的 task_id；也可由 local_task_list 拿到）。'},
                                             'grace_seconds': {'type': 'number',
                                                               'description': '可选。SIGTERM 后等待秒数，默认 3。0 表示立即强杀。'}},
                              'required': ['task_id']}}},
 {'type': 'function',
  'function': {'name': 'local_task_wait',
               'description': '**显式阻塞**等指定后台任务完成（最多 timeout_seconds 秒，上限 180）。已经退出的会立即返回。完成时返回 final_status / '
                              'exit_code / log_tail，省一次 local_read_file。**仅当你确实需要在等结果再决定下一步**才用，否则继续 isMeta 通知模式。每个 '
                              'wait 会占用执行端一个工作线程槽位，**并行 wait 数量请控制在 1~2 个**，避免阻塞其它本地工具。',
               'parameters': {'type': 'object',
                              'properties': {'device_id': {'type': 'string',
                                                           'description': '可选。目标执行端ID。不填则使用当前会话绑定的设备。'},
                                             'task_id': {'type': 'string',
                                                         'description': '要等待的后台任务 ID（local_exec_command background '
                                                                        '返回的 task_id；也可由 local_task_list 拿到）。'},
                                             'timeout_seconds': {'type': 'number',
                                                                 'description': '可选。最长等待秒数，默认 30；执行端硬上限 180（超过被 '
                                                                                'clamp）。'}},
                              'required': ['task_id']}}}]

BASIC_TOOL_REQUIRES: Dict[str, List[str]] = {'local_exec_command': ['executor.command.exec'],
 'local_list_files': ['executor.files.list'],
 'local_search_files': ['executor.files.search'],
 'local_read_file': ['executor.files.read'],
 'local_write_file': ['executor.files.write'],
 'local_edit_file': ['executor.files.write'],
 'local_task_list': ['executor.task.list'],
 'local_task_stop': ['executor.task.stop'],
 'local_task_wait': ['executor.task.wait']}


def register_on_executor_package(
    registry: Optional[ToolRegistry] = None,
    *,
    group: Optional[Dict[str, Any]] = None,
    basic: Optional[Dict[str, Any]] = None,
    package_requires: Iterable[str] = ("executor:online",),
) -> List[str]:
    """登记分组包、basic 包与九个工具（全部 ``route=ROUTE_EXECUTOR`` + 执行端能力标签）。

    ``group`` / ``basic``：包文案 ``{"name", "description", "system_prompt"}``。None 时：产品层已登记过该
    路径就沿用产品层的文案，否则用框架默认文案。``package_requires``：两个包共同的包级能力要求
    （产品层的「有执行端在线」标签），传空序列则不设。返回登记的工具名。
    """
    reg = registry if registry is not None else DEFAULT_REGISTRY
    _ensure_package(reg, PACKAGE_PATH, group, DEFAULT_GROUP_NAME, DEFAULT_GROUP_DESCRIPTION, DEFAULT_GROUP_PROMPT)
    _ensure_package(reg, BASIC_PATH, basic, DEFAULT_BASIC_NAME, DEFAULT_BASIC_DESCRIPTION, DEFAULT_BASIC_PROMPT)
    requires = [str(t) for t in package_requires]
    if requires:
        reg.package_requires[PACKAGE_PATH] = list(requires)
        reg.package_requires[BASIC_PATH] = list(requires)
    names: List[str] = []
    for tool_def in BASIC_TOOLS:
        fn = cast(Dict[str, Any], tool_def["function"])
        name = str(fn["name"])
        reg.register_tool(
            BASIC_PATH, name, tool_def, None,
            requires=list(BASIC_TOOL_REQUIRES.get(name, [])), route=ROUTE_EXECUTOR,
        )
        names.append(name)
    return names


def _ensure_package(
    reg: ToolRegistry, path: str, copy: Optional[Dict[str, Any]],
    default_name: str, default_description: str, default_prompt: str,
) -> None:
    if copy is not None:
        reg.register_package(
            path, name=str(copy.get("name") or default_name),
            description=str(copy.get("description") or default_description),
            system_prompt=copy.get("system_prompt"),
        )
        return
    if path in reg.packages:
        return   # 产品层先登记了自己的文案：沿用
    reg.register_package(path, name=default_name, description=default_description, system_prompt=default_prompt)


__all__ = [
    "PACKAGE_PATH", "BASIC_PATH", "BASIC_TOOLS", "BASIC_TOOL_REQUIRES", "register_on_executor_package",
]

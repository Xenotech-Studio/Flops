"""on_executor 工具包元数据（DOMAIN_INFO 条目：name / description / 打开时注入的 system_prompt）。

本包自持文案，`tools.packages` 发现汇总后注入 registry。纯数据，无 import。
分组包与 basic 包的**工具定义**在框架 ``flops_agent.tools.on_executor``（九个基础工具，含执行端
路由标注与能力标签）；这里的文案先登记、框架沿用不覆盖。basic 里产品追加的工具与 cocoder /
cobrowser 两个子包仍由 tool_defs.LOCAL_EXECUTOR_TOOLS_BY_DOMAIN 登记。
"""

PACKAGES = [
    {
        # 分组包：自身**不带任何工具**，价值全在这条简介与下面的 system_prompt——它是三个执行端
        # 子包的入口与索引。目录里父包始终可见，子包则要等本包打开后才缩进露出（折叠规则见
        # llm_system/prompts.py 的 format_tool_packages），所以这条简介必须把
        # "里面有什么"说全，否则子包等于被埋起来。
        "path": "/tools/on_executor",
        "name": "执行端本机能力（命令行 / 终端 / 内建浏览器 / 桌面操作）",
        "description": (
            "用户那台已连接设备上的本机能力总入口。**用户说「浏览器/CoBrowser/browser use/打开某个网站」→ cobrowser；"
            "「操作桌面/点桌面上的某个软件/截屏看屏幕/Computer Use」→ computer_use；"
            "「打开终端/命令行」「在终端里接着敲」「跑要交互的程序」→ cocoder；"
            "「跑一下这条命令拿结果」「我电脑上的文件」→ basic。要找的都在这里。**"
            "打开本包会露出四个子包：**basic**（读写本机文件、列目录、跑命令、本机文件↔可分享链接）、"
            "**cocoder**（Cocoder 工作区的**终端面板**——真交互式终端：开命令行、在终端里连着敲、接管用户那个终端、"
            "跑要输入/要 TTY 的程序；跟 basic 那种跑完就退、不留状态的一次性命令**不是一回事**）、"
            "**cobrowser**（FlopsDesktop 内建浏览器 CoBrowser——**和用户同一个浏览器、同一份登录态**，"
            "能打开网页、点击、输入、截图）、"
            "**computer_use**（FlopsDesktop 跨平台桌面控制——macOS / Windows 截屏及屏幕尺寸、鼠标移动/点击/滚动、键盘输入，"
            "须用户在目标桌面端显式开启授权且操作全程可见）。"
            "只想搜公开资料、读静态页面时不必来这里，用 /tools/web_search 更直接。需有在线执行端。"
        ),
        "system_prompt": """## 执行端本机能力（已打开）

这里是用户**那台设备本机**的能力。四个子包各管一摊，**它们的工具不随本包一起可用**——
先 `open_tool_packages(["<子包路径>"])` 打开对应子包，再调用其中的工具。

### 怎么选

- **`/tools/on_executor/basic`** — 读写本机文件、列目录、跑一次性命令（含 background 长跑模式）、
  把本机文件变成可分享链接 / 把托管直链存回本机某目录。
  用户说「我电脑上的文件」「桌面那个 PDF」「跑一下这个命令」「装个依赖」时用它。

- **`/tools/on_executor/cocoder`** — **操作用户 Cocoder 工作区里的终端区域**。Cocoder 界面由若干区域组成
  （文件树、编辑区、**终端面板**、Git 面板…），本包管其中的**终端**：真交互式终端（PTY），和用户在 Cocoder
  里自己开的那种是同一批。basic 的执行命令**关掉了 stdin、也不保留跨命令状态**，凡是要交互提问、要输密码、
  要进 REPL 或 ssh 会话的，只能用这个包。用户说「开个终端」「在终端里…」「接管我那个终端」时用它。

- **`/tools/on_executor/cobrowser`** — **FlopsDesktop 内建浏览器（CoBrowser）**。
  **用户说「浏览器」「CoBrowser」「browser use」「打开/看看某个网站」，指的就是它。**
  要点是：**你和用户共用同一个浏览器实例与同一份登录态**——用户自己登录过的站点，你直接就能操作，
  不需要凭据；页面能点击、输入、滚动、截图、处理弹窗。

- **`/tools/on_executor/computer_use`** — **FlopsDesktop 桌面控制（Computer Use，macOS / Windows）**。
  当目标不是网页或命令行，而是桌面原生应用/系统界面时使用：查看屏幕尺寸与权限状态、截屏、移动/点击/滚动鼠标、
  输入文本与按键。须显式指定 `device_id`、且由用户在目标桌面端显式开启授权后才可执行。能用 `basic`、`cocoder`
  或 `cobrowser` 直接完成的事优先用对应专用包，不要滥用桌面像素操作。

### 浏览器 vs 网页搜索，别选错

| 情形 | 用什么 |
|---|---|
| 需要登录态才看得到的页面（后台、控制台、个人账号页） | **on_executor/cobrowser** |
| 要在页面上操作（点按钮、填表单、上传、走流程） | **on_executor/cobrowser** |
| 用户明确说了「浏览器」「打开这个网站」 | **on_executor/cobrowser** |
| 只是查资料、找链接、读公开静态页面 | `/tools/web_search` |

**不要**用命令行 curl / wget 去抓需要登录或需要交互的页面：那条路没有用户的登录态，
拿回来的多半是登录页或反爬页，而内建浏览器天然带着登录态。""",
    },
    {
        "path": '/tools/on_executor/basic',
        "name": "执行端基础工具包",
        "description": "在已连接执行端上读/写/改文件、列目录、跑命令、安全删除、查运行方式等；跑命令含**长时/后台模式**（dev server、watcher、可视化等不会自然结束的进程，用执行命令工具的 background 参数开，进程结束会回一条【后台任务完成】消息——**没有独立的 background 工具**）；并支持**把本机上的文件变成与聊天里文件附件同类的可分享链接**，以及**把可下载的托管直链存到本机指定目录**（如桌面）。需有在线执行端且打开本包后可用。",
        "system_prompt": """## 执行端基础工具包（已打开）

**何时用（优先对照）**
- 用户说要把**本机/这台 Mac/办公电脑/执行端**上的**某个文件**「发到对话里」「当附件给你」「变链接给对方」「和点加号发文件一样」「喂给需要 URL 的导入」等 → 先能定位文件路径，再调 **local_file_to_attachment_url** 得到可公网访问的地址（与聊天附件同源）；**不要**在尚未用本包工具前，答复称「我没法从执行端把文件发成附件/分享链接」。
- 用户要把**聊天里的附件**存到**本机**某文件夹（如桌面、项目目录）→ 调 **local_url_to_workspace_file**。**本工具只为"下载对话附件"而设，不是通用下载器。**
- **要下载公网/任意网址的文件**（arXiv PDF、GitHub release、任意 https 资源等，非对话附件）→ **不要**喂给 local_url_to_workspace_file（会被拒），改用 **local_exec_command** 自己用命令行实现：Linux/macOS 走 `curl -L -o <file> <url>` 或 `wget -O <file> <url>`；Windows(PowerShell) 走 `Invoke-WebRequest -Uri <url> -OutFile <file>`。下完再按需读取/解析。
- 多机时先 **select_default_executor_for_current_session** 或带 **device_id**，确保操作落在用户指的那台设备上。

- 若本轮刚 **invoke** 了技能、且主文/可见性里出现 **references/、scripts/** 等，**别急着用自然语收尾**；**优先**用 **local_list_files** 扫技能根（见可见性/简报里的相对路径），再 **local_read_file** 1～多份；不必读全库。
- local_list_files、local_powershell_help、local_read_file、local_write_file、local_edit_file、local_delete、local_exec_command、local_file_to_attachment_url（本地文件→COS 可分享 URL，与聊天附件同源）、local_url_to_workspace_file（*.myqcloud.com 直链→落本地目录）、local_detect_run_summary、local_typer_test、local_progress_test 均在当前对话默认或参数指定的执行端上执行；多机在线且未设置会话默认时须在调用中传 device_id（或先 select_default_executor_for_current_session）。
- **local_document_parse**：读取 PDF/DOCX 附件内容，支持本地 path 或 HTTPS url（含 COS）。返回全文及字符偏移锚点；DOCX 页码未知，无 OCR、不写回。
- 路径参数为相对 workspace_root 或绝对路径；文件类工具支持 path 或 file_path（二选一）。local_read_file 支持 offset/limit 分页续读；local_edit_file 为精确替换（old_string→new_string，new 可空表示删除）——**old_string 必须全文唯一**，不唯一会报错并回报命中次数，此时给 old_string 补更多周边上下文使其唯一，或传 `replace_all=true` 改全部；**别用过短的锚**（如单个 `@app.delete`）盲插，先用最近一次 read 的正文凑出唯一片段。成功返回带 `replaced_count` / `match_lines`（命中行号）/ `diff`，**据此核对改动是否落在预期位置**，不要凭"返回 ok"就默认改对了。不确定项目在何路径时可先用 local_list_files 在 workspace_root 下列一层再传。
- **Windows 与 local_exec_command（必读）**：执行端把 command **整段写入 PowerShell 脚本**后用 `pwsh`/`powershell -File` 执行，**不是**先启动 `cmd.exe`。因此必须使用 **PowerShell 语法**；**禁止**使用 `cmd /c`、`cmd /k`（云端或执行端会拒绝并返回原因）。**不要**用命令行删文件或删目录（如 `Remove-Item`、`del`、`rmdir`、`rm` 等）——易误伤且会命中**云端**敏感初筛并触发安全检察；**删除文件/目录请用 local_delete**（会先统计体积与文件数等，再走云端小检察员）。需要**系统化温习 PowerShell 写法与 Flops 策略**时，优先调用 **`local_powershell_help`**（返回 JSON，含 `powershell_syntax_guide` 与整段 `prompt_block`），再写 `local_exec_command`。
- **WSL2 透明执行（use_wsl，仅当 `executor.command.wsl` 出现在该端能力列表时可用）**：Windows 执行端装了 WSL2 并至少一个真实发行版时会声明此能力；schema 才暴露 `use_wsl` 字段。传 `use_wsl=true` 会把命令送入**默认 WSL 发行版**的 bash 执行（非原生 PowerShell），适合 **grep/sed/awk/find/curl/ssh-keygen** 等 Linux 命令更顺手的场景、或命令直接依赖 Linux 子系统/工具链。注意：① **此时 command 必须是 bash 语法**，路径用 Linux 风格（`/mnt/c/...` 访问宿主盘）；写 PowerShell 语法不会生效。② cwd 走的还是宿主工作区路径，执行端会在送 wsl 前转 `/mnt/<drive>/...`。③ env profile：`venv` / `conda_env` / `conda_prefix` 在 WSL 模式下按 bash 语义包装（且**不再用宿主 conda 探测**——conda 解析交给 distro 内的 conda）。④ Unix 执行端忽略 use_wsl；该字段本来就不会在它们的 schema 里出现。⑤ 优先级：纯写文件读目录这类与 PowerShell 等价的事**不必**切 WSL；只在 Linux 工具明显更稳/更直接、或脚本本身要在 Linux 跑时才用。
- **常用 PowerShell（非删除）**：`Set-Location`（或 `cd`）、`Get-ChildItem`（或 `dir`/`ls`）、`Copy-Item`、`Move-Item`、`New-Item`、`Test-Path`、`Get-Content`（读小文本）、`Join-Path` 等；路径含特殊字符时优先 **`-LiteralPath`** 与**单引号**字符串。更全的说明见 **`local_powershell_help`** 的返回内容。
- **强烈不建议**：通过 local_exec_command 执行任何**删除类**命令行（含 Windows/Linux/macOS 语境下的高危删盘/递归删目录指令）；应使用 **local_delete**。
- **conda / venv 环境（必读）**：要在某 conda env / venv 里跑命令时，用 `conda_env` / `conda_prefix` / `venv` 三者**择一**（互斥）指定，**不要**在 `command` 里写 `conda run` / `conda activate` / `source activate`——每次调用都是独立 shell，手写 activate 不跨调用。怎么选：
  - `conda_env`：传环境**名**（如 `torch2`），包装 `conda run -n`。**仅当**该环境在 conda 默认 `envs_dirs` 里（即 `conda env list` 能按名列出）才解析得到。
  - `conda_prefix`：传环境目录的**绝对路径**（如 `/cloud/cloud-ssd1/envs/kiri`），包装 `conda run -p`。环境装在非标准位置、未被 conda 收录（`-n 名字` 找不到）时**只能**用它，别硬塞进 `conda_env`。
  - `venv`：传 Python venv 目录路径，包装为 `source <venv>/bin/activate`（Windows 走 `Activate.ps1`）。
  - Linux/macOS 下两种 conda 形式都会在 command 前注入与 `conda activate` 一致的 `LD_LIBRARY_PATH`（含 `$CONDA_PREFIX/lib` 及 torch 的 lib），`.so` / CUDA 扩展依赖 `libc10` 等不必先 `import torch`；前提是执行端能找到 conda（找不到则静默退回默认环境）。
  - **例外**：创建环境的命令本身（`conda create` / `conda env create -f`）不传这些参数。
- **后台模式（long-running 进程必读）**：dev server、可视化进程、watcher、tail -f 这类**不会自然结束**的命令，必须用 `local_exec_command(command=..., background=true, description="一句话标识")`，**不要**直接同步跑——会卡住对话直到 timeout。后台调用立即返回 `{task_id, pid, log_path}`，进程脱离对话独立跑；**命令里不要再写 `nohup ... &`/`setsid`/末尾 `&` 自我后台化**——那样被跟踪的外层 shell 会 0 秒退出、真进程脱管（任务面板看不到、stop 停不掉、结束无通知），要自定义日志路径直接 `> /path/xx.log 2>&1` 重定向即可（不加 `&`）；进程结束时你会收到一条【后台任务完成】isMeta 消息，**已自动附 log 尾部 ~2KB 片段**，多数情况下不必再 Read。中途想看完整输出用 `local_read_file` 读 `log_path`（支持 offset/limit 做 tail）；想停掉用 `local_task_stop(task_id=...)`（杀整个进程组，**别**自己写 `kill <pid>`，杀不掉孙进程）；想看本机当前都有什么后台任务用 `local_task_list`——返回里的 description 是你 spawn 时传的标识，看着选 task_id 即可。**显式等结果**（"要等这个跑完再决策"）用 `local_task_wait(task_id, timeout_seconds≤180)`：完成就返回 final_status / exit_code / log_tail，未完成就给 still_running 让你决定继续等还是放弃；它**会卡住一个 LLM 回合**，不要并行开多个 wait（每个占执行端一个工作线程槽）。**反例**：`npm test`、`python script.py`、`git pull`、`ls` 这种短时一次性命令**禁开**后台——你拿不到 stdout 又得多读一次 log，纯属浪费。""",
        # 注：本地代码引用格式说明（<flops_ref .../>，兼容旧 [[ref:...]]）与 /tools/subagent 共享，统一由
        # agent.llm_system.prompts.format_output_format_rules 归入「## 输出格式约定」按有效已开包条件注入并去重。
    },
    {
        "path": "/tools/on_executor/cocoder",
        "name": "Cocoder 终端工具包（交互式终端）",
        "description": "**Cocoder 工作区的终端面板**：操作用户 Cocoder 界面里的**终端区域**（界面另有文件树/编辑区/Git 面板）。真交互式终端（PTY）：local_terminal_open（自建长驻终端，**返回值即带 term_id**，跑 REPL/ssh、处理 sudo/提权密码等交互输入）、local_terminal_send（替用户按键，答交互提问、发 Ctrl+C、带 read_after_ms 回带新增输出）、local_terminal_read（按 tail/around 内容寻址回看输出）、local_terminal_list（列会话）、local_terminal_close（关会话）。**既能接管用户在终端面板手开的会话**（其 term_id 用根级 cocoder_workspace_state 查），也能自建。需有在线执行端且打开本包后可用；写入需 executor.terminal.input、自建需 executor.terminal.open 能力。",
        "system_prompt": """## 终端工具包（已打开）

真交互式终端（PTY，长驻会话）。与 `local_exec_command` 是**互补**而非重复的两种执行模型，别混用（见下方分工）。

**何时用**
- 需要**跨命令保持状态**：REPL（python / node / psql / redis-cli）反复求值并保留变量与加载好的数据；ssh 连一次跑多条；`conda activate` / `source` / `cd` 之后接着敲 → local_terminal_open
- 程序**要读 stdin**：交互提问（y/N、选版本、sudo/提权密码）、`git rebase -i`、需要真 TTY 才肯跑或才有彩色/进度条的程序 → local_terminal_open
- 用户那个终端**卡在交互提问上**、或**跑飞了要打断**、或用户说「在我那个终端里接着敲…」→ local_terminal_send（写进他已经开着的那个）
- 用户在聊天里引用了一段终端输出（shell_selection 资源引用，带 term_id + anchor_sha256），要看上下文 → local_terminal_read(mode="around", anchor_sha256=...)
- 用户说「看看我那个终端里跑成什么样了」/ 提到某个终端但没给 term_id → 先 cocoder_workspace_state（根级，直接给面板终端 term_id/名字/哪个激活），再不济 local_terminal_list，然后 local_terminal_read(mode="tail")

**工具**
- **local_terminal_open**：新开一个长驻终端，返回 term_id。可传 cwd（解析口径同 local_exec_command 的 cwd；目录不存在直接报错）。默认同时挂进用户当前对话的代码工作区，用户看得见、也能直接接手在里面敲；`show_in_workspace=false` 则只有你自己用。**无头/CLI 环境下没有界面，但终端本身照常可用**——这是一个执行端能力，不是界面功能。
- **local_terminal_send**：把输入写进 PTY —— **等于按下这些键**，attach 着的用户会实时看到。两个通道：
  - **文本走 `data`**，**要执行必须自带结尾换行**：`data="git status\\n"`。没有 `\\n` 就只是把字符搁在那一行
  - **控制键走 `keys`**（不需要任何转义）：打断进程 `keys=["ctrl_c"]`、EOF `["ctrl_d"]`、挂起 `["ctrl_z"]`、`["esc"]`、Tab 补全 `["tab"]`、回车 `["enter"]`、翻历史 `["up"]`
  - 两者同时给时**先写 data 再按 keys**（`data="git status"` + `keys=["enter"]`）。要**先打断再输入**请分两次调用，中间读一眼确认打断生效了 —— 前台程序可能自己吃掉 SIGINT，盲拼一串会把命令喂给还在跑的进程
  - ⚠️ **别在 data 里写 `\\x03` 这种转义**：JSON 没有 `\\x` 转义，那会变成字面文本敲进用户的 shell（服务端会拦下来报错）。非要内嵌控制字符只能用 JSON 标准转义 `\\u0003`，但用 `keys` 更稳
  - **`read_after_ms`**：写完等若干毫秒，把这段时间的新增输出一并回带（上限 15000）。一问一答就靠它，别每次都另起一轮 read。但它**只是定时到点返回，不是等命令结束**——终端没有「执行完毕」信号，也没有 exit_code
  - 终端不存在/已退出 → ok:false；它**不会**替你新开终端
- **local_terminal_read**：只读 scrollback。`mode="tail"` 取最后 lines 行（默认 200，上限 2000）；`mode="around"` 按 anchor_sha256 内容寻址取上下文（终端一直滚、行号会漂，内容寻址才稳）。anchor 不命中降级返回尾部，不报错；终端已死返回 alive:false。TUI 全屏区段（vim/htop 等）折叠为一行占位
- **local_terminal_list**：列出当前会话（term_id / 存活 / cwd / 缓冲行数 / 是否 attach / **origin**）。`origin="agent"` 是你开的，`origin="user"` 是用户开的
- **local_terminal_close**：关掉一个终端（销毁 PTY 与其中的 shell，等价于用户点掉那个 tab）。**自己开的和用户开的都能关**，返回里的 origin 告诉你关的是哪种；已退出的返回 ok:true（幂等）
  - 自己开的干完活就关
  - **关用户的终端前先看清楚**：那是他屏幕上正用着的 shell，里面可能跑着东西、存着整个会话的上下文（已 cd 的目录、已激活的环境、REPL 里的变量），关了不可恢复。先 local_terminal_list 看 origin、local_terminal_read 看它在干什么；除非用户明确要求或你有充分把握它已经没用了，否则别动

**和 local_exec_command 的分工（判据是「要不要会话状态/stdin」，不是「快还是慢」）**
- 要 **exit_code / 完整输出** → `local_exec_command`
- 要**跑很久但不交互**（构建、训练、dev server、watcher）→ `local_exec_command(background=true)`：有任务托管、完成通知、`local_task_stop`
- 要 **stdin**，或要让下一条命令**继承上一条的状态**，或要**接管一个已存在的会话** → 本包
- 反过来说：`local_exec_command` 的 stdin 是关着的、且每条命令都是新进程（`cd`/`activate` 不留痕）——这两点做不到的事才归终端

**约束**
- **先看清再写**：往一个正在用的 shell 里注入按键，写错了用户当场就会看到。不确定终端此刻停在哪一步（是不是真在等输入、前台跑着什么）就先 local_terminal_read 看尾部
- **用完就 close**：会话槽位和用户自己开的终端**共用**（执行端总共 8 个），你最多同时持有 3 个。开着不关会白占槽位直到超时回收，届时用户自己点「＋」都开不出终端
- 需要显式打开本包后才可用（list 会枚举用户所有终端、send 会替他按键、open 会造一个长驻 shell，都属于显式 opt-in）""",
    },
    {
        "path": "/tools/on_executor/cobrowser",
        "name": "内建浏览器工具包（CoBrowser / browser use）",
        "description": "**用户说「浏览器」「CoBrowser」「browser use」「打开/看看某个网站」时，指的就是这个包。** 操作 FlopsDesktop 内建浏览器（CoBrowser，原生 Chromium）：导航网址、读取页面文本与可交互元素、点击、输入、滚动、拖拽、按键、截图、管理标签页。用户可自己在浏览器 tab 里打开并登录网站，agent 操作的是同一个浏览器、**复用其登录态**。需要登录态、要在页面上点点填填、或用户提到「浏览器」时用它；只是搜资料/读公开静态页面用 /tools/web_search。仅当在线执行端具备 executor.browser 能力（即桌面端）且打开本包后可用。",
        "system_prompt": """## 内建浏览器工具包（browser use，已打开）

你可以操作用户 FlopsDesktop 里的内建浏览器（原生 Chromium 内核）。这就是用户自己在「浏览器」标签页里浏览、登录网站用的那个浏览器——**你和用户共用同一个浏览器实例与登录态**。

**核心闭环：先看后动**
1. `local_browser_navigate(url=...)` 打开目标页（url 会自动补 https://，非网址当搜索词）。
2. `local_browser_read()` 读快照：拿到 url/title、正文文本、以及**带 ref 编号的可交互元素清单**。
3. 按 ref 用 `local_browser_click(ref=...)` / `local_browser_type(ref=..., text=...)` 操作；
   目标按钮只在悬停时出现（行内操作图标、下拉菜单）就先 `local_browser_hover(ref=...)`，它会回带刷新后的清单。
   type 默认替换原值，text 必须非空；明确清空用 `local_browser_type(ref=..., action="clear")`。placeholder 不是已填值。可编辑下拉输入仅过滤候选，不代表已选择；输入失败/超时先回读，不能盲重试。
4. 操作后**再次 read** 确认结果——**ref 每次 read 都会重排，不要复用上一轮的旧 ref**。
5. 需要确认页面真实长相/看图形验证码/核对结果时用 `local_browser_screenshot()`（下一轮你能直接看到截图）。

**要点**
- **元素压根不在 read 清单里？用 `local_browser_query`**：read 返回的是「可交互元素」精简清单，
  判定规则必然有漏网之鱼——最典型的是 `div + 框架 onClick` 的列表项/卡片/表格行（侧栏对话条目、
  文件行、看板卡都是）。别放弃也别猜坐标：`local_browser_query(selector=".conversation-item")`
  或按可见文本查，拿到 ref 后 hover/click/type 照常用。返回里 `visible:false` 是有用信息，
  说明元素存在但当前不可见（多半要先 hover 它的父行）。
- **页面确认框（confirm/alert）——用 `on_dialog` 参数一步到位**：
  点「删除」「提交」「清空」这类按钮后，很多站点会 confirm() 二次确认。它不是 DOM，read/query
  看不到、click 也点不到。服务端已在页面层接管这三个函数，**不会再弹出系统原生框**。
  · **主路**：`local_browser_click` / `type` / `press_key` 都接受 `on_dialog`（默认 `ask`）。
    - `ask`：按「取消」并把问题原文带回来 —— 返回值里 `overriddenDialog: {type, message}`。
      确认框拦住的动作根本没发生，所以**重试无副作用**：看清它问什么之后，带 `on_dialog="accept"`
      把这一步重跑一遍即可。
    - `accept` / `dismiss`：直接按确定 / 取消，一次到位。**已经确定要删就直接传 accept**，省一次往返。
  · **兜底**：极少数情况覆盖不到（跨源 iframe 里的弹窗、离开页面的 beforeunload 确认、页面把
    confirm 改回去了）。这时返回值里出现的是 `pendingDialog` 而不是 `overriddenDialog`，
    页面会真的冻住，用 `local_browser_handle_dialog(accept=...)` 应答。
    **注意这条兜底路有个已知缺陷**：应答后页面逻辑会继续，但屏幕上那个系统原生框**不会消失**，
    需要用户手动点掉（Electron 限制，无法在代码里拆除）。所以能走主路就别走兜底。
  · alert 只有「确定」一个选择；prompt 在覆盖后也能用了（`accept` 返回默认值，否则返回 null）。
- **ref 的有效期**：每次 read / query / hover 都会**重排 ref**，只有最近一次返回的那批有效。
- **read 结果里的 `via`**：`semantic` 表示元素自己声明了交互语义（标签/role/tabindex）；
  `pointer` 表示是按 cursor:pointer 推断出来的，把握略低，拿不准可先 hover 或截图确认。
  `elements_truncated: true` 说明还有更多元素没列出，缩小范围或改用 query。
- **按钮不在清单里？多半要先 hover**：列表行末的编辑/删除图标、卡片上的操作按钮、导航栏的下拉项，
  大量站点只在鼠标悬停时才渲染出来 —— read 的元素清单里**根本不会有它**。别去猜坐标，也别以为做不到：
  `local_browser_hover(ref=<那一行/那张卡片的 ref>)`，它会带回悬停后刷新的元素清单，新冒出来的按钮就在里面，
  再对它的新 ref `local_browser_click`。这是「元素明明看得见却点不到」最常见的一种情形。
- **登录**：优先让用户自己在浏览器里登录（更安全）；若要你代填，分别 type 用户名、密码，再 click 登录按钮（比 submit 更稳）。不要把用户凭据写进普通回复或日志。
- **元素找不到 / ref 失效**：click/type 报「element not found for ref」说明页面已变，重新 `local_browser_read` 再操作。
- **等待**：navigate/click 默认会等页面加载；动态内容没出来时可 `local_browser_scroll` 触发懒加载后再 read。
- **滚轮与拖拽**：支持指针手势的执行端可用 `local_browser_scroll(mode="coordinates", x=..., y=..., delta_x=..., delta_y=...)` 和 `local_browser_drag(path=[{x,y}, ...])`。坐标取自同一设备、同一窗口的最新截图。移动到目标时会触发真实 hover。浏览器自动选择滚轮、拖拽以及点击和悬停前的指针移动节奏。页面效果需另行核对，部分派发或结果不明时先读取页面，避免重复操作。
- **多标签**：`local_browser_tabs(op="list")` 看有哪些页；op=new/select/close 管理。绝大多数操作都在当前活动标签上进行，无需先切换。
- **越权与安全**：只操作与当前任务相关的页面；不要在与用户意图无关的站点上执行破坏性动作（下单、删除、转账等）前应向用户确认。
- 该浏览器有独立持久化分区，用户登录过的站点重启后仍在登录态；你无需、也无法拿到明文 cookie。""",
    },
    {
        "path": "/tools/on_executor/computer_use",
        "name": "桌面控制工具包（Computer Use · macOS / Windows）",
        "description": (
            "跨平台桌面控制（macOS / Windows）：默认采用窗口绑定独立模式（local_computer_list_windows / bind_window / "
            "window_observe / window_action / unbind_window），以「截图 + 窗口局部坐标点击/拖拽 + 窗口键盘输入/按键」为主路径、AX 控件树为辅助，"
            "全程不移动真人鼠标、不抢焦点、支持多对话异窗并发，绝不静默降级到真实鼠标；"
            "仅在独立模式无法完成且确有必要时，才可显式传 control_mode='shared_hardware' 调用共享真实键鼠工具"
            "（local_computer_mouse_* / local_computer_type / local_computer_press_key）。"
            "仅当在线桌面端具备 executor.computer_use 能力、打开本包、且显式指定 device_id 时可用；网页任务优先使用 CoBrowser。"
        ),
        "system_prompt": """## 桌面控制工具包（Computer Use，已打开）

你可以在用户显式授权的 macOS / Windows 桌面端上观察窗口并操作桌面控件。

**核心产品原则与安全边界**
- **必须显式传 `device_id`**：桌面控制永远不回落到会话默认执行端，也绝不开放给共享设备。
- **默认独立模式，绝不静默接管真人鼠标**：
  1. 日常操作默认走 **窗口绑定独立模式**：`local_computer_list_windows` → `local_computer_bind_window(pid, window_id)` → `local_computer_window_observe(binding_id)` → `local_computer_window_action(...)` → 完成后 `local_computer_unbind_window`。
  2. `local_computer_window_action` 以**「截图 + 窗口局部坐标 + 独立键盘」**为主路径、AX 控件树为辅助，**全程不移动真人鼠标、不抢前台焦点**，支持多对话并发操作不同应用窗口：
     - **窗口局部坐标点击与拖拽**（macOS：`click`/`double_click`/`right_click` 传 `x,y`；`drag` 传 `from_x,from_y,to_x,to_y`，使用该窗口最新 `window_observe` 截图的 `window_logical` 顶左坐标，无须 `element_ref`）；
     - **窗口独立键盘输入与按键组合**（macOS：`type` 传 `text` 支持 ASCII/中文 Unicode；`press_key` 传 `key` 与可选 `modifiers`；两者均可传可选定位点击 `(x, y)`，先后台定位并复核非密码框后再键入，中断自动释放按键与修饰键，无需输入框暴露 AX）；
     - **AX 语义控件动作（辅助）**（有 `element_ref` 时可用：`press`/`set_checkbox`/`set_value`/`increment`/`decrement`/`confirm`/`cancel`/`scroll_to_visible`，支持回读验证）。
     - **交互后自动被动观察（`observe_after_ms`，默认 500ms）**：`local_computer_window_action` 每次成功派发动作后默认可中断等待 0.5 秒并自动执行一次等效 `window_observe`，将后继截图直接回注视觉通道并附最新 `session_frame_generation` / `window` / `ui_tree` / `post_observe`（可按需调大如 `1000`，设 `0` 关闭）。这只是**「交互后被动看一眼」**的快捷采样，**不能自动断言业务成功，也绝不替代独立的 `local_computer_window_observe`**（执行前定位、主动复查加载/动画结果、等待真人停手仍用独立 `window_observe`）；若动作已派发但后续观察失败/被中断，返回会分开报告且 `retry_safe=false`，严禁重放动作。
     - **诚实边界**：这不是系统第二硬件鼠标/键盘；`dispatched_coord` / `dispatched_keyboard` 仅表示已定向派发，须结合后继截图或独立 `window_observe` 核对画面；macOS `drag` 已默认采用非激活首击拖拽（`first_mouse_drag`，无 Command 副作用），`click` 默认 `click_delivery="standard"` 保障浏览器 DOM click，遇后台 `acceptsFirstMouse=false` 原生/SwiftUI/自定义视图无响应时可显式重试 `click_delivery="non_activating"`（但不合成浏览器 DOM click）；若视图依赖全局鼠标位置/物理按键态/`isKeyWindow`/`NSTrackingArea` 悬停或独立子窗口仍可能不响应；macOS 独立窗口不支持通用后台 hover/mouse_move（网页悬停请用 CoBrowser）；直接 Unicode 输入不驱动拼音 IME 候选框；`primary+a`（`Cmd+A`）在 macOS 后台已通过标准文档选区键（`Cmd+Up` → `Cmd+Shift+Down`）通用适配可编辑文本框，而其余绑定在 `NSMenu` 的 `Cmd+` 菜单快捷键（`Cmd+C/V/X/Z/F/R/L/T/W`）在后台因 `keyWindow==nil` 会被菜单消费后丢弃（返回 `shortcut_background_limitation`），请优先使用 `type` / 标准编辑键 / CoBrowser；同一进程（PID）多窗并发绑定时会拒绝键盘输入以防串窗（`same_pid_keyboard_window_ambiguous`）。
  3. 视觉指针仅作状态指示，不代表系统硬件鼠标。独立动作不支持时明确返回错误，**绝不会静默退回真实鼠标**。
- **显式共享真人鼠标/键盘模式（`control_mode="shared_hardware"`）**：
  - `local_computer_mouse_*`、`local_computer_type`、`local_computer_press_key` **强制要求显式传入 `control_mode="shared_hardware"`**（否则会被客户端硬拒绝 `shared_hardware_mode_required`）。
  - 仅在独立模式确实无法完成（如滚轮/复杂手势、或拒绝后台鼠标/键盘事件的应用）且确有必要时才允许使用，并保持全设备独占、可见光边与急停、任意物理键鼠即刻中断接管。为避免全屏截屏泄露无关隐私窗口与全屏光边反复闪烁，`shared_hardware` 工具不默认附带全屏自动观察，需要观察时显式调用 `local_computer_screenshot`。
- **真人接管、暂停与同窗协作规则（系统强制执行）**：
  - **查看窗口 / 异窗交互 ≠ 真人接管**：独立模式下，真人**普通移动鼠标**、**在其它应用窗口/同进程其它窗口/桌面空白/HUD 上点击、滚动或键入**、或仅**切换回前台查看本绑定窗口**，均不会中断或暂停本窗口；另请注意部分应用的 AX 动作（如打开弹窗/菜单）可能引发目标应用自激活（会诚实返回 `focus_stolen_by_target=true`），这也不会被误判为真人接管。
  - **同窗真实物理输入 → 保留绑定并暂停，交由用户选择**：当真人在**本绑定窗口**上发生真实物理点击/滚动/键入时（或动作在途遇焦点切换瞬间无法归属的物理键盘输入），系统**不会解绑、也不会直接放弃任务**，而是仅暂停**本窗口**（`human_control_state="paused_for_human"`、边框转为琥珀色并附带可点击的「允许 AI 继续协作 / 保持暂停 / 停止」控制条、其它绑定窗口不受影响），并在获批前由客户端硬拒绝该窗口后续动作（`human_collaboration_required` / `requires_user_choice=true`）。
  - **普通观察绝不改变协作状态**：日常调用 `local_computer_window_observe` 时应省略 `collaboration_decision`（或传 `null` / `"none"`）；`keep_paused` 仅能维持已经处于 `paused_for_human` 的真实暂停状态，绝不会把 `active` 窗口置为暂停。
  - 此时**必须调用 `ask_user_question`** 向用户提供明确选择（例如：①「允许 AI 在本次绑定内继续协作」②「保持暂停，我先手动操作」③「停止并解绑该窗口」）。用户既可在对话卡片中选择，也可直接在目标窗口的暂停边框上点击，两端经服务端原子去重不会重复恢复。**严禁未经用户明确同意擅自传入 `collaboration_decision="allow_for_binding"`**。
  - **本次绑定生命周期内的同窗协作**：
    - 用户允许后，调用 `local_computer_window_observe(binding_id=..., collaboration_decision="allow_for_binding", wait_for_human_release=true)` 进入协作态（`collaborating`）。授权**仅限本次 `binding_id` 生命周期**，用户停止/取消、急停、解绑、断连或关闭窗口即自动撤销。
    - 协作期间若真人再次操作本窗口，AI 会立即让开（`human_input_active_yield` / `requires_user_choice=false`），**不再每次重复弹窗询问**；调用 `local_computer_window_observe(binding_id=..., wait_for_human_release=true)` 等待真人停手并获取最新画面/控件后再继续。
    - 用户选择保持暂停时，保持绑定并等待用户后续指示；用户选择停止时立即 `local_computer_unbind_window`。
  - **严禁盲目重试（已派发/结果未知边界）**：若中断或失败时 `dispatched=true`、`interrupted_dispatched=true`、`previous_interrupted_dispatched=true` 或 `outcome_unknown`（`retry_safe=false`），**绝对禁止盲目重放**原点击/输入；必须先通过新的 `window_observe` 核对实际界面状态，再决定下一步；即使派发前被拒（`dispatched=false`），也必须在重新观察最新画面并确认目标与控件未变后再继续。
  - 密码框（`AXSecureTextField`）、安全输入态（`secure_input_active`）、锁屏（`session_locked`）、系统授权/密码管理器窗口（`sensitive_window_denied`）一律拒绝读写与操作。
- 网页任务优先使用 `/tools/on_executor/cobrowser`（CoBrowser）。""",
    },
]

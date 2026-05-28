---
description: "论文速读助手：导入 PDF、生成结构化笔记、查找开源实现并配置实验环境"
flops_open_tool_packages: ["/tools/flowdoc", "/tools/web_search"]
---

# Paper Digest

帮助用户高效消化一篇学术论文。流程分**三步，缺一不可**；**第二步（写 NOTE）不是终点**。每步完成后用一句话向用户汇报进度，**立刻**用工具开始下一步，不要停在本轮、不要等用户回复。

> **只写完 NOTE 就结束属于失败**：发完 NOTE 后**必须**进入第三步：`search_engine` 找仓 → `doc_paper_create_exp_subdoc` → **立刻**给 EXP 写一版**带 TODO 的初稿** → 再分阶段（找仓+clone → 读 README → 真配环境试跑）推进，**每完成一小步就整篇回写 EXP**。若执行端不在线，初稿与后续回写里用 TODO/说明标清缺执行端。未把至少「找开源 + 建 EXP + 初稿」做完**禁止**单独收束。
>
> **严禁** 通过 `read_page_subagent` / `read_page_raw` 直接读取网页内容来代替 FlowDoc 导入和阅读流程。
> **严禁** 调用 `invoke_skill_on_executor`（那是本地技能，不是这里的流程）。

---

## 第一步：导入论文

### 1-A 确定论文来源

| 用户提供 | 做什么 |
|---|---|
| arXiv ID（`2301.12345`、`arxiv:...`）或 arXiv abs/pdf URL | 直接到 1-C |
| 聊天附件 PDF（消息中有 COS URL） | 直接到 1-C |
| 任意 HTTPS PDF 链接 | 直接到 1-C |
| 只有论文标题 / 关键词 | 先做 1-B |

### 1-B 通过标题查找 arXiv ID（仅当用户未提供 ID/URL 时）

调用 `search_engine`（工具包 `/tools/web_search` 已激活），查询 `"<论文标题>" arxiv`，从结果中提取 arXiv ID（形如 `2301.12345`）。**仅用于找 ID，不读网页内容。**

### 1-C 找到论文存放目录

调用 `doc_get_tree`（工具包 `/tools/flowdoc`），浏览用户文档树，寻找惯用论文文件夹（名称含「论文」「papers」「阅读」等，或已有其他 paper 节点的父目录）。记录该文件夹的 `id`（后面作为 `parent_id`）；找不到则 `parent_id` 不传。

### 1-D 导入论文

根据来源选择工具（均在工具包 `/tools/flowdoc`）：

- **arXiv ID / arXiv URL** → 调用 `doc_paper_import_from_arxiv`
  - 参数：`arxiv_id` = 找到的 ID，`parent_id`（步骤 1-C 的结果，没找到则不传），`try_bake_html=true`
- **PDF URL / 聊天附件 COS URL** → 调用 `doc_paper_import_from_pdf_url`
  - 参数：`source_pdf_url` = 该 URL，`parent_id`（同上），`try_bake_html=true`

记录返回值中的 `doc_id` 和 `paper_name`，后续所有步骤都需要。

### 1-E 获取章节结构

调用 `doc_paper_get_sections`，参数 `doc_id`（上一步的值）。
向用户汇报：论文标题 + 主要章节列表，然后继续第二步。

若 `bake_html` 在 1-D 中失败，先调一次 `doc_paper_bake_html`（`doc_id`）；仍失败则后续用纯文本阅读，不影响流程。

---

## 第二步：阅读并写 NOTE

### 2-A 立即创建 NOTE subdoc（阅读前先建）

调用 `doc_paper_create_note_subdoc`，参数 `paper_doc_id` = 第一步的 `doc_id`。
记录返回的 subdoc id（后面 `write_doc_content` 的 `doc_id` 就是它）。

### 2-B 阅读全文

调用 `doc_paper_read`，参数：`doc_id`（paper 节点，不是 NOTE），`max_chars=200000`，不传 section 参数。

若返回内容被截断（`truncated=true`），再按 1-E 的章节列表，依次补读 Introduction、Method/Approach、Experiments、Conclusion（每次调 `doc_paper_read` 时传对应 `section_id` 或 `outline_index`）。

### 2-B' 把 paper 节点标题改成代号

读完正文后**立刻**调用 `doc_update_meta`，参数 `item_id` = 第一步 `doc_id`、`title` = **作者起的 method/system 代号**，把导入时残留的 arxiv ID（如 `2605.15178`）替换成可读名字，**再进入 2-C**。代号挑选规则：

- 论文标题写成 `X: Some Long Description` / `X — ...` / `X (副标题)` 时 **取 X**（典型：`SANA-1.5`、`Lyra 2.0`、`SHARP`、`7DGS`、`Ex4DGS`、`VGGT-Omega`、`SANA-WM`）。
- 没有显式代号时，从 abstract / 第一段抓 `we propose / introduce / present **X**` 中的 X。
- 上面两条都拿不到才把全标题（裁到 ~30 字内）当 title；arxiv 裸 ID 是兜底之兜底。
- 改前**先看一眼 1-C 拿到的同目录 paper 列表**：若该目录现有 paper 节点已统一是代号风格，则**必须**沿用，避免一个文件夹里混用代号 / arxiv ID / 全标题三种风格。

不要把全标题（如 `Fully Explicit Dynamic Gaussian Splatting`）硬塞进节点名——全标题留在 NOTE 正文里足够了，节点名作用只是侧栏速识别。

### 2-C 写入 NOTE

调用 `write_doc_content`，参数 `doc_id` = 2-A 拿到的 NOTE subdoc id，内容为填写完整的以下**结构**（结构本身见下方代码块，仅用于技能内排版；**写入 subdoc 时**按标题与列表**展开**为正文，**勿**把 Markdown 代码围栏或「模板」二字写进笔记）。

```markdown
## 这篇文章解决了什么问题
（一句话核心问题）

- 输入：
- 输出：

当前面临的挑战：

## 相关研究

## 核心贡献

## 新方法

## 数据基础与实验设计

## 后续工作/思考

## Other Notes / Knowledge
```

**写作要求**：语言简练；笔记正文中避免多余代码块、ASCII 流程图、Markdown 表格；用 `-` 或数字列表，不用 `|` 表格（上述代码块是技能里的模板，不是要求你在 NOTE 里再套一层围栏）。

写入成功后，**同一任务未结束前**：将笔记全文输出到对话（Markdown，不加代码块包裹）**仅作同步**，**不是停下来的理由**——接着做第三步。若你此刻还没有做「搜 GitHub + 建 EXP + 写初稿带 TODO」这一串，**就不算完成本技能**。

---

## 第三步：实验记录（EXP）— 先建后写、分阶段、持续回写

**总原则**：

- **不是**等全部做完再一次性写 EXP；**创建 EXP subdoc 之后，立刻**用 `write_doc_content` 按下方模板写一版**初稿**，尚未完成的阶段写 **`TODO` 或「待做」** 占位。
- 之后**每完成一个子阶段**，再次调用 `write_doc_content`，用**完整正文**覆盖同一 EXP：在上一版基础上**合并**新发生的事实、删掉已完成的 TODO、补上经验记录。「完整写入、不追加」= 每次发**整篇**最新版，不是只发补丁（工具若不支持单段 append 则必须自己拼好全文）。
- 执行端即「在 Flops 里可见的、你通过 `local_*` 能操作的那台**机器/环境**」；clone 到该端用户工作区即「到服务器/执行端上」的落地。需要 `local_*` 时：在第三步再 `open_tool_packages` 只打开 `/tools/on_executor/basic`（勿在第一、二步提前开）。多机时按运行时简报使用默认执行端或 `executor_id`。
- 大文件/模型权重下载：**不自动执行**，只在 EXP/对话中写明命令与风险。

**`local_exec_command` 与 conda 环境（工具参数，务必遵守）**：

- **唯一例外**：在「**还没有** 那个环境」时，才用**不带** `conda_env` 的命令去 **创建** 它（如 `conda create -n <name> ...`、`conda env create -f environment.yml`）。这类命令作用在“当前能用的 conda/ shell”上，目标 env 可能尚不存在，**不要**在创建这一次误传 `conda_env=<要新建的名字>`。
- **除上述创建步骤外的所有在目标环境里执行的命令**（包括：`pip install` / `pip install -e`、编译带 CUDA 的本地包、`python` / `pytest`、在仓库里跑官方脚本、为某次安装临时设的 `CUDA_HOME` / 架构等）——**一律**通过 `local_exec_command` 的结构化参数 **`conda_env="<已存在的环境名>"`**（或等价的 **`conda_prefix`（环境绝对路径）**、**`venv`（虚拟环境目录）**，三者**互斥**）指定环境，**不要**在 `command` 里手写 `conda run`、`conda activate`、`source activate` 等。由服务端/执行端把命令包进该环境，并对 Linux/macOS 下补齐与激活环境一致的库路径，避免引号、管道、多层 shell 的错层。
- 在 EXP 里记命令时，可写清「**conda_env=foo** 下执行了……」，便于你或用户复现，并与真实工具调用一致。

### 3-A 搜索开源仓库

调用 `search_engine`（`/tools/web_search`），分别查询：  
`"<paper_name>" site:github.com`、`<paper_name> github code`。  
选定官方或最可信的仓库 URL（多候选时优先 star/引用更高与论文指向一致者）。

### 3-B 创建 EXP 子文档

调用 `doc_paper_create_exp_subdoc`，`paper_doc_id` = 第一步的 `doc_id`，记下 **EXP 的 `doc_id`**。随后所有 EXP 回写都针对这一 id。

### 3-C 初稿：模板 + TODO

**立刻**调用 `write_doc_content`（`doc_id` = 上一步 EXP id），用下方**代码块内结构**展开为正文：已知的写摘要，未知部分用 **TODO** 写清「接下来要做哪一阶段哪件事」。**禁止**在仅写完这一版且仍有大量 TODO 时，用「EXP 已写好」当理由结束当轮主任务；应继续进入 **阶段一**（或先说明无执行端、只能留在 TODO）。

```markdown
## 进度与阶段状态
- 阶段一（仓库与 clone）：TODO / 进行中 / 完成
- 阶段二（README 与环境/Quick start）：TODO / 进行中 / 完成
- 阶段三（实配环境与试跑）：TODO / 进行中 / 完成
- 阶段四及以后：TODO（可写「本技能先做到阶段三；后续再补」等）

## 阶段一：开源仓库与落盘
（TODO：或简略记录已选仓库 URL、clone 目标父目录、clone 后路径；失败则记错误与重试。）

## 阶段二：README 与运行前置
（TODO：或硬件/系统要求、依赖与 Quick start 步骤摘要；可指向仓库内已读文件路径。）

## 阶段三：环境实装与试跑
（TODO：或 conda/venv 名、安装过的关键包、试过的 infer/示例命令、终端输出结论。）

## 经验与订正
（遇坑、命令修正、与 README 不一致处；TODO 到「无」时填「暂无」。）

## 模型与权重
（大文件/权重：仅记录下载方式与是否已下载，勿擅自代下。）

## 待办与第四阶段
（预留：更复杂复现、多机、长期实验等。当前能力目标：**做到阶段三已很厉害**。）
```

**写入 subdoc 时**不要保留 Markdown 围栏；标题与列表用正常正文形式。

### 阶段一：定仓库 + clone + 回写

在**执行端在线**时：`local_list_files` 看目标目录 → `local_exec_command` 执行 `git clone` 等。完成后 **整篇回写 EXP**：更新「阶段一」为真实记录，并刷新顶栏阶段状态。  
**执行端不在线**：不要编造路径；在 EXP 里把阶段一标为「阻塞：无执行端」+ TODO 说明用户需自 clone 或连端后再试。

### 阶段二：读 README/安装说明 + 回读 EXP

`read_page_subagent` 读 `raw.githubusercontent.com/.../README.md` 或仓库内 `README`、`INSTALL` 等（可配合 `local_list_files` / `local_read_file` 看已 clone 树）。**简略**把环境要求、Quick start 写入「阶段二」，再 **整篇回写 EXP**（合并阶段一 + 新内容）。

### 阶段三前置：涉及 CUDA / PyTorch 本地扩展时（3DGS、NeRF 系常见）

在动手「真配环境」前，若仓库存在 **须编译的本地 CUDA 扩展**（常见信号：`setup.py` 含 `CUDAExtension` / `torch.utils.cpp_extension`；`pyproject.toml` 以 `torch` 为 build 依赖；子目录有 `diff-gaussian-rasterization`、`simple-knn`、`pointops2`、`fused-ssim` 等，或含 `.cu` 源码），**不要**直接按 `environment.yml` / README 一把梭——先做下面三段确认，能把绝大多数「装到一半发现版本不对、回头重来」的代价拦在动手之前。

也**不要**为通过编译去 patch `torch/utils/cpp_extension.py` 里的 CUDA 版本校验、或去硬改项目源码绕过 `expandable_segments` 之类的运行时报错——这几乎总是版本选型错了，应回到前置 1/2 重选。

#### 前置 1：识别项目内部版本声明的「自相矛盾」

`environment.yml` 是论文发表时刻的快照，作者后续维护代码时**经常忘了同步它**。按它装之前先扫一眼仓库里几处真实在用的版本声明；如果相互矛盾，**以代码里实际使用 / 最近修改过的为准**，不要迷信 `environment.yml`：

```bash
cd <repo>
grep -rn -E "torch[><=]+|TORCH_CUDA_ARCH_LIST|expandable_segments|requires-python|python_requires" \
  environment.yml setup.py pyproject.toml requirements*.txt train*.py *.py \
  2>/dev/null | head -30
```

典型矛盾信号（出现一条就要警觉）：

- `environment.yml` 写 `pytorch=1.12.x`，但本地扩展 `setup.py` 的 `install_requires` 写 `torch==1.13.x` 或 `>=2.0`；
- 入口脚本顶部 `os.environ["PYTORCH_CUDA_ALLOC_CONF"] = "expandable_segments:True"`（**只有 torch ≥ 2.1 支持**，出现这条几乎可以断定作者实际跑的是 2.x）；
- `pyproject.toml` 写 `requires-python = ">=3.8"`，`environment.yml` 却锁 `python=3.7.x`；
- README 提某 CUDA 大版本，但 `setup.py` / wheel index 用 `+cu117` / `+cu118` 之类后缀。

把这次扫到的矛盾点以及**最终决定按谁的版本走**写进 EXP「经验与订正」，作为后续踩坑的解释依据。

#### 前置 2：硬件 ↔ CUDA ↔ PyTorch 兼容性自查（先探测 → 再去权威源实查 → 装完先做最小烟雾测试）

不要凭训练数据里的印象写版本号。装之前做三件事：

**(a) 在执行端 5 秒拿到三组真实事实**（比读 README 可靠得多）：

```bash
nvidia-smi --query-gpu=name,compute_cap,driver_version --format=csv
nvidia-smi | head -5      # 顶部 "CUDA Version: X.Y" = 当前驱动支持的 CUDA runtime 上限
which nvcc && nvcc --version
ls /usr/local/ 2>/dev/null | grep -i cuda
```

**(b) 用「权威 + 可访问」的源实查兼容矩阵**（PyTorch 与 CUDA 的对照每年都在变，不要靠记忆）：

| 想知道的 | 怎么查 |
|---|---|
| 某 compute_X.Y 何时被引入 / 最低需要哪个 CUDA | `search_engine: "compute capability X.Y minimum CUDA"`、读 NVIDIA CUDA Release Notes |
| 某 PyTorch 版本对应的 CUDA / Python 矩阵 | `read_page_subagent` 抓 `https://pytorch.org/get-started/previous-versions/`（这页就是 PyTorch 版本矩阵的 single source of truth） |
| 某 `torch==X.Y.Z+cuAA` wheel 是否真的存在 | `pip index versions torch --extra-index-url https://download.pytorch.org/whl/cuAA`；或 `curl -s https://download.pytorch.org/whl/cuAA/torch/ \| grep -oE 'torch-X\.Y\.Z[^"]*' \| head` |
| `nvidia/label/cuda-X.Y.Z` 渠道是否齐 | `conda search -c nvidia/label/cuda-X.Y.Z 'cuda-toolkit\|cuda-nvcc'`（不齐就退到最近一个齐的 minor，本次 11.6 不齐被迫退 11.7 即此情形） |

**(c) 由 (a)+(b) 推出版本组合后，环境一建好就先跑最小烟雾测试**，不要装完一大堆 CUDA 扩展才发现 `torch.cuda.is_available()` 都过不了：

```python
import torch
print(torch.__version__, torch.version.cuda)
print(torch.cuda.get_device_capability(), torch.cuda.get_device_name(0))
x = torch.zeros(1).cuda(); print(x + 1)   # 真正触发一次 kernel
```

任何一行报错（典型：`Unrecognized CachingAllocator option`、`no kernel image is available for execution on the device`、`undefined symbol: ...`）都意味着**版本组合本身有问题**，**回到 (a)/(b) 重选**，不要靠补环境变量 / 改 setup.py / patch 源码绕过。

#### 前置 3：把定下的版本一次性装齐，避免来回打架

- **PyTorch 三件套从官方 wheel 源一次装齐**：`torch` / `torchvision` / `torchaudio` 用 `--extra-index-url https://download.pytorch.org/whl/cuXX` 同 minor 装；**不要**在 pip 装好 torch 后再 `conda install torchvision`，常见后果是 conda 把 torch 降级 → 扩展 ABI 不一致 → `undefined symbol`。若必须混用，用 `pip show torch` 确认最终版本，怀疑 ABI 时**强制重编译所有本地扩展**。
- **conda 装与 PyTorch `+cuXX` 同 minor 的完整 `cuda-toolkit`**（含 `nvcc` 与头文件，例如 `nvidia/label/cuda-X.Y.Z::cuda-toolkit`），让编译期与运行期 CUDA 严格一致；不要假设系统 `/usr/local/cuda-*` 能替代。
- **兜底：新 GPU + 老 CUDA 工具链**（如 4090 + CUDA 11.7，sm_89 不被识别）：可设 `TORCH_CUDA_ARCH_LIST=8.6` 或 `CUDA_ARCHITECTURES=86` 做向前兼容，子项目 `setup.py` 强制检测本机算力时须在**同一次** `pip install` 命令环境里带上。**但**这是版本组合次优时的兜底，能在前置 2 里直接选到匹配 CUDA minor 就别走兜底。

**常见系统包（与 conda 独立）**：`apt-get` 可补 `g++` / `build-essential`；若 `import cv2` 报 `libGL.so.1` 可装 `libgl1-mesa-glx`、`libglib2.0-0` 等（以发行版为准）。

完成上述判读后，再进入下方「阶段三」按 README 执行安装与试跑，并把**实际采用**的命令、与 README 不一致处、以及前置 1/2 里识别到的矛盾与反推出的版本依据，全部写进「经验与订正」。

### 阶段三：真配环境、试跑、经验写回

按文档创建 **conda 环境**（或 README 要求的方式；`conda` 与 shell 不兼容时可用 `python -m venv` 等，**以能跑通为准**）。再尝试**最简的 infer/示例/官方 quick start 脚本**（能跑通一部分即可，不必做完全部论文实验）。**任何**报错、版本冲突、与 README 不符，都记入「经验与订正」。**整篇回写 EXP**。  
**能做到这里即视为第三步「高完成度」**；阶段四仅预留标题与一句「后续可再续」即可。

> **与上文「`local_exec_command` 与 conda 环境」总规则一致**：环境建好后的每一步都传 `conda_env`（或 `conda_prefix` / `venv`），不要在 `command` 里手搓激活。Linux/macOS 下工具链会为该环境补 `LD_LIBRARY_PATH`（含常见 torch `lib`），减少扩展找不到 `libc10` 等。示例：`local_exec_command(command="python -c 'import torch; print(torch.__version__)'", conda_env="torch2", cwd="repo")`。

### 未覆盖第四阶段

第四阶段及更多（如完整复现、多卡、全量数据）在 EXP「待办与第四阶段」**占位**即可，**不**作为本次必须完成的收束条件。

---

## 注意事项

- 每步完成后向用户汇报一句话进度，然后继续，不要等待用户回复。
- **第二、三步衔接**：发完 NOTE 后必须进入第三步，且 **EXP 要经历「建 subdoc → 初稿+TODO → 多轮回写」**；勿在仅写完初稿或只写完某一阶段时假装「已全部完成」。
- `doc_paper_read` 的 `max_chars` 上限 200000；全文截断时优先读 Abstract、Introduction、Method、Conclusion。
- **EXP 每次 `write_doc_content` 都发全篇**（合并上版与当前增量，避免只写增量导致丢段落）。
- 需要本机/执行端代操时：第三步再打开 `/tools/on_executor/basic`；**在线**且应 clone/配环境时，须有**真实** `local_*` 与终端结果写回 EXP，勿只用计划代替。
- **执行端与 conda**：除「创建 conda 环境」那几条命令外，其余凡在已建好的环境里跑的一律用 `local_exec_command` 的 `conda_env` / `conda_prefix` / `venv`，勿在 `command` 里手写激活（同第三步总原则下「`local_exec_command` 与 conda 环境」）。
- 执行端**不在线**时：初稿与后续里用 TODO 说清；阶段一/三不撒谎填路径。阶段**三能做完**已很强，不必为第四阶段内耗；第四阶段在 EXP 中占位即可。

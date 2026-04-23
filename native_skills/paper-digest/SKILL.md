---
description: "论文速读助手：导入 PDF、生成结构化笔记、查找开源实现并配置实验环境"
flops_open_tool_packages: ["/tools/flowdoc", "/tools/web_search"]
---

# Paper Digest

帮助用户高效消化一篇学术论文。流程分三步，每步完成后用一句话向用户汇报进度，再继续下一步。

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

调用 `get_doc_tree`（工具包 `/tools/flowdoc`），浏览用户文档树，寻找惯用论文文件夹（名称含「论文」「papers」「阅读」等，或已有其他 paper 节点的父目录）。记录该文件夹的 `id`（后面作为 `parent_id`）；找不到则 `parent_id` 不传。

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

### 2-C 写入 NOTE

调用 `write_doc_content`，参数 `doc_id` = 2-A 拿到的 NOTE subdoc id，内容为填写完整的以下模板：

---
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
---

**写作要求**：语言简练；严格避免代码块、ASCII 流程图、Markdown 表格；用 `-` 或数字列表，不用 `|` 表格。

写入成功后，将笔记全文直接输出到对话（Markdown，不加代码块包裹），然后继续第三步。

---

## 第三步：查找开源实现并配置环境

### 3-A 搜索 GitHub

调用 `search_engine`（`/tools/web_search`），分别查询：
- `"<paper_name>" site:github.com`
- `"<paper_name>" github code`

找到官方仓库 URL（多个时选 star 最多的）。

### 3-B 创建 EXP subdoc

调用 `doc_paper_create_exp_subdoc`，参数 `paper_doc_id` = 第一步 `doc_id`。记录返回的 EXP subdoc id。

### 3-C 若开源：读 README 并配置环境

调用 `read_page_subagent` 读取 GitHub README（URL：`https://raw.githubusercontent.com/<owner>/<repo>/main/README.md`，或直接用仓库首页 URL）。从中提取：
- 硬件要求（GPU / CUDA / 内存）
- Python 版本与依赖安装命令
- 快速运行命令

**若执行端在线**（工具包 `/tools/on_executor/basic` 可用）：
1. 调用 `local_list_files` 确认目标目录（如 `~/projects/`）
2. 调用 `local_exec_command` 执行：
   ```
   git clone <repo_url>
   ```
3. 调用 `local_exec_command` 执行（严格按 README 顺序）：
   ```
   conda create -n <slug> python=<版本> -y
   conda activate <slug>
   pip install -r requirements.txt   # 或 README 指定的安装方式
   ```
4. 若 README 有模型权重下载命令，告知用户但**不自动执行**。

**若执行端不在线**：跳过 clone/conda 步骤，仅记录预期命令到 EXP。

### 3-D 写入 EXP

调用 `write_doc_content`，`doc_id` = 3-B 的 EXP subdoc id，写入：

---
## 开源情况
仓库地址：<URL 或「未开源」>

## 硬件要求
（GPU / CUDA / 内存，来自 README）

## 环境配置
conda 环境名：<name>
Python 版本：<版本>
安装路径：<clone 目录>
主要依赖：（逐行列出关键包）

## 如何运行
（最简运行命令，用自然语言描述，不用代码块）

## 模型权重
（如有，说明下载地址与方式）

## 备注
（clone 位置、实验机器、遇到的问题）
---

---

## 注意事项

- 每步完成后向用户汇报一句话进度，然后继续，不要等待用户回复。
- `doc_paper_read` 的 `max_chars` 上限 200000；全文截断时优先读 Abstract、Introduction、Method、Conclusion。
- 写入 FlowDoc 时用 `write_doc_content` 完整写入（不追加），避免格式混乱。
- 第三步的执行端操作仅在 `/tools/on_executor/basic` 已打开且执行端在线时才执行；不要提前打开该工具包。

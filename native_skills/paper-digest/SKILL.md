---
description: "论文速读助手：导入 PDF、生成结构化笔记、查找开源实现并配置实验环境"
flops_open_tool_packages: ["/tools/flowdoc", "/tools/web_search", "/tools/on_executor/basic"]
---

# Paper Digest

帮助用户高效消化一篇学术论文。整个流程分三步，每步完成后向用户汇报进度再进行下一步。

---

## 第一步：导入论文

> **核心约束**：本技能所有阅读与笔记操作必须基于 FlowDoc 中导入的 paper 节点。
> **严禁**通过 read_page_subagent / read_page_raw 直接读取网页来代替导入和阅读流程。
> 网络搜索仅用于查找 arXiv ID，找到后立即走 `doc_paper_import_from_arxiv`。

### 判断用户提供的是什么

| 用户提供 | 操作 |
|---|---|
| arXiv ID / abs URL / PDF URL | 直接进入「确定存放位置」步骤 |
| 聊天附件 PDF（有 COS URL） | 直接进入「确定存放位置」步骤 |
| **论文标题或关键词**（无 ID/URL） | 先用 `search_engine` 或 `web_search` 搜索，**仅为找 arXiv ID**；找到后继续；**不得**在此阶段阅读论文内容 |

找到 arXiv ID 或 URL 后，按下表选择导入工具：

| 来源 | 工具 | 参数 |
|---|---|---|
| arXiv ID（`2301.12345`、abs URL 等） | `doc_paper_import_from_arxiv` | `arxiv_id` |
| 聊天附件 COS URL / 任意 HTTPS PDF | `doc_paper_import_from_pdf_url` | `source_pdf_url` |

两个工具均默认 `try_bake_html=true`，会自动尝试抓取 arXiv HTML。

### 确定存放位置（导入前）

先调用 `get_doc_tree` 浏览用户的文档树，找到惯用论文文件夹（以「论文」「papers」「阅读」等命名，或历史 paper 节点所在的父目录）。能识别则将其 id 作为 `parent_id` 传入；识别不出则不传（默认根目录），**不要**为此打断用户询问。

### 导入后

1. 记录返回的 `doc_id`（paper 节点 id）与 `paper_name`。
2. 若 `bake_html` 失败或返回 `no_html_available`，再手动调用一次 `doc_paper_bake_html`。若仍失败，后续阅读用 `doc_paper_read` 读取全文纯文本。
3. 调用 `doc_paper_get_sections` 获取章节目录，在回复中告知用户论文标题与章节结构。

**注意**：聊天附件直接取 COS URL 作为 `source_pdf_url`；不要让用户手动复制 URL。

---

## 第二步：阅读全文并写 NOTE

### 阅读策略

- 先用 `doc_paper_read`（`doc_id`，不传 section 参数，`max_chars=200000`）读取全文纯文本摘录。
- 如章节过长导致截断，按 `doc_paper_get_sections` 返回的章节列表逐节补读关键节（Introduction、Method/Approach、Experiments、Conclusion）。
- 阅读时重点提取以下五个维度的信息（与笔记模板对应）：
  1. 问题定义：现有工作的空白、输入与输出的定义、当前面临的挑战
  2. 相关工作：列举主要比较方法或相关研究方向
  3. 核心贡献：本文新颖之处（方法/数据集/系统/理论）
  4. 具体方法：模型结构、关键设计决策
  5. 数据与实验：训练集/测试集、评估指标、主要实验结论
  6. 后续工作：文中指出的局限性与未来方向

### 创建 NOTE 并写入笔记

1. 调用 `doc_paper_create_note_subdoc`（`paper_doc_id` = 第一步的 `doc_id`），拿到 NOTE 的 subdoc id。
2. 调用 `write_doc_content` 将以下模板填写完整后写入 NOTE：

```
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

**写作要求**：
- 语言简练，结构紧凑，直接面向 Obsidian / Typora / Notion 使用。
- 严格避免：代码块、ASCII 流程图、Markdown 表格、任何可能触发特殊 UI 渲染的内容。
- 用连字符 `-` 或数字列表，不用 `|` 表格。
- 写完后向用户展示笔记完整内容（直接输出 Markdown，不加代码块包裹）。

---

## 第三步：查找开源实现并配置环境

### 搜索开源状态

1. 用 web_search 搜索：`"<论文标题>" site:github.com` 以及 `"<论文标题>" github code`。
2. 判断是否开源，找到主仓库 URL（若有多个，优先选 star 最多的官方实现）。
3. 调用 `doc_paper_create_exp_subdoc`（`paper_doc_id` = 第一步的 `doc_id`），拿到 EXP subdoc id。
4. 在 EXP 文档写入已知信息：开源状态、GitHub URL（或「未开源/未公开」）。

### 若开源：配置实验环境

5. 用 `read_page_subagent` 或 `read_page_raw` 读取 GitHub README（`https://github.com/<owner>/<repo>/blob/main/README.md` 或主页 raw 地址）。
   从 README 中提取：
   - 硬件要求（GPU 型号/显存、CUDA 版本）
   - Python 版本与主要依赖
   - 安装命令（pip / conda / requirements.txt / setup.py）
   - 快速运行/推理示例命令

6. 在执行端查找可用服务器（`local_list_files` 查看 `~/.ssh/config` 或询问用户），确认哪台机器满足 GPU 要求。

7. 在目标位置 clone 仓库：
   ```
   git clone <repo_url>
   cd <repo_name>
   ```

8. 创建 conda 环境并安装依赖（严格按照 README 的安装步骤，优先使用 README 里的命令）：
   ```
   conda create -n <paper_slug> python=<版本> -y
   conda activate <paper_slug>
   # 按 README 安装依赖
   pip install -r requirements.txt   # 或其他安装方式
   ```

9. 若 README 提供了模型权重下载命令，告知用户但不自动执行（可能很大）；在 EXP 里记录下载命令。

### 更新 EXP 文档

10. 用 `write_doc_content` 更新 EXP，追加以下内容（同样避免代码块、表格）：

```
## 开源情况
仓库地址：<URL 或「未开源」>

## 硬件要求
（从 README 提取的 GPU/CUDA/内存要求）

## 环境配置
conda 环境名：<name>
Python 版本：<版本>
安装路径：<clone 到的目录>

主要依赖：（逐行列出关键包）

## 如何运行
（从 README 提取的最简运行命令，改写为自然语言描述，不用代码块）

例：在激活 <env_name> 环境后，运行 python scripts/inference.py --config configs/default.yaml --input <输入路径> --output <输出路径>。

## 模型权重
（如有，说明下载地址与方式）

## 备注
（记录 clone 位置、实验机器名、遇到的问题等）
```

---

## 注意事项

- 每步完成后用一句话汇报进度，再继续。
- Step 3 若执行端不在线，跳过 clone/conda 步骤，只做线上搜索并在 EXP 里记录开源信息与预期安装命令，提示用户稍后手动执行。
- `doc_paper_read` 的 `max_chars` 上限为 200000；若全文截断，先读最关键章节（Abstract、Introduction、Method、Conclusion）再补充其他。
- 写入 FlowDoc 时优先用 `write_doc_content` 完整写入（而非追加），避免格式混乱。

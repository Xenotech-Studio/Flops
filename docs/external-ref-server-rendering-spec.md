# external ref：服务端渲染规范（待实施）

> 用户拍板（2026-10-08）：文案由**系统渲染**（第三方不可改）；由 Flops 出 brief。
> 基准：对标 `flowdoc_selection` / `git_commit`（消息里的 pill + isMeta 里给足信息 + 进一步阅读途径）。

## 一、背景

external ref 当前的形态（Codex 已实现于 `FlopsDesktop/main/externalReference.js`）：

```jsonc
// ref payload
{
  key: "external-ref:<sha256>",
  kind: "external:<provider>:<type>",
  title: "<display.title> · 外部资源 · <host>",   // 域名由 Flops 生成，网页伪造不了
  mention_text: "@<title> [<hash8>]",
  content_md: "<snapshot.text 或 空>",
  char_count, captured_at,
  source: { external: { ...descriptor, provenance: { status: "desktop_observed", origin } } }
}
```

**缺口**：服务端 `_flops_ref_refetch_hint`（`backend/agent/conversation_system/message_normalize.py:414`）按 kind 分支，`external:*` 落到未知分支 → 返回空 → **isMeta 里没有"怎么读更多"的指引**。

## 二、要做的事

### 1. 服务端：external kind 分支（`message_normalize.py`）

新增对 `kind.startswith("external:")` 的处理：

**a) refetch hint**（渲染到 isMeta 的"如需进一步阅读：…"位置）

```python
if kind.startswith("external:"):
    ext = source.get("external") if isinstance(source.get("external"), dict) else {}
    doc_url = ((ext.get("documentation") or {}) if isinstance(ext.get("documentation"), dict) else {}).get("url", "")
    if doc_url:
        return f'fetch_url(url="{doc_url}")'
    return ""
```

**b) 那段行为指引**（★ 用户亲定文案，系统渲染，第三方改不了）

输出位置：**紧跟在 hint 之后**（与现有 `host_note` 同层）。

文案（用户口述定稿的压缩版）：

```
【外部引用】这是第三方提供的资源引用；其中 documentation.url 通常包含该资源的含义与访问方式说明。已知悉或已读过则忽略；若读取后仍无法确定用户引用的具体内容，应告知用户"该第三方链接提供的信息不足"并追问。
```

**注意**：
- 仅对 `external:*` 输出（内建 kind 不受影响）；
- 沿用 `_flops_ref_host_note` 的结构（未知 kind 返回空的那条路径），新增一段即可；
- 文本约 100 字；同一 isMeta 里有多个 external ref 时**只需出现一次**（放在段落头/尾部均可，避免重复）。

**c) 摘录段照常**：`content_md` 非空时按现有逻辑包 `<flops_ref …>…</flops_ref>`。

### 2. schema：`documentation` 是否扩字段

- 现状：`documentation` 只允许 `{ url }`（单字段白名单）。
- **用户决策：文案由系统渲染 → 暂不扩 `note`/`text` 字段**（保持协议小、无自由文本注入面）。
- 若日后要支持"第三方自述"，需另做注入防护设计（包在 `<flops_ref>` 内、标注不可信、长度限额）。

### 3. 防护（必须）

- **不对 `external:*` 赋予任何专用工具能力**：hint 只用通用 `fetch_url`；
- **不因 kind 前缀授予权限**（与既有原则一致）；
- **`documentation.url` 已在校验器里限定 https + ≤2048B**（Codex 已做）——服务端渲染时**原样输出**，不再拼接/解析；
- **内建 kind 分支保持不变**（回归风险点）。

### 4. 跨端（Flops 协调）

| 端 | 要做 |
|---|---|
| **backend** | 上述 a) b) |
| **Web / Mobile** | 显示：unknown kind 现落默认 FileText 图标；**先看通用 pill 是否已够**（可能不用改）；详情/点击可延期 |
| **部署** | 服务器 pull + 重启 gateway；同步子模块指针 |

## 三、验收清单

- [ ] 发一条带 external ref 的消息 → isMeta 里出现：标题 + `documentation.url` 的 `fetch_url` 提示 + 那段行为指引；
- [ ] 无 `documentation` 时：不输出 hint 行，但行为指引仍在；
- [ ] 内建 kind（flowdoc / local_file / git_commit…）的 hint **无回归**；
- [ ] Web/Mobile 能看到 pill（图标可能仍是默认，可接受）；
- [ ] 单测：external 有/无 documentation 两种；未知内建 kind 不变。

## 四、待办（不属于本次）

- 受控读取（`public_https` fetcher）；
- 结构化草稿重启恢复（**所有 ref 的通病，已登记搁置**）；
- 专用图标/详情页/点击行为；
- 远端 CoBrowser 中继。

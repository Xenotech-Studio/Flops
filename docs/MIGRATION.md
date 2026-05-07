# Migration Notes (临时文档)

> **此文件为临时迁移说明，会在后续若干 commit 之后被删除。** 仅用于在结构调整落地的窗口期，给已经 clone 过仓库的同事一份"pull 之后该做什么"的指引。一旦所有人都同步完，本文件即可移除。

---

## 2026-05：backend 使用的 submodule 迁入 `backend/`

### 改了什么

| Submodule | 旧路径 | 新路径 |
|---|---|---|
| `user_system` | `user_system/` | `backend/user_system/` |
| `flow_upload` | `flow_upload/` | `backend/flow_upload/` |

`wechat_auto/` 保留在仓库根（独立桌面端库，不属于 backend 范畴）。其它 frontend / 客户端 submodule 不动。

`.gitmodules` 的 submodule **name** 与 **url** 都未改动，只改了 `path`。这意味着对端 `.git/config` 与 `.git/modules/<name>/` 内部存储无需迁移。

### 已 clone 的同事 pull 后必做

```bash
git pull
git submodule update --init --recursive
```

这两条就够。**不需要** `git submodule sync`（因为 name/url 都没变）；**不需要** `deinit` 或重新 clone 内部存储。

### 推荐顺手做的清理

`git pull` 不会自动删除旧路径的工作树目录（git 对已 populate 的 submodule 一律保守处理）。`user_system/` 与 `flow_upload/` 旧目录会留在仓库根，作为孤儿目录。它们不会影响运行（[server.py:5](../server.py#L5) 的 `sys.path.insert(0, "backend")` 让新位置优先解析），但留在那里有个隐患：旧目录里的 `.git` 文件指向的是 `.git/modules/<name>/`——和新位置共享同一份内部存储——**如果误在旧目录里跑 git 命令，会污染新 submodule 的内部存储**。

所以建议同步完后顺手：

```bash
rm -rf user_system flow_upload
```

### 如果 dev env 里 editable 安装过这两个包

如果之前对 `flow_upload` 或 `user_system` 跑过 `pip install -e ./flow_upload` 之类的 editable 安装，需要重新指向新路径：

```bash
pip uninstall -y flow_upload user_system
# 仅在确实需要 editable 安装时：
pip install -e ./backend/flow_upload
pip install -e ./backend/user_system
```

正常情况下这两个包不需要装进 site-packages——server.py 已经把 `backend/` 加进 `sys.path`，`from user_system import …` 与 `from flow_upload import …` 直接可用。

### 想让以后的 submodule 路径变更也只靠 `git pull`

加一次性配置：

```bash
git config --global submodule.recurse true
```

之后 `git pull` 会自动等价于 `git pull --recurse-submodules`，省掉 `submodule update --init --recursive` 这一步。

### Fresh clone 的同事

按常规流程即可，路径已经是新的：

```bash
git clone --recursive git@github.com:Xenotech-Studio/Flops.git
# 或
git clone git@github.com:Xenotech-Studio/Flops.git
cd Flops
git submodule update --init --recursive
```

---

**本文档随同次结构迁移留档，预计在所有协作者完成同步后（几个 commit 之内）删除。**

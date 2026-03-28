# DeskPet DLC 规划（草案）

## 背景与目的

当前桌宠（DeskPet）已完成基础交互壳与视觉内容分离，后续希望把桌宠样式做成可独立发布、按需下载、可运营迭代的 DLC 体系。  
本文档用于沉淀这条线的共识，后续可按阶段实施。

## 现状（As-Is）

- 桌宠渲染链路已经分层：
  - 交互外壳：`FloatBallShell`
  - 视觉实现：样式包内组件（如 `deskpet-packs/orb/FloatBallOrbVisual`）
  - 组合入口：`FloatBallOverlay`
- 已有样式注册/切换骨架并已接入多样式：
  - 样式注册表（当前：`orb`、`cat-maid`）
  - 设置页支持切换样式
  - 主进程设置项 `floatBallStyle` 已打通
- 已有本地样式包目录：`FlopsDesktop/deskpet-packs/<style-id>/`
  - 视觉组件与样式文件放在包内
  - 包内 `pack.meta.json` 已用于声明 `id / label / size(min/max/default)`
  - 主进程已从包元数据读取样式列表与尺寸范围（不在核心硬编码按 ID 配置）
- 视觉边界已明确：外壳不做样式特定裁剪；样式自行负责渲染与裁剪（如 orb 内部 clip 层）。

## 目标形态（To-Be）

把桌宠样式做成可独立发布的 DLC 包，支持：

- 按需下载与本地缓存
- 可版本化管理（升级/回滚）
- 与主应用解耦发布节奏
- 设置页可见可切换（内置 + DLC）

核心原则：

- **开发态**：样式源码可在仓库中本地开发，支持热更新
- **生产态**：样式包独立构建为 zip 发布，不随主应用打包
- **安全边界**：优先“声明式资源包”，避免远程执行任意 JS

## 期望开发体验（DX）

### 1) 开发态体验

- 样式源码就在仓库里（例如 `FlopsDesktop/deskpet-packs/orb/`）
- 启动桌面端开发模式后，可直接改样式并热更新预览
- 新增一个样式时，只需：
  1. 新建样式目录
  2. 声明 `manifest`
  3. 在注册表里挂载（或通过自动扫描）

### 2) 发布态体验

- 一条命令构建样式包：
  - 产出 `style-id-version.zip`
  - 产出 `index.json`（含版本/hash/url）
- 上传服务器/CDN 后，客户端可下载并激活
- 主应用只包含加载器与壳，不包含具体 DLC 资产内容

## DLC 包设计建议

## 包目录（建议）

```text
<style-id>/
  pack.meta.json
  [visual-entry].jsx / .css
  assets/
    *.png / *.webp / *.json(lottie) / ...
```

## 元数据字段（当前 + 后续）

当前已使用（`pack.meta.json`）：

- `id`: 样式 ID（全局唯一）
- `label`: 展示名
- `size.min` / `size.max` / `size.default`: 该样式尺寸范围

后续可扩展（与发布态对齐）：

- `name`: 展示名
- `version`: 语义化版本
- `minAppVersion` / `maxAppVersion`: 兼容范围
- `entry`: 入口配置（如 `style.json`）
- `assets`: 资源清单
- `integrity`: 包完整性（hash/signature）

## 运行时加载策略

- Dev：
  - 优先加载本地源码目录（可热更新）
- Prod：
  - 仅加载本地缓存目录中的已安装包
  - 不从源码目录读取

## 客户端缓存建议

- 缓存目录：`userData/deskpet-dlc/<style-id>/<version>/`
- 下载流程：
  1. 下载到临时目录
  2. 校验 hash/signature
  3. 原子替换安装目录
  4. 更新本地安装索引

## 实施分期

## Phase 1：本地包机制（不联网）

目标：先把“可插拔包”跑通

- [x] 定义并落地最小元数据（`pack.meta.json`）
- [x] 主进程读取包元数据并注册样式选项
- [x] 设置页展示并切换已注册样式
- [x] `orb` 迁移为包内实现（开发态）
- [x] `cat-maid` 作为第二个包接入并验证差异化尺寸范围
- [ ] 补充统一 schema（从 `pack.meta.json` 演进到发布态 `manifest`）

## Phase 2：在线分发

目标：实现按需下载

- 服务端 `index.json`（列表、版本、hash、url）
- 客户端下载器（主进程）
- 安装/删除/更新/失败回退

## Phase 3：运营化与稳定性

目标：长期维护可控

- 灰度发布/回滚
- 兼容策略与拒装策略
- 指标监控（下载成功率、加载失败率、渲染性能）

## 风险与约束

- 不建议远程下发可执行 JS 并直接执行（安全与审计风险高）
- 包版本与主应用版本必须有兼容约束
- 需要明确包体积上限与性能预算（防止低端机卡顿）

## 后续行动清单（待启动）

- [ ] 整理并冻结 `manifest` v1 草案（兼容当前 `pack.meta.json`）
- [ ] 补充包扫描规则文档（目录约定、校验与降级策略）
- [ ] 抽离样式注册为自动发现机制（减少手工挂载）
- [ ] 增加 `build:deskpet-packs` 构建脚本（产 zip + index）
- [ ] 预留服务端分发接口字段（先不接线上）

---

该文档作为规划基线，后续如进入实施阶段，再补充详细的数据结构、接口契约、错误码与回滚策略。

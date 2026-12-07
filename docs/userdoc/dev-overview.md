---
title: 开发者
group: 概览
order: 1
section: build
overview: true
---

# 开发者

开发者区面向希望把 Flops 接到自己的网页、工具或数据上的开发者，说明当前公开的接入方式与使用边界。

这里从网页接入开始，区分现在可以依赖的接口与尚未公开的方向，帮助你选择从哪里动手。

目前可以使用的主要是 **Cobrowser Web API** 与 **资源节点** 两类公开接口：

## 现在能用什么

- [初识 Cobrowser Web API](/docs/build/cobrowser-web-api)：在 Flops 桌面端内建浏览器（CoBrowser）的顶层网页中，通过 `window.flops` 接入三类宿主能力：
  - [API：跳转到本地文件](/docs/build/cobrowser-web-api/show-document)（`showDocument`）：在用户允许的范围内在 Cocoder 中打开本地文件或文件夹；
  - [API：引用内容到对话](/docs/build/cobrowser-web-api/insert-reference)（`insertReference`）：把网页对象作为引用插入当前对话草稿；
  - [API：等待网站任务](/docs/build/cobrowser-web-api/wait-for-task)（`waitForTask`）：让 Flops 等待网页前端或网站后端的异步任务完成并回报对话（含受保护会话与绑定加密 Agent 的动态完成文案 HPKE 密封）。
- [资源节点：接本机能力](/docs/build/resource-node)：将本机能力（如 [微信新消息监听](/docs/build/resource-node/wechat-listen)）以受控方式接入 Flops。

接口参数、可用性检测和失败处理以各自公开规范为准。

## 从这里开始

如果是网页接入，先阅读 [初识 Cobrowser Web API](/docs/build/cobrowser-web-api)，在 Flops 桌面端的内建浏览器中打开你的网页，按规范检查对应接口与能力标记是否可用；如需接入异步等待，直接查阅 [API：等待网站任务](/docs/build/cobrowser-web-api/wait-for-task) 中的前端模式与后端模式最小示例。

## 边界与前提

Cobrowser Web API 仅提供给 Flops 桌面端内建浏览器中的顶层普通 HTML 页面，并通过 HTTP 或 HTTPS 打开；普通外部浏览器和子框架不支持这条路径，PDF 等特殊文档中接口也可能不可用。

所有请求都需要用户授权：`showDocument` 与 `insertReference` 未获得站点授权时会向用户请求确认，且仍受工作区与路径检查约束；`waitForTask` 每次调用都必须由用户逐次确认，不受常驻授权覆盖。具体限制与返回结果请以各 API 规范为准。

## 还会有什么

数据与小应用（如 FlowBase 一类）以及独立发布的官方 npm / PyPI SDK 包，目前尚未公开，没有可据此依赖的契约，也没有发布时间表。

## 想自己搭建 agent

如果你想用 flops-agent 框架搭建自己的 agent，请前往[框架站](https://flops-agent.xenotech.studio)与[公开仓库](https://github.com/Xenotech-Studio/flops-agent)。这里介绍 Flops 产品的接入方式，框架文档仍在框架站维护。

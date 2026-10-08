---
title: 许可证与贡献
group: 参考
order: 9
---
# 许可证与贡献

## 许可证现状（如实说明）

| 对象 | 状态 |
| --- | --- |
| **框架 flops-agent** | **MIT**（框架仓库的 `LICENSE`，版权归 Xenotech Studio，2026） |
| **主仓（Flops 产品）** | **尚未放置 LICENSE** |

::: danger 许可证边界
flops-agent 的 MIT 许可证只说明框架的许可状态，不能据此把 Flops 产品主仓也标为 MIT。产品主仓尚未声明许可证。
:::

## 产品贡献

反馈问题时，请说明使用的产品组件、部署版本、复现步骤和实际结果。例如，执行端无法上线时，应说明服务端与桌面端的版本及连接情况。

涉及产品代码的贡献，按对应产品仓库的贡献说明处理。主仓与各端子模块是独立仓库，提交前检查也需在对应仓库配置。

### 主仓的提交前检查

以下命令在 **Flops 产品主仓**执行：

```bash
npm install
git config core.hooksPath scripts/git-hooks
```

提交标题遵循 Conventional Commits，具体要求以主仓钩子与 CI 的提示为准。主仓的本地钩子设置不会自动传播到子模块。

外部 PR 政策、CLA / DCO 要求和公开联系渠道尚未明确。

## 框架贡献入口

Flops 由独立框架 flops-agent 驱动；框架贡献请到 [flops-agent 文档](https://flops-agent.xenotech.studio) 查看对应说明。 框架站刚上线，仓库仍是私有。

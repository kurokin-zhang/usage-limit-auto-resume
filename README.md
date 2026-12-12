# usage-limit-auto-resume

跨平台（macOS / Windows）、双软件通用（Antigravity / Codex）的 CLI Agent 额度耗尽自动续跑 Skill。

- **默认关闭**：日常普通任务不自动启用，仅在用户主动要求开启时触发（或传 `--on` / `--enable`）。
- **核心机制**：复刻 Orca `usageLimitContinue`，捕获 `429 / usage limit / quota` 报错并解析重置时间（默认 5 小时窗口兜底），每 10 秒对比系统墙上时钟，到点自动续跑（最多连续 5 次防死循环）。
- **可视反馈**：支持 macOS / Windows 系统通知与弹窗确认（`--ask-confirm`）、命令行状态查看（`--status`）以及本地浏览器时钟面板（`--ui`）。

## 安装方法

将本仓库克隆或复制到对应工具的 `skills` 目录：

- **macOS Antigravity**：`~/.gemini/config/skills/usage-limit-auto-resume`
- **macOS Codex**：`~/.codex/skills/usage-limit-auto-resume`
- **Windows Antigravity**：`%USERPROFILE%\.gemini\config\skills\usage-limit-auto-resume`
- **Windows Codex**：`%USERPROFILE%\.codex\skills\usage-limit-auto-resume`

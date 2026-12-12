---
name: usage-limit-auto-resume
description: >-
  【默认关闭 · 仅在用户主动要求开启时触发】跨平台（macOS / Windows）通用 Skill，兼容 Antigravity 与 Codex。当且仅当用户明确要求开启“额度用完自动继续”、“开启 5 小时重置续跑”、“用 auto-resume 跑”或显式调用本 Skill 时才使用；日常普通任务严禁自动启用。
---

# Usage Limit Auto-Resume（默认关闭 · 按需开启）

> **重要规则：本 Skill 默认处于关闭状态。**
> - 不要在普通任务中自动启用或包装命令。
> - 仅当用户**主动明确要求开启**（例如：“开启额度自动续跑”、“帮我打开 5 小时重置继续”、“用 `usage-limit-auto-resume` 跑这个任务”）时，才按下方指令启用。

本 Skill 复刻了 Orca 的 `usageLimitContinue` 守护机制，**同时兼容 Antigravity 与 Codex**，**同时支持 macOS 与 Windows**。

## 脚本位置（相对本 Skill 目录）

`scripts/auto_resume.py`

> 执行提示：macOS 下通常使用 `python3`，Windows 下通常使用 `python`。请将下方 `<SCRIPT>` 替换为本 Skill 目录下的 `scripts/auto_resume.py` 绝对路径。

## 开关控制

- **查看当前开关与任务状态**：
  ```bash
  python3 "<SCRIPT>" --status
  ```
- **主动开启全局开关**（开启后才允许执行自动续跑）：
  ```bash
  python3 "<SCRIPT>" --on
  ```
- **关闭全局开关**（恢复默认关闭）：
  ```bash
  python3 "<SCRIPT>" --off
  ```
- **仅本次任务临时开启**（不改动全局开关）：在命令中加上 `--enable`。

## 主动开启后的使用方式

### 1. 包装运行长任务（需已 `--on` 或本次加 `--enable`）

- **Codex CLI**（macOS / Windows 通用）：
  ```bash
  python3 "<SCRIPT>" --enable --name "<任务名>" --ask-confirm \
    --cmd "codex exec '<任务指令>'" \
    --resume-cmd "codex exec resume --last '额度已重置，请继续完成刚才中断的任务'"
  ```

- **Claude Code**（macOS / Windows 通用）：
  ```bash
  python3 "<SCRIPT>" --enable --name "<任务名>" --ask-confirm \
    --cmd "claude -p '<任务指令>'" \
    --resume-cmd "claude --continue -p '额度已重置，请继续完成刚才中断的任务'"
  ```

- **通用命令行 / 自定义脚本**：
  ```bash
  python3 "<SCRIPT>" --enable --name "<任务名>" --ask-confirm \
    --cmd "<首次执行命令>" \
    --resume-cmd "<续跑命令（不传则默认复用 --cmd）>"
  ```

### 2. 可视化时钟面板、恢复与取消

- **打开本地可视化时钟面板**（浏览器实时查看开关状态、倒计时，支持一键开启/关闭及取消续跑）：
  ```bash
  python3 "<SCRIPT>" --ui
  ```
- **断点恢复**（电脑重启或脚本关闭后继续等待/续跑）：
  ```bash
  python3 "<SCRIPT>" --enable --name "<任务名>" --recover
  ```
- **取消等待中的自动续跑**：
  ```bash
  python3 "<SCRIPT>" --name "<任务名>" --cancel
  ```
- **6 秒快速演示验证**：
  ```bash
  python3 "<SCRIPT>" --demo
  ```

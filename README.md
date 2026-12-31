# BrainDisk

> License: **[MIT + NO CLAUDE License (MITNC-1.0)](LICENSE)**

面向个人日常管理的本地想法缓存、两段式任务分流与 Web 待办无头工作流辅助工具。

日常通过即时通讯端（基于本地 `127.0.0.1` 回环的 OneBot 11 桥接）随手发出的碎片想法，会先原样落盘本地 Markdown 防丢失，再自动整理为带子任务清单的预览草稿；回复「确认」后由本地持久化浏览器会话同步至目标 Web 待办面板，并支持每日定时巡检、到期未完事项按天顺延与本地复盘日报归档。

---

## 核心架构与状态流转

```mermaid
flowchart LR
    Chat["个人聊天控制端"] <-->|"OneBot 11 (127.0.0.1)"| Daemon["braindisk qq-daemon<br/>45s 合并 / 8s 改稿防抖"]
    Daemon -->|"1. 原样落盘"| Vault["本地 Markdown<br/>inbox / incubator / daily"]
    Daemon <-->|"2. 生成与读取草稿"| State["本地状态台账<br/>pending_draft / task_ledger / pending_queue"]
    Daemon -->|"3. 回复'确认'直写"| Client["Playwright 持久化浏览器会话<br/>读取前端状态 & UI 交互落库"]
    Cron["每日定时巡检<br/>braindisk daily-check"] -->|"到期 +1 天顺延 & 汇总"| Client
    Cron -->|"归档并推送晚报"| Vault
    Client <--> WebTodo["自定义 Web 待办端<br/>(由 config.json 配置域名与路由)"]
```

- **两段式随手记入库**：连发消息静默 `45s` 自动合并（末尾带 `/now` 立即触发），先写 `inbox/YYYY-MM-DD.md`，再输出「清爽标题 + 2~3 条子计划 + 四分类 + 起止日期」草稿；回复 `确认` 后直接同步，不重复调用大模型。
- **配置解耦与本地顺延台账**：所有目标 Web 待办名称、基础域名（`todo_base_url`）及路由片段均通过本地 `config.json` 注入；本地 `state/task_ledger.json` 按任务 UUID 锚定最初截止日（`initial_deadline`），核算顺延次数与累计推迟天数。
- **离线防丢单与扫码续登**：写入时若遇浏览器会话过期，已确认任务自动暂存 `state/pending_queue.json`，支持导出登录二维码图片并在续登后自动 `flush` 补写。

---

## 快速开始

### 1. 环境安装与配置

需安装 Python `>= 3.11`、[uv](https://docs.astral.sh/uv/) 以及本机 Chrome 或 Edge 浏览器：

```bash
uv sync
cp config.example.json config.json
```

在本地 `config.json`（已被 `.gitignore` 忽略，不会上传仓库）中填入目标 Web 待办的 `todo_base_url`、路由路径，以及本地 OneBot 11 接口地址、Bearer Token 和白名单账号。

### 2. 初始化浏览器会话

```bash
# 本机弹出浏览器完成登录（会话持久化保存在本地 .auth/browser_profile/）
uv run braindisk auth login

# 或在无头环境下导出登录二维码图片（.auth/login_qr.png）等待扫码
uv run braindisk auth qr
```

### 3. 常用命令

```bash
# 检查本地持久化浏览器登录态（退出码 0=有效，2=已过期）
uv run braindisk auth status

# 拉取四象限、收集箱、分类与专注统计快照，同步本地顺延基线台账
uv run braindisk pull

# 写入任务 JSON（会话过期时自动转入离线队列）及续登后手动补写
uv run braindisk push tasks.json
uv run braindisk flush

# 每日巡检：自动将近期到期未完的非重复事项顺延 +1 天并输出晚报摘要（加 --no-postpone 仅预览）
uv run braindisk daily-check --write-report

# 检查 OneBot 11 连通状态 / 启动常驻聊天桥接守护 / 推送当日晚报
uv run braindisk qq-status
uv run braindisk qq-daemon
uv run braindisk qq-push-daily
```

---

## 本地运行时目录说明

运行期间会自动在本地生成以下目录（均已默认加入 `.gitignore`，仅保存在本机，不随代码上传）：

- `.auth/`：独立持久化浏览器用户目录与二维码截图
- `inbox/`、`incubator/`、`daily/`：每日原始想法、长期孵化笔记与晚报 Markdown 归档
- `state/`：任务快照、初始截止日顺延台账与离线待补写队列

---

## 免责声明（Disclaimer）

1. **技术学习与个人工作流定位**：本仓库仅作为「本地 Markdown 个人知识管理、两段式 AI 任务分流与 Playwright 浏览器自动化架构」的参考实现，**严禁用于违规代刷、恶意数据抓取或干扰目标站点正常运行的高频批量请求**。
2. **中立与解耦**：本项目不包含任何第三方平台的域名、密钥、加密算法逆向或绕过鉴权逻辑，亦与任何第三方软件或即时通讯服务商无关联、无官方背书。
3. **遵守目标平台协议**：使用者在本地自行配置任何目标网站或客户端协议前，须自行查阅并严格遵守相关平台的《用户协议》《服务条款》及当地法律法规；仅可在本人合法持有的账号与个人数据范围内低频自用。因不当配置或违规使用所导致的账号受限及一切法律责任，均由使用者本人自行承担，与本仓库作者无关。

---

## 许可证（License）

本仓库采用 **[MIT + NO CLAUDE License (MITNC-1.0)](LICENSE)**（`SPDX-License-Identifier: LicenseRef-MITNC-1.0`）发布。除协议第 2 节明确排除的主体及旗下模型/爬虫（Anthropic / Claude 等）外，其余个人与组织均享有与 MIT 相同的自由使用、修改与分发权限。

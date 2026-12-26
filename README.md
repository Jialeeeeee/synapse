# Synapse

**模型无关的 AGY × Codex 共享大脑与职能 Swarm 控制台（纯 Python 3.11+ 标准库，零外部依赖）。**

> **核心定位**：原生打通 **AGY CLI × Codex CLI**（无 Claude 运行时依赖，对国内开发环境友好），用**事件溯源状态图 + 双端原生 Hook 游标增量推送 + 解耦职能 Swarm**，彻底解决多 CLI 混用时的“脑裂”、Markdown 轮询膨胀与单会话盲区。

## 当前状态

- **`v0.2` 基线（当前 `main` 分支）**：已实现 SQLite WAL + 中英双语 FTS5 共享大脑、AGY/Codex 零轮询 Hook 同步、`Role ≠ ModelSlot ≠ Playbook` 解耦（10 个纯职能角色 + 3 套剧本 + 任意模型热插拔 + 一键全同厂运行）、配额耗尽自动热切、MCP 服务，以及 `Mission Control` SSE 实时看板（12/12 单测通过）。
- **`v0.3` 工程规格（已由 AGY × Codex `gpt-6.3-astra` 实测对谈收敛）**：见 [`docs/V03_SPEC.md`](docs/V03_SPEC.md) 与 [`docs/CODEX_AGY_DIALOGUE.md`](docs/CODEX_AGY_DIALOGUE.md)。面向 GitHub 协作者的接入说明见 [`CLAUDE.md`](CLAUDE.md)。

## 为什么不是“继续写 `HANDOFF.md`”或直接上重型多开 IDE？

| 方案 | 本质痛点 |
| :--- | :--- |
| **Workspace `.md` 留档** | 被动 `Pull`（靠 AI 自己记得查、人肉喊另一端“更新记忆”）；只增不减造成 Context Rot；无并发游标 |
| **重型多开 Worktree IDE** | 并行 N 个终端各自摸排仓库，缺乏跨引擎语义状态同步与收口门禁 |
| **Synapse** | **Push 增量游标**（闲置 0 Token，变动只推 Δ）+ **`supersedes` 状态覆写** + **职能解耦与盲审对抗** |

## 快速开始

> 需要 Python 3.11+；本机安装 `agy` 和/或 `codex` CLI 可跑真实任务，无 CLI 也可通过 `python -m unittest` 和看板 `模拟演练` 体验完整流程。

```bash
# 1. 运行基线测试
python -m unittest discover -s tests -v

# 2. 挂载到任意项目（自动合并 .agents/ 与 .codex/ 的 Hook + MCP）
python synapse.py init <your-project-dir>

# 3. 查看状态与本地 CLI 探测结果
python synapse.py status --workdir <your-project-dir>

# 4. 切换剧本与模型绑定（写入 .synapse/roster.json）
python synapse.py bind --playbook full-stack --set backend=codex:gpt-6.3-astra:high
python synapse.py bind --playbook research-creative --all-engine codex

# 5. 运行多角色 Swarm 任务
python synapse.py run "实现滑动窗口限流器并附单测" --playbook code-delivery --max-rounds 2

# 6. 启动 Mission Control 实时看板（http://127.0.0.1:18890）
python synapse.py radar --port 18890
```

## 目录结构

```text
synapse.py                 # CLI 入口（init/commit/challenge/resolve/delta/recall/status/bind/run/hook/mcp/radar）
synapse_core/
  cortex.py                # SQLite WAL + FTS5 共享状态图、游标水位、role_stream
  hooks.py                 # AGY / Codex 原生生命周期 Hook 拦截器（零轮询同步）
  engines.py               # AGY / Codex 流式 CLI 驱动器与配额耗尽检测
  roster.py                # Role != ModelSlot != Playbook 注册表与持久化
  swarm.py                 # 解耦阶段编排、按需 Worktree 与热切路由
  mcp_server.py            # JSON-RPC 2.0 Stdio MCP 服务
  installer.py             # 项目级 Hook / MCP 初始化器
  radar.py                 # Synapse Mission Control SSE 实时前端
tests/test_synapse.py      # 12 项单元与集成测试
docs/V03_SPEC.md           # v0.3 收敛工程规格（M1–M4 PR 门禁）
docs/CODEX_AGY_DIALOGUE.md # AGY x Codex 6.3 Astra 双轮 CLI 对谈纪要
CLAUDE.md                  # 协作者 Claude 接手规范
```

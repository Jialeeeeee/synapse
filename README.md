# Synapse

**模型无关的 AGY × Codex 共享大脑与职能 Swarm 控制台（Local Headless Control Plane + 现代独立 React/Vite 前端包；Python 运行时零外部依赖）。**

> **核心定位**：原生打通 **AGY CLI × Codex CLI**（无 Claude 运行时依赖，对国内开发环境友好），用**事件溯源状态图 + 双端原生 Hook 游标增量推送 + 解耦职能 Swarm + 独立现代 GUI**，解决多 CLI 混用时的“脑裂”、Markdown 轮询膨胀与单会话盲区。

## 当前状态（v0.3）

**M1 → M4 已全部落地并通过 37/37 单元与不变量测试，同时完成真实浏览器端到端核验。**

- **M1 账本与 Hook 正确性**：SQLite WAL `PRAGMA user_version = 3`、`PRAGMA foreign_keys = ON`、内容寻址产物库（`.synapse/artifacts/<aa>/<sha256>`）、统一 `obligations` 状态机（`open / resolved / waived`）、三模式可见性隔离（`interactive` / `swarm_builder` / `blind_reviewer`）、非破坏性 `prepare_delta` / 单调 `ack_delta`、规范化 Git worktree 根解析、保护畸形 JSON 的原子安装器。
- **M2 安全执行底座**：跨平台 `ProcessSupervisor`（Windows Job Object `KILL_ON_JOB_CLOSE` / POSIX 进程组）与 `CancellationToken`、`CandidateWorkspace` 隔离快照（验证通过后再集成，保留删除/重命名/未跟踪与脏主工作区）、`shell=False` 白名单 `VERIFICATION_PROFILES`。
- **M3 Swarm 协作智能**：显式任务状态机（`queued → planning → building → verifying → reviewing → integrating → converged`，失败闭环）、Clean-Room 并行盲审、Progress-Aware Cognitive Pivot、`single | partitioned | arena` 三种执行策略、耗时与质量指标。
- **M4 无头控制面与独立前端包**：回环 `127.0.0.1` HTTP + `Last-Event-ID` 可重放 SSE 服务（`SynapseControlService`），按进程生成 Bearer bootstrap token（注入 `window.__SYNAPSE_BOOTSTRAP__`）；独立 **React 19 + TypeScript + Vite + `lucide-react`** 前端包位于 `web/`，构建产物打包在 `synapse_core/ui_dist/`。

工程规格与设计纪要见 [`docs/V03_SPEC.md`](docs/V03_SPEC.md) 与 [`docs/CODEX_AGY_DIALOGUE.md`](docs/CODEX_AGY_DIALOGUE.md)。

## 为什么不是“继续写 `HANDOFF.md`”或直接上重型多开 IDE？

| 方案 | 本质痛点 |
| :--- | :--- |
| **Workspace `.md` 留档** | 被动 `Pull`（靠 AI 自己记得查、人肉喊另一端“更新记忆”）；只增不减造成 Context Rot；无并发游标 |
| **重型多开 Worktree IDE** | 并行 N 个终端各自摸排仓库，缺乏跨引擎语义状态同步与收口门禁 |
| **Synapse v0.3** | **Push 增量游标**（闲置 0 Token，变动只推 Δ）+ **`supersedes` 状态覆写** + **隔离候选快照** + **独立盲审与门禁** |

## 快速开始

> 需要 **Python 3.11+**（运行核心与控制面零外部 Python 依赖）；本机安装 `agy` 和/或 `codex` CLI 可执行真实多角色任务，无 CLI 也可通过 `python -m unittest` 和 GUI 里的 **`模拟演练 (0 Token)`** 体验完整流程。

```bash
# 1. 可编辑安装命令行包（零外部运行时依赖）
python -m pip install --no-deps -e .

# 2. 启动 Mission Control 现代独立前端并自动打开浏览器（默认 http://127.0.0.1:18890）
synapse ui --open
# 或直接通过脚本运行：
python synapse.py ui --port 18890 --open

# 3. 挂载到任意项目（自动合并 .agents/ 与 .codex/ 的 Hook + MCP）
synapse init <your-project-dir>

# 4. 查看状态与本地 CLI 探测结果
synapse status --workdir <your-project-dir>

# 5. 切换剧本与模型绑定（写入 .synapse/roster.json）
synapse bind --playbook full-stack --set backend=codex:gpt-6.3-astra:high
synapse bind --playbook research-creative --all-engine codex

# 6. 运行多角色 Swarm 任务（支持 single / partitioned / arena）
synapse run "实现滑动窗口限流器并附单测" --playbook code-delivery --strategy arena --max-rounds 2

# 7. 运行全部自动化测试（37 项单元、不变量与进程树取消测试）
python -m unittest discover -s tests -v
```

### 前端开发与重新打包（`web/`）

```bash
cd web
npm install
npm run typecheck
npm run build   # 构建产物输出至 ../synapse_core/ui_dist/
```

## 目录结构

```text
pyproject.toml                  # 包定义（synapse-swarm v0.3.0，console script: synapse）
.github/workflows/ci.yml        # 跨平台 Python 测试矩阵 + web 构建 CI
synapse.py                      # CLI 入口（init/commit/challenge/resolve/delta/recall/status/bind/run/hook/mcp/ui/radar）
synapse_core/
  cortex.py                     # SQLite WAL v3 + FTS5 状态图、内容寻址产物、obligations、3 模式可见性
  hooks.py                      # AGY / Codex 原生生命周期 Hook 拦截器（规范根解析与摘要去重）
  installer.py                  # 项目级 Hook / MCP 原子合并安装器（保留畸形 JSON 现场）
  supervisor.py                 # 跨平台进程树监督器（Job Object / POSIX 进程组）与取消令牌
  workspace.py                  # CandidateWorkspace 隔离快照与 shell=False 验证白名单
  engines.py                    # AGY / Codex 受监督 CLI 驱动器与配额耗尽检测
  roster.py                     # Role != ModelSlot != Playbook 注册表与持久化
  swarm.py                      # 任务状态机、Clean-Room 盲审、认知切换、single/partitioned/arena
  control.py                    # SynapseControlService 统一无头控制面
  api.py                        # 回环 127.0.0.1 HTTP + Last-Event-ID SSE 服务与 Token 注入
  mcp_server.py                 # JSON-RPC 2.0 Stdio MCP 服务
  radar.py                      # 兼容旧版 `synapse radar` 入口（委托统一控制面）
  ui_dist/                      # 预构建的独立前端静态产物（随 Python 包分发）
web/                            # 独立 React 19 + TypeScript + Vite + lucide-react 前端包
  src/components/               # TopCommandBar / RoleCard / RoleIcon / InspectorDrawer /
                                # ObligationGatePanel / HumanSteerBar / CortexGraphPanel
tests/
  test_synapse.py               # 12 项基线单元与集成测试
  test_v03_invariants.py        # 25 项 v0.3 不变量、HTTP/SSE 边界与进程树取消测试
docs/V03_SPEC.md                # v0.3 收敛工程规格（M1–M4）
docs/CODEX_AGY_DIALOGUE.md      # AGY x Codex 6.3 Astra 双轮 CLI 对谈纪要
```

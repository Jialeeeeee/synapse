import { Play, Square, Zap } from "lucide-react";
import type { RosterCatalog, Strategy } from "../types/synapse";
import { RoleIcon } from "./RoleIcon";

interface TopCommandBarProps {
  connected: boolean;
  headSeq: number;
  activeCount: number;
  blockerCount: number;
  activeStrategy: Strategy;
  roster: RosterCatalog;
  customRoles: string[] | null;
  goal: string;
  isRunning: boolean;
  toast: { text: string; err?: boolean } | null;
  onGoalChange: (v: string) => void;
  onStrategyChange: (s: Strategy) => void;
  onSelectPlaybook: (pb: string) => void;
  onSelectEnginePreset: (eng: "auto" | "agy" | "codex") => void;
  onToggleRoleChip: (role: string) => void;
  onStartDemo: () => void;
  onStartLive: () => void;
  onCancel: () => void;
}

const STRATEGIES: Array<{ key: Strategy; label: string }> = [
  { key: "single", label: "Single 单线" },
  { key: "partitioned", label: "Partitioned 并行" },
  { key: "arena", label: "Arena 双池赛马" },
];

export function TopCommandBar(props: TopCommandBarProps) {
  const {
    connected,
    headSeq,
    activeCount,
    blockerCount,
    activeStrategy,
    roster,
    customRoles,
    goal,
    isRunning,
    toast,
  } = props;

  const saved = roster.saved || { active_playbook: "code-delivery", all_engine: null, bindings: {} };
  const pbKey = saved.active_playbook || "code-delivery";
  const pbRoles = roster.playbooks[pbKey]?.roles ?? [];
  const activeRoles = customRoles ?? pbRoles;

  return (
    <>
      <header className="topbar">
        <div className="topbar-row">
          <div className="brand">
            <span className={`conn-dot ${connected ? "" : "off"}`} />
            <span>Synapse Mission Control</span>
            <div className="stat-strip">
              <span className="pill">
                HEAD <b>{headSeq}</b>
              </span>
              <span className="pill">
                真相 <b>{activeCount}</b>
              </span>
              <span className={`pill ${blockerCount > 0 ? "bad" : "ok"}`}>
                阻断 <b>{blockerCount}</b>
              </span>
              <span className="pill">
                策略 <b>{activeStrategy}</b>
              </span>
            </div>
          </div>

          <div className="toolbar">
            <div className="seg" aria-label="Playbooks">
              {Object.entries(roster.playbooks).map(([key, meta]) => (
                <button
                  key={key}
                  className={key === pbKey && !customRoles ? "active" : ""}
                  onClick={() => props.onSelectPlaybook(key)}
                  title={meta.description}
                >
                  {meta.label}
                </button>
              ))}
            </div>

            <div className="seg" aria-label="Strategies">
              {STRATEGIES.map((s) => (
                <button
                  key={s.key}
                  className={activeStrategy === s.key ? `active ${s.key === "arena" ? "arena" : ""}` : ""}
                  onClick={() => props.onStrategyChange(s.key)}
                >
                  {s.label}
                </button>
              ))}
            </div>

            <div className="seg" aria-label="Engine presets">
              {(["auto", "agy", "codex"] as const).map((eng) => {
                const isAct = (eng === "auto" && !saved.all_engine) || saved.all_engine === eng;
                return (
                  <button
                    key={eng}
                    className={isAct ? `active ${eng}` : ""}
                    onClick={() => props.onSelectEnginePreset(eng)}
                  >
                    {eng === "auto" ? "自由混编" : eng === "agy" ? "全 AGY" : "全 Codex"}
                  </button>
                );
              })}
            </div>
          </div>
        </div>

        <div className="chips-row">
          <span className="chip-label">自由编队：</span>
          {Object.values(roster.roles).map((meta) => {
            const on = activeRoles.includes(meta.name);
            return (
              <button
                key={meta.name}
                className={`role-chip ${on ? "on" : ""}`}
                style={{ ["--rc" as string]: meta.color }}
                onClick={() => props.onToggleRoleChip(meta.name)}
                title={meta.charter}
              >
                <RoleIcon name={meta.icon} size={12} />
                {meta.label}
              </button>
            );
          })}
        </div>
      </header>

      <div className="launch-bar" style={{ margin: "16px 20px 0", maxWidth: 1400, alignSelf: "center", width: "calc(100% - 40px)" }}>
        <input
          value={goal}
          onChange={(e) => props.onGoalChange(e.target.value)}
          placeholder="输入任务目标（例如：设计并实现滑动窗口限流器，附单测与净室盲审）"
        />
        <button className="btn demo" onClick={props.onStartDemo}>
          <Play size={13} />
          模拟演练 (0 Token)
        </button>
        <button className="btn primary" onClick={props.onStartLive}>
          <Zap size={13} />
          启动真实 Swarm
        </button>
        {isRunning && (
          <button className="btn danger" onClick={props.onCancel}>
            <Square size={12} />
            急停 Cancel
          </button>
        )}
        {toast && <span className={`toast ${toast.err ? "err" : ""}`}>{toast.text}</span>}
      </div>
    </>
  );
}

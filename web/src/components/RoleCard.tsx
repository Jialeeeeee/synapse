import React from "react";
import type { CursorItem, ModelPreset, RoleMeta, StreamEvent } from "../types/synapse";
import { RoleIcon } from "./RoleIcon";

const STATUS_LABELS: Record<string, string> = {
  idle: "待命",
  thinking: "思考中…",
  acting: "执行中…",
  done: "已完成",
  error: "异常",
};

const KIND_PREFIX: Record<string, string> = {
  thinking: "💭",
  tool: "⚙",
  file_change: "📄",
  output: "✍",
  verdict: "🛡",
  failover: "⚡",
  pivot: "🔄",
  done: "✓",
  error: "✕",
  start: "▶",
  session: "🔗",
};

interface RoleCardProps {
  meta: RoleMeta;
  events: StreamEvent[];
  cursor?: CursorItem;
  headSeq: number;
  effectiveSpec: string;
  presets: ModelPreset[];
  missionActive: boolean;
  onBindingChange: (role: string, spec: string) => void;
  onInspect: (role: string) => void;
}

export function RoleCard({
  meta,
  events,
  cursor,
  headSeq,
  effectiveSpec,
  presets,
  missionActive,
  onBindingChange,
  onInspect,
}: RoleCardProps) {
  const recent = events.slice(-10);
  const latest = recent[recent.length - 1];
  const rawStatus = latest?.status ?? "idle";
  const status =
    !missionActive && (rawStatus === "thinking" || rawStatus === "acting") ? "done" : rawStatus;
  const seqVal = cursor?.last_seq ?? 0;
  const pct = headSeq > 0 ? Math.min(100, Math.round((seqVal / headSeq) * 100)) : 0;

  return (
    <article
      className={`role-card ${status}`}
      style={{ ["--rc" as string]: meta.color }}
      onClick={() => onInspect(meta.name)}
      role="button"
      tabIndex={0}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          onInspect(meta.name);
        }
      }}
    >
      <div className="rc-head">
        <div className="rc-icon">
          <RoleIcon name={meta.icon} size={19} />
        </div>
        <div className="rc-meta">
          <div className="rc-name">{meta.label}</div>
          <div className="rc-sub">
            {meta.name} · {meta.phase} · {meta.writable ? "rw" : "ro"}
          </div>
        </div>
        <span className={`badge ${status}`}>{STATUS_LABELS[status] ?? status}</span>
      </div>

      <div className="slot-row" onClick={(e) => e.stopPropagation()}>
        <span>Model:</span>
        {meta.default_slot.engine === "shell" ? (
          <span className="tag shell">确定性 Shell · 0 Token</span>
        ) : (
          <select
            value={presets.some((p) => p.spec === effectiveSpec) ? effectiveSpec : "auto"}
            onChange={(e) => onBindingChange(meta.name, e.target.value)}
          >
            <option value="auto">默认 / 跟随全局</option>
            {presets.map((p) => (
              <option key={p.spec} value={p.spec}>
                {p.label}
              </option>
            ))}
          </select>
        )}
      </div>

      <div className="stream-box">
        {recent.length ? (
          recent.map((ev) => (
            <div key={ev.id} className={`s-line ${ev.kind}`}>
              {KIND_PREFIX[ev.kind] ?? "•"} {ev.text}
            </div>
          ))
        ) : (
          <div className="s-empty">等待唤醒…（点击卡片可查看完整思考流与 Diff）</div>
        )}
      </div>

      <div className="bar-wrap">
        <div style={{ display: "flex", justifyContent: "space-between" }}>
          <span>游标水位</span>
          <span>
            {seqVal}/{headSeq}
          </span>
        </div>
        <div className="bar-bg">
          <div className="bar-fg" style={{ width: `${pct}%` }} />
        </div>
      </div>
    </article>
  );
}

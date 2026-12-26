import { useCallback, useEffect, useMemo, useState } from "react";
import {
  cancelMission,
  fetchState,
  overrideMission,
  startDemo,
  startMission,
  steerMission,
  subscribeEvents,
  updateBindings,
} from "./api/client";
import { CortexGraphPanel } from "./components/CortexGraphPanel";
import { HumanSteerBar } from "./components/HumanSteerBar";
import { InspectorDrawer, type DrawerTab } from "./components/InspectorDrawer";
import { ObligationGatePanel } from "./components/ObligationGatePanel";
import { RoleCard } from "./components/RoleCard";
import { TopCommandBar } from "./components/TopCommandBar";
import type { CursorItem, RosterCatalog, Strategy, StreamEvent, SynapseSnapshot } from "./types/synapse";

const ACTIVE_STATES = new Set([
  "queued",
  "running",
  "planning",
  "building",
  "verifying",
  "reviewing",
  "integrating",
  "cancelling",
]);

function effectiveSpec(roleName: string, roster: RosterCatalog): string {
  const saved = roster.saved || { bindings: {}, all_engine: null };
  const meta = roster.roles[roleName];
  if (!meta) return "auto";
  if (meta.default_slot.engine === "shell") return "shell";
  if (saved.bindings?.[roleName]) return saved.bindings[roleName];
  if (saved.all_engine) return `${saved.all_engine}:default:${meta.default_slot.effort}`;
  return meta.default_slot.spec;
}

export function App() {
  const [snap, setSnap] = useState<SynapseSnapshot | null>(null);
  const [connected, setConnected] = useState(false);
  const [goal, setGoal] = useState("设计并实现轻量的 AI 协作模块，完成单测与净室盲审");
  const [strategy, setStrategy] = useState<Strategy>("single");
  const [customRoles, setCustomRoles] = useState<string[] | null>(null);
  const [showHistory, setShowHistory] = useState(false);
  const [toast, setToast] = useState<{ text: string; err?: boolean } | null>(null);

  const [drawerOpen, setDrawerOpen] = useState(false);
  const [drawerTab, setDrawerTab] = useState<DrawerTab>("stream");
  const [inspectRole, setInspectRole] = useState<string | null>(null);
  const [artifactRef, setArtifactRef] = useState<string | null>(null);

  const flash = useCallback((text: string, err = false) => {
    setToast({ text, err });
    window.setTimeout(() => {
      setToast((cur) => (cur?.text === text ? null : cur));
    }, 3200);
  }, []);

  useEffect(() => {
    void fetchState()
      .then(setSnap)
      .catch((e: Error) => flash(`初始化加载失败: ${e.message}`, true));
    return subscribeEvents({
      onSnapshot: setSnap,
      onStatus: setConnected,
    });
  }, [flash]);

  const roster = snap?.roster;
  const saved = roster?.saved;
  const pbKey = saved?.active_playbook ?? "code-delivery";
  const pbRoles = roster?.playbooks?.[pbKey]?.roles ?? [];
  const activeRoles = customRoles ?? pbRoles;
  const latestMission = snap?.missions?.[0];
  const isRunning = Boolean(latestMission && ACTIVE_STATES.has(latestMission.state));

  const streamByRole = useMemo(() => {
    const map: Record<string, StreamEvent[]> = {};
    for (const ev of snap?.stream ?? []) {
      const k = ev.role === "critic" ? "red_team" : ev.role;
      (map[k] ??= []).push(ev);
    }
    return map;
  }, [snap?.stream]);

  const cursorByRole = useMemo(() => {
    const map: Record<string, CursorItem> = {};
    for (const c of snap?.cursors ?? []) {
      const k = c.role === "critic" ? "red_team" : c.role;
      if (!map[k] || c.last_seq > map[k].last_seq) map[k] = c;
    }
    return map;
  }, [snap?.cursors]);

  async function handleSelectPlaybook(pb: string) {
    try {
      setCustomRoles(null);
      await updateBindings({ active_playbook: pb });
      flash(`已切换剧本：${roster?.playbooks[pb]?.label ?? pb}`);
    } catch (e) {
      flash((e as Error).message, true);
    }
  }

  async function handleSelectEnginePreset(eng: "auto" | "agy" | "codex") {
    try {
      await updateBindings({ all_engine: eng === "auto" ? null : eng, bindings: {} });
      flash(eng === "auto" ? "已切回自由混编" : `已切换全员 → ${eng.toUpperCase()}`);
    } catch (e) {
      flash((e as Error).message, true);
    }
  }

  function handleToggleRoleChip(role: string) {
    const base = new Set(activeRoles);
    if (base.has(role)) {
      if (base.size <= 1) return flash("至少保留 1 个职能角色", true);
      base.delete(role);
    } else {
      base.add(role);
    }
    const ordered = Object.keys(roster?.roles ?? {}).filter((r) => base.has(r));
    setCustomRoles(ordered);
  }

  async function handleBindingChange(role: string, spec: string) {
    if (!roster) return;
    try {
      const next = { ...(roster.saved.bindings ?? {}) };
      if (spec === "auto") delete next[role];
      else next[role] = spec;
      await updateBindings({ bindings: next });
      flash(`${role} → ${spec}`);
    } catch (e) {
      flash((e as Error).message, true);
    }
  }

  async function handleStartDemo() {
    try {
      await startDemo({
        goal: goal.trim() || "模拟演练：多角色 Swarm 实时盲审",
        playbook: pbKey,
        roles: customRoles ?? undefined,
        strategy,
      });
      flash("模拟演练已启动（0 Token）");
    } catch (e) {
      flash((e as Error).message, true);
    }
  }

  async function handleStartLive() {
    if (!goal.trim()) return flash("请先输入任务目标", true);
    try {
      const res = await startMission({
        goal: goal.trim(),
        playbook: pbKey,
        roles: customRoles ?? undefined,
        strategy,
        max_rounds: 4,
      });
      flash(`已派发真实 Swarm 任务：${res.mission_id ?? ""}`);
    } catch (e) {
      flash((e as Error).message, true);
    }
  }

  async function handleCancel() {
    if (!latestMission) return;
    try {
      await cancelMission(latestMission.id);
      flash(`已发送急停信号：${latestMission.id}`);
    } catch (e) {
      flash((e as Error).message, true);
    }
  }

  async function handleSteer(text: string, scope: "mission" | "repo"): Promise<string | null> {
    if (!latestMission) return "没有可操作的任务";
    try {
      await steerMission({ mission_id: latestMission.id, text, scope, pinned: true });
      flash(`已钉入人类规则 (${scope})`);
      return null;
    } catch (e) {
      const msg = (e as Error).message;
      flash(msg, true);
      return msg;
    }
  }

  async function handleWaive(obligationId: string, reason: string) {
    if (!latestMission) return;
    try {
      await overrideMission({
        mission_id: latestMission.id,
        action: "waive_obligation",
        obligation_id: obligationId,
        reason,
      });
      flash(`已豁免 ${obligationId}（证据保留）`);
    } catch (e) {
      flash((e as Error).message, true);
    }
  }

  if (!snap || !roster) {
    return (
      <div className="main-shell" style={{ paddingTop: 48, textAlign: "center", color: "var(--muted)" }}>
        正在连接 Synapse Mission Control 本地服务…
      </div>
    );
  }

  const blockerCount = snap.open_blocker_count ?? snap.blockers.length;
  const activeCount = snap.status_counts?.active ?? 0;

  return (
    <div style={{ display: "flex", flexDirection: "column", minHeight: "100vh" }}>
      <TopCommandBar
        connected={connected}
        headSeq={snap.head_seq}
        activeCount={activeCount}
        blockerCount={blockerCount}
        activeStrategy={strategy}
        roster={roster}
        customRoles={customRoles}
        goal={goal}
        isRunning={isRunning}
        toast={toast}
        onGoalChange={setGoal}
        onStrategyChange={setStrategy}
        onSelectPlaybook={(pb) => void handleSelectPlaybook(pb)}
        onSelectEnginePreset={(eng) => void handleSelectEnginePreset(eng)}
        onToggleRoleChip={handleToggleRoleChip}
        onStartDemo={() => void handleStartDemo()}
        onStartLive={() => void handleStartLive()}
        onCancel={() => void handleCancel()}
      />

      <main className="main-shell" style={{ width: "100%" }}>
        <section className="stage-grid">
          {activeRoles.map((rn) => {
            const meta = roster.roles[rn];
            if (!meta) return null;
            return (
              <RoleCard
                key={rn}
                meta={meta}
                events={streamByRole[rn] ?? []}
                cursor={cursorByRole[rn]}
                headSeq={snap.head_seq}
                effectiveSpec={effectiveSpec(rn, roster)}
                presets={roster.presets}
                missionActive={isRunning}
                onBindingChange={(role, spec) => void handleBindingChange(role, spec)}
                onInspect={(role) => {
                  setInspectRole(role);
                  setDrawerTab("stream");
                  setDrawerOpen(true);
                }}
              />
            );
          })}
        </section>

        <HumanSteerBar missionId={latestMission?.id} missionActive={isRunning} onSteer={handleSteer} />

        <section className="bottom-grid">
          <CortexGraphPanel
            recentNodes={snap.recent_nodes}
            supersededNodes={snap.superseded_nodes}
            showHistory={showHistory}
            onToggleHistory={() => setShowHistory((v) => !v)}
            onOpenArtifact={(nodeId) => {
              setArtifactRef(nodeId);
              setInspectRole(null);
              setDrawerTab("artifact");
              setDrawerOpen(true);
            }}
          />

          <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
            <ObligationGatePanel
              missionId={latestMission?.id}
              blockers={snap.blockers}
              obligations={snap.obligations}
              onWaive={handleWaive}
            />

            <div className="panel-card">
              <h2>
                <span>Swarm 任务记录 · Missions</span>
                {latestMission && (
                  <button
                    className="btn ghost"
                    onClick={() => {
                      setInspectRole(null);
                      setDrawerTab("diff");
                      setDrawerOpen(true);
                    }}
                  >
                    查看 Diff / PK
                  </button>
                )}
              </h2>
              {snap.missions.length === 0 ? (
                <div className="empty">暂无任务记录</div>
              ) : (
                snap.missions.slice(0, 6).map((m) => (
                  <div
                    key={m.id}
                    className="item-row clickable"
                    onClick={() => {
                      setInspectRole(null);
                      setDrawerTab("diff");
                      setDrawerOpen(true);
                    }}
                  >
                    <div className="meta-row">
                      <span className="tag">{m.id}</span>
                      <span
                        className={`tag ${
                          m.state === "converged"
                            ? "ok"
                            : ACTIVE_STATES.has(m.state)
                              ? "codex"
                              : "bad"
                        }`}
                      >
                        {m.state}
                      </span>
                      <span className="tag">
                        r{m.round}/{m.max_rounds}
                      </span>
                      {m.metrics?.wall_clock_seconds !== undefined && (
                        <span className="tag">{Number(m.metrics.wall_clock_seconds).toFixed(2)}s</span>
                      )}
                      {(m.metrics?.pivots_count ?? 0) > 0 && (
                        <span className="tag warn">pivot×{m.metrics.pivots_count}</span>
                      )}
                    </div>
                    <div>{m.goal}</div>
                    {m.summary && (
                      <div style={{ fontSize: 11, color: "var(--muted)", marginTop: 3 }}>{m.summary}</div>
                    )}
                  </div>
                ))
              )}
            </div>
          </div>
        </section>
      </main>

      <InspectorDrawer
        open={drawerOpen}
        initialTab={drawerTab}
        roleFilter={inspectRole}
        roleMeta={inspectRole ? roster.roles[inspectRole] : undefined}
        mission={latestMission}
        stream={snap.stream}
        artifactRef={artifactRef}
        onClose={() => setDrawerOpen(false)}
      />
    </div>
  );
}
export default App;

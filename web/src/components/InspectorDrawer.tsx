import { useEffect, useState } from "react";
import { FileCode2, FileText, ListTree, X } from "lucide-react";
import { fetchArtifact, fetchDiff } from "../api/client";
import type {
  ArtifactPayload,
  DiffPayload,
  MissionItem,
  RoleMeta,
  StreamEvent,
} from "../types/synapse";

export type DrawerTab = "stream" | "diff" | "artifact";

interface InspectorDrawerProps {
  open: boolean;
  initialTab: DrawerTab;
  roleFilter: string | null;
  roleMeta?: RoleMeta;
  mission?: MissionItem;
  stream: StreamEvent[];
  artifactRef: string | null;
  onClose: () => void;
}

function classifyDiffLine(line: string): string {
  if (line.startsWith("+++") || line.startsWith("---") || line.startsWith("diff --git")) return "hdr";
  if (line.startsWith("@@")) return "hunk";
  if (line.startsWith("+")) return "add";
  if (line.startsWith("-")) return "del";
  return "";
}

export function InspectorDrawer({
  open,
  initialTab,
  roleFilter,
  roleMeta,
  mission,
  stream,
  artifactRef,
  onClose,
}: InspectorDrawerProps) {
  const [tab, setTab] = useState<DrawerTab>(initialTab);
  const [diff, setDiff] = useState<DiffPayload | null>(null);
  const [diffErr, setDiffErr] = useState<string | null>(null);
  const [artifact, setArtifact] = useState<ArtifactPayload | null>(null);
  const [artifactErr, setArtifactErr] = useState<string | null>(null);

  useEffect(() => {
    setTab(initialTab);
  }, [initialTab, roleFilter, artifactRef, open]);

  useEffect(() => {
    if (!open || tab !== "diff") return;
    setDiffErr(null);
    void fetchDiff(mission?.id)
      .then(setDiff)
      .catch((e: Error) => setDiffErr(e.message));
  }, [open, tab, mission?.id]);

  useEffect(() => {
    if (!open || tab !== "artifact" || !artifactRef) return;
    setArtifactErr(null);
    void fetchArtifact(artifactRef)
      .then(setArtifact)
      .catch((e: Error) => setArtifactErr(e.message));
  }, [open, tab, artifactRef]);

  if (!open) return null;

  const filteredStream = roleFilter
    ? stream.filter((ev) => (ev.role === "critic" ? "red_team" : ev.role) === roleFilter)
    : stream;

  const arenaBoard = mission?.metrics?.arena ?? [];

  return (
    <div className="drawer-backdrop" onClick={onClose}>
      <aside className="drawer" onClick={(e) => e.stopPropagation()}>
        <div className="drawer-head">
          <div>
            <div style={{ fontWeight: 700, fontSize: 15 }}>
              {roleMeta ? `${roleMeta.label} (${roleMeta.name})` : mission ? `任务 ${mission.id}` : "检查器"}
            </div>
            <div style={{ fontSize: 11.5, color: "var(--muted)" }}>
              {roleMeta ? roleMeta.charter : mission?.goal ?? "查看完整思考流、Git Diff 与内容寻址产物原件"}
            </div>
          </div>
          <button className="btn ghost" onClick={onClose} aria-label="Close drawer">
            <X size={16} />
          </button>
        </div>

        <div className="drawer-tabs">
          <button className={`btn ghost ${tab === "stream" ? "primary" : ""}`} onClick={() => setTab("stream")}>
            <ListTree size={13} />
            思考流 & 换脑轨迹 ({filteredStream.length})
          </button>
          <button className={`btn ghost ${tab === "diff" ? "primary" : ""}`} onClick={() => setTab("diff")}>
            <FileCode2 size={13} />
            Diff & Arena PK
          </button>
          <button
            className={`btn ghost ${tab === "artifact" ? "primary" : ""}`}
            onClick={() => setTab("artifact")}
            disabled={!artifactRef}
          >
            <FileText size={13} />
            产物原件
          </button>
        </div>

        <div className="drawer-body">
          {tab === "stream" && (
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              {filteredStream.length ? (
                filteredStream.map((ev) => (
                  <div key={ev.id} className="item-row">
                    <div className="meta-row">
                      <span className="tag">#{ev.id}</span>
                      <span className={`tag ${ev.engine}`}>{ev.engine}</span>
                      <span className="tag">{ev.role}</span>
                      <span className="tag">{ev.kind}</span>
                      <span style={{ marginLeft: "auto" }}>
                        {new Date(ev.ts * 1000).toLocaleTimeString("zh-CN", { hour12: false })}
                      </span>
                    </div>
                    <div className={`s-line ${ev.kind}`} style={{ whiteSpace: "pre-wrap" }}>
                      {ev.text}
                    </div>
                  </div>
                ))
              ) : (
                <div className="empty">暂无流事件</div>
              )}
            </div>
          )}

          {tab === "diff" && (
            <div>
              {arenaBoard.length > 0 && (
                <div className="arena-grid">
                  {arenaBoard.map((c) => (
                    <div key={c.candidate_id} className={`arena-card ${c.winner ? "winner" : ""}`}>
                      <div className="meta-row">
                        <span className="tag">{c.candidate_id}</span>
                        <span className={`tag ${c.engine}`}>{c.engine}</span>
                        {c.winner && <span className="tag ok">WINNER</span>}
                      </div>
                      <div>验证：{c.verification_outcome}</div>
                      <div>阻断：{c.blockers}</div>
                      <div style={{ fontSize: 10.5, color: "var(--muted)", fontFamily: "var(--mono)" }}>
                        hash: {c.snapshot_hash.slice(0, 12)}
                      </div>
                    </div>
                  ))}
                </div>
              )}
              {diffErr ? (
                <div className="item-row blocker">加载 Diff 失败：{diffErr}</div>
              ) : diff?.diff ? (
                <div className="diff-view">
                  {diff.diff.split("\n").map((line, i) => (
                    <div key={i} className={`diff-line ${classifyDiffLine(line)}`}>
                      {line || " "}
                    </div>
                  ))}
                </div>
              ) : (
                <div className="empty">当前没有可展示的代码 Diff（或尚无候选快照）。</div>
              )}
            </div>
          )}

          {tab === "artifact" && (
            <div>
              {artifactErr ? (
                <div className="item-row blocker">加载产物原件失败：{artifactErr}</div>
              ) : artifact ? (
                <>
                  <div className="meta-row" style={{ marginBottom: 10 }}>
                    <span className="tag">sha256: {artifact.sha256.slice(0, 16)}…</span>
                    <span className="tag">{artifact.media_type}</span>
                    <span className="tag">{artifact.byte_length} bytes</span>
                  </div>
                  <pre className="artifact-pre">{artifact.content}</pre>
                </>
              ) : (
                <div className="empty">正在读取内容寻址产物原件…</div>
              )}
            </div>
          )}
        </div>
      </aside>
    </div>
  );
}

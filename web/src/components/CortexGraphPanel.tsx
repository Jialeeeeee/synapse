import { FileText, Lock } from "lucide-react";
import type { CortexNode } from "../types/synapse";

interface CortexGraphPanelProps {
  recentNodes: CortexNode[];
  supersededNodes: CortexNode[];
  showHistory: boolean;
  onToggleHistory: () => void;
  onOpenArtifact: (nodeId: string) => void;
}

export function CortexGraphPanel({
  recentNodes,
  supersededNodes,
  showHistory,
  onToggleHistory,
  onOpenArtifact,
}: CortexGraphPanelProps) {
  const list = showHistory ? [...recentNodes, ...supersededNodes] : recentNodes;

  return (
    <div className="panel-card">
      <h2>
        <span>共享大脑 · Active Truth</span>
        <button className="btn ghost" onClick={onToggleHistory}>
          {showHistory ? "仅看活跃真相" : `显示已覆写历史 (${supersededNodes.length})`}
        </button>
      </h2>

      {list.length === 0 ? (
        <div className="empty">暂无状态节点</div>
      ) : (
        list.slice(0, 22).map((n) => (
          <div
            key={n.id}
            className={`item-row ${n.status === "superseded" ? "superseded" : ""} ${n.artifact_sha256 ? "clickable" : ""}`}
            onClick={() => {
              if (n.artifact_sha256) onOpenArtifact(n.id);
            }}
          >
            <div className="meta-row">
              <span className="tag">{n.id}</span>
              <span className="tag">{n.kind}</span>
              <span className={`tag ${n.author_engine}`}>
                {n.author_engine}/{n.author_role}
              </span>
              {n.authority === "human" && <span className="tag human">HUMAN</span>}
              {n.confidence === "verified" && <span className="tag verified">verified</span>}
              {Boolean(n.pinned) && (
                <span className="tag pinned" style={{ display: "inline-flex", alignItems: "center", gap: 3 }}>
                  <Lock size={10} /> pinned
                </span>
              )}
              {n.scope && <span className="tag">{n.scope}</span>}
              {n.superseded_by && <span className="tag bad">→ {n.superseded_by}</span>}
              {n.artifact_sha256 && (
                <span className="tag ok" style={{ marginLeft: "auto", display: "inline-flex", alignItems: "center", gap: 3 }}>
                  <FileText size={10} /> 原件
                </span>
              )}
            </div>
            <div style={{ color: "var(--muted)", fontSize: 11.5, marginBottom: 2 }}>{n.topic}</div>
            <div>{n.summary}</div>
          </div>
        ))
      )}
    </div>
  );
}

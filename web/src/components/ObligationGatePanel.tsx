import { useState } from "react";
import { ShieldAlert } from "lucide-react";
import type { CortexNode, ObligationItem } from "../types/synapse";

interface ObligationGatePanelProps {
  missionId?: string;
  blockers: CortexNode[];
  obligations?: ObligationItem[];
  onWaive: (obligationId: string, reason: string) => Promise<void>;
}

export function ObligationGatePanel({
  missionId,
  blockers,
  obligations,
  onWaive,
}: ObligationGatePanelProps) {
  const [waiveTarget, setWaiveTarget] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);

  const items: Array<{
    id: string;
    severity: string;
    state: string;
    summary: string;
    source: string;
    discoveredFrom?: string | null;
    target?: string;
  }> =
    obligations && obligations.length > 0
      ? obligations.map((o) => ({
          id: o.node_id,
          severity: o.severity,
          state: o.state,
          summary: o.summary || o.topic || o.node_id,
          source: o.source,
          discoveredFrom: o.discovered_from,
          target: o.target_id,
        }))
      : blockers.map((b) => ({
          id: b.id,
          severity: String(b.payload?.severity || "blocker"),
          state: b.status === "resolved" ? "resolved" : b.status === "waived" ? "waived" : "open",
          summary: b.summary,
          source: String(b.payload?.source || "review"),
          discoveredFrom: b.discovered_from,
          target: String(b.payload?.target_id || ""),
        }));

  async function submitWaive(id: string) {
    if (!reason.trim()) return;
    setBusy(true);
    try {
      await onWaive(id, reason.trim());
      setWaiveTarget(null);
      setReason("");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="panel-card">
      <h2>
        <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
          <ShieldAlert size={13} />
          红队阻断与衍生义务门禁
        </span>
        <span>{items.filter((i) => i.state === "open" && i.severity === "blocker").length} open blocker</span>
      </h2>

      {items.length === 0 ? (
        <div className="empty" style={{ color: "var(--ok)" }}>
          ✓ 当前无未解决阻断项或遗留义务
        </div>
      ) : (
        items.slice(0, 12).map((item) => (
          <div
            key={item.id}
            className={`item-row ${item.severity === "blocker" && item.state === "open" ? "blocker" : ""} ${item.state === "waived" ? "waived" : ""}`}
          >
            <div className="meta-row">
              <span className={`tag ${item.severity === "blocker" ? "bad" : "warn"}`}>
                {item.id} · {item.severity.toUpperCase()}
              </span>
              <span className="tag">{item.state}</span>
              <span className="tag">{item.source}</span>
              {item.discoveredFrom && <span className="tag">from:{item.discoveredFrom}</span>}
              {item.target && <span className="tag">target:{item.target}</span>}
            </div>
            <div>{item.summary}</div>

            {missionId && item.state === "open" && (
              <div className="waive-box">
                {waiveTarget === item.id ? (
                  <>
                    <input
                      value={reason}
                      onChange={(e) => setReason(e.target.value)}
                      placeholder="填写人工豁免理由（必须非空，保留原证据）"
                    />
                    <button className="btn ghost" disabled={busy || !reason.trim()} onClick={() => void submitWaive(item.id)}>
                      确认豁免
                    </button>
                    <button className="btn ghost" onClick={() => setWaiveTarget(null)}>
                      取消
                    </button>
                  </>
                ) : (
                  <button className="btn ghost" onClick={() => setWaiveTarget(item.id)}>
                    人工豁免放行 (Waive)
                  </button>
                )}
              </div>
            )}
          </div>
        ))
      )}
    </div>
  );
}

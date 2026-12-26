import { useState } from "react";
import { Pin } from "lucide-react";

interface HumanSteerBarProps {
  missionId?: string;
  missionActive: boolean;
  onSteer: (text: string, scope: "mission" | "repo") => Promise<string | null>;
}

export function HumanSteerBar({ missionId, missionActive, onSteer }: HumanSteerBarProps) {
  const [text, setText] = useState("");
  const [scope, setScope] = useState<"mission" | "repo">("mission");
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<{ text: string; err: boolean } | null>(null);

  async function submit() {
    if (!text.trim() || !missionId) return;
    setBusy(true);
    setNote(null);
    try {
      const err = await onSteer(text.trim(), scope);
      if (err) {
        setNote({ text: err, err: true });
      } else {
        setText("");
        setNote({ text: `已钉入 (${scope})`, err: false });
        window.setTimeout(() => setNote(null), 2600);
      }
    } finally {
      setBusy(false);
    }
  }

  const disabled = !missionId || !missionActive || busy;

  return (
    <div className="steer-bar">
      <Pin size={14} color="#a5b4fc" />
      <input
        value={text}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter") void submit();
        }}
        placeholder={
          missionActive && missionId
            ? `向运行中任务 ${missionId} 钉入人类铁律（authority=human，AI 无权覆写）…`
            : "当前任务已结束；启动或演练新任务后可在此实时钉入人类规则"
        }
        disabled={disabled}
      />
      <select value={scope} onChange={(e) => setScope(e.target.value as "mission" | "repo")} disabled={disabled}>
        <option value="mission">当前任务 (mission)</option>
        <option value="repo">全局仓库 (repo)</option>
      </select>
      <button className="btn ghost" disabled={disabled || !text.trim()} onClick={() => void submit()}>
        钉入规则
      </button>
      {note && <span className={`toast ${note.err ? "err" : ""}`}>{note.text}</span>}
    </div>
  );
}

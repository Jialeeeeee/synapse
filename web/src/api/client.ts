import type {
  ArtifactPayload,
  AttemptItem,
  CandidateItem,
  DiffPayload,
  MissionItem,
  ObligationItem,
  RosterCatalog,
  Strategy,
  SynapseSnapshot,
} from "../types/synapse";

function getToken(): string {
  return window.__SYNAPSE_BOOTSTRAP__?.token ?? "";
}

function getBase(): string {
  return window.__SYNAPSE_BOOTSTRAP__?.apiBase ?? "";
}

function authHeaders(extra?: Record<string, string>): Record<string, string> {
  const token = getToken();
  const headers: Record<string, string> = { ...(extra ?? {}) };
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  return headers;
}

async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${getBase()}${path}`, {
    ...init,
    headers: authHeaders({
      "Content-Type": "application/json",
      ...((init?.headers as Record<string, string> | undefined) ?? {}),
    }),
  });
  const text = await res.text();
  let data: unknown = {};
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = { raw: text };
    }
  }
  if (!res.ok) {
    const errMsg =
      typeof data === "object" && data && "error" in data
        ? String((data as { error: unknown }).error)
        : `HTTP ${res.status}`;
    throw new Error(errMsg);
  }
  return data as T;
}

export function fetchState(): Promise<SynapseSnapshot> {
  return requestJson<SynapseSnapshot>("/api/state", { method: "GET" });
}

export function updateBindings(patch: {
  active_playbook?: string;
  all_engine?: "agy" | "codex" | null;
  bindings?: Record<string, string>;
}): Promise<RosterCatalog> {
  return requestJson<RosterCatalog>("/api/bindings", {
    method: "POST",
    body: JSON.stringify(patch),
  });
}

export function startDemo(payload: {
  goal: string;
  playbook?: string;
  roles?: string[];
  strategy?: Strategy;
}): Promise<{ status: string; mission_id?: string; playbook?: string }> {
  return requestJson("/api/demo", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function startMission(payload: {
  goal: string;
  playbook?: string;
  roles?: string[];
  strategy?: Strategy;
  max_rounds?: number;
  all_engine?: "agy" | "codex" | null;
  verification_profile?: string | null;
  bindings?: Record<string, string>;
}): Promise<{ status?: string; mission_id: string; state: string; event_seq?: number }> {
  return requestJson("/api/run", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function cancelMission(missionId: string): Promise<{ status?: string; state?: string; mission_id: string }> {
  return requestJson("/api/cancel", {
    method: "POST",
    body: JSON.stringify({ mission_id: missionId }),
  });
}

export function steerMission(payload: {
  mission_id: string;
  text: string;
  scope: "mission" | "repo";
  pinned: boolean;
}): Promise<{ id?: string; node_id?: string; status?: string }> {
  return requestJson("/api/steer", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function overrideMission(
  payload:
    | {
        mission_id: string;
        action: "waive_obligation";
        obligation_id: string;
        reason: string;
      }
    | {
        mission_id: string;
        action: "set_binding";
        role: string;
        engine: "agy" | "codex";
        effort?: string;
      }
): Promise<Record<string, unknown>> {
  return requestJson("/api/override", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function fetchMissionDetail(missionId: string): Promise<{
  mission: MissionItem;
  attempts?: AttemptItem[];
  candidates?: CandidateItem[];
  obligations?: ObligationItem[];
}> {
  return requestJson(`/api/missions/${encodeURIComponent(missionId)}`, { method: "GET" });
}

export function fetchDiff(missionId?: string, candidateId?: string): Promise<DiffPayload> {
  const params = new URLSearchParams();
  if (missionId) params.set("mission_id", missionId);
  if (candidateId) params.set("candidate_id", candidateId);
  const qs = params.toString();
  return requestJson<DiffPayload>(`/api/diff${qs ? `?${qs}` : ""}`, { method: "GET" });
}

export function fetchArtifact(idOrSha: string): Promise<ArtifactPayload> {
  return requestJson<ArtifactPayload>(`/api/artifacts/${encodeURIComponent(idOrSha)}`, { method: "GET" });
}

/** Authenticated streaming fetch() SSE client with Last-Event-ID replay & reconnect. */
export function subscribeEvents(handlers: {
  onSnapshot: (snap: SynapseSnapshot) => void;
  onStatus: (connected: boolean) => void;
}): () => void {
  let stopped = false;
  let lastEventId = "";
  let activeController: AbortController | null = null;
  let retryTimer: number | null = null;

  async function connect() {
    if (stopped) return;
    activeController = new AbortController();
    try {
      const headers = authHeaders(lastEventId ? { "Last-Event-ID": lastEventId } : undefined);
      const res = await fetch(`${getBase()}/api/events`, {
        method: "GET",
        headers,
        signal: activeController.signal,
      });
      if (!res.ok || !res.body) {
        handlers.onStatus(false);
        scheduleReconnect();
        return;
      }
      handlers.onStatus(true);
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      while (!stopped) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });

        let sepIdx = buffer.indexOf("\n\n");
        while (sepIdx !== -1) {
          const frame = buffer.slice(0, sepIdx);
          buffer = buffer.slice(sepIdx + 2);
          parseSseFrame(frame);
          sepIdx = buffer.indexOf("\n\n");
        }
      }
    } catch {
      if (!stopped) handlers.onStatus(false);
    }
    if (!stopped) {
      handlers.onStatus(false);
      scheduleReconnect();
    }
  }

  function parseSseFrame(frame: string) {
    let evId = "";
    const dataLines: string[] = [];
    for (const rawLine of frame.split("\n")) {
      const line = rawLine.replace(/\r$/, "");
      if (!line || line.startsWith(":")) continue;
      if (line.startsWith("id:")) {
        evId = line.slice(3).trim();
      } else if (line.startsWith("data:")) {
        dataLines.push(line.slice(5).trimStart());
      }
    }
    if (evId) lastEventId = evId;
    if (!dataLines.length) return;
    try {
      const parsed = JSON.parse(dataLines.join("\n"));
      if (parsed && typeof parsed === "object" && "head_seq" in parsed) {
        handlers.onSnapshot(parsed as SynapseSnapshot);
      } else {
        // Fine-grained lifecycle event: refresh full state snapshot cleanly.
        void fetchState().then(handlers.onSnapshot).catch(() => undefined);
      }
    } catch {
      // ignore malformed frames
    }
  }

  function scheduleReconnect() {
    if (stopped || retryTimer !== null) return;
    retryTimer = window.setTimeout(() => {
      retryTimer = null;
      void connect();
    }, 1500);
  }

  void connect();

  return () => {
    stopped = true;
    if (retryTimer !== null) window.clearTimeout(retryTimer);
    activeController?.abort();
  };
}

export type EngineId = "agy" | "codex" | "shell";
export type Strategy = "single" | "partitioned" | "arena";

export interface ModelSlotMeta {
  engine: EngineId;
  model: string | null;
  effort: string;
  spec: string;
}

export interface RoleMeta {
  name: string;
  label: string;
  icon: string;
  color: string;
  phase: "plan" | "build" | "verify" | "review";
  writable: boolean;
  default_slot: ModelSlotMeta;
  charter: string;
}

export interface PlaybookMeta {
  label: string;
  description: string;
  roles: string[];
  verification_required?: boolean;
}

export interface ModelPreset {
  spec: string;
  label: string;
}

export interface SavedRoster {
  active_playbook: string;
  all_engine: "agy" | "codex" | null;
  bindings: Record<string, string>;
}

export interface RosterCatalog {
  saved: SavedRoster;
  roles: Record<string, RoleMeta>;
  aliases: Record<string, string>;
  playbooks: Record<string, PlaybookMeta>;
  presets: ModelPreset[];
}

export interface CortexNode {
  id: string;
  seq: number;
  kind: string;
  topic: string;
  summary: string;
  payload: Record<string, unknown>;
  status: string;
  superseded_by: string | null;
  author_engine: string;
  author_role: string;
  session_id: string;
  mission_id: string | null;
  created_at: string;
  scope?: "mission" | "repo";
  authority?: "human" | "system" | "agent";
  confidence?: "hypothesis" | "verified";
  pinned?: number | boolean;
  artifact_sha256?: string | null;
  discovered_from?: string | null;
  archived_at?: number | null;
}

export interface ObligationItem {
  node_id: string;
  mission_id: string;
  source: string;
  severity: "blocker" | "warning";
  state: "open" | "resolved" | "waived";
  fingerprint: string;
  evidence_sha256?: string | null;
  closed_by?: string | null;
  closed_at?: number | null;
  summary?: string;
  topic?: string;
  target_id?: string;
  minimal_fix?: string;
  discovered_from?: string | null;
  author_engine?: string;
  author_role?: string;
}

export interface StreamEvent {
  id: number;
  mission_id: string;
  role: string;
  engine: string;
  model: string | null;
  status: "idle" | "thinking" | "acting" | "done" | "error";
  kind: string;
  text: string;
  ts: number;
}

export interface CursorItem {
  consumer_id: string;
  engine: string;
  role: string;
  last_seq: number;
  lag: number;
  updated_at: number;
}

export interface MissionMetrics {
  rounds_used?: number;
  turns_count?: number;
  llm_turns?: number;
  zero_token_turns?: number;
  failovers_count?: number;
  pivots_count?: number;
  wall_clock_seconds?: number;
  total_duration_sec?: number;
  time_to_first_verified_candidate?: number | null;
  first_pass_acceptance_rate?: number | null;
  reviewer_unique_valid_findings?: number;
  compression_ratio?: number;
  arena?: Array<{
    candidate_id: string;
    role: string;
    engine: string;
    snapshot_hash: string;
    verification_outcome: string;
    blockers: number;
    score?: number;
    winner?: boolean;
  }>;
}

export interface MissionItem {
  id: string;
  goal: string;
  state: string;
  round: number;
  max_rounds: number;
  roles: string[];
  sessions: Record<string, string>;
  metrics: MissionMetrics;
  started_at: number;
  finished_at: number | null;
  summary: string | null;
}

export interface CandidateItem {
  id: string;
  mission_id: string;
  round: number;
  role: string;
  base_ref: string;
  snapshot_hash: string;
  diff_sha256: string | null;
  state: string;
  created_at: number;
}

export interface AttemptItem {
  id: string;
  mission_id: string;
  candidate_id: string | null;
  role: string;
  engine: string;
  model: string | null;
  round: number;
  input_seq: number;
  outcome: string;
  failure_fingerprint: string | null;
  started_at: number;
  finished_at: number | null;
}

export interface SynapseSnapshot {
  workdir: string;
  head_seq: number;
  latest_stream_id: number;
  status_counts: Record<string, number>;
  active_by_kind: Record<string, number>;
  open_blocker_count?: number;
  open_obligation_count?: number;
  contracts: CortexNode[];
  blockers: CortexNode[];
  warnings: CortexNode[];
  obligations?: ObligationItem[];
  recent_nodes: CortexNode[];
  superseded_nodes: CortexNode[];
  stream: StreamEvent[];
  cursors: CursorItem[];
  missions: MissionItem[];
  roster: RosterCatalog;
}

export interface DiffPayload {
  mission_id?: string;
  candidate_id?: string;
  snapshot_hash?: string;
  diff: string;
  files?: string[];
  candidates?: CandidateItem[];
}

export interface ArtifactPayload {
  id?: string;
  sha256: string;
  media_type: string;
  byte_length: number;
  content: string;
}

export interface BootstrapConfig {
  token?: string;
  apiBase?: string;
}

declare global {
  interface Window {
    __SYNAPSE_BOOTSTRAP__?: BootstrapConfig;
  }
}

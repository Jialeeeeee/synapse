"""Decoupled Role != ModelSlot != Playbook registry for Synapse v0.3."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path

from .workspace import VERIFICATION_PROFILES

VERIFICATION_PROFILE_NAMES = tuple(VERIFICATION_PROFILES)


@dataclass(frozen=True)
class ModelSlot:
    engine: str  # "agy" | "codex" | "shell"
    model: str | None = None
    effort: str = "high"

    def __post_init__(self):
        if self.engine not in ("agy", "codex", "shell"):
            raise ValueError(f"Unsupported engine {self.engine!r}")

    def to_spec(self) -> str:
        if self.engine == "shell":
            return "shell"
        model_part = self.model if self.model else "default"
        return f"{self.engine}:{model_part}:{self.effort}"

    def to_dict(self) -> dict:
        return {
            "engine": self.engine,
            "model": self.model,
            "effort": self.effort,
            "spec": self.to_spec(),
        }


def parse_model_slot(raw: str | dict | ModelSlot) -> ModelSlot:
    """Parse 'agy', 'codex:gpt-6.3-astra:medium', 'shell', or dict into a ModelSlot."""
    if isinstance(raw, ModelSlot):
        return raw
    if isinstance(raw, dict):
        if not isinstance(raw.get("engine"), str) or any(
            raw.get(k) is not None and not isinstance(raw[k], str) for k in ("model", "effort")
        ):
            raise ValueError("Invalid ModelSlot fields")
        eng = raw["engine"].strip().lower()
        if eng == "shell":
            return ModelSlot("shell", None, "none")
        model = str(raw["model"]).strip() if raw.get("model") else None
        if model in ("", "default", "none"):
            model = None
        effort = str(raw.get("effort") or "high").strip().lower()
        return ModelSlot(eng, model, effort)

    text = str(raw or "").strip()
    if not text or text.lower() == "shell":
        return ModelSlot("shell", None, "none")
    parts = [p.strip() for p in text.split(":")]
    eng = parts[0].lower()
    if eng not in ("agy", "codex", "shell"):
        raise ValueError(f"Unsupported engine in ModelSlot {raw!r}; expected agy, codex, or shell")
    if eng == "shell":
        return ModelSlot("shell", None, "none")
    model = parts[1] if len(parts) >= 2 and parts[1].lower() not in ("", "default", "none") else None
    effort = parts[2].lower() if len(parts) >= 3 and parts[2] else "high"
    return ModelSlot(eng, model, effort)


@dataclass(frozen=True)
class RoleSpec:
    name: str
    label: str
    icon: str
    color: str
    phase: str  # "plan" | "build" | "verify" | "review"
    writable: bool
    default_slot: ModelSlot
    charter: str

    def to_meta(self) -> dict:
        return {
            "name": self.name,
            "label": self.label,
            "icon": self.icon,
            "color": self.color,
            "phase": self.phase,
            "writable": self.writable,
            "default_slot": self.default_slot.to_dict(),
            "charter": self.charter,
        }


ROLE_ALIASES: dict[str, str] = {
    "critic": "red_team",
}

DEFAULT_ROLES: dict[str, RoleSpec] = {
    "pm": RoleSpec(
        name="pm",
        label="项目经理",
        icon="compass",
        color="#818cf8",
        phase="plan",
        writable=False,
        default_slot=ModelSlot("agy", None, "high"),
        charter=(
            "You are PM (read-only). Clarify the goal into sharp scope, priorities, non-goals, "
            "and observable acceptance criteria. Commit concise contract/decision nodes."
        ),
    ),
    "scout": RoleSpec(
        name="scout",
        label="信息搜集",
        icon="radar",
        color="#22d3ee",
        phase="plan",
        writable=False,
        default_slot=ModelSlot("agy", None, "medium"),
        charter=(
            "You are SCOUT (read-only recon). Gather facts, workspace pointers (file:line), "
            "constraints, or source notes minimally so downstream roles do not re-search."
        ),
    ),
    "architect": RoleSpec(
        name="architect",
        label="架构契约",
        icon="layers",
        color="#a78bfa",
        phase="plan",
        writable=False,
        default_slot=ModelSlot("agy", None, "high"),
        charter=(
            "You are ARCHITECT (read-only). Define the minimal, clean contract to satisfy the goal "
            "without unnecessary abstractions: exact file paths, public interfaces, edge cases, "
            "and a single deterministic shell `verify_cmd`."
        ),
    ),
    "frontend": RoleSpec(
        name="frontend",
        label="前端实现",
        icon="layout",
        color="#34d399",
        phase="build",
        writable=True,
        default_slot=ModelSlot("agy", None, "high"),
        charter=(
            "You are FRONTEND builder. Implement UI and client-side behavior strictly matching "
            "the active contract. Keep changes minimal, clean, and inside your contract scope."
        ),
    ),
    "backend": RoleSpec(
        name="backend",
        label="后端工程",
        icon="cpu",
        color="#f59e0b",
        phase="build",
        writable=True,
        default_slot=ModelSlot("codex", None, "high"),
        charter=(
            "You are BACKEND builder. Implement core logic, APIs, and focused tests matching "
            "the active contract. Keep the code direct and maintainable; verify your own tests."
        ),
    ),
    "builder": RoleSpec(
        name="builder",
        label="通用承做",
        icon="wrench",
        color="#fbbf24",
        phase="build",
        writable=True,
        default_slot=ModelSlot("codex", None, "high"),
        charter=(
            "You are BUILDER. Implement the goal cleanly matching the active contract. "
            "Prefer simple, direct solutions with targeted verification."
        ),
    ),
    "creator": RoleSpec(
        name="creator",
        label="内容与方案",
        icon="feather",
        color="#f472b6",
        phase="build",
        writable=True,
        default_slot=ModelSlot("agy", None, "high"),
        charter=(
            "You are CREATOR. Produce the requested research synthesis, product spec, "
            "or creative draft grounded in active contracts and scout findings."
        ),
    ),
    "tester": RoleSpec(
        name="tester",
        label="实证测试",
        icon="shield",
        color="#60a5fa",
        phase="verify",
        writable=False,
        default_slot=ModelSlot("shell", None, "none"),
        charter="Deterministic shell verification runner (0 LLM tokens).",
    ),
    "creative_reviewer": RoleSpec(
        name="creative_reviewer",
        label="创意性外审",
        icon="spark",
        color="#fb7185",
        phase="review",
        writable=False,
        default_slot=ModelSlot("agy", None, "high"),
        charter=(
            "You are CREATIVE REVIEWER (read-only outside-in critique — do NOT modify files). "
            "Evaluate originality, clarity, UX taste, narrative sharpness, and elegance. "
            "Challenge bland clichés or bloated complexity; raise `blocker` only for severe "
            "clarity/quality/goal-fit failures and `warning` for polish ideas."
        ),
    ),
    "red_team": RoleSpec(
        name="red_team",
        label="反驳核验",
        icon="crosshair",
        color="#f87171",
        phase="review",
        writable=False,
        default_slot=ModelSlot("agy", None, "high"),
        charter=(
            "You are RED_TEAM (read-only adversarial verifier — do NOT modify files). "
            "Test every assumption objectively against the contract, facts, diff, and test verdict. "
            "Raise `blocker` only for concrete bugs, factual/contract violations, failing checks, "
            "or clearly unnecessary complexity, with proof and minimal fix; resolve fixed blockers."
        ),
    ),
}

PLAYBOOKS: dict[str, dict] = {
    "code-delivery": {
        "verification_required": True,
        "label": "工程研发闭环",
        "description": "架构契约 → 后端实现 → 0-Token单测 → 反驳核验",
        "roles": ["architect", "backend", "tester", "red_team"],
    },
    "full-stack": {
        "verification_required": True,
        "label": "全栈并行小队",
        "description": "信息搜集 → 架构契约 → 前端+后端并行(Worktree) → 实证测试 → 反驳核验",
        "roles": ["scout", "architect", "frontend", "backend", "tester", "red_team"],
    },
    "research-creative": {
        "verification_required": False,
        "label": "研究与创意评审",
        "description": "项目经理 → 信息搜集 → 内容与方案 → 创意性外审 + 反驳核验",
        "roles": ["pm", "scout", "creator", "creative_reviewer", "red_team"],
    },
}

MODEL_PRESETS: list[dict] = [
    {"spec": "agy:default:high", "label": "AGY · 默认 (high)"},
    {"spec": "agy:default:medium", "label": "AGY · 默认 (medium)"},
    {"spec": "agy:pro:high", "label": "AGY · pro (high)"},
    {"spec": "agy:flash:medium", "label": "AGY · flash (medium)"},
    {"spec": "codex:default:high", "label": "Codex · 默认 (high)"},
    {"spec": "codex:gpt-6.3-astra:high", "label": "Codex · 6.3 Astra (high)"},
    {"spec": "codex:gpt-6.3-astra:medium", "label": "Codex · 6.3 Astra (medium)"},
    {"spec": "codex:gpt-6.2-sol:high", "label": "Codex · 6.2 Sol (high)"},
]


def resolve_role(name: str) -> RoleSpec:
    key = (name or "").strip().lower()
    canonical = ROLE_ALIASES.get(key, key)
    if canonical not in DEFAULT_ROLES:
        raise ValueError(f"Unknown role {name!r}; valid roles: {list(DEFAULT_ROLES)} (aliases: {list(ROLE_ALIASES)})")
    return DEFAULT_ROLES[canonical]


def _binding(spec: RoleSpec, raw) -> ModelSlot:
    slot = parse_model_slot(raw)
    if slot.engine == "shell" and spec.phase != "verify":
        raise ValueError(f"Cannot bind shell to {spec.name}")
    return slot


def roster_path(workdir: Path | str) -> Path:
    return Path(workdir).resolve() / ".synapse" / "roster.json"


def load_roster(workdir: Path | str) -> dict:
    path = roster_path(workdir)
    default = {
        "active_playbook": "code-delivery",
        "all_engine": None,
        "bindings": {},
    }
    if not path.is_file():
        return default
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return default
        pb = str(raw.get("active_playbook") or "code-delivery")
        if pb not in PLAYBOOKS:
            pb = "code-delivery"
        all_eng = raw.get("all_engine")
        if all_eng not in ("agy", "codex"):
            all_eng = None
        bindings = {}
        for k, v in (raw.get("bindings") or {}).items():
            try:
                spec = resolve_role(k)
                bindings[spec.name] = _binding(spec, v).to_spec()
            except ValueError:
                continue
        return {
            "active_playbook": pb,
            "all_engine": all_eng,
            "bindings": bindings,
        }
    except (OSError, ValueError):
        return default


def save_roster(workdir: Path | str, data: dict) -> dict:
    current = load_roster(workdir)
    if "active_playbook" in data and data["active_playbook"] in PLAYBOOKS:
        current["active_playbook"] = data["active_playbook"]
    if "all_engine" in data:
        ae = data["all_engine"]
        current["all_engine"] = ae if ae in ("agy", "codex") else None
    if "bindings" in data and isinstance(data["bindings"], dict):
        cleaned = {}
        for k, v in data["bindings"].items():
            if v is None or v == "" or str(v).lower() in ("auto", "default"):
                continue
            spec = resolve_role(k)
            slot = _binding(spec, v)
            if spec.default_slot.engine != "shell":
                cleaned[spec.name] = slot.to_spec()
        current["bindings"] = cleaned
    path = roster_path(workdir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(current, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return current


def resolve_slot(
    role_name: str,
    *,
    bindings: dict[str, str | dict | ModelSlot] | None = None,
    all_engine: str | None = None,
    saved_roster: dict | None = None,
) -> tuple[ModelSlot, bool]:
    """Resolve effective ModelSlot and whether it was explicitly pinned (vs default fallback)."""
    spec = resolve_role(role_name)
    if spec.default_slot.engine == "shell":
        return ModelSlot("shell", None, "none"), True

    norm_key = (role_name or "").strip().lower()
    # 1. Explicit per-run binding
    if bindings:
        for candidate_key in (norm_key, spec.name):
            if candidate_key in bindings and bindings[candidate_key] is not None:
                return _binding(spec, bindings[candidate_key]), True

    # 2. Explicit per-run all_engine
    if all_engine in ("agy", "codex"):
        return ModelSlot(all_engine, None, spec.default_slot.effort), True

    # 3. Saved workspace roster binding
    if saved_roster:
        s_bind = saved_roster.get("bindings") or {}
        if spec.name in s_bind and s_bind[spec.name] is not None:
            return _binding(spec, s_bind[spec.name]), True
        if saved_roster.get("all_engine") in ("agy", "codex"):
            return ModelSlot(saved_roster["all_engine"], None, spec.default_slot.effort), True

    # 4. Role default (unpinned — eligible for diversity pairing in red_team)
    return spec.default_slot, False


def roster_catalog(workdir: Path | str) -> dict:
    saved = load_roster(workdir)
    return {
        "saved": saved,
        "roles": {k: v.to_meta() for k, v in DEFAULT_ROLES.items()},
        "aliases": dict(ROLE_ALIASES),
        "playbooks": PLAYBOOKS,
        "presets": MODEL_PRESETS,
        "verification_profiles": VERIFICATION_PROFILE_NAMES,
    }

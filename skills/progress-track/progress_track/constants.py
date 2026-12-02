"""Default policies, field names, version strings. Pure data."""
import hashlib

SCHEMA = 2
ENGINE_VERSION = "1.2.1"
DEFAULT_POLICY = {
    "auto": True,
    "order": "easy_first",
    "stop_on": ["user_stop", "plan_complete", "unresolvable_mismatch", "verification_failure"],
    "evidence_required": True,
    "strict_evidence": False,
    "allow_exec": False,
    "max_attempts": 3,
    "lock_ttl": 900,
    "max_context_chars": 2000,
    "ev_output_bytes": 4096,
    "hash_chain": False,
    "manifest": "scoped",
    "big_file_mb": 32,
    "exec_timeout": 300,
    "quality_gates": [],
    "quality_gates_every": None,
    "allow_unverified_deps": False,
}
VALID_STATUSES = ("done", "in_progress", "pending", "blocked", "done_unverified")
VALID_SPEC_TYPES = ("test", "artifact", "approval")
MAX_HISTORY = 10
DEFAULT_IGNORERS = (
    ".git", ".agent", "node_modules", ".venv", "venv", "__pycache__",
    "dist", "build", ".next", "target", ".pytest_cache", "*.pyc",
)
OLD_RECORDS = ("docs/progress.md", "PROGRESS.md", "TODO.md", "CHECKPOINTS.md")
DEFAULT_REDACTION = (
    (r"sk-[A-Za-z0-9_-]{8,}", "sk-***"),
    (r"ghp_[A-Za-z0-9]{10,}", "ghp_***"),
    (r"AKIA[0-9A-Z]{16}", "AKIA***"),
    (r"(?i)bearer\s+[\w\.\-]+", "bearer ***"),
    (r"(?i)password\s*=\s*[^\s,\"']+", "password=***"),
    (r"(?i)api_key\s*=\s*[^\s,\"']+", "API_KEY=***"),
)
GENESIS = hashlib.sha256(b"GENESIS").hexdigest()

# activation scaffolding
_RULE_MARK_START = "<!-- progress-track:start -->"
_RULE_MARK_END = "<!-- progress-track:end -->"
_INSTALL_HARNESSES = {
    "opencode": {
        "project_file": "AGENTS.md",
        "global_target": (".config", "opencode", "AGENTS.md"),
        "snippet": "AGENTS.md.snippet",
        "global_hint": "~/.config/opencode/AGENTS.md",
    },
    "claude": {
        "project_file": "CLAUDE.md",
        "global_target": (".claude", "CLAUDE.md"),
        "snippet": "CLAUDE.md.snippet",
        "global_hint": "~/.claude/CLAUDE.md",
    },
    "cursor": {
        "project_file": ".cursorrules",
        "global_target": (".cursor", "rules", "progress-track.mdc"),
        "snippet": "cursorrules.snippet",
        "global_hint": "~/.cursor/rules/progress-track.mdc",
    },
}

# migration constants
_MIGRATE_KNOWN_FILES = (
    "TODO.md", "TODO.txt", "PROGRESS.md", "PROGRESS.txt",
    "PLAN.md", "PLAN.txt", "CHECKPOINTS.md", "CHECKPOINTS.txt",
    "docs/progress.md", "docs/plan.md",
)
_MIGRATE_SCAN_EXCLUDE = {".agent", ".git", "node_modules", "__pycache__", ".venv", "venv"}
_MIGRATE_MAX_CANDIDATES = 25
_JSON_PLAN_KEYS = ("steps", "plan", "checkpoints", "items", "checklist")
_MIGRATE_STATUS_MAP = {
    "done": "done", "complete": "done", "completed": "done", "finished": "done",
    "in_progress": "in_progress", "wip": "in_progress", "active": "in_progress",
    "pending": "pending", "todo": "pending", "not_started": "pending",
    "queued": "pending", "deferred": "pending",
    "blocked": "blocked", "on_hold": "blocked",
    "done_unverified": "done_unverified",
}

__all__ = [
    "SCHEMA", "ENGINE_VERSION", "DEFAULT_POLICY", "VALID_STATUSES",
    "VALID_SPEC_TYPES", "MAX_HISTORY", "DEFAULT_IGNORERS", "OLD_RECORDS",
    "DEFAULT_REDACTION", "GENESIS", "_RULE_MARK_START", "_RULE_MARK_END",
    "_INSTALL_HARNESSES", "_MIGRATE_KNOWN_FILES", "_MIGRATE_SCAN_EXCLUDE",
    "_MIGRATE_MAX_CANDIDATES", "_JSON_PLAN_KEYS", "_MIGRATE_STATUS_MAP",
]

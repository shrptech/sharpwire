"""Every shared value list, declared once as a Literal. Imports nothing from the app.

A schema uses the alias as its field type, and the model builds its CHECK constraint from it,
so a new value is one edit plus a migration. The value order is the CHECK's order: add at the end.
"""

from typing import Literal

# What a plan op does to one object on a target (docs/03-pipeline-and-validation.md, step 5).
OpAction = Literal["add", "set", "remove", "move"]

# A target: one thing sharpwire plans for (docs/04-drivers.md). Proxmox kinds arrive with the Proxmox targets
# (docs/later-proxmox.md).
TargetKind = Literal["core", "leaf"]

# The Postgres job queue (app/jobs/).
JobKind = Literal["reconcile", "apply"]
JobStatus = Literal["queued", "running", "done", "failed"]

# A plan's life (docs/03-pipeline-and-validation.md#plan-lifecycle): open until approved or rejected, or superseded by
# a different plan; an approved plan ends applied (kept) or failed (rolled back, interrupted).
PlanStatus = Literal["open", "superseded", "approved", "rejected", "applied", "failed"]

# How an apply run ended (docs/05-apply-and-rollout.md). `applying` while it runs; `refused` and `stale` changed
# nothing; `interrupted` is a run whose worker died, found by crash recovery.
RunStatus = Literal["applying", "kept", "rolled_back", "rollback_failed", "stale", "refused", "interrupted"]

AlertSeverity = Literal["warning", "critical"]

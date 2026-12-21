"""Pure signoff guard and domain-glob invalidation rules (zero I/O)."""

from __future__ import annotations

import re
from functools import lru_cache

from role_hub.core.models import (
    ErrorCode,
    RoleId,
    SignoffRecord,
    SignoffStatus,
)


@lru_cache(maxsize=256)
def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Convert a POSIX glob pattern supporting '**/' zero-or-more directory matching."""
    norm = pattern.replace("\\", "/")
    out: list[str] = ["^"]
    idx = 0
    length = len(norm)
    while idx < length:
        if norm.startswith("**/", idx):
            out.append("(?:.*/)?")
            idx += 3
        elif norm.startswith("**", idx):
            out.append(".*")
            idx += 2
        elif norm[idx] == "*":
            out.append("[^/]*")
            idx += 1
        elif norm[idx] == "?":
            out.append("[^/]")
            idx += 1
        else:
            out.append(re.escape(norm[idx]))
            idx += 1
    out.append("$")
    return re.compile("".join(out))


def match_glob_patterns(changed_files: tuple[str, ...] | list[str], globs: tuple[str, ...] | list[str]) -> list[str]:
    """Return changed file paths matching at least one glob pattern."""
    if not changed_files or not globs:
        return []
    compiled = [_glob_to_regex(p) for p in globs if p]
    matched: list[str] = []
    for raw_path in changed_files:
        norm = raw_path.replace("\\", "/")
        if any(regex.match(norm) for regex in compiled):
            matched.append(raw_path)
    return matched


def evaluate_signoff_invalidation(
    signoffs: dict[str, SignoffRecord],
    changed_files: tuple[str, ...] | list[str],
    ui_globs: tuple[str, ...] | list[str],
    arch_globs: tuple[str, ...] | list[str],
    *,
    security_globs: tuple[str, ...] | list[str] = (),
    has_issue_code_change: bool = False,
) -> list[str]:
    """Determine which active signoff roles become STALE after a new commit."""
    invalidated: list[str] = []
    design = signoffs.get(RoleId.DESIGNER.value)
    if design is not None and design.status == SignoffStatus.PASS:
        if match_glob_patterns(changed_files, ui_globs):
            invalidated.append(RoleId.DESIGNER.value)

    arch = signoffs.get(RoleId.ARCHITECT.value)
    if arch is not None and arch.status == SignoffStatus.PASS:
        if match_glob_patterns(changed_files, arch_globs):
            invalidated.append(RoleId.ARCHITECT.value)

    security = signoffs.get(RoleId.SECURITY.value)
    if security is not None and security.status == SignoffStatus.PASS:
        if match_glob_patterns(changed_files, security_globs):
            invalidated.append(RoleId.SECURITY.value)

    qa = signoffs.get(RoleId.QA.value)
    if qa is not None and qa.status == SignoffStatus.PASS:
        if has_issue_code_change or len(changed_files) > 0:
            invalidated.append(RoleId.QA.value)

    return invalidated


def check_qa_close_guard(
    labels: frozenset[str],
    trusted_signoffs: dict[str, SignoffRecord],
    unchecked_checklists: tuple[str, ...] | list[str],
    *,
    deploy_sha: str | None,
    current_generation: int,
    task_generation: int,
) -> tuple[bool, ErrorCode | None, list[str]]:
    """Enforce FLOWS-AND-STATES 2.1 hard closure guard using trusted SQLite records only."""
    missing: list[str] = []

    if task_generation != current_generation:
        missing.append(f"stale generation ({task_generation} != {current_generation})")

    if not deploy_sha:
        missing.append("missing immutable deploy_sha")

    qa_sig = trusted_signoffs.get(RoleId.QA.value)
    if qa_sig is None or qa_sig.status != SignoffStatus.PASS:
        missing.append("signoff:qa (missing or invalidated)")
    elif deploy_sha and qa_sig.deploy_sha != deploy_sha:
        missing.append("signoff:qa (deploy_sha mismatch)")
    elif qa_sig.generation != current_generation:
        missing.append("signoff:qa (stale generation)")

    for item_id in unchecked_checklists:
        prefix = item_id.split("-", 1)[0]
        if prefix in ("QA", "PM"):
            missing.append(f"unchecked [{item_id}]")

    if "ui-change" in labels:
        design_sig = trusted_signoffs.get(RoleId.DESIGNER.value)
        if design_sig is None or design_sig.status != SignoffStatus.PASS:
            missing.append("signoff:design (missing or invalidated)")
        elif deploy_sha and design_sig.deploy_sha != deploy_sha:
            missing.append("signoff:design (deploy_sha mismatch)")
        elif design_sig.generation != current_generation:
            missing.append("signoff:design (stale generation)")
        for item_id in unchecked_checklists:
            if item_id.startswith("UI-"):
                missing.append(f"unchecked [{item_id}]")

    if "needs:arch" in labels:
        arch_sig = trusted_signoffs.get(RoleId.ARCHITECT.value)
        if arch_sig is None or arch_sig.status != SignoffStatus.PASS:
            missing.append("signoff:arch (missing or invalidated)")
        elif deploy_sha and arch_sig.deploy_sha != deploy_sha:
            missing.append("signoff:arch (deploy_sha mismatch)")
        elif arch_sig.generation != current_generation:
            missing.append("signoff:arch (stale generation)")
        for item_id in unchecked_checklists:
            if item_id.startswith("ARCH-"):
                missing.append(f"unchecked [{item_id}]")

    if "needs:security" in labels:
        sec_sig = trusted_signoffs.get(RoleId.SECURITY.value)
        if sec_sig is None or sec_sig.status != SignoffStatus.PASS:
            missing.append("signoff:security (missing or invalidated)")
        elif deploy_sha and sec_sig.deploy_sha != deploy_sha:
            missing.append("signoff:security (deploy_sha mismatch)")
        elif sec_sig.generation != current_generation:
            missing.append("signoff:security (stale generation)")
        for item_id in unchecked_checklists:
            if item_id.startswith("SEC-"):
                missing.append(f"unchecked [{item_id}]")

    if missing:
        return False, ErrorCode.ERR_SIGNOFF_MISSING, missing
    return True, None, []

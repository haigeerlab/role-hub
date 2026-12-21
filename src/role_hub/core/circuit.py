"""Pure circuit-breaker, session-rotation, process-fingerprint, and idempotency rules."""

from __future__ import annotations

from role_hub.core.models import (
    CircuitState,
    ErrorCode,
    IdemState,
    ProcessFingerprint,
)

DEFAULT_CIRCUIT_MAX_ROUNDS = 2
DEFAULT_ROTATE_TURNS = 12
HARD_ROTATE_TURNS = 15
DEFAULT_OUTBOX_MAX_ATTEMPTS = 5


def evaluate_circuit_event(
    current_round_count: int,
    *,
    outcome: str,
    summary: str | None = None,
    max_rounds: int = DEFAULT_CIRCUIT_MAX_ROUNDS,
) -> CircuitState:
    """Update 2-round circuit breaker state.

    outcome: 'FAIL' | 'PASS' | 'OWNER_APPROVE'.
    """
    if outcome in ("PASS", "OWNER_APPROVE"):
        return CircuitState(round_count=0, is_open=False, error_code=None, last_summary=summary)
    if outcome == "FAIL":
        new_count = current_round_count + 1
        is_open = new_count >= max_rounds
        return CircuitState(
            round_count=new_count,
            is_open=is_open,
            error_code=ErrorCode.ERR_CIRCUIT_OPEN if is_open else None,
            last_summary=summary,
        )
    return CircuitState(
        round_count=current_round_count,
        is_open=current_round_count >= max_rounds,
        error_code=ErrorCode.ERR_CIRCUIT_OPEN if current_round_count >= max_rounds else None,
        last_summary=summary,
    )


def evaluate_session_rotation(
    turn_count: int,
    *,
    soft_limit: int = DEFAULT_ROTATE_TURNS,
    hard_limit: int = HARD_ROTATE_TURNS,
) -> str:
    """Return 'KEEP', 'FLUSH_AND_RESTART', or 'FORCE_RESTART'."""
    if turn_count >= hard_limit:
        return "FORCE_RESTART"
    if turn_count >= soft_limit:
        return "FLUSH_AND_RESTART"
    return "KEEP"


def should_kill_recovered_process(
    recorded: ProcessFingerprint | None,
    live: ProcessFingerprint | None,
) -> bool:
    """Enforce C05: require exact match on all 3 fields before sending killpg."""
    if recorded is None or live is None:
        return False
    if recorded.pgid <= 0 or live.pgid <= 0:
        return False
    return (
        recorded.pgid == live.pgid
        and recorded.proc_start_time == live.proc_start_time
        and recorded.cmd_fingerprint != ""
        and recorded.cmd_fingerprint == live.cmd_fingerprint
    )


def evaluate_idempotency_claim(
    existing_state: IdemState | str | None,
    existing_hash: str | None,
    incoming_hash: str,
) -> tuple[str, ErrorCode | None]:
    """Decide outcome for an atomic idempotency claim.

    Returns ('PROCEED', None) | ('REPLAY', None) | ('IN_FLIGHT', ERR_LOCK_BUSY)
    | ('CONFLICT', ERR_CONTRACT_INVALID) | ('FAILED_TERMINAL', ERR_CONTRACT_INVALID).
    """
    if existing_state is None:
        return "PROCEED", None
    if existing_hash != incoming_hash:
        return "CONFLICT", ErrorCode.ERR_CONTRACT_INVALID
    state_val = existing_state.value if isinstance(existing_state, IdemState) else existing_state
    if state_val == IdemState.SUCCEEDED.value:
        return "REPLAY", None
    if state_val == IdemState.IN_PROGRESS.value:
        return "IN_FLIGHT", ErrorCode.ERR_LOCK_BUSY
    if state_val == IdemState.FAILED_RETRYABLE.value:
        return "PROCEED", None
    return "FAILED_TERMINAL", ErrorCode.ERR_CONTRACT_INVALID


def compute_outbox_backoff(attempts: int, *, base_sec: int = 5, max_sec: int = 300) -> int:
    """Compute bounded exponential backoff in seconds for outbox delivery retries."""
    if attempts <= 0:
        return base_sec
    return min(max_sec, base_sec * (2 ** min(attempts, 10)))

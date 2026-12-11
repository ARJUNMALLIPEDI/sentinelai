"""Remediation status state machine.

    proposed ──► approved ──► executing ──► succeeded
       │            │             │
       │            │             └──────► failed
       │            └──────────────────► failed   (approval expired before it ran)
       ├──► rejected                     (a human, or policy, said no)
       └──► expired                      (stale evidence, superseded, incident resolved)

Every arrow is taken with a compare-and-set on the current status
(``UPDATE … WHERE status = :expected``). A proposal's content — action, target,
parameters — never changes after creation, so "the status is still what I saw"
is all the optimistic locking an approval needs: two people (or one double
click) approving the same proposal produce exactly one approval and one 409.
"""

from app.domain.enums import RemediationStatus as S

TRANSITIONS: dict[S, frozenset[S]] = {
    S.PROPOSED: frozenset({S.APPROVED, S.REJECTED, S.EXPIRED}),
    S.APPROVED: frozenset({S.EXECUTING, S.FAILED}),
    S.EXECUTING: frozenset({S.SUCCEEDED, S.FAILED}),
    S.REJECTED: frozenset(),
    S.EXPIRED: frozenset(),
    S.SUCCEEDED: frozenset(),
    S.FAILED: frozenset(),
}

TERMINAL = frozenset(s for s, targets in TRANSITIONS.items() if not targets)
# Statuses that hold the per-service lock (one approved/executing action per service).
IN_FLIGHT = frozenset({S.APPROVED, S.EXECUTING})


class InvalidRemediationTransition(ValueError):
    pass


def check_transition(current: S, target: S) -> None:
    if target not in TRANSITIONS[current]:
        raise InvalidRemediationTransition(
            f"cannot move a remediation from {current.value} to {target.value}"
        )

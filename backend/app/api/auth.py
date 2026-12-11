"""Operator authentication for actions that change the fleet.

Approving or rejecting a remediation (and proposing one by hand) needs a
bearer token from ``OPERATOR_TOKENS``. The token's *name* becomes the actor in
the timeline and the audit log, so "who approved this?" is answered by
authentication, not by a free-text field the caller fills in.

Deliberately small: static tokens are enough to make approval an authenticated
act in a single-team deployment. SSO/OIDC would replace this dependency and
nothing else.
"""

import hmac
from typing import Annotated

from fastapi import Depends, Header

from app.api.deps import get_app_settings
from app.core.config import Settings
from app.core.errors import AppError


class Unauthorized(AppError):
    status_code = 401
    code = "unauthorized"


class ApprovalsNotConfigured(AppError):
    status_code = 503
    code = "approvals_not_configured"


def require_operator(
    settings: Annotated[Settings, Depends(get_app_settings)],
    authorization: Annotated[str | None, Header()] = None,
) -> str:
    """Return the authenticated operator's name, or raise 401/503."""
    if not settings.approvals_configured:
        raise ApprovalsNotConfigured(
            "OPERATOR_TOKENS is not set; remediation approvals are disabled"
        )
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise Unauthorized("send 'Authorization: Bearer <operator token>'")
    supplied = token.strip().encode()
    match = None
    for name, secret in settings.operator_tokens.items():
        # Compare against every token (no early exit) in constant time per token.
        if hmac.compare_digest(supplied, secret.get_secret_value().encode()):
            match = name
    if match is None:
        raise Unauthorized("invalid operator token")
    return match


Operator = Annotated[str, Depends(require_operator)]

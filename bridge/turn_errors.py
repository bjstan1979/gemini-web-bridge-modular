"""Shared classification of turn-level Gemini Web failure codes.

The bridge reports a failed *turn* (as opposed to a failed *request*) by streaming a short
text chunk with ``finishReason=STOP`` and an HTTP 200::

    **Gemini Web Error (`quota_limit`):** You have reached your limit for this model.

Clients that only look at the HTTP status therefore see a normal answer. Before this module
existed, both the plain CLI (``stream_plain``) and the TUI SSE reader recorded such a turn as
successful (``rc=0``) — which silently disabled ``/goal``'s consecutive-error circuit breaker
and kept re-sending prompts into an account Google was already limiting. Keeping the marker
and the code list in one dependency-free module lets every client agree on what a failure is.

Codes:

``quota_limit``
    Google's own usage limit for the account/model was hit.
``captcha_required``
    Google is challenging the session (CAPTCHA / "unusual traffic" interstitial). Continuing
    to automate here is what escalates a soft limit into an actual enforcement action.
``throttled``
    Google is briefly rejecting automated traffic; back off rather than retry immediately.
``upstream_error``
    Recoverable upstream hiccup — the only code worth retrying.
``context_limit``
    The conversation is too long; a fresh chat (``/handoff`` or ``/new``) is required.
``input_failed`` / ``send_failed`` / ``timeout`` / ``ws_disconnected`` / ``no_bridge``
    Local plumbing failures, not risk-control signals.
"""

from __future__ import annotations

import re
from typing import Optional

TURN_ERROR_MARKER_RE = re.compile(r"\*\*Gemini Web Error \(`([a-z_]+)`\):\*\*", re.IGNORECASE)

#: Codes where a short cooldown followed by a retry is reasonable.
TRANSIENT_TURN_ERROR_CODES = frozenset({"upstream_error"})

#: Codes that mean "stop automating this account now, a human must intervene".
RISK_CONTROL_TURN_ERROR_CODES = frozenset({"quota_limit", "captcha_required", "throttled"})


def detect_turn_error_code(answer_text: str) -> Optional[str]:
    """Return the turn-level error code embedded in ``answer_text``, or None if it is a real answer."""
    if not answer_text:
        return None
    match = TURN_ERROR_MARKER_RE.search(answer_text)
    return match.group(1).lower() if match else None


def format_turn_error(code: str, message: str, hint: str = "") -> str:
    """Render the canonical error marker used on the wire.

    Keeps the leading blank line the SSE streams always carried so a failure still appears as its
    own paragraph when a UI renders the accumulated answer text.
    """
    return f"\n\n**Gemini Web Error (`{code}`):** {message}{hint}"

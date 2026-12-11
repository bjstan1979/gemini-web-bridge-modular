"""Product rule: this bridge logs in exactly one Gemini account.

Companion (`_companion`) is a local UI window, not an account. Extra Chrome
windows of the same profile are still that one account. A second profile,
a switch, or a launch of another ``--user-data-dir`` is refused.
"""

COMPANION_PROFILE_ID = "_companion"

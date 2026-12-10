"""On-demand independent Chrome window slot pool with sticky session routing.

Each secondary slot corresponds to its own dedicated Chrome window containing a
single active Gemini Web tab (`active: true`), avoiding Chrome's background-tab
throttling while keeping `Always Allow` confirmation cards responsive.

Design invariants:
  - `slot_0` (primary) always exists and aliases the legacy `turn_lock` and
    `SessionMetrics` so single-CLI behavior and existing callers remain 100%
    backward-compatible.
  - Named headless/concurrent sessions (`--session <id>` / `X-Bridge-Session`)
    never hijack the user's interactive `slot_0` when `max_slots > 1`; instead
    they bind to a dedicated lazy-spawned secondary slot (`slot_1`..`slot_{N-1}`).
  - Reassigning an idle secondary slot from a previous session forces a fresh
    Gemini chat (`needs_new_chat=True`) so contexts never cross-contaminate.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

_SESSION_KEY_RE = re.compile(r"[^a-zA-Z0-9_.:/-]+")


def normalize_session_key(raw: Optional[str]) -> str:
    """Normalize an external session/slot key; empty or 'default' maps to '' (primary slot)."""
    text = str(raw or "").strip()
    if not text or text.lower() in {"default", "main", "primary", "slot_0", "0"}:
        return ""
    cleaned = _SESSION_KEY_RE.sub("-", text)[:64].strip("-")
    if not cleaned or cleaned.lower() in {"default", "main", "primary", "slot_0", "0"}:
        return ""
    return cleaned


@dataclass
class SlotState:
    slot_id: str
    is_primary: bool
    lock: asyncio.Lock
    session: Any  # SessionMetrics from bridge.server
    session_key: str = ""
    tab_id: Optional[int] = None
    window_id: Optional[int] = None
    conversation_id: str = ""
    conversation_title: str = ""
    url: str = ""
    active_turn: Optional[Dict[str, Any]] = None
    last_used_at: float = field(default_factory=time.time)
    # Set while a window teardown owns the slot. `reserve()` refuses such a slot, which closes
    # the TOCTOU gap between "is it idle?" and "close its window" without touching lock internals.
    reaping: bool = False

    @property
    def busy(self) -> bool:
        return self.lock.locked() or self.reaping

    def snapshot(self) -> Dict[str, Any]:
        active = None
        if self.active_turn:
            active = dict(self.active_turn)
            active["elapsed_s"] = round(
                max(0.0, time.time() - float(active.get("started_at") or time.time())),
                1,
            )
        return {
            "slot_id": self.slot_id,
            "is_primary": self.is_primary,
            "busy": self.busy,
            "session_key": self.session_key or ("default" if self.is_primary else ""),
            "tab_id": self.tab_id,
            "window_id": self.window_id,
            "conversation_id": self.conversation_id,
            "conversation_title": self.conversation_title,
            "url": self.url,
            "turn_count": int(getattr(self.session, "turn_count", 0) or 0),
            "active_turn": active,
            "last_used_at": round(self.last_used_at, 1),
        }


@dataclass
class SlotReservation:
    slot: Optional[SlotState]
    needs_window: bool = False
    needs_new_chat: bool = False
    busy_reason: str = ""


class SlotPool:
    """Manages primary `slot_0` plus on-demand secondary background window slots."""

    def __init__(
        self,
        *,
        primary_lock: asyncio.Lock,
        primary_session: Any,
        session_factory: Callable[[], Any],
        max_slots: int = 3,
        idle_ttl_s: float = 600.0,
    ) -> None:
        self._session_factory = session_factory
        self.max_slots = max(1, min(4, int(max_slots)))
        self.idle_ttl_s = max(60.0, float(idle_ttl_s))
        self.primary = SlotState(
            slot_id="slot_0",
            is_primary=True,
            lock=primary_lock,
            session=primary_session,
            session_key="",
        )
        self.slots: Dict[str, SlotState] = {"slot_0": self.primary}

    def configure(self, *, max_slots: Optional[int] = None, idle_ttl_s: Optional[float] = None) -> None:
        if max_slots is not None:
            self.max_slots = max(1, min(4, int(max_slots)))
        if idle_ttl_s is not None:
            self.idle_ttl_s = max(60.0, float(idle_ttl_s))

    def sync_primary_refs(self, primary_lock: asyncio.Lock, primary_session: Any) -> None:
        """Keep `slot_0` aligned if tests monkeypatch `state.turn_lock` or `state.session`."""
        self.primary.lock = primary_lock
        self.primary.session = primary_session

    def get_slot(self, slot_id: str) -> Optional[SlotState]:
        return self.slots.get(slot_id)

    def find_by_session_key(self, session_key: Optional[str]) -> Optional[SlotState]:
        key = normalize_session_key(session_key)
        if not key:
            return self.primary
        for slot in self.slots.values():
            if slot.session_key == key:
                return slot
        return None

    def restore_session_binding(
        self,
        *,
        session_key: str,
        conversation_id: str = "",
        conversation_url: str = "",
        conversation_title: str = "",
        turn_count: int = 0,
    ) -> Optional[SlotState]:
        """Lazily bind a restored secondary session to its previous Gemini conversation URL.

        Does not open a Chrome window eagerly; the window will be opened directly at
        `conversation_url` on the first turn sent to this session.
        """
        key = normalize_session_key(session_key)
        if not key or self.max_slots <= 1:
            return None
        existing = self.find_by_session_key(key)
        if existing is not None:
            if not existing.busy:
                if conversation_id and not existing.conversation_id:
                    existing.conversation_id = conversation_id
                if conversation_url and not existing.url:
                    existing.url = conversation_url
                if conversation_title and not existing.conversation_title:
                    existing.conversation_title = conversation_title
                if turn_count > 0 and getattr(existing.session, "turn_count", 0) == 0:
                    existing.session.turn_count = int(turn_count)
            return existing
        if len(self.slots) >= self.max_slots:
            return None
        for idx in range(1, self.max_slots):
            sid = f"slot_{idx}"
            if sid not in self.slots:
                sess = self._session_factory()
                if turn_count > 0:
                    sess.turn_count = int(turn_count)
                slot = SlotState(
                    slot_id=sid,
                    is_primary=False,
                    lock=asyncio.Lock(),
                    session=sess,
                    session_key=key,
                    conversation_id=conversation_id,
                    conversation_title=conversation_title,
                    url=conversation_url,
                )
                self.slots[sid] = slot
                return slot
        return None

    def any_busy(self) -> bool:
        return any(s.busy for s in self.slots.values())

    def reserve(self, session_key: Optional[str] = None) -> SlotReservation:
        """Select the slot for `session_key` without blocking.

        Caller is responsible for acquiring `slot.lock` immediately after reserve.
        """
        key = normalize_session_key(session_key)

        # 1) Default/interactive session (or pool disabled with max_slots == 1)
        if not key or self.max_slots <= 1:
            if self.primary.busy:
                return SlotReservation(
                    slot=None,
                    busy_reason="primary_busy",
                )
            self.primary.last_used_at = time.time()
            return SlotReservation(slot=self.primary)

        # 2) Existing sticky slot already bound to this session key
        for slot in self.slots.values():
            if not slot.is_primary and slot.session_key == key:
                if slot.busy:
                    return SlotReservation(
                        slot=None,
                        busy_reason=f"session_busy:{key}",
                    )
                slot.last_used_at = time.time()
                return SlotReservation(
                    slot=slot,
                    needs_window=(slot.tab_id is None),
                    needs_new_chat=False,
                )

        # 3) Allocate a fresh secondary slot if below max_slots
        if len(self.slots) < self.max_slots:
            for idx in range(1, self.max_slots):
                sid = f"slot_{idx}"
                if sid not in self.slots:
                    new_slot = SlotState(
                        slot_id=sid,
                        is_primary=False,
                        lock=asyncio.Lock(),
                        session=self._session_factory(),
                        session_key=key,
                        last_used_at=time.time(),
                    )
                    self.slots[sid] = new_slot
                    return SlotReservation(
                        slot=new_slot,
                        needs_window=True,
                        needs_new_chat=False,
                    )

        # 4) All slot IDs exist: reuse the least-recently-used idle secondary slot
        #    and force a fresh chat so prior session context never leaks.
        idle_secondaries = [s for s in self.slots.values() if not s.is_primary and not s.busy]
        if idle_secondaries:
            idle_secondaries.sort(key=lambda s: s.last_used_at)
            reused = idle_secondaries[0]
            reused.session_key = key
            reused.session = self._session_factory()
            reused.conversation_id = ""
            reused.conversation_title = ""
            reused.url = ""
            reused.last_used_at = time.time()
            return SlotReservation(
                slot=reused,
                needs_window=True,
                needs_new_chat=(reused.tab_id is not None),
            )

        return SlotReservation(
            slot=None,
            busy_reason=f"pool_exhausted:{self.max_slots}",
        )

    def clear_window_binding(self, slot_id: str) -> None:
        slot = self.slots.get(slot_id)
        if slot and not slot.is_primary:
            slot.tab_id = None
            slot.window_id = None

    def release_secondary_slot(self, slot_id: str, *, claimed: bool = False) -> Optional[SlotState]:
        """Remove an idle secondary slot from the pool (after closing its browser window).

        ``claimed=True`` is used by callers that already own the slot via ``try_claim_for_reap``
        (so ``slot.busy`` is legitimately True for them).
        """
        slot = self.slots.get(slot_id)
        if not slot or slot.is_primary:
            return None
        if not claimed and slot.busy:
            return None
        return self.slots.pop(slot_id, None)

    def find_idle_secondary_slots(self, now: Optional[float] = None) -> List[SlotState]:
        ts = time.time() if now is None else now
        out: List[SlotState] = []
        for slot in self.slots.values():
            if slot.is_primary or slot.busy:
                continue
            if ts - slot.last_used_at >= self.idle_ttl_s:
                out.append(slot)
        return out

    def try_claim_for_reap(self, slot: SlotState) -> bool:
        """Atomically claim an idle secondary slot for window teardown.

        Checking ``slot.busy`` and later closing the window is a TOCTOU race: a new turn can
        acquire the lock in between and its freshly created window would be closed underneath
        it. Claiming marks the slot busy for the whole close sequence instead.
        """
        if slot.is_primary:
            return False
        if slot.busy:
            return False
        # No await happens between the check and the assignment, so this cannot interleave.
        slot.reaping = True
        return True

    def finish_reap_claim(self, slot: SlotState) -> None:
        """Release a reap claim (when the slot is kept in the pool)."""
        slot.reaping = False

    def forget_window_binding(self, slot_id: str) -> None:
        """Drop a secondary slot's window/tab binding (used when the window is known to be gone)."""
        slot = self.slots.get(slot_id)
        if slot is None or slot.is_primary:
            return
        slot.tab_id = None
        slot.window_id = None
        slot.url = ""
        slot.conversation_id = ""
        slot.conversation_title = ""

    def purge_secondary_slots(self) -> List[str]:
        """Remove every secondary slot from the pool (used when the account changes)."""
        removed: List[str] = []
        for sid in [k for k in self.slots if k != "slot_0"]:
            if self.slots.pop(sid, None) is not None:
                removed.append(sid)
        return removed

    def snapshot(self) -> Dict[str, Any]:
        ordered = [self.primary] + [
            self.slots[k] for k in sorted(self.slots.keys()) if k != "slot_0"
        ]
        return {
            "max_slots": self.max_slots,
            "idle_ttl_s": int(self.idle_ttl_s),
            "active_count": len(ordered),
            "busy_count": sum(1 for s in ordered if s.busy),
            "slots": [s.snapshot() for s in ordered],
        }

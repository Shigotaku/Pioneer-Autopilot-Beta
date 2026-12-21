"""Mining recovery helpers for Pioneer Autopilot.

1. Depleted surface deposits: breakable BP_ResourceDeposit* boulders stay listed in
   state["resource_nodes"] after they break, so a chisel session on them ends at once with
   0 ore gained and the planner kept re-selecting them. Such deposits are remembered as depleted
   and skipped, so the next reachable node (normally the permanent BP_ResourceNode* beside it)
   is chosen. Permanent nodes that stop with 0 gain are only put on a short cooldown.
2. Game-time stall / pause detection: if game_time_seconds stops advancing across consecutive ticks
   the game is paused (Pause Menu / save) or stalled. When game time advances again, the E-key
   chisel hold is restarted from scratch, because a pause drops the held Use key.
"""

from __future__ import annotations

from dataclasses import dataclass, field

DEPOSIT_PREFIX = "BP_ResourceDeposit"
NODE_COOLDOWN_S = 30.0
STALL_TICKS = 2  # consecutive ticks with unchanged game time (about 3 s at the 1.5 s tick)
GAME_TIME_EPS = 1e-3


def is_surface_deposit(node_id):
    return str(node_id or "").startswith(DEPOSIT_PREFIX)


@dataclass
class DepletedTracker:
    depleted: dict = field(default_factory=dict)          # permanent skips (deposits)
    cooldown_until: dict = field(default_factory=dict)    # temporary skips (permanent nodes)
    zero_gain_counts: dict = field(default_factory=dict)

    def note_session_end(self, node_id, gained, game_time, after_pause=False):
        """Record the end of a chisel session. Returns 'depleted', 'cooldown' or None."""
        if not node_id or after_pause:
            return None
        nid = str(node_id)
        if gained > 0:
            self.zero_gain_counts.pop(nid, None)
            if is_surface_deposit(nid):
                # A surface boulder breaks once mined; never go back to it.
                self.depleted[nid] = "surface deposit mined out"
                return "depleted"
            return None
        self.zero_gain_counts[nid] = self.zero_gain_counts.get(nid, 0) + 1
        if is_surface_deposit(nid):
            self.depleted[nid] = "surface deposit stopped with 0 ore gained"
            return "depleted"
        if self.zero_gain_counts[nid] >= 2:
            self.cooldown_until[nid] = game_time + NODE_COOLDOWN_S
            return "cooldown"
        return None

    def is_skipped(self, node_id, game_time):
        nid = str(node_id or "")
        if nid in self.depleted:
            return True
        until = self.cooldown_until.get(nid)
        if until is not None:
            if game_time < until:
                return True
            self.cooldown_until.pop(nid, None)
            self.zero_gain_counts.pop(nid, None)
        return False

    def sync_scanner(self, scanner, game_time):
        """Mirror skips into OreAccessScanner.unreachable so selection ignores them."""
        for nid, why in self.depleted.items():
            scanner.mark_unreachable(nid, "depleted: " + why)
        for nid in list(self.cooldown_until):
            if self.is_skipped(nid, game_time):
                scanner.mark_unreachable(nid, "0-gain mining stop; cooling down")
            elif str(scanner.unreachable.get(nid, "")).startswith("0-gain"):
                scanner.clear_unreachable(nid)


@dataclass
class GameTimeStall:
    stall_ticks: int = STALL_TICKS
    last_time: float | None = None
    unchanged: int = 0
    stalled: bool = False
    frozen: bool = False

    def observe(self, game_time):
        """Return 'ok', 'stalled' (entered or still stalled) or 'resumed' (time advancing again)."""
        if game_time is None:
            return "ok"
        t = float(game_time)
        if self.last_time is None:
            self.last_time = t
            return "ok"
        if abs(t - self.last_time) <= GAME_TIME_EPS:
            self.frozen = True
            self.unchanged += 1
            if self.unchanged >= self.stall_ticks:
                self.stalled = True
                return "stalled"
            return "stalled" if self.stalled else "ok"
        self.last_time = t
        self.unchanged = 0
        self.frozen = False
        if self.stalled:
            self.stalled = False
            return "resumed"
        return "ok"

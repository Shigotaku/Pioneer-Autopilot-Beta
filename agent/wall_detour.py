"""Python-side wall/cliff bounce detection and wide lateral detour routing.

The C++ controller only reports move=stuck when the pioneer stops moving a little.
Against a wall or cliff the pioneer jumps and slides, and each jump moves it far enough
that the C++ progress timer keeps resetting, so the status stays move=moving forever
(live, 2026-12-19: bouncing around (-63204, 196539) on the way to Limestone node
BP_ResourceNode575).

This module watches the pioneer's XY positions over a sliding window of game time while
move=moving. If the window spans ~6 s and the pioneer never got more than a few metres
(XY) away from where the window started, it is treated as a wall/cliff bounce stall even
though Z keeps jumping up and down. The router then issues real grounded move commands
to a wide lateral waypoint (back off a little, step sideways), then a forward waypoint past
the obstacle, alternating sides and widening the offset if a detour leg stalls too. After
several failed detours around the same node it gives up on that node so the planner can pick
the next reachable one.

Everything is computed from telemetry and applied through client.move (grounded
walking). No teleporting, no menus, no injection.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from typing import Any

WINDOW_S = 7.0            # sliding window length (game seconds)
MIN_SPAN_S = 6.0          # window must cover at least this long before judging
MAX_EXCURSION_CM = 300.0  # XY distance from window start below which there is "no net progress"
NEAR_GOAL_CM = 450.0      # don't judge when already close to the goal
DETOUR_BACKOFF_CM = 350.0
LATERAL_STEPS_CM = (1500.0, 1500.0, 2100.0, 2500.0)
FORWARD_CM = 2200.0
DETOUR_ACCEPT_CM = 300.0
MAX_DETOURS_PER_NODE = 4   # detour attempts on one node before it is given up
SAME_SPOT_CM = 800.0      # stalls within this XY distance count as the same blocked spot
BLOCKED_CORRIDOR_CM = 1300.0
PROACTIVE_RANGE_CM = 4500.0   # start a learned/remembered detour when this close to the blocked spot
PROACTIVE_MIN_CM = 400.0      # closer than this: let the bounce detector handle it
MAX_PROACTIVE_PER_SPOT = 2
MAX_LEARNED_SPOTS = 40


def _xy(p: dict[str, Any]) -> tuple[float, float]:
    return float(p.get("x", 0.0)), float(p.get("y", 0.0))


def dist2d(a: dict[str, Any], b: dict[str, Any]) -> float:
    ax, ay = _xy(a)
    bx, by = _xy(b)
    return math.hypot(ax - bx, ay - by)


def lateral_waypoint(pos: dict[str, Any], goal: dict[str, Any], side: int, lateral_cm: float,
                     backoff_cm: float = DETOUR_BACKOFF_CM) -> dict[str, float]:
    """Back off backoff_cm from the goal direction and step lateral_cm sideways.

    side is +1 (left of the goal direction) or -1 (right). Z is kept at the pioneer's
    current Z; the C++ side walks grounded anyway.
    """
    px, py = _xy(pos)
    gx, gy = _xy(goal)
    dx, dy = gx - px, gy - py
    n = math.hypot(dx, dy)
    if n < 1e-6:
        ux, uy = 1.0, 0.0
    else:
        ux, uy = dx / n, dy / n
    # left perpendicular of (ux, uy) is (-uy, ux)
    lx, ly = -uy * side, ux * side
    return {"x": px - ux * backoff_cm + lx * lateral_cm,
            "y": py - uy * backoff_cm + ly * lateral_cm,
            "z": float(pos.get("z", 0.0))}


def forward_waypoint(lateral: dict[str, Any], goal: dict[str, Any], origin: dict[str, Any],
                     forward_cm: float = FORWARD_CM) -> dict[str, float]:
    """From the lateral waypoint, step forward parallel to the original goal direction."""
    ox, oy = _xy(origin)
    gx, gy = _xy(goal)
    dx, dy = gx - ox, gy - oy
    n = math.hypot(dx, dy)
    ux, uy = (dx / n, dy / n) if n > 1e-6 else (1.0, 0.0)
    lx, ly = _xy(lateral)
    return {"x": lx + ux * forward_cm, "y": ly + uy * forward_cm, "z": float(lateral.get("z", 0.0))}


def side_name(side: int) -> str:
    return "left" if side > 0 else "right"


def side_sign(name: Any) -> int:
    return -1 if str(name).lower() == "right" else 1


def segment_distance(p: dict[str, Any], a: dict[str, Any], b: dict[str, Any]) -> float:
    """XY distance from point p to segment a->b."""
    px, py = _xy(p)
    ax, ay = _xy(a)
    bx, by = _xy(b)
    vx, vy = bx - ax, by - ay
    L2 = vx * vx + vy * vy
    if L2 < 1e-9:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * vx + (py - ay) * vy) / L2))
    return math.hypot(px - (ax + t * vx), py - (ay + t * vy))


@dataclass
class _Sample:
    t: float
    pos: dict[str, float]


@dataclass
class WallDetourRouter:
    window_s: float = WINDOW_S
    min_span_s: float = MIN_SPAN_S
    max_excursion_cm: float = MAX_EXCURSION_CM
    samples: deque = field(default_factory=deque)
    phase: str = "idle"               # idle | lateral | forward
    node_id: str | None = None        # node the current detour episode belongs to
    goal: dict[str, float] | None = None
    origin: dict[str, float] | None = None   # where the stall was detected
    attempts: dict[str, int] = field(default_factory=dict)   # detours tried per node
    lateral: dict[str, float] | None = None
    forward: dict[str, float] | None = None
    side: int = 1
    blocked_spots: list[dict[str, float]] = field(default_factory=list)
    gave_up_nodes: set[str] = field(default_factory=set)
    gave_up_spots: list[dict[str, float]] = field(default_factory=list)
    learned: list[dict[str, Any]] = field(default_factory=list)   # blocked zones + detour preferences
    proactive_used: dict[int, int] = field(default_factory=dict)
    active_zone: dict[str, Any] | None = None
    active_lateral_cm: float = 0.0
    pending_events: list[dict[str, Any]] = field(default_factory=list)
    _last_t: float | None = None

    # ------------------------------------------------------------- learned zones
    def find_zone(self, spot: dict[str, Any]) -> dict[str, Any] | None:
        best, best_d = None, SAME_SPOT_CM
        for z in self.learned:
            d = dist2d(z, spot)
            if d <= best_d:
                best, best_d = z, d
        return best

    def zone_for(self, spot: dict[str, Any], node_id: str | None) -> dict[str, Any]:
        z = self.find_zone(spot)
        if z is None:
            z = {"x": round(float(spot["x"])), "y": round(float(spot["y"])), "z": round(float(spot.get("z", 0.0))),
                 "node_id": str(node_id) if node_id else None, "stalls": 0, "preferred_side": None,
                 "preferred_lateral_cm": None, "cleared": 0, "failed": [], "unreachable": False}
            self.learned.append(z)
            if len(self.learned) > MAX_LEARNED_SPOTS:
                del self.learned[0]
        if node_id and not z.get("node_id"):
            z["node_id"] = str(node_id)
        return z

    def load_learned(self, zones: list[dict[str, Any]] | None) -> int:
        '''Seed remembered blocked spots and detour preferences from the learned profile.'''
        n = 0
        for raw in zones or []:
            try:
                z = {"x": float(raw["x"]), "y": float(raw["y"]), "z": float(raw.get("z", 0.0)),
                     "node_id": raw.get("node_id"), "stalls": int(raw.get("stalls", 0)),
                     "preferred_side": raw.get("preferred_side") if raw.get("preferred_side") in ("left", "right") else None,
                     "preferred_lateral_cm": (float(raw["preferred_lateral_cm"])
                                              if raw.get("preferred_lateral_cm") is not None else None),
                     "cleared": int(raw.get("cleared", 0)), "failed": list(raw.get("failed") or [])[-8:],
                     "unreachable": bool(raw.get("unreachable", False))}
            except (KeyError, TypeError, ValueError):
                continue
            if self.find_zone(z) is None:
                self.learned.append(z)
                n += 1
            if not any(dist2d(b, z) <= SAME_SPOT_CM for b in self.blocked_spots):
                self.blocked_spots.append({"x": z["x"], "y": z["y"], "z": z["z"]})
        del self.learned[MAX_LEARNED_SPOTS:]
        return n

    def learned_snapshot(self) -> list[dict[str, Any]]:
        return [dict(z) for z in self.learned]

    def learned_unreachable_nodes(self) -> list[str]:
        return sorted({str(z["node_id"]) for z in self.learned if z.get("unreachable") and z.get("node_id")})

    def _event(self, kind: str, zone: dict[str, Any] | None, **kw: Any) -> None:
        if zone is None:
            return
        ev = {"event": kind, "zone": dict(zone)}
        ev.update(kw)
        self.pending_events.append(ev)

    def pop_events(self) -> list[dict[str, Any]]:
        ev, self.pending_events = self.pending_events, []
        return ev

    def _side_order(self, zone: dict[str, Any] | None, attempt: int) -> tuple[int, float]:
        '''Attempt order: learned preferred side first (if any), then alternate, widening.'''
        first = 1
        if zone is not None and zone.get("preferred_side"):
            first = side_sign(zone["preferred_side"])
        side = first if attempt % 2 == 0 else -first
        lateral = LATERAL_STEPS_CM[min(attempt, len(LATERAL_STEPS_CM) - 1)]
        if attempt == 0 and zone is not None and zone.get("preferred_lateral_cm"):
            lateral = max(lateral, min(float(zone["preferred_lateral_cm"]), LATERAL_STEPS_CM[-1]))
        return side, lateral

    def _mark_active_failed(self) -> None:
        z = self.active_zone
        if z is not None:
            rec = {"side": side_name(self.side), "lateral_cm": float(self.active_lateral_cm)}
            z.setdefault("failed", []).append(rec)
            del z["failed"][:-8]
            self._event("detour_failed", z, side=rec["side"], lateral_cm=rec["lateral_cm"])

    # ------------------------------------------------------------- proactive
    def proactive_check(self, pos: dict[str, Any], goal: dict[str, Any] | None,
                        node_id: str | None) -> dict[str, Any] | None:
        '''Before reaching a remembered/learned blocked spot ahead, start the detour that worked before.'''
        if self.phase != "idle" or goal is None:
            return None
        spot = self.straight_line_blocked(pos, goal)
        if spot is None:
            return None
        if any(dist2d(b, spot) <= SAME_SPOT_CM for b in self.gave_up_spots):
            return None
        d = dist2d(pos, spot)
        if not (PROACTIVE_MIN_CM <= d <= PROACTIVE_RANGE_CM):
            return None
        zone = self.find_zone(spot)
        idx = self.learned.index(zone) if zone is not None else -1
        if self.proactive_used.get(idx, 0) >= MAX_PROACTIVE_PER_SPOT and idx >= 0:
            return None
        if idx >= 0:
            self.proactive_used[idx] = self.proactive_used.get(idx, 0) + 1
        key = str(node_id)
        attempt = self.attempts.get(key, 0)
        if attempt >= MAX_DETOURS_PER_NODE:
            return None
        self.attempts[key] = attempt + 1
        side, lateral_cm = self._side_order(zone, 0 if (zone and zone.get("preferred_side")) else attempt)
        self.node_id = node_id
        self.goal = {k: float(goal[k]) for k in ("x", "y", "z") if k in goal}
        self.goal.setdefault("z", float(pos.get("z", 0.0)))
        self.origin = dict(spot)
        self.side = side
        # Aim beside the blocked spot itself so the route passes around it.
        self.lateral = lateral_waypoint(spot, goal, side, lateral_cm, backoff_cm=DETOUR_BACKOFF_CM)
        self.forward = forward_waypoint(self.lateral, goal, spot)
        self.phase = "lateral"
        self.active_zone = zone if zone is not None else self.zone_for(spot, node_id)
        self.active_lateral_cm = lateral_cm
        self.reset_window()
        return {"type": "detour", "waypoint": dict(self.lateral), "node_id": node_id, "side": side_name(side),
                "attempt": attempt + 1, "lateral_cm": lateral_cm, "spot": dict(spot), "in_detour": False,
                "proactive": True,
                "reason": "learned wall/cliff spot ahead at (%.0f, %.0f); steering %s %.0fcm around it%s"
                          % (spot["x"], spot["y"], side_name(side), lateral_cm,
                             " (learned preference)" if zone is not None and zone.get("preferred_side") else "")}

    # ------------------------------------------------------------------ window
    def reset_window(self) -> None:
        self.samples.clear()

    def _time(self, state: dict[str, Any], fallback: float) -> float:
        gt = state.get("game_time_seconds")
        try:
            if gt is not None:
                return float(gt)
        except (TypeError, ValueError):
            pass
        return fallback

    def observe(self, state: dict[str, Any], goal: dict[str, Any] | None, node_id: str | None,
                wall_time: float = 0.0) -> dict[str, Any] | None:
        """Feed one tick. Returns an action dict or None.

        Actions: {"type": "detour"|"forward"|"resume", "waypoint": {...}, ...}
                 {"type": "give_up", "node_id": ..., "spot": {...}}
        """
        pos = (state.get("pioneer") or {}).get("position")
        if not pos:
            return None
        t = self._time(state, wall_time)
        if self._last_t is not None and t < self._last_t - 1.0:
            self.reset_window()  # game time went backwards (reload)
        self._last_t = t
        mv = state.get("movement") or {}
        status = str(mv.get("status", ""))
        if state.get("is_mining"):
            self.reset_window()
            return None
        if goal is None:
            goal = mv.get("target") if mv.get("has_target") else None
        if goal is None and self.goal is not None:
            goal = self.goal

        # --- detour legs in progress: did we reach the current leg's waypoint?
        if self.phase in ("lateral", "forward"):
            wp = self.lateral if self.phase == "lateral" else self.forward
            if wp is not None and dist2d(pos, wp) <= DETOUR_ACCEPT_CM:
                self.reset_window()
                if self.phase == "lateral":
                    self.phase = "forward"
                    return {"type": "forward", "waypoint": dict(self.forward or wp), "node_id": self.node_id,
                            "reason": "lateral detour reached; stepping forward around the obstacle"}
                self.phase = "idle"
                self._mark_cleared()
                return {"type": "resume", "waypoint": dict(self.goal or goal or wp), "node_id": self.node_id,
                        "reason": "past the obstacle; resuming toward the target"}

        if status == "stuck" and self.phase in ("lateral", "forward"):
            # C++ gave up on a detour leg: count it as a failed detour and try the next side/radius.
            self.reset_window()
            return self._on_stall(pos, goal, node_id, 0.0, 0.0, stuck=True)
        if status != "moving":
            if status == "stuck":
                self.phase = "idle"
            self.reset_window()
            return None
        if goal is not None and dist2d(pos, goal) <= NEAR_GOAL_CM and self.phase == "idle":
            self.reset_window()
            return None

        self.samples.append(_Sample(t, {"x": float(pos["x"]), "y": float(pos["y"]), "z": float(pos.get("z", 0.0))}))
        while self.samples and t - self.samples[0].t > self.window_s:
            self.samples.popleft()
        if len(self.samples) < 3 or t - self.samples[0].t < self.min_span_s:
            return None
        start = self.samples[0].pos
        excursion = max(dist2d(start, s.pos) for s in self.samples)
        span = t - self.samples[0].t
        if excursion < self.max_excursion_cm:
            return self._on_stall(pos, goal, node_id, excursion, span)
        # Sliding/bouncing along a wall can cover > 300cm XY without getting any closer to the
        # current move target (live: forward leg target (-65549, 195901), sliding y 1954xx-1961xx).
        ref = mv.get("target") if (mv.get("has_target") and mv.get("target")) else goal
        if ref is None:
            return None
        d0 = dist2d(start, ref)
        best = min(dist2d(s.pos, ref) for s in self.samples)
        if d0 - best >= self.max_excursion_cm:
            return None
        return self._on_stall(pos, goal, node_id, excursion, span, no_closure=d0 - best)

    # ------------------------------------------------------------------ stalls
    def _on_stall(self, pos: dict[str, Any], goal: dict[str, Any] | None, node_id: str | None,
                  excursion: float, span: float, no_closure: float | None = None,
                  stuck: bool = False) -> dict[str, Any]:
        self.reset_window()
        spot = {"x": float(pos["x"]), "y": float(pos["y"]), "z": float(pos.get("z", 0.0))}
        in_detour = self.phase in ("lateral", "forward")
        if any(dist2d(b, spot) <= SAME_SPOT_CM for b in self.gave_up_spots):
            self.phase = "idle"
            return {"type": "blocked_again", "node_id": self.node_id, "spot": spot,
                    "reason": "wall/cliff bounce stall at a spot already given up (XY excursion %.0fcm over %.1fs)"
                              % (excursion, span)}
        if in_detour:
            self._mark_active_failed()
        if not in_detour:
            self.node_id = node_id
            self.goal = ({k: float(goal[k]) for k in ("x", "y", "z") if k in goal} if goal else None)
            if self.goal is not None:
                self.goal.setdefault("z", spot["z"])
            self.origin = dict(spot)
        key = str(self.node_id)
        if not any(dist2d(b, spot) <= SAME_SPOT_CM for b in self.blocked_spots):
            self.blocked_spots.append(dict(spot))
        tried = self.attempts.get(key, 0)
        if tried >= MAX_DETOURS_PER_NODE:
            self.phase = "idle"
            self.gave_up_nodes.add(key)
            self.gave_up_spots.append(dict(spot))
            z = self.zone_for(self.origin or spot, self.node_id)
            z["unreachable"] = True
            self._event("unreachable", z, node_id=self.node_id)
            return {"type": "give_up", "node_id": self.node_id, "spot": spot,
                    "reason": "wall/cliff bounce stall (XY excursion %.0fcm over %.1fs) after %d detour attempts"
                              % (excursion, span, tried)}
        attempt = tried
        self.attempts[key] = tried + 1
        zone = self.zone_for(self.origin or spot, self.node_id)
        if not in_detour:
            zone["stalls"] = int(zone.get("stalls", 0)) + 1
            self._event("stall", zone, node_id=self.node_id)
        side, lateral_cm = self._side_order(zone, attempt)
        self.active_zone = zone
        self.active_lateral_cm = lateral_cm
        base_goal = self.goal or goal or spot
        origin = self.origin or spot
        self.side = side
        self.lateral = lateral_waypoint(pos, base_goal, side, lateral_cm)
        self.forward = forward_waypoint(self.lateral, base_goal, origin)
        self.phase = "lateral"
        return {"type": "detour", "waypoint": dict(self.lateral), "node_id": self.node_id,
                "side": side_name(side),
                "attempt": attempt + 1, "lateral_cm": lateral_cm, "spot": spot, "in_detour": in_detour,
                "reason": (("wall/cliff bounce stall: XY excursion %.0fcm over %.1fs while move=moving" % (excursion, span)
                           if no_closure is None else
                           "wall/cliff slide stall: got only %.0fcm closer to the move target over %.1fs while move=moving"
                           % (no_closure, span)) if not stuck else
                           "detour leg reported move=stuck by the game controller")}

    def _mark_cleared(self) -> None:
        z = self.active_zone
        if z is not None:
            z["preferred_side"] = side_name(self.side)
            z["preferred_lateral_cm"] = float(self.active_lateral_cm)
            z["cleared"] = int(z.get("cleared", 0)) + 1
            z["unreachable"] = False
            self._event("cleared", z, side=z["preferred_side"], lateral_cm=z["preferred_lateral_cm"])
        self.active_zone = None
        # A cleared obstacle: allow the node a fresh detour budget next time it is approached.
        if self.node_id is not None:
            self.attempts.pop(str(self.node_id), None)

    # ------------------------------------------------------- blocked corridors
    def straight_line_blocked(self, pos: dict[str, Any], goal: dict[str, Any]) -> dict[str, float] | None:
        """A remembered stall spot that lies ahead on the straight line from pos to goal."""
        for b in self.blocked_spots:
            if dist2d(pos, b) < 150.0:
                continue  # standing at the spot: the stall detector handles it
            if dist2d(b, goal) < NEAR_GOAL_CM:
                continue
            if segment_distance(b, pos, goal) <= BLOCKED_CORRIDOR_CM and dist2d(pos, b) < dist2d(pos, goal):
                return b
        return None

    def detour_active(self) -> bool:
        return self.phase in ("lateral", "forward")

"""Starter base-site selection for the HUB (Sora 2026-12-19).

"it needs to find a good place to set up a base" / "a smart location for access" /
"not like that smart just for a begining location".

Simple and starter-focused: look at the local Iron, Limestone and Copper nodes near the
pioneer, take their purity-weighted centre, and score a small ring of nearby candidate
spots. A good beginning spot is:
- central to the local Iron / Limestone / Copper nodes (short walks to each, not parked on one),
- clear of the node pads themselves (>= ~20 m from node centres, room for Miners/Smelters),
- at about the same elevation as those nodes (no high ledge / deep pit),
- away from remembered wall_zones, danger_zones and previously failed placement spots.
Pure > Normal > Impure nodes pull the centre more strongly and give a small cluster bonus.
Flatness/clearance is finally confirmed in-world by the real Build Gun hologram check.
"""

from __future__ import annotations

import math
from typing import Any

CORE_RESOURCES = ("Iron Ore", "Limestone", "Copper Ore")
PURITY_WEIGHT = {"pure": 3.0, "normal": 2.0, "impure": 1.0}
LOCAL_RADIUS_CM = 30000.0        # only nodes within 300 m of the pioneer count as "local"
NODES_PER_RESOURCE = 3           # nearest few nodes of each resource form the local cluster
NODE_STANDOFF_CM = 2000.0        # keep >= 20 m from any node centre
COMFORT_STANDOFF_CM = 2800.0     # sweet spot starts a bit further out
HAZARD_RADIUS_CM = 3000.0        # stay 30 m away from wall/danger zones
FAILED_SPOT_RADIUS_CM = 800.0    # stay away from spots where the hologram was rejected
CANDIDATE_RINGS_CM = (0.0, 2000.0, 3500.0, 5000.0)
RING_DIRECTIONS = 8
MAX_ELEVATION_DIFF_CM = 1500.0   # hard reject if the estimated ground is > 15 m off the nodes


def _xy(p: dict[str, Any]) -> tuple[float, float]:
    return float(p.get("x", 0.0)), float(p.get("y", 0.0))


def _dist2d(a: dict[str, Any], b: dict[str, Any]) -> float:
    ax, ay = _xy(a)
    bx, by = _xy(b)
    return math.hypot(ax - bx, ay - by)


def _purity_weight(node: dict[str, Any]) -> float:
    return PURITY_WEIGHT.get(str(node.get("purity", "")).lower(), 2.0)


def local_core_nodes(nodes: list[dict[str, Any]], origin: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Nearest local nodes of each core resource (Iron, Limestone, Copper)."""
    out: dict[str, list[dict[str, Any]]] = {}
    for res in CORE_RESOURCES:
        same = [n for n in nodes or [] if n.get("resource") == res and n.get("position")]
        local = [n for n in same if _dist2d(n["position"], origin) <= LOCAL_RADIUS_CM]
        pool = local or same  # if nothing local, fall back to the nearest known of that resource
        pool = sorted(pool, key=lambda n: _dist2d(n["position"], origin))[:NODES_PER_RESOURCE]
        if pool:
            out[res] = pool
    return out


def weighted_center(core: dict[str, list[dict[str, Any]]]) -> dict[str, float]:
    """Purity-weighted centre of the local cluster; each resource type counts equally."""
    cx = cy = cz = 0.0
    types = 0
    for res, ns in core.items():
        wsum = sum(_purity_weight(n) for n in ns) or 1.0
        cx += sum(_purity_weight(n) * float(n["position"]["x"]) for n in ns) / wsum
        cy += sum(_purity_weight(n) * float(n["position"]["y"]) for n in ns) / wsum
        cz += sum(_purity_weight(n) * float(n["position"].get("z", 0.0)) for n in ns) / wsum
        types += 1
    if not types:
        return {"x": 0.0, "y": 0.0, "z": 0.0}
    return {"x": cx / types, "y": cy / types, "z": cz / types}


def candidate_points(center: dict[str, float]) -> list[dict[str, float]]:
    pts = [{"x": center["x"], "y": center["y"], "z": center["z"]}]
    for r in CANDIDATE_RINGS_CM:
        if r <= 0:
            continue
        for k in range(RING_DIRECTIONS):
            a = 2.0 * math.pi * k / RING_DIRECTIONS
            pts.append({"x": center["x"] + r * math.cos(a), "y": center["y"] + r * math.sin(a), "z": center["z"]})
    return pts


def _zones(profile: dict[str, Any] | None) -> list[tuple[str, dict[str, Any], float]]:
    prof = profile or {}
    out: list[tuple[str, dict[str, Any], float]] = []
    for z in prof.get("wall_zones") or []:
        if isinstance(z, dict) and "x" in z:
            out.append(("wall_zone", z, HAZARD_RADIUS_CM))
    for z in prof.get("danger_zones") or []:
        if isinstance(z, dict) and "x" in z:
            out.append(("danger_zone", z, HAZARD_RADIUS_CM))
    for z in ((prof.get("base_sites") or {}).get("failed_spots") or []):
        if isinstance(z, dict) and "x" in z:
            out.append(("failed_spot", z, FAILED_SPOT_RADIUS_CM))
    return out


def score_candidate(cand: dict[str, float], core: dict[str, list[dict[str, Any]]],
                    all_nodes: list[dict[str, Any]], origin: dict[str, Any],
                    profile: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Score one candidate. Returns None when the spot is rejected outright."""
    reasons: list[str] = []
    # 1. Stand-off from node pads (room for Miners + Smelters).
    node_clear = min((_dist2d(cand, n["position"]) for n in all_nodes or [] if n.get("position")), default=1e9)
    if node_clear < NODE_STANDOFF_CM:
        return None
    # 2. Hazards / remembered bad spots.
    hazard_pen = 0.0
    for kind, z, radius in _zones(profile):
        d = _dist2d(cand, z)
        if d < radius:
            return None
        if d < radius * 2.0:
            hazard_pen += (radius * 2.0 - d) / 100.0
            reasons.append(f"near {kind}")
    # 3. Access: distance to the nearest node of each core resource (mean + worst case).
    per_res: dict[str, float] = {}
    purity_bonus = 0.0
    node_zs: list[float] = []
    nearest_for_z: tuple[float, float] | None = None
    for res, ns in core.items():
        best = min(ns, key=lambda n: _dist2d(cand, n["position"]))
        d = _dist2d(cand, best["position"])
        per_res[res] = d
        purity_bonus += 150.0 * (_purity_weight(best) - 1.0)   # pure cluster pulls a little
        node_zs += [float(n["position"].get("z", 0.0)) for n in ns]
        if nearest_for_z is None or d < nearest_for_z[0]:
            nearest_for_z = (d, float(best["position"].get("z", 0.0)))
    if not per_res:
        return None
    mean_d = sum(per_res.values()) / len(per_res)
    worst_d = max(per_res.values())
    access_cost = (0.6 * mean_d + 0.4 * worst_d) / 100.0       # in metres
    # 4. Elevation: estimated ground at the candidate ~ nearest node's ground.
    node_z = sorted(node_zs)[len(node_zs) // 2] if node_zs else float(cand.get("z", 0.0))
    est_z = nearest_for_z[1] if nearest_for_z else node_z
    elev_diff = abs(est_z - node_z)
    if elev_diff > MAX_ELEVATION_DIFF_CM:
        return None
    elev_pen = elev_diff / 100.0 * 1.5                          # 1.5 per metre of height difference
    # 5. Open room: mild bonus for comfortable stand-off, mild penalty for being far from everything.
    room_bonus = 5.0 if node_clear >= COMFORT_STANDOFF_CM else 0.0
    far_pen = max(0.0, node_clear - 8000.0) / 100.0 * 0.5
    walk = _dist2d(cand, origin) / 100.0
    walk_pen = walk * 0.05                                     # slight preference for a shorter walk
    score = -access_cost - elev_pen - hazard_pen - far_pen - walk_pen + purity_bonus / 100.0 + room_bonus
    return {
        "position": {"x": round(cand["x"], 1), "y": round(cand["y"], 1), "z": round(est_z, 1)},
        "score": round(score, 2),
        "breakdown": {
            "dist_m": {k: round(v / 100.0, 1) for k, v in per_res.items()},
            "access_cost": round(access_cost, 2),
            "elevation_diff_m": round(elev_diff / 100.0, 1),
            "elevation_penalty": round(elev_pen, 2),
            "node_clearance_m": round(node_clear / 100.0, 1),
            "hazard_penalty": round(hazard_pen, 2),
            "purity_bonus": round(purity_bonus / 100.0, 2),
            "walk_m": round(walk, 1),
        },
        "notes": reasons,
    }


def rank_base_sites(state: dict[str, Any], profile: dict[str, Any] | None = None,
                    top: int = 5) -> list[dict[str, Any]]:
    """Rank starter base spots near the local Iron/Limestone/Copper cluster (best first)."""
    origin = (state.get("pioneer") or {}).get("position") or {"x": 0.0, "y": 0.0, "z": 0.0}
    nodes = [n for n in state.get("resource_nodes") or [] if n.get("position")]
    core = local_core_nodes(nodes, origin)
    if not core:
        return []
    center = weighted_center(core)
    scored = []
    for c in candidate_points(center):
        s = score_candidate(c, core, nodes, origin, profile)
        if s is not None:
            scored.append(s)
    scored.sort(key=lambda s: s["score"], reverse=True)
    for s in scored:
        s["cluster_center"] = {k: round(v, 1) for k, v in center.items()}
        s["core_nodes"] = {res: [n.get("id") for n in ns] for res, ns in core.items()}
    return scored[:top]


def placement_offsets(site: dict[str, float]) -> list[dict[str, float]]:
    """Site first, then nearby offsets to try when the Build Gun hologram says the spot is invalid."""
    out = [dict(site)]
    for r in (600.0, 1200.0, 1800.0):
        for k in range(RING_DIRECTIONS):
            a = 2.0 * math.pi * k / RING_DIRECTIONS + (math.pi / 8.0 if r == 1200.0 else 0.0)
            out.append({"x": site["x"] + r * math.cos(a), "y": site["y"] + r * math.sin(a),
                        "z": site.get("z", 0.0)})
    return out


def format_site(s: dict[str, Any]) -> str:
    p, b = s["position"], s["breakdown"]
    dists = ", ".join(f"{k.split()[0]} {v:.0f}m" for k, v in b["dist_m"].items())
    return (f"({p['x']:.0f},{p['y']:.0f},{p['z']:.0f}) score {s['score']:.1f} [{dists}; "
            f"node clearance {b['node_clearance_m']:.0f}m; elevation diff {b['elevation_diff_m']:.1f}m; "
            f"hazard -{b['hazard_penalty']:.1f}; purity +{b['purity_bonus']:.1f}; walk {b['walk_m']:.0f}m]")

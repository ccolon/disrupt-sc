"""State-fingerprinting for resumable runs (criticality, Monte-Carlo).

A *fingerprint* captures everything that, if changed between two runs,
would invalidate already-computed results: code version, RNG seed, the
subset of config keys that drives agent / SC / route construction, and
the input data files — path AND content (sha256 + size). Until 3 Nov
2026 only the filepaths were recorded, with filename bumps left to the
user; that contract was violated twice (KI-47: the 24 Sep UKR 5-bloc
mrio replacement, then the 3 Nov D14 seat-snap edits, where the cluster
criticality sweep silently reused the previous economy's agent caches).
Content hashing costs well under a second for a national scope and is
mtime-insensitive, so OneDrive sync churn and git checkouts do not
invalidate caches spuriously. NOTE: adding the content signature changed
every fingerprint hash once — the first `--cache auto` run per scope
after this fix rebuilds all stages (EU/r6cal included, ~1 h).

Typical usage::

    payload = build_fingerprint(config, criticality_duration=duration)
    digest = fingerprint_hash(payload)
    save_fingerprint(payload, sidecar_path)

    prev = load_fingerprint(sidecar_path)
    if prev and prev["hash"] != digest:
        raise RuntimeError(diff_fingerprints(prev, payload))
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import subprocess
from pathlib import Path

from disruptsc._version import __version__


# Keys whose value contributes to the fingerprint. Everything that
# changes the agent set, the supply-chain graph, or the routing problem.
WATERMARKED_CONFIG_KEYS = (
    # Economic filtering
    "flow_coverage",
    "sectors_to_include",
    "sectors_to_exclude",
    "countries_no_transport",
    "country_attachment",
    "agent_attachment",
    "countries_to_include",
    # Transport / routing
    "use_cargo_types",
    "transport_modes",
    "capacity_constraint",
    "transport_to_households",
    "sectors_no_transport_network",
    "with_transport",
    "price_increase_threshold",
    "rationing_mode",
    # Units & resolution
    "monetary_units_in_data",
    "monetary_units_in_model",
    "time_resolution",
    # Agent / SC params
    "nb_suppliers_per_input",
    "weight_localization_firm",
    "weight_localization_household",
    "country_transport_share",
    "firm_transport_share",
    "utilization_rate",
    "critical_input_threshold",
    "capital_to_value_added_ratio",
    "inventory_duration_targets",
    # region-specific stock depths (MC1, 18 Nov 2026); re-applied on every cache load like
    # inventory_duration_targets, so run provenance only, not a stage cache key
    "inventory_duration_targets_by_region",
    "inventory_restoration_time",
    "enable_household_inventories",
    "firm_data_type",
    "explicit_service_firm",
    # Reproducibility
    "seed",
    # Full logistics block (cost coefficients, speeds, switching costs…)
    "logistics",
    # Edge capacities (the gate) and cargo-mode eligibility (which cargo may use
    # which mode: it decides which edges carry a cost label)
    "cargo_mode_eligibility",
    "transport_capacity_overrides",
    # The shock itself (18 Nov 2026, MC3): until then only parameters.yaml held it, so two
    # runs differing by a per-cargo capacity_reduction had the same run fingerprint. Run
    # provenance only - not a cache key (the caches are built before any disruption) and
    # left out of the criticality payload, which builds its own closures (build_fingerprint).
    "disruptions",
)

# Keys of WATERMARKED_CONFIG_KEYS that the criticality runs do not read: they stay out of
# its fingerprint, which names the resumable result folders.
_NOT_IN_CRITICALITY_FINGERPRINT = ("disruptions",)

# Filepath keys to include in the fingerprint. Each is recorded as a
# content signature (path + sha256 + size, see _file_signature), so an
# in-place edit of the data invalidates caches like a rename does.
WATERMARKED_FILEPATH_KEYS = (
    "mrio",
    "sector_table",
    "transport",
    "multimodal",
    "households_spatial",
    "firms_spatial",
    "countries_spatial",
    "input_criticality",
)


# ---------------------------------------------------------------------------
# Per-stage fingerprints for the pickle caches (run_pipeline/cache.py)
# ---------------------------------------------------------------------------
# Each cache stage is invalidated by the config keys that shape what it
# builds, plus everything an earlier stage depends on (agents are placed on
# transport nodes, the SC network wires those agents, routes serve that
# network) — so the key sets are CUMULATIVE down the pipeline. Deliberately
# NOT included: run-time parameters that do not change the build (t_final,
# epsilon_stop, simulation_type, disruptions, the household-inventory config
# — which is re-applied on every cache load), and the code version/git SHA
# (caches survive commits; delete tmp/ after a change that alters build
# behavior — data files, by contrast, ARE content-hashed since 3 Nov 2026).

_STAGE_ORDER = ("transport_network", "agents", "sc_network", "logistic_routes")

_STAGE_CONFIG_KEYS = {
    "transport_network": (
        "time_resolution", "transport_modes", "use_cargo_types",
        "logistics", "cargo_mode_eligibility", "transport_capacity_overrides",
    ),
    "agents": (
        "monetary_units_in_data", "monetary_units_in_model",
        "flow_coverage", "sectors_to_include", "sectors_to_exclude",
        "countries_to_include", "countries_no_transport", "country_attachment",
        "per_sector_import_links",
        "agent_attachment", "firm_data_type",
        "explicit_service_firm", "utilization_rate",
        # NOT critical_input_threshold / input_criticality /
        # inventory_duration_targets: production-rule parameters and firm
        # inventory targets are re-applied on every cache load (run.py
        # _configure_firms), like the household-inventory config — a
        # sensitivity on them must not rebuild the agents (EU: ~1 h per run).
        # NOT inventory_restoration_time since 6 Oct 2026: re-applied on load
        # (run.py _configure_firms), it acts in plan_purchase only.
        "capital_to_value_added_ratio", "country_transport_share",
        "firm_transport_share",
    ),
    "sc_network": (
        "nb_suppliers_per_input", "weight_localization_firm",
        "weight_localization_household", "seed",
        "with_transport", "transport_to_households", "sectors_no_transport_network",
    ),
    # NOT capacity_constraint: since 21 Sep 2026 the initial assignment is the
    # plain Dijkstra whatever the switch (capacities act through the within-step
    # gate), so toggling it on a build reuses the routes.
    "logistic_routes": (
        "price_increase_threshold", "use_route_cache",
    ),
}

# What LATER stages inherit from the transport stage. Agents (od_points) and
# the supply chain (supplier choice by network distance, cargo typing) depend
# on the network GEOMETRY and the cargo mapping, not on cost parameters, so a
# change of logistics costs must not rebuild them (EU scope: 15 of ~40 build
# minutes per calibration iteration). Routes depend on everything.
_TRANSPORT_GEOMETRY_KEYS = ("time_resolution", "transport_modes", "use_cargo_types")
_TRANSPORT_INHERITED_SUBKEYS = {"logistics": ("sector_to_cargo_type",)}

_STAGE_FILEPATH_KEYS = {
    "transport_network": ("transport", "multimodal"),
    "agents": ("mrio", "sector_table", "households_spatial", "firms_spatial",
               "countries_spatial", "transit_matrix"),
    "sc_network": (),
    "logistic_routes": (),
}


# Build-algorithm version per stage: bump when the CODE that builds a stage changes its output for
# the same inputs (KI-34, 11 Sep 2026: the firm table and the supply-chain draws became
# deterministic - caches written by the order-dependent code must not be reused). The transport
# network stage is untouched by that fix and keeps version 1.
# transport_network 2 / logistic_routes 3 (KI-37, 16 Sep 2026): the edge cost lost the
# days_per_step / 7 factor on its time term, so networks and routes cached before then carry
# costs that depended on time_resolution (identical at weekly resolution, different elsewhere).
# transport_network 3 / logistic_routes 4 (21 Sep 2026, capacity rework): edges no longer carry
# a capacity on every edge nor the congestion cost labels (a cached edge dict with
# ``capacity`` on every edge would make every edge a gate), and links no longer carry
# multi-route plans; caches written by the retired code must not be reused.
_STAGE_BUILD_VERSION = {"transport_network": 3, "agents": 2, "sc_network": 2, "logistic_routes": 4}


def build_stage_fingerprint(config: dict, stage: str) -> dict:
    """Return ``{"hash", "payload"}`` for one cache stage.

    The payload covers the stage's own keys plus every earlier stage's
    (cumulative — later stages are built from earlier stages' outputs).
    A per-stage subset, rather than the full run fingerprint, keeps the
    legitimate sweep pattern working: changing e.g. the seed invalidates
    the sc_network cache but NOT the transport-network cache.
    """
    idx = _STAGE_ORDER.index(stage)
    cfg_keys: list = []
    fp_keys: list = []
    sub_cfg: dict = {}
    for s in _STAGE_ORDER[: idx + 1]:
        if s == "transport_network" and stage in ("agents", "sc_network"):
            # geometry + cargo mapping only: costs do not change agents or links
            cfg_keys += list(_TRANSPORT_GEOMETRY_KEYS)
            for key, subkeys in _TRANSPORT_INHERITED_SUBKEYS.items():
                block = config.get(key) or {}
                for sub in subkeys:
                    sub_cfg[f"{key}.{sub}"] = block.get(sub) if isinstance(block, dict) else None
        else:
            cfg_keys += list(_STAGE_CONFIG_KEYS[s])
        fp_keys += list(_STAGE_FILEPATH_KEYS[s])
    filepaths = config.get("filepaths") or {}
    cfg = {k: _without_subkeys(k, config.get(k)) for k in cfg_keys}
    # input_pooling.origins: region rewrites the firms' input mixes before the agents are cached and the
    # supply chain is drawn (KI-89, 22 Nov 2026): a key from the agents stage on, and only when it is set,
    # so that the caches of every other run keep their hash
    if idx >= _STAGE_ORDER.index("agents") and (config.get("input_pooling") or {}).get("origins") == "region":
        sub_cfg["input_pooling.origins"] = "region"
    # sector_supplier_draw changes the supplier draw, own_region_modes the routes (Hormuz Q85, Q86, 9 Dec
    # 2026): keys of those stages on, and only when set, so that the caches of every other run keep their hash
    if idx >= _STAGE_ORDER.index("sc_network") and config.get("sector_supplier_draw"):
        sub_cfg["sector_supplier_draw"] = config.get("sector_supplier_draw")
    if idx >= _STAGE_ORDER.index("logistic_routes") and config.get("own_region_modes"):
        sub_cfg["own_region_modes"] = config.get("own_region_modes")
    payload = {
        "stage": stage,
        "build_version": _STAGE_BUILD_VERSION.get(stage, 1),
        "scope": config.get("scope"),
        "config": {**cfg, **sub_cfg},
        "filepaths": {k: _file_signature(filepaths.get(k)) for k in fp_keys},
    }
    return {"hash": fingerprint_hash(payload), "payload": payload}


# Sub-keys of watermarked blocks that only act at simulation time and must not
# invalidate the build caches: the modal-switch penalty is read in
# send_shipment when a link is rerouted, never during network, agent or route
# construction (a sensitivity on it re-uses every cache).
_STAGE_EXCLUDED_SUBKEYS = {"logistics": ("switching_costs", "bulk_relief")}   # bulk_relief: read by the capacity gate only (6 Oct 2026)


def _without_subkeys(key: str, value):
    drop = _STAGE_EXCLUDED_SUBKEYS.get(key)
    if drop and isinstance(value, dict):
        return {k: v for k, v in value.items() if k not in drop}
    return value


def _git_sha() -> str | None:
    """Return the current git HEAD SHA, or None if not in a git repo."""
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL,
            cwd=Path(__file__).resolve().parent,
            timeout=2,
        )
        return out.decode().strip()
    except (FileNotFoundError, subprocess.CalledProcessError,
            subprocess.TimeoutExpired):
        return _git_sha_from_files()


def _git_sha_from_files() -> str | None:
    """HEAD read from the .git folder itself (the cluster jobs have no git binary on their PATH, which left
    git_sha null in every run fingerprint to 12 Oct 2026)."""
    here = Path(__file__).resolve()
    for parent in [here] + list(here.parents):
        git_dir = parent / ".git"
        if git_dir.is_dir():
            try:
                head = (git_dir / "HEAD").read_text().strip()
                if not head.startswith("ref:"):
                    return head
                ref = head.split(":", 1)[1].strip()
                ref_file = git_dir / ref
                if ref_file.exists():
                    return ref_file.read_text().strip()
                packed = git_dir / "packed-refs"
                if packed.exists():
                    for line in packed.read_text().splitlines():
                        parts = line.split()
                        if len(parts) == 2 and parts[1] == ref:
                            return parts[0]
            except OSError:
                return None
            return None
    return None


def _path_str(value) -> str | None:
    """Coerce a filepath-shaped value to a string for the fingerprint."""
    if value is None:
        return None
    return str(value)


@functools.lru_cache(maxsize=128)
def _content_sha(path_str: str, size: int, mtime_ns: int) -> str:
    """sha256 of a file's content. The (size, mtime_ns) arguments only key
    the per-process cache so each file is read once per run, not per stage;
    the hash itself is pure content."""
    h = hashlib.sha256()
    with open(path_str, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _file_signature(value) -> dict | None:
    """Path + content signature of one data input (KI-47 fix, 3 Nov 2026).

    The path alone missed same-name edits twice; sha256 + size catches
    them and ignores mtime churn (OneDrive sync, git checkout). A missing
    path is recorded as such — a config pointing at a file that appears
    later must not reuse caches built without it. A directory is signed
    by the sorted manifest of its files' (relative path, size, sha256).
    """
    if value is None:
        return None
    p = Path(str(value))
    sig: dict = {"path": str(value)}
    try:
        if p.is_file():
            st = p.stat()
            sig["size"] = st.st_size
            sig["sha256"] = _content_sha(str(p), st.st_size, st.st_mtime_ns)
        elif p.is_dir():
            h = hashlib.sha256()
            n = 0
            for q in sorted(p.rglob("*")):
                if not q.is_file():
                    continue
                st = q.stat()
                h.update(str(q.relative_to(p)).encode())
                h.update(str(st.st_size).encode())
                h.update(_content_sha(str(q), st.st_size, st.st_mtime_ns).encode())
                n += 1
            sig["dir_files"] = n
            sig["sha256"] = h.hexdigest()
        else:
            sig["missing"] = True
    except OSError as exc:
        logging.warning(f"Could not hash fingerprint input {p}: {exc}")
        sig["unreadable"] = True
    return sig


def build_fingerprint(config: dict, *, criticality_duration: int | None = None) -> dict:
    """Return the fingerprint payload for the current run.

    *criticality_duration* is passed explicitly by the criticality path
    (so we don't have to peek into the already-parsed criticality
    sub-dict here); plain disruption/initial-state provenance stamps
    leave it None.
    """
    filepaths = config.get("filepaths") or {}
    keys = WATERMARKED_CONFIG_KEYS
    if criticality_duration is not None:
        keys = tuple(k for k in keys if k not in _NOT_IN_CRITICALITY_FINGERPRINT)
    payload = {
        "version": __version__,
        "git_sha": _git_sha(),
        "criticality_duration": criticality_duration,
        "config": {k: config.get(k) for k in keys},
        "filepaths": {k: _file_signature(filepaths.get(k))
                      for k in WATERMARKED_FILEPATH_KEYS},
    }
    # Export bans (18 Nov 2026) are recorded in the run provenance - the only scenario record
    # of a Monte-Carlo run, which writes no parameters.yaml. Added only when present, so
    # every fingerprint without an export ban keeps its hash (criticality resume subfolders).
    # Not a stage-cache key: a ban acts at run time and changes no build.
    export_bans = [d for d in (config.get("disruptions") or [])
                   if isinstance(d, dict) and d.get("type") == "export_ban"]
    if export_bans:
        payload["export_bans"] = export_bans
    # Per-firm spare capacity and exogenous price paths (Hormuz Q63, 24 Nov 2026): run provenance,
    # added only when set (as the export bans), so every other fingerprint keeps its hash. Neither is
    # a stage-cache key: both are applied after the caches are loaded.
    for key in ("utilization_rate_by_region_sector", "exogenous_price_paths"):
        if config.get(key):
            payload[key] = config[key]
    return payload


def fingerprint_hash(payload: dict) -> str:
    """Stable sha256 over a fingerprint payload (JSON-canonicalized)."""
    blob = json.dumps(payload, sort_keys=True, default=str).encode()
    return hashlib.sha256(blob).hexdigest()


def save_fingerprint(payload: dict, path: Path) -> None:
    """Write the fingerprint + its hash to *path* as JSON."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    out = {"hash": fingerprint_hash(payload), "payload": payload}
    path.write_text(json.dumps(out, indent=2, sort_keys=True, default=str))


def load_fingerprint(path: Path) -> dict | None:
    """Return the persisted fingerprint dict (with keys ``hash`` and
    ``payload``), or ``None`` if no sidecar exists."""
    path = Path(path)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        logging.warning(f"Could not read fingerprint sidecar {path}: {exc}")
        return None


def diff_fingerprints(prev: dict, current_payload: dict) -> str:
    """Human-readable diff between a persisted fingerprint and the
    current payload, listing only keys whose values changed."""
    prev_payload = prev.get("payload") or {}
    lines = []
    keys = sorted(set(prev_payload) | set(current_payload))
    for k in keys:
        old = prev_payload.get(k)
        new = current_payload.get(k)
        if old == new:
            continue
        if isinstance(old, dict) and isinstance(new, dict):
            sub_keys = sorted(set(old) | set(new))
            for sk in sub_keys:
                if old.get(sk) != new.get(sk):
                    lines.append(f"  {k}.{sk}: was={old.get(sk)!r}  now={new.get(sk)!r}")
        else:
            lines.append(f"  {k}: was={old!r}  now={new!r}")
    return "\n".join(lines) or "  (hashes differ but no key-level diff — check git_sha/version)"

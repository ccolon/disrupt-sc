"""Load YAML configuration and build scoped parameter bundles."""

import logging
import os
from datetime import datetime
from pathlib import Path

import yaml

from disruptsc import paths
from disruptsc.params import TransportParams, SimParams, AgentParams, LogisticsParams

EPSILON = 1e-6
SIMU_TYPES_WITH_EXPORT = ("initial_state", "disruption")


# ---------------------------------------------------------------------------
# YAML loading
# ---------------------------------------------------------------------------

def _merge_dicts(base: dict, overrides: dict):
    """Recursively merge overrides into base (mutates base)."""
    for key, val in overrides.items():
        if key in base and isinstance(base[key], dict) and isinstance(val, dict):
            _merge_dicts(base[key], val)
        else:
            base[key] = val


def load_config(scope: str, parameter_folder: Path = None) -> dict:
    """Load default.yaml, overlay user_defined_<scope>.yaml then .local.yaml.

    Both the shared and the local file are optional. The shared file
    (``user_defined_<scope>.yaml``) is committed; the local file
    (``user_defined_<scope>.local.yaml``) is gitignored and overlays the
    shared one. If neither exists, only defaults are used.
    """
    parameter_folder = parameter_folder or paths.PARAMETER_FOLDER

    with open(parameter_folder / "default.yaml", "r") as f:
        config = yaml.safe_load(f)

    user_file = parameter_folder / f"user_defined_{scope}.yaml"
    local_file = parameter_folder / f"user_defined_{scope}.local.yaml"

    for candidate, label in ((user_file, "user-defined"),
                              (local_file, "local override")):
        if os.path.exists(candidate):
            logging.info(f"Loading {label} parameters for {scope}: {candidate.name}")
            with open(candidate, "r") as f:
                overrides = yaml.safe_load(f)
            if overrides:
                _merge_dicts(config, overrides)

    if not user_file.exists() and not local_file.exists():
        logging.info(
            f"No user-defined or local parameter file for {scope}; using defaults"
        )

    # Final overlay from DISRUPT_SC_EXTRA_CONFIG (a YAML file path): lets
    # cluster batch tasks inject per-task parameters (e.g. a criticality
    # edge chunk) without touching the shared config files.
    extra = os.environ.get("DISRUPT_SC_EXTRA_CONFIG")
    if extra:
        if not os.path.exists(extra):
            raise FileNotFoundError(f"DISRUPT_SC_EXTRA_CONFIG points to a "
                                    f"missing file: {extra}")
        logging.info(f"Loading extra config overlay: {extra}")
        with open(extra, "r") as f:
            overrides = yaml.safe_load(f)
        if overrides:
            _merge_dicts(config, overrides)

    config["scope"] = scope
    if config.get("events") and not config.get("disruptions"):
        logging.warning("'events' is deprecated; use 'disruptions' instead.")
        config["disruptions"] = config["events"]

    # Resolve filepaths to absolute. Plain relative values resolve against the
    # scope's data folder; a "repo:" prefix resolves against the code-repo root
    # instead (for inputs committed with the code) and a "studies:" prefix
    # against the studies repository (e.g. the input-criticality matrix of a
    # study); absolute values pass through unchanged.
    for key, val in config.get("filepaths", {}).items():
        if val and val != "None":
            resolved = resolve_repo_prefix(val)
            if resolved is not val:
                config["filepaths"][key] = Path(resolved)
            else:
                config["filepaths"][key] = paths.get_data_path(scope) / val
        else:
            config["filepaths"][key] = None

    return config


def resolve_repo_prefix(value):
    """Resolve a ``repo:<relpath>`` or ``studies:<relpath>`` string.

    ``repo:`` resolves against the code-repo root, ``studies:`` against the
    studies repository (``DISRUPT_SC_STUDIES``, else the folder
    ``disrupt-sc-studies`` next to the code repo) — e.g.
    ``studies:earthquake/additional_data/earthquake_shock_modelready.csv``.
    Any other value is returned unchanged (identity preserved, so callers can
    detect whether resolution happened).

    Study files were under ``studies/`` of the code repo until 18 Nov 2026: a
    ``repo:studies/<relpath>`` value whose file is not in the code repo is
    read as ``studies:<relpath>``, so older configuration files keep working.
    """
    if isinstance(value, str) and value.startswith("studies:"):
        return str(paths.get_studies_root() / value[len("studies:"):])
    if isinstance(value, str) and value.startswith("repo:"):
        rel = value[len("repo:"):]
        in_repo = paths.ROOT_FOLDER / rel
        if rel.startswith("studies/") and not in_repo.exists():
            return str(paths.get_studies_root() / rel[len("studies/"):])
        return str(in_repo)
    return value


# ---------------------------------------------------------------------------
# Build param bundles from config dict
# ---------------------------------------------------------------------------

def _parse_sector_list(raw) -> tuple:
    """``sectors_to_exclude`` as a tuple of sector codes.

    YAML parses an unquoted ``None`` as the STRING "None" (only null/~ are
    null), and ``tuple("None")`` is ``('N', 'o', 'n', 'e')`` - which silently
    excluded every sector literally named ``N`` (ICIO: administrative and
    support services) from every scope built on the shipped default.yaml
    (Romania 2026-08/09 runs, EU smoke run 20260903_072310). Accept
    None/"None"/"none"/"" as empty and reject a bare string otherwise, so a
    typo cannot become a per-character sector filter again."""
    if raw is None:
        return ()
    if isinstance(raw, str):
        if raw.strip().lower() in ("", "none", "null", "~"):
            return ()
        raise ValueError(
            f"sectors_to_exclude must be a list of sector codes (got the string {raw!r})"
        )
    return tuple(str(s) for s in raw)


def _parse_country_attachment(raw) -> str:
    """Validate ``country_attachment``: 'roads' (legacy, nearest road node)
    or 'any' (nearest node of any mode, so sea-placed blocs attach to the
    maritime layer). Typos raise instead of silently keeping the legacy rule."""
    return _parse_attachment(raw, "country_attachment")


def _parse_attachment(raw, key: str) -> str:
    value = str(raw).strip().lower()
    if value not in ("roads", "any"):
        raise ValueError(f"{key} must be 'roads' or 'any' (got {raw!r})")
    return value


_LEGACY_CAPACITY_MODES = ("gradual", "binary")
_LEGACY_CAPACITY_BRANCH = "legacy/v2-capacity-routing"


def _parse_capacity_constraint(raw) -> bool:
    """``capacity_constraint`` as a bool.

    On-off since 21 Sep 2026: the capacities named in transport_capacity_overrides
    are enforced by the within-step gate, with no cost multiplier. The former
    'gradual' / 'binary' modes (congestion-adjusted cost labels, capacity-aware
    initial assignment) live on the ``legacy/v2-capacity-routing`` branch and
    RAISE here rather than silently mapping to the new mechanism. Unknown values
    raise too — a typo on a scientifically active switch must fail loudly.
    """
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return False
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("off", "disabled", "false", "no"):
            return False
        if low in ("on", "enabled", "true", "yes"):
            return True
        if low in _LEGACY_CAPACITY_MODES:
            raise ValueError(
                f"capacity_constraint: {raw!r} was retired on 21 Sep 2026 (the capacity gate "
                f"is on-off: set true/false); the {raw!r} code path is archived on the "
                f"{_LEGACY_CAPACITY_BRANCH} branch - see docs/architecture/transport-capacity.md"
            )
    raise ValueError(f"capacity_constraint must be true or false (got {raw!r})")


# Keys of the retired capacity-aware routing (21 Sep 2026). They RAISE rather
# than warn: a config still carrying them expects behaviour that no longer
# exists (multi-route plans, LP assignment, per-mode placeholder capacities).
_REMOVED_TOP_LEVEL_KEYS = {
    "default_transport_capacity": (
        "replaced by cargo_mode_eligibility ({mode: [cargo types]}, the former zeros) - "
        "capacities exist only where transport_capacity_overrides names an edge"),
    "capacity_routing_max_iterations": "the capacity-aware initial assignment was retired",
}
_REMOVED_LOGISTICS_KEYS = (
    "initial_route_assignment", "chunk_size",
    "route_candidate_count", "route_candidate_stretch", "route_candidate_overlap",
    "lp_route_candidate_count", "lp_route_candidate_stretch", "lp_route_candidate_overlap",
    "lp_overcapacity_limit",
)


def _reject_removed_capacity_keys(config: dict) -> None:
    for key, why in _REMOVED_TOP_LEVEL_KEYS.items():
        if key in config:
            raise ValueError(
                f"config key '{key}' was removed on 21 Sep 2026: {why}. Delete it "
                f"(the old behaviour is on the {_LEGACY_CAPACITY_BRANCH} branch)."
            )
    logistics = config.get("logistics") or {}
    present = [k for k in _REMOVED_LOGISTICS_KEYS if k in logistics]
    if present:
        raise ValueError(
            f"logistics keys {present} belong to the retired capacity-aware routing "
            f"(chunked heuristic, candidate-path LP, edge LP; 21 Sep 2026). Delete them "
            f"(the old behaviour is on the {_LEGACY_CAPACITY_BRANCH} branch)."
        )


def _parse_cargo_mode_eligibility(raw) -> dict:
    """``cargo_mode_eligibility`` as {mode: [cargo types]} (shape check only; the
    cargo types are validated against the scope's when the network is built)."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"cargo_mode_eligibility must be a mapping mode -> [cargo types] (got {raw!r})")
    out = {}
    for mode, allowed in raw.items():
        if isinstance(allowed, str):
            allowed = [allowed]
        if allowed is None:
            allowed = []
        if not isinstance(allowed, (list, tuple)):
            raise ValueError(f"cargo_mode_eligibility['{mode}'] must be a list of cargo types (got {allowed!r})")
        out[str(mode)] = [str(a) for a in allowed]
    return out


def _parse_own_region_modes(raw) -> dict:
    """``own_region_modes`` as {cargo type: [modes]} (shape check only; cargo types, modes and the
    edges' regions are validated when the network is built)."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"own_region_modes must be a mapping cargo type -> [modes] (got {raw!r})")
    out = {}
    for cargo, modes in raw.items():
        if isinstance(modes, str):
            modes = [modes]
        if not isinstance(modes, (list, tuple)) or not modes:
            raise ValueError(f"own_region_modes['{cargo}'] must be a non-empty list of modes (got {modes!r})")
        out[str(cargo)] = sorted(str(m) for m in modes)
    return out


def _parse_sector_supplier_draw(raw) -> dict:
    """``sector_supplier_draw`` as {sector: {"nb_suppliers": "all" | number >= 1,
    "weight_localization": number >= 0}}; either key may be left out (the global value)."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"sector_supplier_draw must be a mapping sector -> rule (got {raw!r})")
    out = {}
    for sector, rule in raw.items():
        if not isinstance(rule, dict) or not rule:
            raise ValueError(f"sector_supplier_draw['{sector}'] must be a mapping (got {rule!r})")
        unknown = set(rule) - {"nb_suppliers", "weight_localization"}
        if unknown:
            raise ValueError(f"sector_supplier_draw['{sector}']: unknown key(s) {sorted(unknown)}")
        r = {}
        if "nb_suppliers" in rule:
            nb = rule["nb_suppliers"]
            if nb != "all" and (isinstance(nb, bool) or not isinstance(nb, (int, float)) or nb < 1):
                raise ValueError(f"sector_supplier_draw['{sector}'].nb_suppliers must be 'all' or a number >= 1 "
                                 f"(got {nb!r})")
            r["nb_suppliers"] = nb
        if "weight_localization" in rule:
            w = rule["weight_localization"]
            if isinstance(w, bool) or not isinstance(w, (int, float)) or w < 0:
                raise ValueError(f"sector_supplier_draw['{sector}'].weight_localization must be a number >= 0 "
                                 f"(got {w!r})")
            r["weight_localization"] = float(w)
        out[str(sector)] = r
    return out


def _parse_inventory_targets_by_region(raw) -> dict:
    """``inventory_duration_targets_by_region`` as {region: {input id | sector | type: days}}.

    Shape and values are checked here (a number >= 0 of DAYS per key); whether a region
    or a key matches any agent is logged when the targets are applied (load_inventories),
    since the agents do not exist yet. None / {} = off."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"inventory_duration_targets_by_region must be a mapping region -> "
                         f"{{input or type: days}} (got {raw!r})")
    out = {}
    for region, entry in raw.items():
        if not isinstance(entry, dict) or not entry:
            raise ValueError(f"inventory_duration_targets_by_region['{region}'] must be a non-empty mapping "
                             f"input id / sector / type -> days (got {entry!r})")
        clean = {}
        for key, days in entry.items():
            if isinstance(days, bool) or not isinstance(days, (int, float)) or not days >= 0:
                raise ValueError(f"inventory_duration_targets_by_region['{region}']['{key}'] must be a number "
                                 f"of days >= 0 (got {days!r})")
            clean[str(key)] = float(days)
        out[str(region)] = clean
    return out


def _parse_utilization_overrides(raw) -> dict:
    """``utilization_rate_by_region_sector`` as {region_sector | sector: u}, 0 < u <= 1 (KI-92).

    Whether a key matches any firm is logged when the rates are applied (run.py
    _configure_firms). None / {} = off."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"utilization_rate_by_region_sector must be a mapping region_sector or sector -> "
                         f"utilization rate (got {raw!r})")
    out = {}
    for key, u in raw.items():
        if isinstance(u, bool) or not isinstance(u, (int, float)) or not 0.0 < u <= 1.0:
            raise ValueError(f"utilization_rate_by_region_sector['{key}'] must be a number in (0, 1] (got {u!r})")
        out[str(key)] = float(u)
    return out


def _parse_price_paths(raw) -> dict:
    """``exogenous_price_paths`` as {sector | region_sector: {step: multiplier > 0}}, steps sorted (Hormuz Q63).

    None / {} = off."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"exogenous_price_paths must be a mapping sector or region_sector -> {{step: multiplier}} "
                         f"(got {raw!r})")
    out = {}
    for key, path in raw.items():
        if not isinstance(path, dict) or not path:
            raise ValueError(f"exogenous_price_paths['{key}'] must be a non-empty mapping step -> multiplier "
                             f"(got {path!r})")
        clean = {}
        for step, m in path.items():
            if isinstance(m, bool) or not isinstance(m, (int, float)) or not m > 0:
                raise ValueError(f"exogenous_price_paths['{key}'][{step!r}] must be a number > 0 (got {m!r})")
            clean[int(step)] = float(m)
        out[str(key)] = dict(sorted(clean.items()))
    return out


def resolve_keyed(mapping: dict, region_sector: str, sector: str, default=None):
    """The value of *mapping* for a firm: its region_sector key first, then its sector, else *default*."""
    if region_sector in mapping:
        return mapping[region_sector]
    return mapping.get(sector, default)


def price_factor(path: dict, time_step: int) -> float:
    """Multiplier of a piecewise-constant price path at *time_step* (1 before its first step)."""
    m = 1.0
    for step, value in path.items():
        if step > time_step:
            break
        m = value
    return m


def _parse_monitored_edges(raw) -> tuple:
    """``monitored_edges`` as a tuple of edge names (reporting only, Hormuz A26, 18 Nov 2026).

    A list of names of the 'name' column of the GeoPackage layers; the logistics report
    covers them on top of the edges named in transport_capacity_overrides, without giving
    them a capacity. A bare string raises (it would be read as one name per character, the
    sectors_to_exclude trap); whether each name matches an edge is checked when the
    network exists (run.py) and in validate-inputs. None / [] = none."""
    if raw is None:
        return ()
    if isinstance(raw, str) or not isinstance(raw, (list, tuple)):
        raise ValueError(f"monitored_edges must be a list of edge names (got {raw!r})")
    out = []
    for name in raw:
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"monitored_edges: every entry must be a non-empty edge name (got {name!r})")
        if name not in out:
            out.append(name)
    return tuple(out)


_DAYS_PER_TIMESTEP = {"day": 1, "week": 7, "month": 30, "year": 365}


def days_per_timestep(time_resolution: str) -> float:
    """Calendar days in one model time step (for day<->step unit conversion)."""
    return float(_DAYS_PER_TIMESTEP.get(time_resolution, 7))


_REMOVED_CUTOFFS = (
    "cutoff_sector_output", "cutoff_sector_demand", "combine_sector_cutoff",
    "cutoff_firm_output", "cutoff_household_demand",
    "min_nb_firms_per_sector", "pop_density_cutoff", "pop_cutoff",
    "local_demand_cutoff", "io_cutoff",
)


# Keys that were parsed but never consumed by the v2 runtime — setting them
# has no effect. Kept here so old configs surface a warning instead of a
# silent no-op.
_INERT_KEYS = (
    "congestion", "mc_caching", "logging_level", "flow_data",
    "route_optimization_weight", "admin",
)
_INERT_LOGISTICS_KEYS = ("variability", "variability_coef")


def _warn_removed_cutoff_params(config: dict) -> None:
    """Surface old cutoff keys that are silently ignored under flow_coverage."""
    present = [k for k in _REMOVED_CUTOFFS if k in config]
    if present:
        logging.warning(
            f"The following config keys are no longer used (replaced by "
            f"flow_coverage): {present}. Remove them from your YAML."
        )
    inert = [k for k in _INERT_KEYS if k in config]
    inert += [f"logistics.{k}" for k in _INERT_LOGISTICS_KEYS
              if k in (config.get("logistics") or {})]
    if inert:
        logging.warning(
            f"The following config keys have NO effect in v2 and are ignored: "
            f"{inert}. Remove them from your YAML."
        )


def _validated_flow_coverage(config: dict) -> float:
    """flow_coverage is the cumulative flow-coverage fraction in (0, 1].

    A single quantile knob: per-buyer and per-supplier top cells are
    kept until cumulative share ≥ flow_coverage; the union defines the
    agent and link sets. Replaces input_coverage / cutoff_sector_output /
    cutoff_sector_demand / cutoff_firm_output / cutoff_household_demand /
    combine_sector_cutoff.

    For backward compatibility, falls back to `input_coverage` if
    `flow_coverage` is absent — that lets old configs keep running while
    they get migrated.
    """
    raw = config.get("flow_coverage")
    if raw is None:
        legacy = config.get("input_coverage")
        if legacy is not None:
            logging.warning(
                "`input_coverage` is deprecated; rename it to `flow_coverage`. "
                "Using the old value for now."
            )
            raw = legacy
        else:
            raw = 0.95
    f = float(raw)
    if not (0 < f <= 1):
        raise ValueError(
            f"flow_coverage must be in (0, 1] (got {f}). "
            f"Typical values are 0.7–0.99."
        )
    return f


def build_params(config: dict) -> tuple[TransportParams, SimParams, AgentParams, LogisticsParams]:
    """Build frozen parameter bundles from a raw config dict."""
    logistics = config.get("logistics", {})
    _reject_removed_capacity_keys(config)
    cap_enabled = _parse_capacity_constraint(config.get("capacity_constraint", False))

    rationing_mode = config.get("rationing_mode", "equal")
    if rationing_mode not in ("equal", "household_first", "need_first"):
        raise ValueError(
            f"rationing_mode must be 'equal', 'household_first' or 'need_first' (got {rationing_mode!r})"
        )

    transport_params = TransportParams(
        with_transport=config.get("with_transport", True),
        transport_to_households=config.get("transport_to_households", True),
        capacity_constraint_enabled=cap_enabled,
        cargo_mode_eligibility=_parse_cargo_mode_eligibility(config.get("cargo_mode_eligibility")),
        rationing_mode=rationing_mode,
        use_route_cache=config.get("use_route_cache", True),
        switching_costs=logistics.get("switching_costs", {"modal_switch": 0.15, "port_switch": 0.05}),
        bulk_relief=dict(logistics.get("bulk_relief") or {}),
        price_increase_threshold=config.get("price_increase_threshold", 2.0),
        delivered_price_increase_threshold=config.get("delivered_price_increase_threshold"),
        sectors_no_transport=tuple(config.get("sectors_no_transport_network",
                                              ["utility", "transport", "trade", "services", "service", "construction"])),
        countries_no_transport=tuple(config.get("countries_no_transport") or ()),
        country_attachment=_parse_country_attachment(config.get("country_attachment", "roads")),
        agent_attachment=_parse_attachment(config.get("agent_attachment", "any"), "agent_attachment"),
        use_cargo_types=bool(config.get("use_cargo_types", True)),
        monetary_units=config.get("monetary_units_in_model", "mUSD"),
        own_region_modes=_parse_own_region_modes(config.get("own_region_modes")),
    )

    sim_params = SimParams(
        t_final=config.get("t_final", 10),
        epsilon_stop=float(config.get("epsilon_stop_condition", 1e-3)),
        time_resolution=config.get("time_resolution", "week"),
        simulation_type=config.get("simulation_type", "initial_state"),
        mc_repetitions=config.get("mc_repetitions", 0) or 0,
        propagate_input_price_change=config.get("propagate_input_price_change", True),
        adaptive_inventories=config.get("adaptive_inventories", False),
        adaptive_supplier_weight=config.get("adaptive_supplier_weight", False),
        capacity_constrained_orders=config.get("capacity_constrained_orders", False),
        input_constrained_orders=bool(config.get("input_constrained_orders", False)),
        time_to_activate_idle_capital=config.get("time_to_activate_idle_capital", 30.0),
        exogenous_price_paths=_parse_price_paths(config.get("exogenous_price_paths")),
        sensitivity=config.get("sensitivity") or {},
        export_link_data=bool(config.get("export_link_data", True)),
        export_inventory_data=bool(config.get("export_inventory_data", True)),
        export_trade_by_region_sector=bool(config.get("export_trade_by_region_sector", False)),
        export_logistics_every_step=bool(config.get("export_logistics_every_step", False)),
        export_edge_flows_every_step=bool(config.get("export_edge_flows_every_step", False)),
        monitored_edges=_parse_monitored_edges(config.get("monitored_edges")),
        seed=(int(config["seed"]) if config.get("seed") is not None else None),
    )

    # Warn loudly about removed legacy params so existing configs surface them.
    _warn_removed_cutoff_params(config)

    agent_params = AgentParams(
        flow_coverage=_validated_flow_coverage(config),
        nb_suppliers_per_input=config.get("nb_suppliers_per_input", 1),
        weight_localization_firm=config.get("weight_localization_firm", 1.0),
        weight_localization_household=config.get("weight_localization_household", 4.0),
        weight_localization_import=config.get("weight_localization_import", 0.0),
        sector_supplier_draw=_parse_sector_supplier_draw(config.get("sector_supplier_draw")),
        per_sector_import_links=config.get("per_sector_import_links", False),
        utilization_rate=config.get("utilization_rate", 0.8),
        utilization_rate_by_region_sector=_parse_utilization_overrides(
            config.get("utilization_rate_by_region_sector")),
        critical_input_threshold=config.get("critical_input_threshold", 0.0),
        inventory_duration_targets=config.get("inventory_duration_targets", {}),
        inventory_duration_targets_by_region=_parse_inventory_targets_by_region(
            config.get("inventory_duration_targets_by_region")),
        # Household buffers are a separate, retail/pantry-calibrated scheme (NOT the
        # firm map). Falls back to the storable/non-storable default in params.py
        # when the config omits it. (The legacy 'household_inventory_duration_target'
        # key was never read; this wires it up.)
        household_inventory_duration_targets=(
            config.get("household_inventory_duration_target")
            or AgentParams.__dataclass_fields__["household_inventory_duration_targets"].default_factory()),
        # inventory_restoration_time is given in DAYS in config; convert to time steps.
        inventory_restoration_time=config.get("inventory_restoration_time", 30.0)
        / days_per_timestep(config.get("time_resolution", "week")),
        enable_household_inventories=config.get("enable_household_inventories", False),
        firm_data_type=config.get("firm_data_type", "mrio"),
        sectors_to_include=config.get("sectors_to_include", "all"),
        sectors_to_exclude=_parse_sector_list(config.get("sectors_to_exclude")),
        countries_to_include=config.get("countries_to_include", "all"),
        explicit_service_firm=config.get("explicit_service_firm", True),
        monetary_units_in_model=config.get("monetary_units_in_model", "mUSD"),
        monetary_units_in_data=config.get("monetary_units_in_data", "mUSD"),
        capital_to_value_added_ratio=config.get("capital_to_value_added_ratio", 3.0),
        country_transport_share=config.get("country_transport_share", 0.2),
        # Was declared on AgentParams and used as the firm transport-share
        # fallback, but never wired to the config — the YAML value was
        # silently ignored (its sibling country_transport_share was wired).
        firm_transport_share=config.get("firm_transport_share", 0.2),
    )

    logistics_params = LogisticsParams(
        speeds=logistics.get("speeds", {}),
        basic_cost=logistics.get("basic_cost", {}),
        switching_costs=logistics.get("switching_costs", {}),
        dwell_times=logistics.get("dwell_times", {}),
        loading_fees=logistics.get("loading_fees", {}),
        border_crossing_fees=logistics.get("border_crossing_fees", {}),
        border_crossing_times=logistics.get("border_crossing_times", {}),
        cost_of_time=logistics.get("cost_of_time", 0.49),
        name_specific=logistics.get("name-specific", {}),
        sector_to_cargo_type=logistics.get("sector_to_cargo_type", {}),
    )

    return transport_params, sim_params, agent_params, logistics_params


# ---------------------------------------------------------------------------
# Output folder setup
# ---------------------------------------------------------------------------

def setup_output(config: dict, sim_params: SimParams) -> Path | None:
    """Create timestamped output folder. Returns None if no export needed."""
    if not config.get("export_files", False):
        return None
    if sim_params.simulation_type not in SIMU_TYPES_WITH_EXPORT:
        return None
    if sim_params.is_monte_carlo:
        return None

    scope = config["scope"]
    output_dir = paths.OUTPUT_FOLDER / scope
    output_dir.mkdir(parents=True, exist_ok=True)
    export_folder = output_dir / datetime.now().strftime("%Y%m%d_%H%M%S")
    export_folder.mkdir()

    # Save config snapshot
    with open(export_folder / "parameters.yaml", "w") as f:
        yaml.dump(config, f, default_flow_style=False)

    return export_folder


_LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_RUN_LOG_HANDLER: "logging.Handler | None" = None


def setup_logging(level: str = "info"):
    """Configure console logging."""
    logger = logging.getLogger()
    if logger.hasHandlers():
        logger.handlers.clear()
    logger.setLevel(logging.DEBUG)

    formatter = logging.Formatter(_LOG_FORMAT)
    console = logging.StreamHandler()
    console.setLevel(logging.DEBUG if level == "debug" else logging.INFO)
    console.setFormatter(formatter)
    logger.addHandler(console)


def attach_run_log(export_folder) -> None:
    """Mirror the log into ``<export_folder>/exp.log`` (DEBUG level).

    Restores the v1 behavior of archiving each run's log with its outputs —
    without it, the provenance of an exported run lives only in terminal
    scrollback. Replaces the handler from any previous run in this process,
    so programmatic drivers calling ``execute()`` in a loop never accumulate
    handlers.
    """
    global _RUN_LOG_HANDLER
    detach_run_log()
    handler = logging.FileHandler(Path(export_folder) / "exp.log", encoding="utf-8")
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    logging.getLogger().addHandler(handler)
    _RUN_LOG_HANDLER = handler


def detach_run_log() -> None:
    global _RUN_LOG_HANDLER
    if _RUN_LOG_HANDLER is not None:
        logging.getLogger().removeHandler(_RUN_LOG_HANDLER)
        _RUN_LOG_HANDLER.close()
        _RUN_LOG_HANDLER = None

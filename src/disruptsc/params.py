"""Scoped, frozen parameter bundles for DisruptSC v2."""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class TransportParams:
    """Parameters that govern transport and delivery behavior."""
    with_transport: bool = True
    transport_to_households: bool = True
    # Transport capacities (transport_capacity_overrides, by edge name) are
    # enforced by the within-step capacity gate (run_pipeline/capacity_gate.py):
    # on-off, no cost multiplier, one rationing rule. Off = capacities ignored.
    capacity_constraint_enabled: bool = False
    # {mode: [cargo types]} - which cargo may use which mode (no bulk by air,
    # only liquid bulk in pipelines); a mode not listed takes every cargo.
    cargo_mode_eligibility: dict = field(default_factory=dict)
    rationing_mode: str = "equal"
    use_route_cache: bool = True
    switching_costs: dict = field(default_factory=lambda: {"modal_switch": 0.15, "port_switch": 0.05})
    # Bounded substitution for the cargo classes whose modal switch is prohibitive
    # (6 Oct 2026, review OR2): after the capacity gate, the cut shares of these
    # classes that found no acceptable route may complete a switch to the listed
    # modes at *penalty* (a fraction of the normal freight bill), up to *weekly_tons*
    # in the step, allocated pro rata when the candidates exceed the ceiling (the
    # gate's own convention). {} = no relief, the rule of every run before that
    # date (a ceiling of zero). Keys: weekly_tons, cargo_types, modes, penalty.
    bulk_relief: dict = field(default_factory=dict)
    price_increase_threshold: float | None = 2.0  # None = no threshold
    # Optional give-up rule on the DELIVERED price instead of the freight bill:
    # drop a delivery when transport_share x relative transport-cost increase
    # exceeds this fraction (0.5 = the delivered price would rise by more than
    # half). A tripled freight bill on goods whose transport is 3% of value is
    # a 6% price rise that shippers pay (Rhine 2026: x5 rates were paid); the
    # legacy rule drops it. None = legacy rule only.
    delivered_price_increase_threshold: float | dict | None = None  # scalar, or {product_type|cargo_type: x, default: x}
    sectors_no_transport: tuple = ("utility", "transport", "trade", "services", "service", "construction")
    countries_no_transport: tuple = ()
    # Where external Country agents attach to the transport network:
    # "roads" (legacy) snaps every country point to the nearest ROAD node, so
    # a maritime partner enters at one fixed port; "any" snaps to the nearest
    # node of any mode, letting a Point placed at sea attach to the maritime
    # layer so that the port of entry is chosen by routing per OD pair
    # (continental scopes: one "Americas" bloc served through Rotterdam,
    # Le Havre or Algeciras depending on the buyer).
    country_attachment: str = "roads"
    # Where firms and households attach to the network: "any" (legacy: nearest
    # node of any mode) or "roads" (nearest ROAD node - first/last mile by
    # road, rail/barge reached through the multimodal connectors). On a
    # trunk-only network (EU TEN-T) "any" put 46% of firm output directly on
    # rail nodes and 12% on waterway/maritime nodes, shipping by rail or barge
    # with no access leg and no transfer cost.
    agent_attachment: str = "any"
    # When False, all shipments are tagged with a single cargo type
    # ("any") and the routing pipeline runs Dijkstra/LP once instead of
    # once per cargo type. Useful for studies without pipelines or other
    # per-cargo-type infrastructure. When True, cargo types are derived
    # from sector_to_cargo_type as before.
    use_cargo_types: bool = True
    monetary_units: str = "mUSD"
    # {cargo type: [modes]} - the cargo may use an edge of a listed mode only when
    # the edge's 'region' is its supplier's or its buyer's region (Hormuz Q86,
    # KI-106, 9 Dec 2026: crude landed at Ras Tanura took Saudi Arabia's East-West
    # pipeline to Yanbu). {} = no rule.
    own_region_modes: dict = field(default_factory=dict)


@dataclass(frozen=True)
class SimParams:
    """Parameters that govern the simulation run."""
    t_final: int = 10
    epsilon_stop: float = 1e-3
    time_resolution: str = "week"
    simulation_type: str = "initial_state"
    mc_repetitions: int = 0
    propagate_input_price_change: bool = True
    adaptive_inventories: bool = False
    adaptive_supplier_weight: bool = False
    # When True, firms cap input orders at current production capacity (a
    # capacity-destroyed firm stops over-ordering inputs it cannot process).
    capacity_constrained_orders: bool = False
    # When True, a firm held back by a binding input orders its other inputs only for the
    # output its inputs allow (KI-90); the binding inputs are still ordered for the target.
    input_constrained_orders: bool = False
    # Characteristic time (DAYS) to mobilize idle capital into active capacity.
    # Per step at most min(1, days_per_step/tau) of idle can be activated (or
    # active mothballed), so a firm reaches full mobilization in ~tau.
    time_to_activate_idle_capital: float = 30.0
    # Exogenous price paths (Hormuz Q63, 24 Nov 2026): {key: {step: multiplier}}, key = a sector
    # ("Oil") or a region_sector ("SAU_Oil", which wins over the sector). From each listed step
    # on, the firms of that key sell at eq_price x multiplier (piecewise constant, 1 before the
    # first listed step), in place of their input-cost pass-through. Their buyers pass the change
    # on only with propagate_input_price_change. Prices move money, not quantities: households
    # buy fixed baskets (the change shows as extra_spending) and the give-up rule reads transport
    # costs. Empty = off.
    exogenous_price_paths: dict = field(default_factory=dict)
    sensitivity: dict = field(default_factory=dict)
    # Per-file export switches (KI-33): link_data.csv (one row per commercial
    # link and step, 4-6 GB on the EU scope) and inventory_data.csv (one row per
    # firm input and step, 2-3 GB) can be skipped; the other exports stay.
    export_link_data: bool = True
    export_inventory_data: bool = True
    # Reporting-only outputs (Hormuz 2026 node A26, decision Q28; 18 Nov 2026). None of
    # them changes a result: they read the state the step leaves, nothing more.
    # - trade_by_region_sector.csv: per step, the cross-region deliveries summed by
    #   seller region, seller sector and buyer region (quantity = realized_delivery as in
    #   trade_data.csv, tons = delivery_in_tons) - the bilateral split that link_data.csv
    #   carries at GBs per run (KI-33).
    export_trade_by_region_sector: bool = False
    # - logistics_report.csv (and logistics_summary / logistics_top_utilized) at EVERY
    #   step instead of steps 0 and 1 only (KI-73).
    export_logistics_every_step: bool = False
    # - the per-edge flow files transport_edges_with_flows_<t>.geojson at EVERY step
    #   instead of steps 0 and 1 only. Kept apart from the report: each file is the whole
    #   network (about 1 MB a week on the Gulf scope, ~100 MB per 104-week run).
    export_edge_flows_every_step: bool = False
    # - edges the logistics report covers on top of those named in
    #   transport_capacity_overrides, by edge name; no capacity is set on them.
    monitored_edges: tuple = ()
    # Seed both Python's `random` and `numpy.random` before stochastic
    # stages (currently: supply-chain build, Monte-Carlo disruption arrival).
    # None ⇒ no seeding (legacy non-reproducible behavior).
    seed: int | None = None

    @property
    def is_monte_carlo(self) -> bool:
        return self.mc_repetitions >= 1


@dataclass(frozen=True)
class AgentParams:
    """Parameters for agent creation and filtering."""
    # Cumulative flow-coverage fraction in (0, 1]. A single quantile-style
    # knob that decides which agents and bilateral trade cells are kept.
    # Per-buyer top inputs and per-supplier top buyers are unioned; every
    # kept agent retains at least this fraction of its in-flows and
    # out-flows. Replaces the legacy cutoff_*/input_coverage knobs.
    flow_coverage: float = 0.95
    nb_suppliers_per_input: float = 1
    weight_localization_firm: float = 1.0
    weight_localization_household: float = 4.0
    # Distance elasticity of IMPORT sourcing: buyers nearer a partner's gateway
    # tilt their import mix toward that partner (border effect), RAS-rebalanced
    # so national MRIO totals per partner stay exact. 0 = off (national
    # coefficients for every buyer, the legacy behavior).
    weight_localization_import: float = 0.0
    # {sector: {"nb_suppliers": "all" | number, "weight_localization": w}} - a
    # buyer's draw of suppliers of that sector, in place of nb_suppliers_per_input
    # and the buyer's weight_localization (Hormuz Q85, KI-105/KI-107, 9 Dec 2026:
    # crude buyers connect to every field of an origin, shares by field size).
    # {} = the global draw for every sector.
    sector_supplier_draw: dict = field(default_factory=dict)
    # One import link per (buyer, country, product) via per-sector country
    # seller sub-agents - same granularity as exports - instead of one
    # aggregated link per (buyer, country) with dominant-type cargo and the
    # country's average density.
    per_sector_import_links: bool = False
    utilization_rate: float = 0.8
    # Per-firm spare capacity (KI-92, Hormuz Q63, 24 Nov 2026): {key: u in (0, 1]}, key = a
    # region_sector ("SAU_Oil") or a sector ("Oil"); region_sector wins, then sector, then
    # utilization_rate. A firm can raise output up to eq/u (u = 1: no spare capacity). Re-applied
    # on every cache load (run.py _configure_firms), so not an agents cache key. Empty = off.
    utilization_rate_by_region_sector: dict = field(default_factory=dict)
    # Partially-Binding Leontief: inputs below this share of a firm's intermediate
    # cost are non-critical (don't constrain output). 0.0 = strict Leontief.
    critical_input_threshold: float = 0.0
    # Firm INPUT inventories. Storable goods (mfg/ag/trade) ~ inventory-to-sales stock;
    # utility/transport are short (non-storable). service=90 is NOT literal stockpiling
    # (services can't be warehoused) but a reduced-form COPING/resilience duration: firms
    # keep operating through a service-input disruption via contracts, redundancy, degraded
    # operation and substitution the model under-captures. Tested the storability-literal
    # cut to 7d (2026-07-17): it did NOT improve MMI>7 local severity (acute sales DiD -2.9%
    # vs UQ -9.6%) but doubled the SPURIOUS national cascade (control-zone recovery sales
    # -4.9%->-10.9%), so the longer coping-duration value is retained. This is the single
    # dominant inventory lever -- treat it as a sensitivity axis, not a hard number.
    inventory_duration_targets: dict = field(default_factory=lambda: {
        "definition": "per_input_type",
        "values": {"default": 30, "utility": 3, "agriculture": 15,
                   "manufacturing": 30, "service": 90, "services": 90,
                   "trade": 30, "transport": 5},
        "unit": "day",
    })
    # Region-specific stock depths (MC1, Hormuz 2026, 18 Nov 2026): {REGION: {key: days}}
    # overrides the targets above (and the household targets) for the agents located in
    # REGION; key = an input id (SAU_B06), an input sector (B06) or an input type (mining).
    # Strategic stocks differ by country (IEA net-import cover), not by sector alone.
    # {} = off (no agent touched). See init_pipeline.agents.load_inventories.
    inventory_duration_targets_by_region: dict = field(default_factory=dict)
    # In TIME STEPS (the config supplies DAYS; build_params divides by
    # days_per_timestep). 4 steps ≈ the 30-day config default at weekly resolution.
    inventory_restoration_time: float = 4.0
    enable_household_inventories: bool = False
    # Household buffers proxy the retail-shelf + home-pantry stock that the IO
    # framework omits (bought-for-resale is netted out, so B2C links run
    # producer->household with no retailer node). Unlike firms, this is calibrated
    # to *final-consumption* storability, not production buffering: non-storable
    # services/utilities/transport get a token buffer (coping/substitution proxy),
    # construction is investment (0), and only physical goods hold real stock.
    # Keyed on sector_table['type']; see configure_household_inventories.
    household_inventory_duration_targets: dict = field(default_factory=lambda: {
        "definition": "per_input_type",
        "values": {"default": 7, "construction": 0,
                   "service": 3, "transport": 3, "utility": 3, "trade": 3, "mining": 3,
                   "agriculture": 7, "manufacturing": 14, "imports": 14},
        "unit": "day",
    })
    firm_data_type: str = "mrio"
    sectors_to_include: str = "all"
    sectors_to_exclude: tuple = ()
    countries_to_include: str = "all"
    explicit_service_firm: bool = True
    monetary_units_in_model: str = "mUSD"
    monetary_units_in_data: str = "mUSD"
    capital_to_value_added_ratio: float = 3.0
    country_transport_share: float = 0.2
    firm_transport_share: float = 0.2


@dataclass(frozen=True)
class LogisticsParams:
    """Parameters for logistics cost computation."""
    speeds: dict = field(default_factory=lambda: {"roads": 50, "maritime": 35})
    basic_cost: dict = field(default_factory=lambda: {"roads": 0.01, "maritime": 0.001})
    switching_costs: dict = field(default_factory=lambda: {"modal_switch": 0.15, "port_switch": 0.05})
    dwell_times: dict = field(default_factory=dict)
    loading_fees: dict = field(default_factory=dict)
    border_crossing_fees: dict = field(default_factory=dict)
    border_crossing_times: dict = field(default_factory=dict)
    cost_of_time: float | dict = 0.49  # USD/(ton·hour); dict = per cargo type with 'default'
    name_specific: dict = field(default_factory=dict)
    sector_to_cargo_type: dict = field(default_factory=dict)

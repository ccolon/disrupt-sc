"""Firm agent — production, inventory, purchasing, delivery, finance."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import numpy as np

from disruptsc.config import EPSILON
from disruptsc.agents.transport_utils import (
    send_shipment, deliver_without_transport,
)

if TYPE_CHECKING:
    from disruptsc.network.commercial_link import CommercialLink
    from disruptsc.network.sc_network import ScNetwork
    from disruptsc.network.transport_network import TransportNetwork
    from disruptsc.params import TransportParams

# EMA weight for supplier satisfaction (delivery/order fill rate). New signal gets
# this weight, prior satisfaction (1-this). 0.5 ⇒ converges in ~3-4 steps; damps the
# order/deliver oscillation a raw per-step ratio would cause.
SATISFACTION_SMOOTHING = 0.5


@dataclass(eq=False)
class Firm:
    # --- Identity ---
    pid: str
    region: str
    sector: str
    sector_type: str
    region_sector: str
    od_point: int = 0
    name: str = "noname"
    long: float | None = None
    lat: float | None = None
    geometry: object = None
    subregion: str | None = None
    subregions: dict = field(default_factory=dict)
    importance: float = 1.0
    usd_per_ton: float = 2864.0
    monetary_unit_factor: float = 1.0  # multiplier to convert model monetary units to USD
    input_mix: dict[str, float] = field(default_factory=dict)

    # --- Production state ---
    production_capacity: float = 0.0
    current_production_capacity: float = 0.0
    eq_production_capacity: float = 0.0
    utilization_rate: float = 0.8
    # Partially-Binding Leontief: inputs whose share of the firm's total intermediate
    # cost is below this threshold are non-critical and do NOT constrain production
    # (they are still consumed if available). 0.0 = strict Leontief (all inputs bind).
    # Composes with input_criticality: an input below the threshold is non-critical whatever its
    # survey weight (a materiality floor, see produce()); comment corrected 18 Nov 2026 (KI-76).
    critical_input_threshold: float = 0.0
    # Per-input criticality weight (Pichler et al. 2022 adapted Leontief), keyed by
    # input_id: 1.0 = critical (hard Leontief bind), 0.5 = important (soft floor at
    # half of eq output), 0.0 = non-critical (never binds). Empty ⇒ fall back to
    # critical_input_threshold / strict Leontief. Missing key defaults to 1.0.
    input_criticality: dict[str, float] = field(default_factory=dict)
    # Pooling of the same product across regions (Rhine study, 9 Sep 2026): input_id -> pool
    # id. Inputs that share a pool are perfect substitutes: their stocks and coefficients are
    # summed in the production constraint, and the pool's order is split across ALL its
    # suppliers by baseline share x fill-rate signal (adaptive_supplier_weight), so a region
    # that under-delivers loses orders to the others, up to their spare capacity (Guan et al.
    # 2020, Inoue & Todo 2019). Empty = every input its own pool (region-keyed, the rule
    # before 9 Sep 2026). Set by init_pipeline.agents.load_input_pooling for the commodity-like
    # products of the substitutability table; differentiated products and import bundles stay
    # region-keyed.
    input_pools: dict[str, str] = field(default_factory=dict)
    # "region" once init_pipeline.agents.widen_pools_to_region_origins has spread the firm's pooled
    # products over its region's origins (input_pooling.origins: region; KI-89, 22 Nov 2026)
    pool_origins: str = "firm"
    production: float = 0.0
    production_target: float = 0.0
    product_stock: float = 0.0
    eq_production: float = 0.0

    # Production disruption
    production_capacity_reduction: float = 0.0
    remaining_disrupted_time: float = 0.0

    # --- Inventory state ---
    inventory: dict[str, float] = field(default_factory=dict)
    inventory_duration_target: dict[str, float] = field(default_factory=dict)
    inventory_restoration_time: float = 1.0
    input_needs: dict[str, float] = field(default_factory=dict)
    eq_needs: dict[str, float] = field(default_factory=dict)
    purchase_plan: dict[str, float] = field(default_factory=dict)
    # KI-100: the part of purchase_plan that covers this step's input needs (the rest restores stock); sent as
    # link.order_need, read by suppliers rationing with rationing_mode 'need_first'.
    purchase_plan_need: dict[str, float] = field(default_factory=dict)
    purchase_plan_per_input: dict[str, float] = field(default_factory=dict)

    # --- Financial state ---
    eq_price: float = 1.0
    price: float = 1.0
    target_margin: float = 0.2
    transport_share: float = 0.2
    capital_to_value_added_ratio: float = 4.0
    capital_initial: float = 0.0
    active_capital: float = 0.0      # utilized capital -> supports current output
    idle_capital: float = 0.0        # spare capital -> mobilizable (over tau) to boom above eq
    eq_finance: dict = field(default_factory=dict)
    finance: dict = field(default_factory=dict)
    eq_profit: float = 0.0
    profit: float = 0.0
    delta_price_input: float = 0.0
    # Exogenous price (SimParams.exogenous_price_paths, Hormuz Q63): when set, the firm sells at
    # eq_price x this factor, in place of its input-cost pass-through. None = not on a path.
    exogenous_price_factor: float | None = None

    # --- Order / delivery ---
    order_book: dict[str, float] = field(default_factory=dict)
    # KI-100: the need part of each client's order, snapshotted with order_book (rationing_mode 'need_first').
    order_book_need: dict[str, float] = field(default_factory=dict)
    total_order: float = 0.0
    eq_total_order: float = 0.0
    total_input: float = 0.0  # sum of realized deliveries from all suppliers
    rationing: float = 1.0
    reconstruction_demand: float = 0.0       # capital-good output requested for rebuilding this step
    reconstruction_produced: float = 0.0     # output actually allocated to rebuilding this step
    reconstruction_sales: float = 0.0        # revenue for that output (investment-financed, not a client sale)
    imports: float = 0.0                     # inputs received from country agents this step
    input_consumed: float = 0.0              # inputs actually drawn from inventory this step (true intermediate use)
    capital_demanded: float = 0.0            # own capital the firm wants rebuilt (privately) this step
    public_capital_demanded: float = 0.0     # own capital rebuilt publicly (directly) this step
    # Export ban (run_pipeline/disruption.py ExportBan): share of the rationed delivery withheld
    # from buyers in another region, {destination region: share, None: other foreign regions}.
    # Empty = no ban. Set every step by update_export_bans, cleared by set_initial_conditions.
    export_ban_shares: dict = field(default_factory=dict)

    # --- Supplier / client maps (set during init_pipeline) ---
    suppliers: dict = field(default_factory=dict)
    clients: dict = field(default_factory=dict)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def id_str(self) -> str:
        return f"Firm {self.pid} in {self.region} sector {self.sector}"

    # ------------------------------------------------------------------
    # Initialization (called once after agent creation)
    # ------------------------------------------------------------------

    def initialize_production(self, eq_production: float):
        """Set up production state from equilibrium output."""
        self.eq_production = eq_production
        self.production = eq_production
        self.production_target = eq_production
        self.product_stock = 0.0
        self.production_capacity = eq_production / self.utilization_rate if self.utilization_rate > 0 else eq_production
        # Rest at operating capacity (eq). The spare head-room up to
        # production_capacity is held as idle_capital and only reachable by
        # mobilizing it over tau (see adjust_active_capital). The active/idle
        # split is sized in initialize_capital once capital_initial is known.
        self.current_production_capacity = eq_production
        self.eq_production_capacity = self.production_capacity

    def initialize_inventory(self, time_resolution: str):
        """Set up inventory from equilibrium needs and targets."""
        self.eq_needs = {
            input_id: self.input_mix[input_id] * self.eq_production
            for input_id in self.input_mix
        }
        self.input_needs = dict(self.eq_needs)
        # Inventory = needs_per_step * target_duration_in_steps
        # (inventory_duration_target is already in model time-step units)
        # Clamp to at least 1 step so firms can produce at full capacity
        # from t=0 (sub-step targets can't be represented within one step).
        self.inventory = {
            input_id: need * max(self.inventory_duration_target.get(input_id, 1), 1.0)
            for input_id, need in self.eq_needs.items()
        }

    def initialize_finance(self, eq_input_cost: float, eq_other_cost: float,
                           periods_per_year: float = 1.0):
        """Set up financial state from equilibrium values.

        Costs are the intermediate inputs (every kept MRIO input row, transport
        sectors included) and an "other" residual that closes the target margin.
        There is no separate transport line: the firm's freight spending is
        already among its transport-sector inputs, and subtracting
        ``eq_production x transport_share`` on top (as the code did until
        15 Sep 2026) counted the same MRIO cells twice and understated value
        added (KI-38).

        ``periods_per_year`` annualizes the per-time-step value added when sizing
        the capital stock (see ``capital_initial`` below).
        """
        eq_sales = self.eq_production
        self.eq_finance = {
            "sales": eq_sales,
            "costs": {
                "input": eq_input_cost,
                "other": eq_other_cost,
            },
        }
        self.finance = {
            "sales": eq_sales,
            "costs": {
                "input": eq_input_cost,
                "other": eq_other_cost,
            },
        }
        self.eq_profit = eq_sales - eq_input_cost - eq_other_cost
        self.profit = self.eq_profit
        # Capital is a *stock*: the capital-to-value-added ratio is an annual ratio,
        # but value added here is a per-time-step flow. Annualize VA so capital_initial
        # is a realistic stock comparable to absolute capital-destruction shocks
        # (e.g. with daily steps, periods_per_year=365). Value added = sales minus
        # all intermediate inputs, as in the MRIO.
        annual_value_added = (eq_sales - eq_input_cost) * periods_per_year
        self.capital_initial = self.capital_to_value_added_ratio * annual_value_added
        self.initialize_capital()

    def initialize_capital(self):
        """Split capital_initial into active (utilized) and idle (spare) stocks.

        active/idle = utilization_rate : (1 - utilization_rate), so at rest
        current_production_capacity = (active/capital_initial)*production_capacity
        = eq_production. Firms with no modeled capital keep an inert split.
        """
        u = self.utilization_rate
        if self.capital_initial > 0:
            self.active_capital = u * self.capital_initial
            self.idle_capital = (1.0 - u) * self.capital_initial
        else:
            self.active_capital = 0.0
            self.idle_capital = 0.0
        self._recompute_capacity_from_active()

    # ------------------------------------------------------------------
    # Simulation loop — Phase 1: Retrieve orders & plan
    # ------------------------------------------------------------------

    def retrieve_orders(self, sc_network: ScNetwork):
        """Extract orders placed by all clients from the SC network."""
        self.order_book = {}
        self.order_book_need = {}
        self.total_order = 0.0
        for _, client, data in sc_network.out_edges(self, data=True):
            link: CommercialLink = data["object"]
            self.order_book[client.pid] = link.order
            need = getattr(link, "order_need", None)          # None: the whole order is need (KI-100)
            self.order_book_need[client.pid] = link.order if need is None else max(0.0, min(need, link.order))
            self.total_order += link.order
        if self.reconstruction_demand > 0:
            self.total_order += self.reconstruction_demand

    def plan_production(self, sc_network: ScNetwork, propagate_price: bool):
        """Decide production target based on orders and stock."""
        self.production_target = max(0.0, self.total_order - self.product_stock)
        if propagate_price:
            self._calculate_price(sc_network)
        if self.exogenous_price_factor is not None:
            # a market price set outside the model replaces the pass-through (delta_price_input is
            # still computed and reported, but does not enter the price)
            self.price = self.eq_price * self.exogenous_price_factor

    def plan_purchase(self, adaptive_inventories: bool, adaptive_weight: bool,
                      capacity_constrained: bool = False, input_constrained: bool = False):
        """Decide purchase plan per supplier based on inventory needs."""
        self._evaluate_input_needs(capacity_constrained, input_constrained)
        self._decide_purchase_plan(adaptive_inventories, adaptive_weight)

    def send_purchase_orders(self, sc_network: ScNetwork):
        """Write purchase plan onto incoming commercial links."""
        for supplier, _, data in sc_network.in_edges(self, data=True):
            link: CommercialLink = data["object"]
            link.order = self.purchase_plan.get(supplier.pid, 0.0)
            link.order_need = min(link.order, self.purchase_plan_need.get(supplier.pid, link.order))   # KI-100

    def update_supplier_satisfaction(self, sc_network: ScNetwork,
                                     smoothing: float = SATISFACTION_SMOOTHING):
        """Update each supplier's satisfaction = EMA of its realized fill rate
        (delivery / served_order on that link). This feeds the NEXT step's adaptive
        supplier-weight substitution: a supplier that persistently under-delivers
        loses weight, so buyers shift orders toward reliable suppliers of the same
        input. Call AFTER deliver(). Suppliers not ordered from this step keep their
        prior satisfaction (no order ⇒ no new signal, avoids recovery oscillation).

        The denominator is ``served_order`` — the order this step's delivery was
        actually serving — not ``link.order``, which step 4 already overwrote
        with the NEXT step's order (same epoch fix as the order-book delivery
        fix): dividing by the fresh order rewards a supplier whose client just
        cut its order and penalizes one whose client raised it."""
        for supplier, _, data in sc_network.in_edges(self, data=True):
            info = self.suppliers.get(supplier.pid)
            if info is None:
                continue
            link: CommercialLink = data["object"]
            if link.served_order < EPSILON:
                continue
            rate = min(1.0, link.delivery / link.served_order)
            info["satisfaction"] = smoothing * rate + (1.0 - smoothing) * info.get("satisfaction", 1.0)

    # ------------------------------------------------------------------
    # Simulation loop — Phase 2: Produce
    # ------------------------------------------------------------------

    def produce(self):
        """Partially-Binding ("adapted") Leontief production (Pichler et al. 2022).

        Each input gets a criticality weight that decides how it constrains output:
          * critical (>=1.0): hard Leontief bind — output ≤ inventory/coef;
          * important (0.5): soft floor — output ≤ 0.5·(inventory/coef) + 0.5·eq,
            so a fully depleted important input caps output at half of eq, not zero;
          * non-critical (<0.5): never constrains output (still consumed if present).

        The weight comes from two composable knobs:
          * ``input_criticality`` — the IHS Markit survey weight per input (if set);
          * ``critical_input_threshold`` — a *materiality floor*: any input whose
            cost share is below it is forced non-critical. This makes the binding
            set invariant to tiny links, so results saturate in flow_coverage.

        Combinations: matrix only ⇒ survey weights (can over-bind on tiny links);
        matrix + threshold ⇒ survey weights among material inputs only (saturates);
        threshold only ⇒ cost-share proxy (material ⇒ critical); neither ⇒ strict
        Leontief (every input binds). Inputs are consumed in proportion to output."""
        self.input_consumed = 0.0
        if self.production_target < EPSILON:
            self.production = 0.0
            return

        max_production = self.current_production_capacity
        for limit in self._input_limits().values():
            max_production = min(max_production, limit)
        pools = self._pooled_inputs()

        self.production = max(0.0, min(self.production_target, max_production))

        # Consume inputs (a depleted non-critical input caps its own use at what is left);
        # a multi-region pool draws from its members in proportion to their stocks
        for pool, members in pools.items():
            if len(members) == 1:
                input_id = members[0]
                consumed = self.input_mix[input_id] * self.production
                available = self.inventory.get(input_id, 0.0)
                self.input_consumed += min(consumed, available)
                self.inventory[input_id] = max(0.0, available - consumed)
                continue
            consumed = sum(self.input_mix.get(i, 0.0) for i in members) * self.production
            stocks = {i: self.inventory.get(i, 0.0) for i in members}
            total = sum(stocks.values())
            take = min(consumed, total)
            self.input_consumed += take
            for i in members:
                self.inventory[i] = max(0.0, stocks[i] - (take * stocks[i] / total if total > EPSILON else 0.0))
        # inputs with a zero coefficient are left untouched (never in a pool)

        self.product_stock += self.production

    # ------------------------------------------------------------------
    # Simulation loop — Phase 3: Deliver
    # ------------------------------------------------------------------

    def deliver(self, sc_network: ScNetwork,
                transport_network: TransportNetwork,
                available_transport_network: TransportNetwork,
                tp: TransportParams,
                routing_event_collector=None):
        """Ration and deliver to all clients."""
        # Deduct realized_delivery, NOT link.delivery: for multi-route links a
        # blocked/too-expensive chunk is dropped, so realized < planned — the
        # undeliverable portion must stay in stock rather than vanish. On every
        # fully-delivered path realized_delivery == delivery, so this is a
        # strict generalization.
        def _after_delivery(link):
            self.product_stock = max(0.0, self.product_stock - link.realized_delivery)

        def _after_shipment(link, route):
            self.product_stock = max(0.0, self.product_stock - link.realized_delivery)

        self._evaluate_quantities_to_deliver(sc_network, tp.rationing_mode)
        # getattr: firms unpickled from a cache written before the field existed
        ban_shares = getattr(self, "export_ban_shares", None)
        for _, client, data in sc_network.out_edges(self, data=True):
            link: CommercialLink = data["object"]
            link.reset_transport_tracking()
            if ban_shares and link.delivery > 0.0:
                self._withhold_export(link, client, ban_shares)
            # KI-53: every positive quantity is delivered. A threshold of EPSILON model units (1 USD a day in
            # mUSD at daily resolution) left small orders unserved for ever while the buyer kept using the
            # input, until its stock ran out and strict Leontief stopped it.
            if link.delivery <= 0.0:
                continue

            # Check if this link needs the transport network
            if link.product_type in tp.sectors_no_transport:
                deliver_without_transport(link, _after_delivery, supplier_price=self.price)
            elif getattr(client, "virtual", False):
                deliver_without_transport(link, _after_delivery, supplier_price=self.price)
            elif not tp.with_transport:
                deliver_without_transport(link, _after_delivery, supplier_price=self.price)
            elif client.__class__.__name__ == "Household" and not tp.transport_to_households:
                deliver_without_transport(link, _after_delivery, supplier_price=self.price)
            else:
                send_shipment(
                    self.pid, self.od_point, self.transport_share,
                    link, transport_network, available_transport_network, tp,
                    routing_event_collector, _after_shipment,
                    supplier_price=self.price,
                )

    # ------------------------------------------------------------------
    # Simulation loop — Phase 4: Receive inputs
    # ------------------------------------------------------------------

    def receive_products(self, sc_network: ScNetwork,
                         transport_network: TransportNetwork,
                         sectors_no_transport: tuple,
                         with_transport: bool = True):
        """Receive all shipments from suppliers.

        Mirrors the routing in :meth:`deliver`: a link is received as a
        direct (no-transport) delivery when transport is globally off
        (``with_transport`` False), when the product is a non-transported
        sector, or when the supplier is virtual; otherwise it is collected
        from the transport network. Without the ``with_transport`` guard,
        transportable inputs delivered via ``deliver_without_transport``
        would be looked up as transport-network shipments that were never
        placed, and silently received as zero.
        """
        self.total_input = 0.0
        self.imports = 0.0
        for supplier, _, data in sc_network.in_edges(self, data=True):
            link: CommercialLink = data["object"]
            if (not with_transport
                    or link.product_type in sectors_no_transport
                    or getattr(supplier, "virtual", False)):
                qty = self._receive_service(link)
            else:
                qty = self._receive_shipment(link, transport_network)
            self.total_input += qty
            if supplier.__class__.__name__ == "Country":
                self.imports += qty

    # ------------------------------------------------------------------
    # Simulation loop — Phase 5: Finance
    # ------------------------------------------------------------------

    def evaluate_profit(self, sc_network: ScNetwork):
        """Calculate profit from current sales and costs."""
        sales = sum(
            data["object"].payment
            for _, _, data in sc_network.out_edges(self, data=True)
        )
        # Capital goods produced for reconstruction are sold as investment (externally
        # financed), not to a client on the graph -- count them as revenue so a capital-
        # good firm's value-added reflects the rebuild output it makes (keeps profit-based
        # VA consistent with production-based VA, which already includes this output).
        sales += self.reconstruction_sales
        input_cost = sum(
            data["object"].payment
            for _, _, data in sc_network.in_edges(self, data=True)
        )
        self.finance["sales"] = sales
        self.finance["costs"]["input"] = input_cost
        self.profit = sales - input_cost - self.finance["costs"]["other"]

    # ------------------------------------------------------------------
    # Disruption
    # ------------------------------------------------------------------

    def disrupt_production_capacity(self, duration: float, reduction: float):
        """Apply a timed productivity/capacity shock.

        ``reduction`` is a temporary multiplicative hit (negative ⇒ a gain) to the
        capacity that active capital yields — a TFP-style shock affecting active
        and idle capital alike, so it scales the whole capacity curve:
        ``current = (active/capital_initial)*production_capacity*(1-reduction)``.
        It lasts ``duration`` time steps (``float('inf')`` ⇒ permanent) and is
        lifted by :meth:`update_disrupted_production_capacity`.
        """
        self.production_capacity_reduction = reduction
        self.remaining_disrupted_time = duration
        self._recompute_capacity_from_active()

    def update_disrupted_production_capacity(self):
        if self.remaining_disrupted_time > 0:
            self.remaining_disrupted_time -= 1
            if self.remaining_disrupted_time <= 0:
                self.production_capacity_reduction = 0.0
                self._recompute_capacity_from_active()

    @property
    def capital_destroyed(self) -> float:
        """Capital still missing (destroyed and not yet rebuilt), model units.

        Derived from the stocks: ``capital_initial - active - idle``. Drives
        reconstruction demand, which stops once the stocks are fully restored.
        """
        return max(0.0, self.capital_initial - self.active_capital - self.idle_capital)

    def incur_capital_destruction(self, amount: float):
        """Destroy ``amount`` (model monetary units) of built capital.

        The quake hits active and idle capital alike: both stocks are scaled by
        ``(1 - amount/capital_initial)``. On impact this reproduces
        ``current = eq*(1-destruction_rate)``. The loss is permanent until
        :meth:`rebuild_capital` restores it.
        """
        if amount <= 0 or self.capital_initial <= 0:
            return
        survival = max(0.0, 1.0 - amount / self.capital_initial)
        self.active_capital *= survival
        self.idle_capital *= survival
        self._recompute_capacity_from_active()

    def rebuild_capital(self, amount: float):
        """Restore ``amount`` of destroyed capital (reconstruction), lifting capacity.

        New capital refills the *original* split: active up to
        ``utilization_rate*capital_initial`` first (restoring operating
        capacity), then idle up to the remainder (rebuilding the spare buffer).
        A fully-rebuilt firm rests back at eq with its idle head-room intact.
        """
        if amount <= 0 or self.capital_initial <= 0:
            return
        u = self.utilization_rate
        add_active = min(amount, max(0.0, u * self.capital_initial - self.active_capital))
        self.active_capital += add_active
        amount -= add_active
        if amount > 0:
            add_idle = min(amount, max(0.0, (1.0 - u) * self.capital_initial - self.idle_capital))
            self.idle_capital += add_idle
        self._recompute_capacity_from_active()

    def adjust_active_capital(self, activation_fraction: float):
        """Move capital between idle and active to track the production target.

        If the target needs more capacity than active capital yields, mobilize
        idle -> active; if it needs less, mothball active -> idle. Each step at
        most ``activation_fraction`` (= min(1, days_per_step/tau)) of the source
        stock moves, so full mobilization takes ~tau (geometric approach). Total
        capital is conserved here (only destruction/rebuild change it).
        """
        if self.capital_initial <= 0 or self.production_capacity <= 0:
            return
        effective_max = self.production_capacity * (1.0 - self.production_capacity_reduction)
        if effective_max <= 0:
            return
        active_need = min(self.capital_initial,
                          self.production_target / effective_max * self.capital_initial)
        gap = active_need - self.active_capital
        if gap > 0:                                   # bring idle capacity online
            move = min(gap, activation_fraction * self.idle_capital)
        elif gap < 0:                                 # mothball unused capacity
            move = -min(-gap, activation_fraction * self.active_capital)
        else:
            return
        if move == 0.0:
            return
        self.active_capital += move
        self.idle_capital -= move
        self._recompute_capacity_from_active()

    def _recompute_capacity_from_active(self):
        """Current capacity = active share of the physical ceiling, net of any
        temporary productivity shock. At rest (active = u*capital_initial) this is
        eq_production; fully mobilizing idle reaches production_capacity."""
        if self.capital_initial > 0:
            base = self.active_capital / self.capital_initial * self.production_capacity
        else:
            base = self.eq_production
        self.current_production_capacity = max(0.0, base * (1.0 - self.production_capacity_reduction))

    # ------------------------------------------------------------------
    # Data collection
    # ------------------------------------------------------------------

    def collect_data(self, time_step: int) -> dict:
        return {
            "time_step": time_step,
            "firm": self.pid,
            "region": self.region,
            "sector": self.sector,
            "production": self.production,
            "production_target": self.production_target,
            "production_capacity": self.current_production_capacity,
            "active_capital": self.active_capital,
            "idle_capital": self.idle_capital,
            "product_stock": self.product_stock,
            "total_order": self.total_order,
            "total_input": self.total_input,
            "rationing": self.rationing,
            "profit": self.profit,
            "price": self.price,
            "delta_price_input": self.delta_price_input,
            "reconstruction_sales": self.reconstruction_sales,  # private capital-good sales to reconstruction (investment)
            "imports": self.imports,
            "input_consumed": self.input_consumed,
            "input_stock": sum(self.inventory.values()),
        }

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _input_limits(self) -> dict[str, float]:
        """{pool id: the output its current stock allows} for the pools that can bind
        output under the partially-binding Leontief rule of ``produce`` (critical: stock /
        coef; important: 0.5 x stock / coef + 0.5 x equilibrium output); non-critical and
        immaterial pools are left out (they never constrain output)."""
        limits: dict[str, float] = {}
        use_matrix = bool(self.input_criticality)
        thr = self.critical_input_threshold
        need_share = thr > 0.0
        total_coef = (sum(c for c in self.input_mix.values() if c > EPSILON)
                      if need_share else 0.0)
        for pool, members in self._pooled_inputs().items():
            coef = sum(self.input_mix.get(i, 0.0) for i in members)
            if coef <= EPSILON:
                continue
            if need_share and (coef / total_coef if total_coef > 0 else 1.0) < thr:
                weight = 0.0                                   # immaterial ⇒ non-critical
            elif use_matrix:
                weight = max(self.input_criticality.get(i, 1.0) for i in members)
            else:
                weight = 1.0                                   # material (or strict): binds
            available = sum(self.inventory.get(i, 0.0) for i in members)
            if weight >= 1.0:                                  # critical: hard bind
                limits[pool] = available / coef
            elif weight >= 0.5:                                # important: soft floor
                limits[pool] = 0.5 * (available / coef) + 0.5 * self.eq_production
            # else non-critical: no production constraint
        return limits

    def _evaluate_input_needs(self, capacity_constrained: bool = False,
                              input_constrained: bool = False):
        """Calculate how much of each input is needed. By default needs track the
        production *target* (demand). With ``capacity_constrained`` they are capped at
        the firm's current production capacity, so a capacity-limited firm (e.g. one
        whose capital was destroyed) orders inputs only for the output it can actually
        make — instead of over-ordering inputs it cannot process (which otherwise pile
        into inventory and inflate the value-added loss).

        With ``input_constrained`` (KI-90, Hormuz Q57, 22 Nov 2026) the same holds for a
        firm held back by its inputs: when the stock of a binding input allows less than
        the planned output, the firm keeps ordering every short input (one whose stock
        allows less than the planned output) for the planned output, so it can recover,
        but orders the inputs in ample supply and the non-critical ones only for the output
        its inputs allow (the smallest limit of ``_input_limits``). Without it, an
        input-limited firm keeps buying its other inputs for output it cannot make; they
        pile up in stock (until 11 Dec 2026 never drawn down above target, KI-72) and their suppliers —
        services above all — produce more than without the shock."""
        planned = self.production_target
        if capacity_constrained:
            planned = min(planned, self.current_production_capacity)
        capped: dict[str, float] = {}
        if input_constrained and planned > EPSILON:
            limits = self._input_limits()
            if limits:
                feasible = max(0.0, min(limits.values()))
                if feasible < planned * (1.0 - 1e-9):
                    # every SHORT pool (its stock allows less than the planned output) is still
                    # ordered for the plan, not only the one that binds this step: capping a
                    # second short input made the binding input alternate and output ratchet
                    # down (Hormuz Q58 pilot, 23 Nov 2026). Only inputs in ample supply, and
                    # non-critical ones, are capped at the feasible output.
                    short = {p for p, v in limits.items() if v < planned * (1.0 - 1e-9)}
                    for pool, members in self._pooled_inputs().items():
                        if pool not in short:
                            for input_id in members:
                                capped[input_id] = feasible
        self.input_needs = {
            input_id: coef * capped.get(input_id, planned)
            for input_id, coef in self.input_mix.items()
        }

    def _pooled_inputs(self) -> dict[str, list[str]]:
        """{pool id: [input ids]} over the inputs with a positive coefficient (see input_pools)."""
        pools: dict[str, list[str]] = {}
        for input_id, coef in self.input_mix.items():
            if coef <= EPSILON:
                continue
            pools.setdefault(self.input_pools.get(input_id, input_id), []).append(input_id)
        return pools

    def _decide_purchase_plan(self, adaptive_inventories: bool, adaptive_weight: bool):
        """Compute purchase_plan per supplier, accounting for inventory targets.

        Inputs that share a pool (the same product from several regions) are ordered
        as one: the pool's need plus the restoration of the POOLED stock towards the
        pooled target, split across all the pool's suppliers by baseline share and, with
        adaptive_weight, by their fill-rate signal. A single-input pool is the legacy rule.

        The stock target of an input is its need times its duration target in steps, clamped
        to at least one step - the clamp of ``initialize_inventory``, which starts every input
        at one step at least (KI-87, 20 Nov 2026). Without it, an input whose duration is under
        one step (utilities 3 days, transport 5 days at weekly steps) has a target below the
        stock it starts with; after a shock the firm refilled it only to that sub-step target,
        never back to its starting stock, and the economy drifted instead of recovering
        (Hormuz A6: world household consumption 0.905 of the undisturbed run at week 104 and
        still falling, against never below 0.999 with the clamp). At rest nothing changes.

        Order rule: order = max(0, need + (target - stock) / restoration time), the floor on
        the whole order. A stock above its target lowers the order, so the surplus is drawn
        down (KI-72). This is the 2025 engine's rule, restored on 11 Dec 2026 (Hormuz Q87/Q88);
        the v2 rewrite of 24 Mar 2026 floored the top-up alone (need + max(0, target - stock)
        / time), so a surplus was never drawn down and producers at full capacity piled up the
        inputs they ordered for order books they could not fill (KI-100).
        """
        self.purchase_plan = {}
        self.purchase_plan_need = {}
        self.purchase_plan_per_input = {}
        pools = self._pooled_inputs()
        pool_total: dict[str, float] = {}
        pool_need: dict[str, float] = {}       # KI-100: the need part of pool_total (the rest restores stock)
        pool_of: dict[str, str] = {}
        for pool, members in pools.items():
            need = desired = current = 0.0
            for input_id in members:
                pool_of[input_id] = pool
                duration = max(self.inventory_duration_target.get(input_id, 1), 1.0)   # as initialize_inventory (KI-87)
                n = self.input_needs.get(input_id, 0.0)
                need += n
                current += self.inventory.get(input_id, 0.0)
                desired += (n * duration) if adaptive_inventories else self.eq_needs.get(input_id, 0.0) * duration
            restoration = (desired - current) / max(self.inventory_restoration_time, 1.0)   # < 0: surplus drawn down
            total = max(0.0, need + restoration)
            pool_total[pool] = total
            pool_need[pool] = need
            eq_pool = sum(self.eq_needs.get(i, 0.0) for i in members)
            for input_id in members:
                share = (self.eq_needs.get(input_id, 0.0) / eq_pool) if (len(members) > 1 and eq_pool > EPSILON) else 1.0
                self.purchase_plan_per_input[input_id] = total * share

        # Distribute across suppliers: baseline share of the supplier within its input, times
        # the input's baseline share within its pool, times the fill-rate signal if adaptive.
        input_weight = {}
        for info in self.suppliers.values():
            input_weight[info["sector"]] = input_weight.get(info["sector"], 0.0) + info.get("weight", 1.0)
        eq_pool_need = {p: sum(self.eq_needs.get(i, 0.0) for i in members) for p, members in pools.items()}
        effective: dict[str, tuple[str, float, float]] = {}
        pool_weight: dict[str, float] = {}
        pool_base_weight: dict[str, float] = {}
        for supplier_id, info in self.suppliers.items():
            input_id = info["sector"]
            pool = pool_of.get(input_id, input_id)
            base = info.get("weight", 1.0) / input_weight[input_id] if input_weight.get(input_id, 0.0) > EPSILON else 0.0
            if len(pools.get(pool, [])) > 1 and eq_pool_need.get(pool, 0.0) > EPSILON:
                base *= self.eq_needs.get(input_id, 0.0) / eq_pool_need[pool]
            w = base * info.get("satisfaction", 1.0) if adaptive_weight else base
            effective[supplier_id] = (pool, base, w)
            pool_weight[pool] = pool_weight.get(pool, 0.0) + w
            pool_base_weight[pool] = pool_base_weight.get(pool, 0.0) + base
        for supplier_id, (pool, base, w) in effective.items():
            total_w = pool_weight.get(pool, 0.0)
            if total_w <= EPSILON:
                # KI-57 (13 Nov 2026): when every supplier of a pool has failed for ~20 steps, the
                # fill-rate signals (0.5^n) sum below EPSILON. Ordering nothing would be an absorbing
                # state: satisfaction only updates on a positive order, so the firm would never order
                # the input again. With no supplier to prefer, the firm orders by baseline shares
                # instead, as it does without switching, and the signals recover once deliveries do.
                w, total_w = base, pool_base_weight.get(pool, 0.0)
            split = w / total_w if total_w > EPSILON else 0.0
            self.purchase_plan[supplier_id] = pool_total.get(pool, 0.0) * split
            self.purchase_plan_need[supplier_id] = pool_need.get(pool, 0.0) * split

    def _calculate_price(self, sc_network: ScNetwork):
        """Pass through the change in the *unit* cost of inputs.

        The basket is priced twice, at current and at equilibrium prices, and only the
        ratio is used, so the result is invariant to how much the firm happens to be
        ordering. Comparing total spend against equilibrium spend instead — as this did
        previously — counts restocking as a cost increase: a firm refilling depleted
        inventories orders more, its measured input cost rises, and it raises its price
        even though every supplier is still charging the equilibrium price and its true
        cost per unit of output is unchanged. Inputs bought to rebuild stock are not
        consumed by current production, so billing current buyers for them charges twice,
        once now and again when the stock is drawn down.

        This leaves no price response to scarcity: with the transport channel disabled
        nothing raises a supplier's price, so prices stay at equilibrium. A scarcity
        response would have to be modeled on its own terms — keyed on rationing or on
        inventories below target — rather than arriving as a side effect of order volume.
        """
        if not self.eq_finance or self.eq_finance.get("sales", 0) < EPSILON:
            return
        current_cost = reference_cost = 0.0
        for _, _, data in sc_network.in_edges(self, data=True):
            link = data["object"]
            if link.order > EPSILON:
                current_cost += link.price * link.order
                reference_cost += link.eq_price * link.order      # same basket, equilibrium prices
        eq_input_cost = self.eq_finance["costs"]["input"]
        if eq_input_cost > EPSILON and reference_cost > EPSILON:
            input_intensity = eq_input_cost / self.eq_finance["sales"]
            self.delta_price_input = max(0.0, input_intensity * (current_cost / reference_cost - 1.0))
        else:
            self.delta_price_input = 0.0
        self.price = self.eq_price + self.delta_price_input

    def _evaluate_quantities_to_deliver(self, sc_network: ScNetwork, rationing_mode: str):
        """Determine delivery quantities, applying rationing if needed.

        Deliveries are computed on ``order_book`` — the orders snapshotted by
        ``retrieve_orders`` and used to plan this step's production — NOT on
        ``link.order``, which step 4 has already overwritten with the orders for
        the NEXT delivery. Serving the fresh orders against a stock produced for
        the old ones breaks goods conservation: whenever clients raise orders
        between steps the firm ships more than it holds and the drain clip
        silently creates the difference (0.5% of VA over the earthquake year).
        """
        if self.total_order < EPSILON:
            self.rationing = 1.0
            # Zero the links explicitly: link.delivery persists across steps, so
            # returning without clearing it would re-ship LAST step's delivery
            # against no order at all (phantom goods) whenever a firm's orders
            # drop to zero while its previous deliveries were positive.
            for _, client, data in sc_network.out_edges(self, data=True):
                link: CommercialLink = data["object"]
                link.delivery = 0.0
                link.delivery_in_tons = 0.0
                link.served_order = 0.0
            return

        available = self.product_stock
        if available >= self.total_order - EPSILON:
            self.rationing = 1.0
            for _, client, data in sc_network.out_edges(self, data=True):
                link: CommercialLink = data["object"]
                ordered = self.order_book.get(client.pid, 0.0)
                link.served_order = ordered
                link.delivery = ordered
                link.delivery_in_tons = link.delivery * self.monetary_unit_factor / self.usd_per_ton if self.usd_per_ton > 0 else 0.0
        else:
            self.rationing = available / self.total_order
            if rationing_mode == "equal":
                for _, client, data in sc_network.out_edges(self, data=True):
                    link: CommercialLink = data["object"]
                    ordered = self.order_book.get(client.pid, 0.0)
                    link.served_order = ordered
                    link.delivery = ordered * self.rationing
                    link.delivery_in_tons = link.delivery * self.monetary_unit_factor / self.usd_per_ton if self.usd_per_ton > 0 else 0.0
            elif rationing_mode == "household_first":
                # Serve household clients first, then ration firm/country clients
                # with the remainder. Any stock left after the graph clients flows
                # to the reconstruction pseudo-client downstream (rebuilt capital is
                # taken from leftover product_stock), so reconstruction is served last.
                hh_links, other_links = [], []
                hh_demand = other_demand = 0.0
                for _, client, data in sc_network.out_edges(self, data=True):
                    link: CommercialLink = data["object"]
                    ordered = self.order_book.get(client.pid, 0.0)
                    if client.__class__.__name__ == "Household":
                        hh_links.append((link, ordered))
                        hh_demand += ordered
                    else:
                        other_links.append((link, ordered))
                        other_demand += ordered
                hh_ration = min(1.0, available / hh_demand) if hh_demand > EPSILON else 1.0
                remainder = max(0.0, available - hh_demand * hh_ration)
                other_ration = min(1.0, remainder / other_demand) if other_demand > EPSILON else 1.0
                for link, ordered in hh_links:
                    link.served_order = ordered
                    link.delivery = ordered * hh_ration
                    link.delivery_in_tons = link.delivery * self.monetary_unit_factor / self.usd_per_ton if self.usd_per_ton > 0 else 0.0
                for link, ordered in other_links:
                    link.served_order = ordered
                    link.delivery = ordered * other_ration
                    link.delivery_in_tons = link.delivery * self.monetary_unit_factor / self.usd_per_ton if self.usd_per_ton > 0 else 0.0
            elif rationing_mode == "need_first":
                # KI-100 (26 Nov 2026): serve every client's need for this step first (pro rata if even the needs
                # cannot all be met), then share what is left over the stock-restoration parts of the orders.
                # Under proportional rationing a buyer refilling its stock takes a share of a scarce good from
                # buyers that only need their current flow; with no spare capacity (oil and gas at utilization
                # 1.0) the refill orders never end and either pile up upstream or starve the producers' own
                # suppliers. As household_first, reconstruction demand (outside the graph) takes the leftover.
                links = []
                need_total = rest_total = 0.0
                for _, client, data in sc_network.out_edges(self, data=True):
                    link: CommercialLink = data["object"]
                    ordered = self.order_book.get(client.pid, 0.0)
                    need = max(0.0, min(ordered, self.order_book_need.get(client.pid, ordered)))
                    links.append((link, ordered, need))
                    need_total += need
                    rest_total += ordered - need
                need_ration = min(1.0, available / need_total) if need_total > EPSILON else 1.0
                remainder = max(0.0, available - need_total * need_ration)
                rest_ration = min(1.0, remainder / rest_total) if rest_total > EPSILON else 1.0
                for link, ordered, need in links:
                    link.served_order = ordered
                    link.delivery = need * need_ration + (ordered - need) * rest_ration
                    link.delivery_in_tons = link.delivery * self.monetary_unit_factor / self.usd_per_ton if self.usd_per_ton > 0 else 0.0
            else:
                raise ValueError(
                    f"Unknown rationing_mode {rationing_mode!r}; expected 'equal', 'household_first' or 'need_first'"
                )

    def _withhold_export(self, link: CommercialLink, client, shares: dict):
        """Export ban: withhold a share of the delivery the rationing allotted to a foreign buyer.

        Applied after rationing, on the quantity this step would otherwise ship, so a share f
        withholds exactly f of it; the domestic buyers keep their rationed share and the withheld
        goods stay in product_stock (only realized_delivery leaves it), as in the thesis rule.
        served_order is left at the order, so the buyer's fill rate (and adaptive supplier weight)
        and the routing summary's blocked value see the ban.
        """
        region = getattr(client, "region", None)
        if region is None or region == self.region:
            return
        share = shares.get(region, shares.get(None, 0.0))
        if share <= 0.0:
            return
        planned = link.delivery
        link.delivery = planned * (1.0 - share)
        link.delivery_in_tons *= (1.0 - share)
        link.export_withheld = planned - link.delivery

    def _receive_shipment(self, link: CommercialLink, transport_network: TransportNetwork) -> float:
        """Receive a shipment from the transport network. Returns quantity received."""
        available_shipments = transport_network._node[self.od_point].get("shipments", {})
        if link.pid in available_shipments:
            shipment = available_shipments.pop(link.pid)
            quantity_received = shipment["quantity"]
            self.inventory[link.product] = self.inventory.get(link.product, 0.0) + quantity_received
            link.payment = quantity_received * link.price
        else:
            # No shipment arrived
            quantity_received = 0.0

        link.update_indicator(quantity_received)
        return quantity_received

    def _receive_service(self, link: CommercialLink) -> float:
        """Receive a service (no transport needed). Returns quantity received."""
        quantity_received = link.realized_delivery
        self.inventory[link.product] = self.inventory.get(link.product, 0.0) + quantity_received
        link.payment = quantity_received * link.price
        link.update_indicator(quantity_received)
        return quantity_received

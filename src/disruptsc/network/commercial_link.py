"""CommercialLink — a buyer-supplier trade relationship."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

_REGION_PREFIX = re.compile(r"^[A-Z]{3}_")

import numpy as np

from disruptsc.config import EPSILON

if TYPE_CHECKING:
    from disruptsc.network.route import Route
    from disruptsc.network.transport_network import TransportNetwork


@dataclass
class CommercialLink:
    # --- Identity ---
    # NOTE on pickling: see __getstate__/__setstate__ at the bottom of this
    # class. The 10 transient fields listed in _TRANSIENT_FIELDS are reset
    # every simulation step by reset_transport_tracking(); excluding them
    # from pickle saves recursion depth and size at scale.

    pid: str = ""
    supplier_id: str = ""
    buyer_id: str = ""
    product: str = ""
    product_type: str = ""
    category: str = ""  # domestic_B2B, B2C, import, export, transit
    origin_node: int = 0
    destination_node: int = 0

    # --- Route state ---
    route: Route | None = None
    alternative_route: Route | None = None
    route_length: float = 1.0
    route_cost_per_ton: float = 0.0
    alternative_route_length: float = 1.0
    alternative_route_cost_per_ton: float = 0.0
    current_route: str = "main"
    alternative_found: bool = False
    use_transport_network: bool = False
    cargo_type: str = "dry_bulk"
    essential: bool = True

    # --- Flow state ---
    order: float = 0.0
    # KI-100 (26 Nov 2026): the part of `order` the buyer needs for this step's use (production inputs or
    # consumption); the rest restores its stock. Read by rationing_mode 'need_first'. None = the whole order is
    # need (buyers that do not split it, and links unpickled from a cache built before this field: read it with
    # getattr(link, "order_need", None)).
    order_need: float | None = None
    # The order this step's delivery is serving. `order` itself is overwritten
    # mid-step with the NEXT step's order (agents send new orders before
    # deliveries execute), so any delivery/order ratio must use served_order —
    # dividing by `order` mixes epochs and mis-measures fill rates exactly when
    # orders are changing, i.e. during disruption transients.
    served_order: float = 0.0
    delivery: float = 0.0
    delivery_in_tons: float = 0.0
    realized_delivery: float = 0.0
    payment: float = 0.0
    eq_price: float = 1.0
    price: float = 1.0
    fulfilment_rate: float = 1.0
    status: str = "ok"
    main_route_realized_delivery: float = 0.0
    alternative_route_realized_delivery: float = 0.0
    # What the supplier decided to ship this step before the substitution
    # ceiling and the capacity gate cut it (KI-31: the exported `delivery`
    # used to lose that quantity), and the part the gate withheld for want of
    # capacity (a route search that found nothing acceptable, or none at all).
    delivery_offered: float = 0.0
    capacity_blocked: float = 0.0
    # The part of a cut share delivered through the bounded substitution of the
    # gate (TransportParams.bulk_relief, 6 Oct 2026); counted in the alternative
    # delivery as well, reported apart in the routing summary.
    relief_delivery: float = 0.0
    # The part of this step's rationed delivery an export ban withheld (ExportBan,
    # 18 Nov 2026); it stays in the supplier's stock. Diagnostic for observers.
    export_withheld: float = 0.0
    # --- Pipelined flows (22 Sep 2026) ---
    # Share of the link's flow that reaches the buyer by pipeline (config
    # `pipelined_flows`: 1 for a pipelined product, the products' composition
    # share of an import bundle). That part is delivered without transport at
    # the supplier's price whatever the network does - a pipeline is neither
    # disrupted by the river nor a back-up for it; the rest is routed as
    # before. A load-time rule on the final link set (supply_chain.
    # load_pipelined_flows), re-applied on every cache load, not persisted.
    pipelined_share: float = 0.0
    pipelined_delivery: float = 0.0     # the part delivered by pipeline this step
    # The supplier's and the buyer's regions, set when the link is routed: the
    # own_region_modes rule keeps the link off other regions' edges of those modes.
    route_regions: frozenset | None = None

    # ------------------------------------------------------------------

    def get_current_route(self):
        if self.current_route == "main":
            return self.route
        elif self.current_route == "alternative":
            return self.alternative_route
        return None

    def reset(self):
        self.current_route = "main"
        self.order = 0.0
        self.served_order = 0.0
        self.delivery = 0.0
        self.fulfilment_rate = 1.0
        self.price = self.eq_price
        self.status = "ok"
        self.reset_transport_tracking()

    def reset_transport_tracking(self):
        """Reset per-timestep transport execution fields."""
        self.realized_delivery = 0.0
        self.payment = 0.0
        self.price = self.eq_price
        self.status = "ok"
        self.current_route = "main"
        self.alternative_route = None
        self.alternative_route_length = 1.0
        self.alternative_route_cost_per_ton = 0.0
        self.alternative_found = False
        self.main_route_realized_delivery = 0.0
        self.alternative_route_realized_delivery = 0.0
        self.delivery_offered = 0.0
        self.capacity_blocked = 0.0
        self.relief_delivery = 0.0
        self.pipelined_delivery = 0.0
        self.export_withheld = 0.0

    def determine_cargo_type(self, sector_to_cargo_type: dict):
        # Sector-level keys take precedence over sector-type keys, so a
        # config can route e.g. C24A (metals) to a 'wagonload' class while
        # the rest of 'manufacturing' stays 'container'. self.product is a
        # sector id, sometimes region-prefixed ("ROU_C24A" / "ROU_C17_18"),
        # so the bare id is tried after stripping one leading XXX_ prefix.
        product = str(self.product)
        bare = product[4:] if _REGION_PREFIX.match(product) else product
        self.cargo_type = (
            sector_to_cargo_type.get(product)
            or sector_to_cargo_type.get(bare)
            or sector_to_cargo_type.get(self.product_type)
            or sector_to_cargo_type.get("default", "container")
        )

    def store_route_information(self, route: Route, main_or_alternative: str, cost_per_ton: float):
        self.use_transport_network = True
        if main_or_alternative == "main":
            self.route = route
            self.route_length = route.length
            self.route_cost_per_ton = cost_per_ton
        elif main_or_alternative == "alternative":
            self.alternative_found = True
            self.alternative_route = route
            self.alternative_route_length = route.length
            self.alternative_route_cost_per_ton = cost_per_ton

    def calculate_fulfilment_rate(self):
        # Compare against the order this delivery was serving, not `order`,
        # which already holds the next step's order at receive time.
        if self.served_order < EPSILON:
            self.fulfilment_rate = 1.0
        elif self.delivery > self.served_order + EPSILON:
            self.fulfilment_rate = 1.0
        else:
            self.fulfilment_rate = self.delivery / self.served_order

    def update_indicator(self, quantity_delivered: float):
        if abs(self.delivery - quantity_delivered) > EPSILON:
            logging.debug(
                f"Delivery mismatch {self.supplier_id}→{self.buyer_id}: "
                f"expected {self.delivery:.4f}, got {quantity_delivered:.4f}"
            )
        self.calculate_fulfilment_rate()
        self._update_status()

    def calculate_relative_increase_in_transport_cost(self) -> float:
        if self.delivery_in_tons == 0 and self.delivery > EPSILON:
            raise ValueError(f"Link {self.supplier_id}→{self.buyer_id}: delivery_in_tons is 0 "
                             f"for a delivery of {self.delivery}")
        for label, val in [("route_cost_per_ton", self.route_cost_per_ton),
                           ("alt_route_cost_per_ton", self.alternative_route_cost_per_ton)]:
            if isinstance(val, float) and np.isnan(val):
                raise ValueError(f"Link {self.supplier_id}→{self.buyer_id}: {label} is nan")

        # KI-58 (14 Nov 2026): a supplier whose stock is empty ships 0 on every link (rationing 0 in
        # Firm._evaluate_quantities_to_deliver), and Firm.deliver still routes those links; when the main
        # route is closed this used to raise. The relative increase does not depend on the tonnage, so a
        # zero delivery takes it from the costs per ton; with a tonnage the arithmetic is unchanged.
        tons = self.delivery_in_tons if self.delivery_in_tons != 0 else 1.0
        normal_bill = tons * self.route_cost_per_ton
        new_bill = tons * self.alternative_route_cost_per_ton

        if normal_bill == 0:
            return 0.0

        result = max(new_bill - normal_bill, 0) / normal_bill
        if isinstance(result, float) and (np.isnan(result) or np.isinf(result)):
            raise ValueError(f"Link {self.supplier_id}→{self.buyer_id}: cost increase is {result}")
        return result

    def has_modal_switch(self, transport_network: TransportNetwork, switching_costs: dict | None = None) -> bool:
        return self._routes_have_modal_switch(self.route, self.alternative_route, transport_network, switching_costs,
                                              self.cargo_type)

    def has_port_switch(self, transport_network: TransportNetwork) -> bool:
        return self._routes_have_port_switch(self.route, self.alternative_route, transport_network)

    def _switching_penalty(self, switching_costs: dict, key: str, default: float) -> float:
        """Switching penalty as a fraction of the normal transport bill.

        ``logistics.switching_costs.<key>`` is a scalar or a per-cargo-type dict
        ({default: 0.15, liquid_bulk: 1000}). A prohibitive value for a cargo
        class says that its alternative mode does not exist at volume (tank
        barges, ore trains): the give-up rule then rejects the reroute whatever
        the price threshold, while the same shipper still pays a surcharge on
        its usual route when that route stays open.
        """
        value = switching_costs.get(key, default)
        if isinstance(value, dict):
            value = value.get(self.cargo_type, value.get("default", default))
        return float(value)

    def calculate_switching_cost(self, switching_costs: dict, transport_network: TransportNetwork) -> float:
        if self.has_modal_switch(transport_network, switching_costs):
            return self._switching_penalty(switching_costs, "modal_switch", 0.15)
        elif self.has_port_switch(transport_network):
            return self._switching_penalty(switching_costs, "port_switch", 0.05)
        return 0.0

    def calculate_switching_cost_between(self, baseline_route: Route | None,
                                         alternative_route: Route | None,
                                         switching_costs: dict,
                                         transport_network: TransportNetwork) -> float:
        if self._routes_have_modal_switch(baseline_route, alternative_route, transport_network, switching_costs,
                                          self.cargo_type):
            return self._switching_penalty(switching_costs, "modal_switch", 0.15)
        if self._routes_have_port_switch(baseline_route, alternative_route, transport_network):
            return self._switching_penalty(switching_costs, "port_switch", 0.05)
        return 0.0

    # ------------------------------------------------------------------
    # Private
    # ------------------------------------------------------------------

    @staticmethod
    def _km_by_mode(route: Route, transport_network: TransportNetwork) -> dict:
        """Kilometres of *route* per edge type, multimodal connectors excluded
        (memoised on the route: km and type are static)."""
        return route.km_by_mode(transport_network)

    @staticmethod
    def _line_haul_modes(switching_costs: dict | None, cargo_type: str | None) -> set | None:
        """Modes that may carry line haul for *cargo_type*: ``switching_costs.line_haul_modes``, a
        list or a per-cargo dict with ``default``; None when every mode may (no setting)."""
        value = (switching_costs or {}).get("line_haul_modes")
        if isinstance(value, dict):
            value = value.get(cargo_type, value.get("default"))
        if value is None:
            return None
        return set(value)

    @staticmethod
    def _line_haul_of(base_km: dict, switching_costs: dict | None, cargo_type: str | None) -> set:
        """The line-haul modes of a normal route with *base_km* kilometres per mode: the modes that
        carry at least ``line_haul_km`` there AND may carry line haul for the cargo class
        (``line_haul_modes``, 15 Sep 2026: road is never one for bulk). A shipper whose route uses
        none of its eligible modes (an all-road bulk shipper) keeps the kilometre rule on its own
        modes, so it can still detour on them."""
        costs = switching_costs or {}
        line_haul_km = float(costs.get("line_haul_km", 100.0))
        by_km = {m for m, km in base_km.items() if km >= line_haul_km and m != "multimodal"}
        eligible = CommercialLink._line_haul_modes(costs, cargo_type)
        if eligible is None:
            return by_km
        if not any(m in eligible for m in base_km if m != "multimodal"):
            return by_km
        return {m for m in by_km if m in eligible}

    @staticmethod
    def _routes_have_modal_switch(baseline_route: Route | None,
                                  alternative_route: Route | None,
                                  transport_network: TransportNetwork | None = None,
                                  switching_costs: dict | None = None,
                                  cargo_type: str | None = None) -> bool:
        """Line-haul rule (14 Sep 2026): the alternative switches mode when it puts line-haul
        kilometres on a mode that only served access in the normal route - for some mode m outside
        the route's line-haul modes, km_alt(m) - km_base(m) > access_km. The line-haul modes are the
        modes carrying at least line_haul_km in the normal route and allowed to carry line haul
        for the cargo class (``line_haul_modes``; since 15 Sep 2026 road is never one for bulk, so a
        bulk shipper may not lengthen a road leg beyond the allowance whatever that leg's length).
        More kilometres on a line-haul mode (a canal detour) or a longer access leg within the
        allowance is not a switch, nor is a dropped mode. Every route in a road-attached scope
        carries road access legs, so neither set equality (a longer road leg passes) nor 'no new
        mode' (an all-road path passes) separates access from line haul; this rule does.
        Thresholds: switching_costs access_km (default 50), line_haul_km (default 100),
        line_haul_modes (default: every mode). Without a network the legacy set comparison
        applies."""
        if baseline_route is None or alternative_route is None:
            return False
        if transport_network is None:
            return set(baseline_route.transport_modes) != set(alternative_route.transport_modes)
        costs = switching_costs or {}
        access_km = float(costs.get("access_km", 50.0))
        base_km = CommercialLink._km_by_mode(baseline_route, transport_network)
        alt_km = CommercialLink._km_by_mode(alternative_route, transport_network)
        line_haul = CommercialLink._line_haul_of(base_km, costs, cargo_type)
        for mode, km in alt_km.items():
            if mode not in line_haul and km - base_km.get(mode, 0.0) > access_km:
                return True
        return False

    @staticmethod
    def _routes_have_port_switch(baseline_route: Route | None,
                                 alternative_route: Route | None,
                                 transport_network: TransportNetwork) -> bool:
        if baseline_route is None or alternative_route is None:
            return False
        baseline_edges = baseline_route.get_maritime_multimodal_edges(transport_network)
        alternative_edges = alternative_route.get_maritime_multimodal_edges(transport_network)
        return (
            len(baseline_edges) > 0
            and len(alternative_edges) > 0
            and baseline_edges != alternative_edges
        )

    def _update_status(self):
        delivery_status = "ok"
        price_status = "ok"
        if abs(self.price - self.eq_price) > EPSILON:
            price_status = "more expensive"
        if EPSILON < self.fulfilment_rate < 1 - EPSILON:
            delivery_status = "partial"
        elif self.fulfilment_rate < EPSILON:
            delivery_status = "no delivery"

        if delivery_status == "ok" and price_status == "ok":
            self.status = "ok"
        else:
            self.status = f"delivery: {delivery_status}, price: {price_status}"

    # ------------------------------------------------------------------
    # Pickle hooks — exclude transient per-timestep fields
    # ------------------------------------------------------------------
    # These fields are reset by reset_transport_tracking() at the start of
    # every simulation step, so persisting them through pickle is wasted
    # work (and adds recursion depth at scale: ~316k links × 10 fields).
    _TRANSIENT_FIELDS = frozenset({
        "served_order",
        "alternative_route",
        "alternative_route_length",
        "alternative_route_cost_per_ton",
        "alternative_found",
        "realized_delivery",
        "payment",
        "main_route_realized_delivery",
        "alternative_route_realized_delivery",
        "delivery_offered",
        "capacity_blocked",
        "relief_delivery",
        "status",
        "current_route",
        # the pipelined share is a load-time rule (re-applied on every load),
        # so the caches stay what they were before the rule existed
        "pipelined_share",
        "pipelined_delivery",
        "export_withheld",
    })

    def __getstate__(self) -> dict:
        return {k: v for k, v in self.__dict__.items()
                if k not in self._TRANSIENT_FIELDS}

    def __setstate__(self, state: dict):
        self.__dict__.update(state)
        self.__dict__.setdefault("order_need", None)   # links cached before KI-100: the whole order is need
        # Restore transient fields to the same values reset_transport_tracking()
        # would write at the start of the next step.
        self.pipelined_share = 0.0
        self.pipelined_delivery = 0.0
        self.served_order = 0.0
        self.alternative_route = None
        self.alternative_route_length = 1.0
        self.alternative_route_cost_per_ton = 0.0
        self.alternative_found = False
        self.realized_delivery = 0.0
        self.payment = 0.0
        self.main_route_realized_delivery = 0.0
        self.alternative_route_realized_delivery = 0.0
        self.delivery_offered = 0.0
        self.capacity_blocked = 0.0
        self.relief_delivery = 0.0
        self.export_withheld = 0.0
        self.status = "ok"
        self.current_route = "main"

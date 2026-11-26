"""Rationing-mode tests: household_first priority + rejection of unknown modes."""

import math

import pytest

from disruptsc.agents.firm import Firm
from disruptsc.config import build_params


def _supplier(stock, total_order, eq=100.0):
    f = Firm(pid="s", region="ECU", sector="COM", sector_type="trade", region_sector="ECU_COM")
    f.utilization_rate = 1.0
    f.initialize_production(eq)
    f.product_stock = stock
    f.total_order = total_order
    return f


class Household:   # the firm checks client.__class__.__name__ == "Household"
    def __init__(self, pid):
        self.pid = pid


class Other:
    def __init__(self, pid):
        self.pid = pid


class _Link:
    def __init__(self, order):
        self.order = order
        self.delivery = 0.0
        self.delivery_in_tons = 0.0


class _Sc:
    def __init__(self, edges):
        self._edges = edges

    def out_edges(self, firm, data=True):
        return self._edges

    def in_edges(self, firm, data=True):
        return []


def _sc_two_clients(f, hh_order, other_order):
    """Wire two clients and snapshot their orders the way retrieve_orders does:
    deliveries are computed on the retrieved order_book, not on link.order,
    which the next step's purchasing has already overwritten by delivery time."""
    lhh, lo = _Link(hh_order), _Link(other_order)
    f.order_book = {"hh": hh_order, "other": other_order}
    return _Sc([(None, Household("hh"), {"object": lhh}), (None, Other("other"), {"object": lo})]), lhh, lo


def test_household_first_serves_households_before_firms():
    f = _supplier(stock=70.0, total_order=100.0)        # 60 household + 40 firm
    sc, lhh, lo = _sc_two_clients(f, 60.0, 40.0)
    f._evaluate_quantities_to_deliver(sc, "household_first")
    assert math.isclose(lhh.delivery, 60.0)             # household fully served (70 >= 60)
    assert math.isclose(lo.delivery, 10.0)              # firm gets only the 10 remainder


def test_household_first_rations_households_when_stock_below_household_demand():
    f = _supplier(stock=30.0, total_order=100.0)
    sc, lhh, lo = _sc_two_clients(f, 60.0, 40.0)
    f._evaluate_quantities_to_deliver(sc, "household_first")
    assert math.isclose(lhh.delivery, 30.0)             # 30/60 of the household order
    assert math.isclose(lo.delivery, 0.0)               # nothing left for firms


def _sc_need_split(f, orders, needs):
    """Two firm clients whose orders carry a need part (KI-100): order_book and order_book_need as retrieve_orders
    snapshots them."""
    links = {k: _Link(v) for k, v in orders.items()}
    f.order_book = dict(orders)
    f.order_book_need = dict(needs)
    return _Sc([(None, Other(k), {"object": links[k]}) for k in orders]), links


def test_need_first_serves_needs_before_restoration():
    # a: order 60 = need 20 + restoration 40; b: order 40 = need 40 (no stock to restore). Stock 70.
    f = _supplier(stock=70.0, total_order=100.0)
    sc, l = _sc_need_split(f, {"a": 60.0, "b": 40.0}, {"a": 20.0, "b": 40.0})
    f._evaluate_quantities_to_deliver(sc, "need_first")
    assert math.isclose(l["b"].delivery, 40.0)          # b's need fully served
    assert math.isclose(l["a"].delivery, 30.0)          # a: need 20 + 10 of its 40 restoration (the 10 left)
    assert math.isclose(l["a"].delivery + l["b"].delivery, 70.0)   # the whole stock, no more
    f._evaluate_quantities_to_deliver(sc, "equal")      # for contrast: equal gives a 42, b only 28 of its need
    assert math.isclose(l["a"].delivery, 42.0) and math.isclose(l["b"].delivery, 28.0)


def test_need_first_rations_needs_pro_rata_when_stock_below_needs():
    f = _supplier(stock=30.0, total_order=100.0)
    sc, l = _sc_need_split(f, {"a": 60.0, "b": 40.0}, {"a": 20.0, "b": 40.0})
    f._evaluate_quantities_to_deliver(sc, "need_first")
    assert math.isclose(l["a"].delivery, 10.0)          # 30 / 60 of each need, no restoration served
    assert math.isclose(l["b"].delivery, 20.0)
    assert math.isclose(l["a"].served_order, 60.0)      # fill rates still against the full order


def test_need_first_without_need_split_is_equal_rationing():
    # orders that carry no need part (order_book_need missing) count wholly as need: same as 'equal'
    f = _supplier(stock=70.0, total_order=100.0)
    sc, lhh, lo = _sc_two_clients(f, 60.0, 40.0)
    f.order_book_need = {}
    f._evaluate_quantities_to_deliver(sc, "need_first")
    assert math.isclose(lhh.delivery, 42.0) and math.isclose(lo.delivery, 28.0)


def test_purchase_plan_carries_need_part_to_the_link():
    # a firm short of stock orders need + restoration; the link carries the need part (KI-100)
    f = Firm(pid="buyer", region="ECU", sector="MAN", sector_type="manufacturing", region_sector="ECU_MAN")
    f.input_mix = {"ECU_COM": 0.5}
    f.eq_needs = {"ECU_COM": 50.0}
    f.input_needs = {"ECU_COM": 50.0}
    f.inventory_duration_target = {"ECU_COM": 4.0}
    f.inventory = {"ECU_COM": 100.0}                     # target 200: 100 short
    f.inventory_restoration_time = 4.0                  # 25 a step of restoration
    f.suppliers = {"s": {"sector": "ECU_COM", "weight": 1.0}}
    f._decide_purchase_plan(adaptive_inventories=False, adaptive_weight=False)
    assert math.isclose(f.purchase_plan["s"], 75.0)
    assert math.isclose(f.purchase_plan_need["s"], 50.0)

    class _Sup:
        pid = "s"
    link = _Link(0.0)
    link.order_need = None
    f.send_purchase_orders(type("Sc", (), {"in_edges": lambda self, a, data=True: [(_Sup(), None, {"object": link})]})())
    assert math.isclose(link.order, 75.0) and math.isclose(link.order_need, 50.0)


def test_need_first_is_an_accepted_mode():
    tp, *_ = build_params({"rationing_mode": "need_first"})
    assert tp.rationing_mode == "need_first"


def test_equal_rations_everyone_proportionally():
    f = _supplier(stock=70.0, total_order=100.0)
    sc, lhh, lo = _sc_two_clients(f, 60.0, 40.0)
    f._evaluate_quantities_to_deliver(sc, "equal")
    assert math.isclose(lhh.delivery, 42.0)             # 60 * 0.7
    assert math.isclose(lo.delivery, 28.0)              # 40 * 0.7


def test_unknown_rationing_mode_rejected():
    with pytest.raises(ValueError):
        build_params({"flow_coverage": 0.9, "rationing_mode": "bogus"})

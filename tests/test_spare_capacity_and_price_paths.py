"""KI-92 and Hormuz Q63 (24 Nov 2026): spare capacity per region_sector or sector, and exogenous price paths.

utilization_rate_by_region_sector: a firm can raise output up to eq/u; u = 1 leaves it no spare capacity (oil and gas
outside the producers with documented spare capacity). exogenous_price_paths: firms of a sector (or region_sector)
sell at eq_price x a piecewise-constant multiplier, in place of their input-cost pass-through. Both off by default.
"""
import math

import pytest

from disruptsc.agents.firm import Firm
from disruptsc.config import _parse_price_paths, _parse_utilization_overrides, price_factor, resolve_keyed
from disruptsc.run_pipeline.fingerprint import build_fingerprint


def _firm(u):
    f = Firm(pid="f1", region="NGA", sector="Oil", sector_type="mining", region_sector="NGA_Oil")
    f.utilization_rate = u
    f.input_mix = {"services": 0.2}
    f.initialize_production(100.0)
    f.initialize_finance(eq_input_cost=20.0, eq_other_cost=10.0, periods_per_year=52.0)
    return f


def test_region_sector_wins_then_sector_then_default():
    m = {"SAU_Oil": 0.8, "Oil": 1.0}
    assert resolve_keyed(m, "SAU_Oil", "Oil", 0.8) == 0.8
    assert resolve_keyed(m, "NGA_Oil", "Oil", 0.8) == 1.0
    assert resolve_keyed(m, "NGA_Gas", "Gas", 0.8) == 0.8


def test_no_spare_capacity_at_u_one():
    f = _firm(1.0)
    assert math.isclose(f.production_capacity, 100.0)
    assert math.isclose(f.idle_capital, 0.0)
    f.production_target = 150.0
    f.adjust_active_capital(1.0)                      # nothing idle to mobilize
    assert math.isclose(f.current_production_capacity, 100.0)


def test_default_spare_capacity_unchanged():
    f = _firm(0.8)
    assert math.isclose(f.production_capacity, 125.0)
    f.production_target = 150.0
    f.adjust_active_capital(1.0)
    assert math.isclose(f.current_production_capacity, 125.0)


def test_parse_utilization_overrides():
    assert _parse_utilization_overrides(None) == {}
    assert _parse_utilization_overrides({"Oil": 1, "SAU_Oil": 0.8}) == {"Oil": 1.0, "SAU_Oil": 0.8}
    for bad in ({"Oil": 0}, {"Oil": 1.2}, {"Oil": "x"}, ["Oil"]):
        with pytest.raises(ValueError):
            _parse_utilization_overrides(bad)


def test_price_path_is_piecewise_constant_and_sorted():
    p = _parse_price_paths({"Oil": {"9": 1.4, 1: 1.2}})["Oil"]
    assert list(p) == [1, 9]
    assert price_factor(p, 0) == 1.0
    assert price_factor(p, 1) == 1.2
    assert price_factor(p, 8) == 1.2
    assert price_factor(p, 9) == 1.4
    assert price_factor(p, 100) == 1.4
    for bad in ({"Oil": {}}, {"Oil": {1: 0}}, {"Oil": {1: -1.0}}, {"Oil": 1.2}):
        with pytest.raises(ValueError):
            _parse_price_paths(bad)


def test_exogenous_price_replaces_pass_through():
    f = _firm(0.8)
    f.eq_price = 1.0
    f.total_order, f.product_stock = 100.0, 0.0
    f.exogenous_price_factor = 1.35
    f.plan_production(sc_network=None, propagate_price=False)   # no pass-through needed: no graph read
    assert math.isclose(f.price, 1.35)
    f.exogenous_price_factor = None
    f.price = 1.0
    f.plan_production(sc_network=None, propagate_price=False)
    assert math.isclose(f.price, 1.0)                           # off: price untouched


def test_fingerprint_records_the_options_only_when_set():
    base = build_fingerprint({})
    assert "utilization_rate_by_region_sector" not in base and "exogenous_price_paths" not in base
    fp = build_fingerprint({"utilization_rate_by_region_sector": {"Oil": 1.0},
                            "exogenous_price_paths": {"Oil": {1: 1.2}}})
    assert fp["utilization_rate_by_region_sector"] == {"Oil": 1.0}
    assert fp["exogenous_price_paths"] == {"Oil": {1: 1.2}}

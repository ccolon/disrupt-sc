"""Hormuz Q85 and Q86 (the user, 9 Dec 2026: "Yes, fix both").

own_region_modes (Q86, KI-106): a cargo listed may use an edge of a listed mode only when the edge's region
is its supplier's or its buyer's region. Network (cost per ton of crude):

    1 KWT field --(roads 1)-- 2 KWT port --(maritime 2, the Gulf)-- 3 Ras Tanura --(pipelines 3, SAU)-- 4 Yanbu
    6 SAU field --(pipelines 1, SAU)-- 3                            4 --(maritime 2)-- 5 buyer (CHN)
    2 --(maritime 20, the Strait and around)-- 5

Without the rule Kuwaiti crude lands at Ras Tanura and takes the Saudi pipeline (1-2-3-4-5, cost 8) rather than
the sea (1-2-5, cost 21); with it, only Saudi crude may. When the sea route closes, Kuwaiti crude has no route.

sector_supplier_draw (Q85, KI-105/KI-107): a buyer of a ruled sector connects to every firm of the origin,
shares by importance when weight_localization is 0, whatever the distances.
"""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from disruptsc.agents.transport_utils import discover_route, discover_routes_batched
from disruptsc.config import _parse_own_region_modes, _parse_sector_supplier_draw
from disruptsc.init_pipeline import routing
from disruptsc.init_pipeline.supply_chain import _attach_sector_draw_rules, _build_rs_cache, _identify_suppliers
from disruptsc.network.commercial_link import CommercialLink
from disruptsc.network.transport_network import TransportNetwork
from disruptsc.run_pipeline.fingerprint import build_stage_fingerprint

CT = "crude"


def _network(rule: bool = True) -> TransportNetwork:
    tn = TransportNetwork()
    tn.cargo_types = [CT]
    for n in range(1, 7):
        tn.add_node(n, id=n, long=float(n), lat=0.0, shipments={}, disruption_duration=0, type="road")
    edges = [(1, 2, 1, "roads", "KWT"), (2, 3, 2, "maritime", None), (3, 4, 3, "pipelines", "SAU"),
             (6, 3, 1, "pipelines", "SAU"), (4, 5, 2, "maritime", None), (2, 5, 20, "maritime", None)]
    for eid, (u, v, cost, mode, region) in enumerate(edges, start=1):
        tn.add_edge(u, v, id=eid, type=mode, km=100.0, name=f"e{eid}", region=region, shipments={},
                    disruption_duration=0, closed=False, **{f"cost_per_ton_{CT}": float(cost)})
    tn.set_own_region_modes({CT: ["pipelines"]} if rule else None)
    return tn


def _link(origin: int, regions: tuple) -> CommercialLink:
    link = CommercialLink(pid=f"L{origin}", supplier_id="S", buyer_id="B", product="Oil", product_type="mining",
                          category="domestic_B2B", origin_node=origin, destination_node=5,
                          use_transport_network=True, cargo_type=CT, delivery=1.0, delivery_in_tons=1.0)
    link.route_regions = frozenset(regions)
    return link


def _assign(tn: TransportNetwork, links: list) -> None:
    specs = [{"link": ln, "origin": ln.origin_node, "destination": 5, "cargo_type": CT, "tons": 1.0} for ln in links]
    routing._precompute_and_assign(specs, tn)


def test_initial_routes_keep_foreign_crude_off_the_pipeline():
    tn = _network()
    kwt, sau = _link(1, ("KWT", "CHN")), _link(6, ("SAU", "CHN"))
    _assign(tn, [kwt, sau])
    assert kwt.route.transport_nodes == [1, 2, 5]
    assert sau.route.transport_nodes == [6, 3, 4, 5]


def test_without_the_rule_foreign_crude_takes_the_pipeline():
    tn = _network(rule=False)
    kwt = _link(1, ("KWT", "CHN"))
    _assign(tn, [kwt])
    assert kwt.route.transport_nodes == [1, 2, 3, 4, 5]


def test_the_buyers_region_opens_its_pipelines():
    tn = _network()
    assert tn.own_region_barred(CT, frozenset({"KWT", "SAU"})) == frozenset()
    assert tn.own_region_barred(CT, frozenset({"KWT", "CHN"})) == frozenset({(3, 4), (3, 6)})
    assert tn.own_region_barred("container", frozenset({"KWT", "CHN"})) == frozenset()
    assert tn.own_region_barred(CT, None) == frozenset()


def _close_sea(tn: TransportNetwork) -> TransportNetwork:
    tn.start_edge_disruption(tn[2][5], 1.0, 3)
    return tn.get_undisrupted_network()


def test_alternative_search_respects_the_rule():
    tn = _network()
    kwt, sau = _link(1, ("KWT", "CHN")), _link(6, ("SAU", "CHN"))
    avail = _close_sea(tn)
    assert discover_route(1, kwt, tn, avail, False) is None
    assert discover_route(6, sau, tn, avail, False).transport_nodes == [6, 3, 4, 5]
    tn_free = _network(rule=False)
    assert discover_route(1, kwt, tn_free, _close_sea(tn_free), False).transport_nodes == [1, 2, 3, 4, 5]


def test_batched_search_respects_the_rule():
    tn = _network()
    kwt, sau = _link(1, ("KWT", "CHN")), _link(6, ("SAU", "CHN"))
    avail = _close_sea(tn)
    out = discover_routes_batched([(1, kwt), (6, sau)], tn, avail, False)
    assert out[0] is None
    assert out[1].transport_nodes == [6, 3, 4, 5]


def test_connectors_of_the_ruled_mode_follow_the_rule():
    # a road from Ras Tanura (3) to a road node 7 at Yanbu, and the terminal's road-pipeline connector 7-4: Kuwaiti
    # crude must not reach Yanbu's pipeline head (4) by road and then the sea through it
    tn = _network(rule=False)
    tn.add_node(7, id=7, long=4.0, lat=1.0, shipments={}, disruption_duration=0, type="road")
    tn.add_edge(3, 7, id=20, type="roads", km=100.0, name="road", region="SAU", shipments={}, disruption_duration=0,
                closed=False, **{f"cost_per_ton_{CT}": 2.0})
    tn.add_edge(7, 4, id=21, type="multimodal", multimodes="roads-pipelines", km=1.0, name="conn", shipments={},
                disruption_duration=0, closed=False, **{f"cost_per_ton_{CT}": 0.5})
    tn.set_own_region_modes({CT: ["pipelines"]})
    assert tn.own_region_barred(CT, frozenset({"KWT", "CHN"})) == frozenset({(3, 4), (3, 6), (4, 7)})
    kwt, sau = _link(1, ("KWT", "CHN")), _link(6, ("SAU", "CHN"))
    avail = _close_sea(tn)
    assert discover_route(1, kwt, tn, avail, False) is None
    # Saudi crude may use both (here the road and the connector are the cheaper way to the pipeline head)
    assert discover_route(6, sau, tn, avail, False).transport_nodes == [6, 3, 7, 4, 5]


def test_rule_validation():
    tn = _network(rule=False)
    with pytest.raises(ValueError, match="unknown cargo type"):
        tn.set_own_region_modes({"lng": ["pipelines"]})
    with pytest.raises(ValueError, match="no edge of mode"):
        tn.set_own_region_modes({CT: ["railways"]})
    tn[3][4]["region"] = float("nan")
    with pytest.raises(ValueError, match="have no 'region'"):
        tn.set_own_region_modes({CT: ["pipelines"]})
    assert _parse_own_region_modes({"crude": "pipelines"}) == {"crude": ["pipelines"]}
    with pytest.raises(ValueError):
        _parse_own_region_modes({"crude": []})


# ---------------------------------------------------------------- sector_supplier_draw

def _firms():
    # three fields of one origin: the nearest is small, the far ones large (importance 1, 3, 6)
    out = {}
    for pid, imp, lon in [(10, 1.0, 1.0), (11, 3.0, 5.0), (12, 6.0, 6.0)]:
        out[pid] = SimpleNamespace(pid=pid, importance=imp, od_point=-2, long=lon, lat=0.0,
                                   region_sector="ARE_Oil")
    return out


def _cache(rules):
    firms = _firms()
    rs_cache, lon, lat = _build_rs_cache(firms, {"ARE_Oil": [10, 11, 12]}, None)
    _attach_sector_draw_rules(rs_cache, rules)
    return rs_cache, lon, lat


def test_ruled_sector_connects_to_every_field_by_size():
    rs_cache, lon, lat = _cache({"Oil": {"nb_suppliers": "all", "weight_localization": 0.0}})
    buyer = SimpleNamespace(pid="b", od_point=-2, long=0.0, lat=0.0, region_sector="CHN_Refining")
    np.random.seed(0)
    kind, ids, w, _ = _identify_suppliers(buyer, "ARE_Oil", rs_cache, 1, 1.0, set(), lon, lat, False)
    assert kind == "firm" and sorted(ids) == [10, 11, 12]
    shares = dict(zip(ids, w))
    assert shares[10] == pytest.approx(0.1) and shares[11] == pytest.approx(0.3) and shares[12] == pytest.approx(0.6)


def test_other_sectors_keep_the_global_draw():
    rs_cache, lon, lat = _cache({"Gas": {"nb_suppliers": "all", "weight_localization": 0.0}})
    buyer = SimpleNamespace(pid="b", od_point=-2, long=0.0, lat=0.0, region_sector="CHN_Refining")
    np.random.seed(0)
    _, ids, w, _ = _identify_suppliers(buyer, "ARE_Oil", rs_cache, 1, 1.0, set(), lon, lat, False)
    assert len(ids) == 1 and w == [1.0]


def test_sector_draw_parsing():
    assert _parse_sector_supplier_draw({"Oil": {"nb_suppliers": "all", "weight_localization": 0}}) == \
        {"Oil": {"nb_suppliers": "all", "weight_localization": 0.0}}
    for bad in ({"Oil": {"nb_suppliers": 0}}, {"Oil": {"weight_localization": -1}}, {"Oil": {"nb": 2}}, {"Oil": {}}):
        with pytest.raises(ValueError):
            _parse_sector_supplier_draw(bad)


def test_fingerprints_change_only_when_the_keys_are_set():
    base = {"scope": "X", "seed": 0}
    with_draw = {**base, "sector_supplier_draw": {"Oil": {"nb_suppliers": "all"}}}
    with_rule = {**base, "own_region_modes": {"crude": ["pipelines"]}}
    fp = lambda c, s: build_stage_fingerprint(c, s)["hash"]
    assert fp(with_draw, "agents") == fp(base, "agents")
    assert fp(with_draw, "sc_network") != fp(base, "sc_network")
    assert fp(with_rule, "sc_network") == fp(base, "sc_network")
    assert fp(with_rule, "logistic_routes") != fp(base, "logistic_routes")

"""Wire the supply-chain network: supplier selection for firms, households, countries."""

from __future__ import annotations

import logging
import math
import random

import numpy as np

from disruptsc.agents.firm import Firm
from disruptsc.network.commercial_link import CommercialLink
from disruptsc.network.sc_network import ScNetwork
from disruptsc.utils import progress


# ------------------------------------------------------------------
# Public API
# ------------------------------------------------------------------

def build_supply_chain_network(
    firms: dict,
    households: dict,
    countries: dict,
    mrio,
    sector_table,
    nb_suppliers_per_input: float,
    weight_localization_firm: float,
    weight_localization_household: float,
    sector_to_cargo_type: dict,
    transport_network=None,
    weight_localization_import: float = 0.0,
    per_sector_import_links: bool = False,
    sector_supplier_draw: dict | None = None,
) -> ScNetwork:
    """Build full supply-chain graph.  Returns populated ScNetwork.

    *sector_supplier_draw* ({sector: {"nb_suppliers": "all" | n, "weight_localization": w}})
    replaces the global draw for the suppliers of those sectors (Hormuz Q85)."""
    sc = ScNetwork()
    # Country products are recognized by their region prefix (works for both
    # the legacy "BLOC_imports" product and sector-resolved "BLOC_SECTOR").
    country_pids = set(countries.keys())
    # Product sector -> sector type, to cargo-type import links by the product
    # actually shipped (grain vs machinery) instead of a flat "imports" type.
    sector_types = {}
    if sector_table is not None and "type" in sector_table.columns:
        sector_types = sector_table.set_index("sector")["type"].to_dict()

    # --- Build index: region_sector -> [firm_pid, ...] ---
    rs_to_firms = {}
    for f in firms.values():
        rs_to_firms.setdefault(f.region_sector, []).append(f.pid)

    # Precompute per-region-sector candidate arrays (pids, importance, coords)
    # once, so supplier selection can vectorize the distance computation
    # instead of looping in Python over every candidate for every buyer.
    rs_cache, node_lon, node_lat = _build_rs_cache(firms, rs_to_firms, transport_network)
    _attach_sector_draw_rules(rs_cache, sector_supplier_draw)
    use_tn = transport_network is not None

    # 0b. Aggregate per-product import inputs into one entry per partner for
    # every buyer, then (optionally) tilt each buyer's import mix by distance
    # to the partners' gateways - RAS-rebalanced so national MRIO totals per
    # partner are conserved. Buyers near a border source more from the country
    # behind it (border effect), which is what makes partner-specific border
    # disruptions regionally differentiated.
    if per_sector_import_links:
        # input_mix / sector_consumption keep their sector-resolved country
        # entries ("UKRW_A01"): each maps to a per-sector seller sub-agent,
        # so no aggregation and no dominant-type bookkeeping is needed.
        firm_import_ptype = {f.pid: {} for f in firms.values()}
        hh_import_ptype = {hh.pid: {} for hh in households.values()}
    else:
        firm_import_ptype = {
            f.pid: _aggregate_import_inputs(f.input_mix, country_pids, sector_types)
            for f in firms.values()
        }
        hh_import_ptype = {
            hh.pid: _aggregate_import_inputs(hh.sector_consumption, country_pids, sector_types)
            for hh in households.values()
        }
    if weight_localization_import > 0:
        _localize_import_mixes(firms, countries, weight_localization_import,
                               value_key="input_mix",
                               scale=lambda f: getattr(f, "importance", 1.0) or 1.0)
        _localize_import_mixes(households, countries, weight_localization_import,
                               value_key="sector_consumption", scale=lambda h: 1.0)

    # 1. Households select retailers (domestic B2C + import B2C)
    logging.info("Households selecting retailers")
    for hh in progress(households.values(), "Households", total=len(households)):
        _household_select_suppliers(
            hh, sc, firms, countries, rs_cache,
            nb_suppliers_per_input, weight_localization_household,
            sector_to_cargo_type, country_pids, hh_import_ptype[hh.pid],
            transport_network, node_lon, node_lat, use_tn,
        )

    # 2. Countries select exporters and create transit links
    logging.info("Countries selecting exporters and creating transit links")
    share_exporting = {}
    if sector_table is not None and "share_exporting_firms" in sector_table.columns:
        share_exporting = sector_table.set_index("sector")["share_exporting_firms"].to_dict()

    for country in progress(countries.values(), "Countries", total=len(countries)):
        _country_select_suppliers(
            country, sc, firms, countries, rs_to_firms,
            share_exporting, sector_to_cargo_type,
        )

    # 3. Firms select B2B + import suppliers
    logging.info("Firms selecting suppliers")
    for firm in progress(firms.values(), "Firms", total=len(firms)):
        _firm_select_suppliers(
            firm, sc, firms, countries, rs_cache,
            nb_suppliers_per_input, weight_localization_firm,
            sector_to_cargo_type, country_pids, firm_import_ptype[firm.pid],
            transport_network, node_lon, node_lat, use_tn,
        )

    # 4. Cleanup: remove disconnected agents
    _cleanup_disconnected(sc, firms, countries, households)

    # 5. Iteratively remove firms without clients
    total_removed = 0
    for iteration in range(10):
        removed = sc.remove_useless_commercial_links()
        if removed == 0:
            logging.info(f"Cleanup converged after {iteration + 1} iterations")
            break
        total_removed += removed
        # Sync firms dict with network
        current_pids = {n.pid for n in sc.nodes() if isinstance(n, Firm)}
        for fid in list(firms.keys()):
            if fid not in current_pids:
                del firms[fid]
    else:
        logging.warning("Cleanup did not converge in 10 iterations")

    if total_removed:
        logging.info(f"Total firms removed in cleanup: {total_removed}")

    logging.info(f"Supply chain: {sc.number_of_nodes()} nodes, {sc.number_of_edges()} edges")
    return sc


def load_pipelined_flows(sc: ScNetwork, rules: dict | None, bundle_shares: dict | None) -> tuple[int, int]:
    """Mark the share of every commercial link that reaches its buyer by pipeline.

    ``pipelined_flows.products`` lists the products (sector codes; B06 = crude
    oil and natural gas) that travel by pipeline, which the transport network
    does not carry - neither disrupted by the river nor a back-up for it. A
    link whose product is one of them is pipelined in full; an import bundle
    (``{BLOC}_imports``) for the share its MRIO composition gives to those
    products; an optional ``buyer_sectors`` list restricts the rule to those
    buyers. The share is a load-time rule on the final link set, not a cache
    key, re-applied on every load like the inventory targets; the delivery
    split happens in transport_utils.send_shipment. Returns (links marked,
    links with a share below 1). Without a rule every share is 0 (the model
    as before).
    """
    from disruptsc.init_pipeline.agents import _bundle_composition
    rules = rules or {}
    products = {str(p) for p in (rules.get("products") or [])}
    buyers = rules.get("buyer_sectors")
    buyers = {str(b) for b in buyers} if buyers else None
    n_full = n_part = 0
    for _, buyer, data in sc.edges(data=True):
        link: CommercialLink = data["object"]
        share = 0.0
        if products and (buyers is None or getattr(buyer, "sector", None) in buyers):
            product = link.product
            sector = product.split("_", 1)[-1] if "_" in product else product
            if sector in products:
                share = 1.0
            elif sector == "imports" and hasattr(buyer, "region") and hasattr(buyer, "sector"):
                comp = _bundle_composition(buyer, product, bundle_shares) or {}
                share = min(1.0, sum(v for s, v in comp.items() if s in products))
        link.pipelined_share = share
        if share >= 1.0:
            n_full += 1
        elif share > 0.0:
            n_part += 1
    if products:
        logging.info(f"pipelined_flows: products {sorted(products)}"
                     f"{'' if buyers is None else ' to buyers ' + str(sorted(buyers))}: "
                     f"{n_full:,} links pipelined in full, {n_part:,} import bundles in part "
                     f"(of {sc.number_of_edges():,})")
    return n_full, n_part


# ------------------------------------------------------------------
# Household supplier selection
# ------------------------------------------------------------------

def _household_select_suppliers(hh, sc, firms, countries, rs_cache,
                                nb_suppliers_per_input, weight_loc,
                                sector_to_cargo_type, country_pids, import_ptype,
                                transport_network, node_lon, node_lat, use_tn):
    hh.purchase_plan = {}
    hh.retailers = {}
    # National government/investment agents override the globals: no geographic weighting
    # (weight_localization=0) and connect to every supplier in each sector (large nb), so
    # a single aggregate buyer spreads demand by firm size and sees localized disruption.
    w_loc = weight_loc if hh.weight_localization is None else hh.weight_localization
    nb = nb_suppliers_per_input if hh.nb_suppliers is None else hh.nb_suppliers
    for region_sector, amount in sorted(hh.sector_consumption.items()):   # deterministic draw order (KI-34)
        supplier_type, ids, weights, distances = _identify_suppliers(
            hh, region_sector, rs_cache,
            nb, w_loc, country_pids,
            node_lon, node_lat, use_tn,
        )
        for sid, w in zip(ids, weights):
            if supplier_type == "country":
                supplier = countries[sid]
                category = "import_B2C"
                ptype = (supplier.sector_type if supplier.sector_type != "imports"
                         else import_ptype.get(sid, "imports"))
                distance = _distance_between(hh, supplier, transport_network)
            else:
                supplier = firms[sid]
                category = "domestic_B2C"
                ptype = supplier.sector_type
                distance = _distance_between(hh, supplier, transport_network)

            link = CommercialLink(
                pid=f"{sid}->{hh.pid}", product=region_sector, product_type=ptype,
                category=category, origin_node=supplier.od_point,
                destination_node=hh.od_point, supplier_id=sid, buyer_id=hh.pid,
            )
            link.determine_cargo_type(sector_to_cargo_type)
            sc.add_edge(supplier, hh, object=link)
            sc[supplier][hh]["weight"] = w

            hh.purchase_plan[sid] = w * amount
            hh.retailers[sid] = {"sector": region_sector, "weight": w}
            supplier.clients[hh.pid] = {"sector": "households", "share": 0,
                                        "transport_share": 0, "distance": distance}


# ------------------------------------------------------------------
# Country supplier selection
# ------------------------------------------------------------------

def _country_select_suppliers(country, sc, firms, countries, rs_to_firms,
                              share_exporting, sector_to_cargo_type):
    # Transit links (loaded from the transit matrix; values are
    # {"quantity": model-units/step, "cargo_type": str} - a bare float is
    # accepted for backward compatibility and rides as dry_bulk).
    for selling_pid, spec in sorted(country.transit_from.items()):   # deterministic draw order (KI-34)
        if isinstance(spec, dict):
            quantity = spec["quantity"]
            cargo_type = spec.get("cargo_type") or "dry_bulk"
        else:
            quantity, cargo_type = spec, "dry_bulk"
        seller = countries[selling_pid]
        link = CommercialLink(
            pid=f"{selling_pid}->{country.pid}", product="transit",
            product_type="transit", category="transit",
            origin_node=seller.od_point, destination_node=country.od_point,
            supplier_id=selling_pid, buyer_id=country.pid,
        )
        link.cargo_type = cargo_type
        sc.add_edge(seller, country, object=link)
        sc[seller][country]["weight"] = 1
        country.purchase_plan[selling_pid] = quantity
        seller.clients[country.pid] = {"sector": country.pid, "share": 0, "transport_share": 0}

    # Export links: country buys from domestic firms
    present_rs = set(rs_to_firms.keys())
    for region_sector in sorted(country.qty_purchased.keys()):   # deterministic draw order (KI-34)
        if region_sector not in present_rs:
            continue
        potential = rs_to_firms[region_sector]

        # How many firms to select
        sector = region_sector.split("_", 1)[1] if "_" in region_sector else region_sector
        if sector in share_exporting:
            nb = max(1, round(len(potential) * share_exporting[sector]))
        else:
            nb = 1
        nb = min(nb, len(potential))

        selected_ids, selected_weights = _select_by_importance(potential, nb, firms)

        for sid, w in zip(selected_ids, selected_weights):
            supplier = firms[sid]
            link = CommercialLink(
                pid=f"{sid}->{country.pid}", product=region_sector,
                product_type=supplier.sector_type, category="export",
                origin_node=supplier.od_point, destination_node=country.od_point,
                supplier_id=sid, buyer_id=country.pid,
            )
            link.determine_cargo_type(sector_to_cargo_type)
            sc.add_edge(supplier, country, object=link)
            sc[supplier][country]["weight"] = w

            country.qty_purchased_perfirm[sid] = {
                "sector": region_sector, "weight": w,
                "amount": country.qty_purchased[region_sector] * w,
            }
            country.purchase_plan[sid] = country.qty_purchased[region_sector] * w
            distance = _distance_between(country, supplier)
            supplier.clients[country.pid] = {"sector": country.pid, "share": 0,
                                             "transport_share": 0, "distance": distance}


# ------------------------------------------------------------------
# Firm supplier selection
# ------------------------------------------------------------------

def _aggregate_import_inputs(needs: dict, country_pids: set, sector_types: dict) -> dict:
    """Fold per-product import entries (sector-resolved MRIO) into one
    "{COUNTRY}_imports" entry per partner, mutating *needs* in place.

    The supply-chain graph holds one edge per (supplier, buyer) pair, so
    per-product country links would silently overwrite each other. The
    aggregate keeps the exact total; the buyer's product mix survives as
    the returned {country: dominant_sector_type} used to cargo-type the
    single link (a food firm's imports ride as dry_bulk, an automotive
    firm's as container).
    """
    by_country: dict = {}
    for key in list(needs.keys()):
        region = key.split("_", 1)[0]
        if region in country_pids and not key.endswith("_imports"):
            by_country.setdefault(region, []).append((key, needs.pop(key)))
    dominant_ptype = {}
    for country, entries in by_country.items():
        agg_key = f"{country}_imports"
        needs[agg_key] = needs.get(agg_key, 0.0) + sum(w for _, w in entries)
        type_w: dict = {}
        for key, w in entries:
            sec = key.split("_", 1)[1]
            t = sector_types.get(sec, "imports")
            type_w[t] = type_w.get(t, 0.0) + w
        dominant_ptype[country] = max(type_w, key=type_w.get)
    return dominant_ptype


def _localize_import_mixes(buyers: dict, countries: dict, gamma: float,
                           value_key: str, scale) -> None:
    """Tilt each buyer's per-partner import entries by distance to the
    partner's gateway (weight d^-gamma relative to the partner's mean buyer
    distance), then RAS-rebalance so that (a) each buyer's TOTAL import value
    is unchanged (production technology / consumption budget preserved) and
    (b) each partner's size-weighted national total is unchanged (MRIO totals
    conserved). Buyers with no entry for a partner stay at zero.

    There is no observed regional-import-mix dataset to calibrate gamma
    against (FIGARO-REG's regional differentiation is itself assumption);
    gamma expresses the border effect needed for partner-specific border
    disruption scenarios to hit near-border regions harder.
    """
    import math

    def hav_km(lo1, la1, lo2, la2):
        lo1, la1, lo2, la2 = map(math.radians, (lo1, la1, lo2, la2))
        return 6371 * 2 * math.asin(math.sqrt(
            math.sin((la2 - la1) / 2) ** 2
            + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2))

    # Partners are the PARENT country blocs (pid == region); per-sector
    # seller sub-agents ("UKRW_A01") belong to their parent's column. A
    # buyer's entries for one partner may be a single aggregated
    # "{PID}_imports" key or several sector-resolved keys - the tilt and
    # RAS operate on the per-partner SUM, and the resulting factor is
    # applied to every key of that partner (product mix within the partner
    # preserved).
    partners = [c for c in countries.values()
                if c.long is not None and c.lat is not None and c.region == c.pid]
    if not partners:
        return
    b_list = [b for b in buyers.values()
              if getattr(b, "long", None) is not None]
    partner_pids = {c.pid for c in partners}
    # matrices as dicts of dicts (sparse over buyers' actual partners)
    W, D, KMAP = {}, {}, {}
    for b in b_list:
        vals = getattr(b, value_key)
        kmap: dict = {}
        for k, v in vals.items():
            reg = k.split("_", 1)[0]
            if reg in partner_pids and v > 0:
                kmap.setdefault(reg, []).append(k)
        if not kmap:
            continue
        KMAP[b.pid] = kmap
        W[b.pid] = {pid: sum(vals[k] for k in ks) for pid, ks in kmap.items()}
        D[b.pid] = {pid: max(hav_km(b.long, b.lat,
                                    countries[pid].long, countries[pid].lat), 25.0)
                    for pid in kmap}
    if not W:
        return
    s = {b.pid: float(scale(b)) for b in b_list if b.pid in W}
    # per-partner mean distance (unweighted) for a scale-free tilt
    dmean = {}
    for pid in partner_pids:
        ds = [D[bp][pid] for bp in W if pid in W[bp]]
        if ds:
            dmean[pid] = sum(ds) / len(ds)
    T = {bp: {pid: w * (D[bp][pid] / dmean[pid]) ** (-gamma)
              for pid, w in row.items()}
         for bp, row in W.items()}
    row_target = {bp: sum(row.values()) for bp, row in W.items()}
    col_target = {}
    for bp, row in W.items():
        for pid, w in row.items():
            col_target[pid] = col_target.get(pid, 0.0) + w * s[bp]
    for _ in range(40):
        for bp, row in T.items():
            f = row_target[bp] / (sum(row.values()) or 1.0)
            for pid in row:
                row[pid] *= f
        colsum = {}
        for bp, row in T.items():
            for pid, w in row.items():
                colsum[pid] = colsum.get(pid, 0.0) + w * s[bp]
        maxdev = 0.0
        for bp, row in T.items():
            for pid in row:
                f = col_target[pid] / (colsum[pid] or 1.0)
                row[pid] *= f
                maxdev = max(maxdev, abs(f - 1.0))
        if maxdev < 1e-6:
            break
    # write back: scale every key of the partner by the RAS factor
    by_pid = {b.pid: b for b in b_list}
    for bp, row in T.items():
        vals = getattr(by_pid[bp], value_key)
        for pid, w in row.items():
            factor = w / W[bp][pid] if W[bp][pid] > 0 else 1.0
            for k in KMAP[bp][pid]:
                vals[k] *= factor
    logging.info(
        f"Import localization (gamma={gamma}): tilted {len(W)} buyers' import "
        f"mixes across {len(dmean)} partners; national totals conserved by RAS")


def _firm_select_suppliers(firm, sc, firms, countries, rs_cache,
                           nb_suppliers_per_input, weight_loc,
                           sector_to_cargo_type, country_pids, import_ptype,
                           transport_network, node_lon, node_lat, use_tn):
    for sector_id, sector_weight in sorted(firm.input_mix.items()):   # deterministic draw order (KI-34)
        supplier_type, ids, weights, distances = _identify_suppliers(
            firm, sector_id, rs_cache,
            nb_suppliers_per_input, weight_loc, country_pids,
            node_lon, node_lat, use_tn,
        )
        for sid, w in zip(ids, weights):
            if supplier_type == "country":
                supplier = countries[sid]
                category = "import"
                ptype = (supplier.sector_type if supplier.sector_type != "imports"
                         else import_ptype.get(sid, "imports"))
            else:
                supplier = firms[sid]
                category = "domestic_B2B"
                ptype = supplier.sector_type

            link = CommercialLink(
                pid=f"{sid}->{firm.pid}", product=sector_id, product_type=ptype,
                category=category, origin_node=supplier.od_point,
                destination_node=firm.od_point, supplier_id=sid, buyer_id=firm.pid,
            )
            link.determine_cargo_type(sector_to_cargo_type)
            sc.add_edge(supplier, firm, object=link)
            sc[supplier][firm]["weight"] = sector_weight * w

            firm.suppliers[sid] = {"sector": sector_id, "weight": w, "satisfaction": 1}
            distance = _distance_between(firm, supplier, transport_network)
            supplier.clients[firm.pid] = {"sector": firm.sector, "share": 0,
                                          "transport_share": 0, "distance": distance}


# ------------------------------------------------------------------
# Core supplier identification (shared by firms + households)
# ------------------------------------------------------------------

def _identify_suppliers(buyer, region_sector, rs_cache,
                        nb_suppliers_per_input, weight_loc, country_pids,
                        node_lon, node_lat, use_tn):
    """Return (supplier_type, selected_ids, weights, distances|None).

    Vectorized over candidate suppliers: importance and candidate coordinates
    are read from the precomputed per-region-sector cache, and the buyer→
    candidate distances are computed in one numpy op. This is arithmetically
    identical to the old per-candidate Python loop (same candidate order, same
    distance formula), so the ``np.random.choice`` draw is unchanged for a
    given seed.
    """

    # Import case. With per-sector import links the product IS a country
    # sub-agent pid ("UKRW_A01"): exact match first. Otherwise the region
    # prefix maps to the aggregated country agent (legacy "BLOC_imports"
    # and aggregated-link sector-resolved products).
    if region_sector in country_pids:
        return "country", [region_sector], [1.0], None
    region = region_sector.split("_", 1)[0]
    if region in country_pids:
        return "country", [region], [1.0], None

    entry = rs_cache.get(region_sector)
    if entry is None:
        raise ValueError(f"{buyer.pid}: no supplier for {region_sector}")

    pids = entry["pids"]
    importances = entry["importance"]
    cand_lon, cand_lat, cand_od = entry["lon"], entry["lat"], entry["od"]
    draw_rule = entry.get("draw")   # sector_supplier_draw (Hormuz Q85)
    if draw_rule is not None and "weight_localization" in draw_rule:
        weight_loc = draw_rule["weight_localization"]

    # Remove self (a firm buying from its own region_sector). Households have
    # no region_sector attribute, so this is a no-op for them.
    if getattr(buyer, "region_sector", None) == region_sector:
        keep = entry["pid_arr"] != buyer.pid
        if not keep.all():
            pids = [p for p, m in zip(pids, keep) if m]
            importances = importances[keep]
            cand_lon, cand_lat, cand_od = cand_lon[keep], cand_lat[keep], cand_od[keep]

    n = len(pids)
    if n == 0:
        raise ValueError(f"{buyer.pid}: no supplier for {region_sector}")

    raw_dists = _distances_from_buyer(buyer, cand_lon, cand_lat, cand_od,
                                      node_lon, node_lat, use_tn)
    dists = _rescale(raw_dists)
    weighted = importances / (dists ** weight_loc)

    # Draw nb suppliers
    nb_rule = draw_rule.get("nb_suppliers") if draw_rule is not None else None
    if nb_rule == "all":
        nb = n
    else:
        nb = _draw_nb_suppliers(nb_rule if nb_rule is not None else nb_suppliers_per_input, n)
    probs = weighted / weighted.sum()
    chosen_idx = np.random.choice(n, size=nb, p=probs, replace=False)
    chosen_ids = [pids[i] for i in chosen_idx]
    chosen_w = probs[chosen_idx]
    chosen_w = chosen_w / chosen_w.sum()

    chosen_dists = [raw_dists[i] for i in chosen_idx]
    return "firm", chosen_ids, chosen_w.tolist(), chosen_dists


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------

def _build_rs_cache(firms, rs_to_firms, transport_network):
    """Precompute per-region-sector candidate arrays for fast supplier draws.

    Returns (rs_cache, node_lon, node_lat) where rs_cache[region_sector] holds
    the candidate pids (in ``rs_to_firms`` order) plus numpy arrays of their
    importance, transport-node coordinates, and od_points.
    """
    node_lon, node_lat = {}, {}
    if transport_network is not None:
        for nid, data in transport_network.nodes(data=True):
            node_lon[nid] = data["long"]
            node_lat[nid] = data["lat"]

    rs_cache = {}
    for rs, pid_list in rs_to_firms.items():
        n = len(pid_list)
        imp = np.empty(n, dtype=float)
        lon = np.empty(n, dtype=float)
        lat = np.empty(n, dtype=float)
        od = np.empty(n, dtype=np.int64)
        for i, p in enumerate(pid_list):
            f = firms[p]
            imp[i] = f.importance
            o = getattr(f, "od_point", -1)
            od[i] = o
            if transport_network is not None:
                lon[i] = node_lon.get(o, np.nan)
                lat[i] = node_lat.get(o, np.nan)
            else:
                lon[i] = getattr(f, "long", 0.0)
                lat[i] = getattr(f, "lat", 0.0)
        rs_cache[rs] = {
            "pids": list(pid_list),
            "pid_arr": np.array(pid_list, dtype=object),
            "importance": imp,
            "lon": lon, "lat": lat, "od": od,
        }
    return rs_cache, node_lon, node_lat


def _attach_sector_draw_rules(rs_cache: dict, rules: dict | None):
    """Attach the ``sector_supplier_draw`` rule of each region_sector's sector to its cache entry
    (read by _identify_suppliers). Hormuz Q85, KI-105/KI-107 (9 Dec 2026): with one supplier per
    input and the distances rescaled within each draw, 88 % of the UAE's crude buyers drew an
    offshore field; crude buyers now connect to every field of an origin, shares by field size."""
    if not rules:
        return
    counts: dict = {}
    for rs, entry in rs_cache.items():
        sector = rs.split("_", 1)[1] if "_" in rs else rs
        rule = rules.get(sector)
        if rule:
            entry["draw"] = dict(rule)
            counts[sector] = counts.get(sector, 0) + 1
    for sector, rule in sorted(rules.items()):
        logging.info(f"sector_supplier_draw: {sector} {rule} on {counts.get(sector, 0)} region_sector(s)")
        if not counts.get(sector):
            logging.warning(f"sector_supplier_draw: no firm of sector {sector!r}; the rule does nothing")


def _distances_from_buyer(buyer, cand_lon, cand_lat, cand_od,
                          node_lon, node_lat, use_tn):
    """Vectorized buyer→candidate distances, matching ``_distance_between``.

    Reproduces the scalar path exactly: od_point == -1 on either side -> 1.0;
    with a transport network, ``degrees_to_km`` between transport-node coords
    (same-node -> 0.0); without one, the euclidean lon/lat fallback (0 -> 1.0).
    """
    buyer_od = getattr(buyer, "od_point", -1)
    n = len(cand_od)
    if buyer_od == -1:
        return np.ones(n, dtype=float)

    if use_tn:
        blon = node_lon.get(buyer_od)
        blat = node_lat.get(buyer_od)
        if blon is None:  # buyer node absent from network (shouldn't happen)
            blon, blat = getattr(buyer, "long", 0.0), getattr(buyer, "lat", 0.0)
        lat_km = 111.0 * np.abs(cand_lat - blat)
        lon_km = 111.0 * np.abs(cand_lon - blon) * np.cos(np.radians((blat + cand_lat) / 2.0))
        d = np.sqrt(lat_km ** 2 + lon_km ** 2)
        d = np.where(cand_od == buyer_od, 0.0, d)
    else:
        blon, blat = getattr(buyer, "long", 0.0), getattr(buyer, "lat", 0.0)
        ew = (cand_lon - blon) * 112.5
        ns = (cand_lat - blat) * 111.0
        d = np.sqrt(ew ** 2 + ns ** 2)
        d = np.where(d == 0.0, 1.0, d)  # matches `... or 1.0`

    d = np.where(cand_od == -1, 1.0, d)
    return d


def _distance_between(a, b, transport_network=None):
    if getattr(a, "od_point", -1) == -1 or getattr(b, "od_point", -1) == -1:
        return 1.0
    if transport_network is not None:
        return transport_network.get_distance_between_nodes(a.od_point, b.od_point)
    ax, ay = getattr(a, "long", 0), getattr(a, "lat", 0)
    bx, by = getattr(b, "long", 0), getattr(b, "lat", 0)
    ew = (bx - ax) * 112.5
    ns = (by - ay) * 111
    return math.sqrt(ew ** 2 + ns ** 2) or 1.0


def _rescale(values, lo=0.1, hi=1.0):
    mn, mx = values.min(), values.max()
    if mx - mn < 1e-9:
        return np.full_like(values, (lo + hi) / 2)
    return lo + (values - mn) / (mx - mn) * (hi - lo)


def _draw_nb_suppliers(nb_suppliers_per_input: float, max_available: int) -> int:
    if nb_suppliers_per_input <= 1:
        nb = 1
    elif nb_suppliers_per_input < 2:
        nb = 2 if random.random() < (nb_suppliers_per_input - 1) else 1
    else:
        # Integer >= 2 (unchanged for the default 2). Representative national agents pass
        # a large value to connect to every supplier in the sector (capped at max_available
        # below), so their aggregate demand spreads across firms by size.
        nb = int(round(nb_suppliers_per_input))
    return min(nb, max_available)


def _select_by_importance(potential_pids, nb, firms):
    importances = np.array([firms[p].importance for p in potential_pids], dtype=float)
    importances = _rescale(importances)
    probs = importances / importances.sum()
    chosen = np.random.choice(potential_pids, size=min(nb, len(potential_pids)),
                              p=probs, replace=False).tolist()
    weights = np.array([firms[p].importance for p in chosen], dtype=float)
    weights = weights / weights.sum()
    return chosen, weights.tolist()


def _cleanup_disconnected(sc, firms, countries, households):
    node_pids = {n.pid for n in sc}
    for label, agents in [("firms", firms), ("countries", countries), ("households", households)]:
        to_remove = [pid for pid in agents if pid not in node_pids]
        if to_remove:
            logging.warning(f"Removing {len(to_remove)} disconnected {label}")
            for pid in to_remove:
                del agents[pid]

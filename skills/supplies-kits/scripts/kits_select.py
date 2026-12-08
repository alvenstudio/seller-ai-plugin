#!/usr/bin/env python3
"""Точный объём из целых поставок готовых Super-заявок — чистый подбор над ответами `supplies_orders_get`.

    python3 kits_select.py rows    in.json  # {"sku", "orders": [ответы supplies_orders_get], "now": "…Z",
                                            #  "dropoff_ids": [точки отгрузки, откуда везут] | null} → кандидаты
    python3 kits_select.py select  in.json  # {"rows": [...], "target": 6000 | "targets": [6000, 3000],
                                            #  "allow_repeats": true, "exclude_supply_ids": [...],
                                            #  "include_supply_ids": [...], "include_clusters": [...],
                                            #  "need": [{"cluster_id", "name", "need", "ads"}] | null,
                                            #  "node_limit": 300000,
                                            #  "packing": {"type": "BOX" | "PALLET", "box_size", "pallet_size"} | null,
                                            #  "allow_repack": true}
    python3 kits_select.py by_need in.json  # {"rows": [...], "need": [{"cluster_id", "name", "need", "ads"}],
                                            #  "exclude_supply_ids": [...], "include_supply_ids": [...],
                                            #  "include_clusters": [...], "total": 1128 | null, "node_limit": 1000000,
                                            #  "packing": {...} | null, "allow_repack": true}
                                            #  → кругами по поставке на кластер с непокрытой потребностью: больше
                                            #  покрыто (ровно total —
                                            #  лучше всего) → меньше поставок другого типа мест → больше штук начатых →
                                            #  меньше заявок; остаток новой заявки — только в кластеры с продажами;
                                            #  `packing_alternatives` и `skipped_same_type` — пропущенные кластеры

Атом — целая поставка (кластер) заявки: весь её товар и все её грузоместа, как их подали. `packing` — упаковка товара на
руках: поставка с местами другого типа (у пользователя коробки, а подана палетой, или наоборот) получает `repack` — как
её везти — и берётся, только если без неё не покрыть потребность (`by_need`) или не набрать объём (`select`); без
`allow_repack` не берётся вовсе. Приоритеты подбора `select`: точная сумма → меньше поставок другого типа мест →
больше начатых заявок, взятых до конца → больше штук из начатых заявок → больше разных кластеров → меньше новых
заявок → меньше поставок → при равенстве — поставки с более ранним слотом (без слота — последними). «Начатая»
заявка — та, часть поставок которой уже отгружена или уже взята в комплекты
(`exclude_supply_ids`), а часть ещё ждёт. Несколько объёмов (`targets`) — непересекающиеся комплекты: поставки
первого не входят во второй, а их заявки для второго — начатые. Приоритеты `by_need` — в его описании; перебор у
обоих один (`_search`).
"""
import argparse
import itertools
import json
import math
import sys
from collections import namedtuple
from datetime import datetime, timezone

SHIPPED = {"ACCEPTED_AT_SUPPLY_WAREHOUSE", "IN_TRANSIT", "ACCEPTANCE_AT_STORAGE_WAREHOUSE",
           "REPORTS_CONFIRMATION_AWAITING", "REPORT_REJECTED", "COMPLETED"}


class KitError(ValueError):
    pass


def _ts(v):
    return datetime.fromisoformat(v.replace("Z", "+00:00")) if v else None


_LAST = datetime.max.replace(tzinfo=timezone.utc)  # строка без слота — после всех слотов


def _slot_key(v):
    """Ключ сортировки по началу слота: без пояса — UTC (так его отдаёт страница заявки), без слота — в конец."""
    t = _ts(v)
    if t is None:
        return _LAST
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def rows_from_orders(order_pages, sku, now=None, dropoff_ids=None):
    """Кандидаты и причины отказа по каждой поставке: Super-заявка, поставка READY_TO_SUPPLY или DATA_FILLING (владелец
    06.11.2026: чего у заявки не хватает — слота, водителя и машины — заполняют и берут: `needs_timeslot`,
    `needs_vehicle`; null — водитель ещё не прочитан), один SKU, места заполнены, точка отгрузки — из `dropoff_ids`
    (откуда пользователь везёт), если они заданы."""
    sku, now_ts = str(sku), _ts(now) if now else None
    points = {str(x) for x in dropoff_ids} if dropoff_ids else None
    rows, rejected = [], []
    for page in order_pages:
        o = page.get("order") or {}
        oid = str(o.get("order_id"))
        comp = {}
        for item in page.get("items") or []:
            for s in item.get("supplies") or []:
                comp.setdefault(str(s["supply_id"]), {})[str(item["sku"])] = int(s.get("quantity") or 0)
        cargo = {}
        for c in page.get("cargoes") or []:
            cargo.setdefault(str(c["supply_id"]), []).append(c)
        supplies = page.get("supplies") or []
        started = any(s.get("state") in SHIPPED for s in supplies)
        slot = o.get("timeslot") or {}
        dropoff = o.get("dropoff") or {}
        vehicle = o.get("vehicle") or {}
        needs_vehicle = (None if vehicle.get("required") is None
                         else bool(vehicle["required"]) and not (vehicle.get("number") and vehicle.get("driver_name")))
        for s in supplies:
            sid = str(s["supply_id"])
            base = {"order_id": oid, "order_number": o.get("order_number"), "supply_id": sid,
                    "cluster_id": str((s.get("cluster") or {}).get("id")), "cluster": (s.get("cluster") or {}).get("name")}
            why = None
            if (o.get("tags") or {}).get("super") is not True:
                why = "заявка без метки Super"
            elif points is not None and str(dropoff.get("id")) not in points:
                why = f"другая точка отгрузки: {dropoff.get('name') or dropoff.get('id')}"
            elif s.get("state") not in ("READY_TO_SUPPLY", "DATA_FILLING"):
                why = f"поставка {s.get('state')}"
            elif set(comp.get(sid, {})) != {sku}:
                why = "в поставке другой или смешанный товар" if comp.get(sid) else "состав не прочитан"
            elif not cargo.get(sid):
                why = "нет грузомест"
            elif any(not c.get("items") for c in cargo[sid]):
                why = "состав грузомест не прочитан"
            elif any(c.get("type") not in ("BOX", "PALLET") for c in cargo[sid]):
                why = "тип грузомест не прочитан"
            elif sum(int(i.get("quantity") or 0) for c in cargo[sid] for i in c["items"]) != comp[sid][sku]:
                why = "грузоместа не сходятся с количеством"
            elif slot.get("to") and now_ts and _ts(slot["to"]) < now_ts:
                why = "таймслот заявки прошёл"
            if why:
                rejected.append(dict(base, reason=why))
                continue
            sizes = sorted({sum(int(i["quantity"]) for i in c["items"]) for c in cargo[sid]})
            places = sorted(({"type": c["type"], "units": sum(int(i["quantity"]) for i in c["items"])}
                             for c in cargo[sid]), key=lambda p: (p["type"], -p["units"]))
            kinds = {p["type"] for p in places}
            rows.append(dict(base, quantity=comp[sid][sku], cargo_ids=sorted(str(c["cargo_id"]) for c in cargo[sid]),
                             units_per_place=sizes, places=places,
                             place_type=kinds.pop() if len(kinds) == 1 else "MIXED",
                             started=started, needs_timeslot=not slot.get("from"),
                             needs_vehicle=needs_vehicle,
                             timeslot_from=slot.get("from"),
                             timeslot_local=slot.get("local_from"), dropoff=dropoff.get("name"),
                             dropoff_id=None if dropoff.get("id") is None else str(dropoff["id"])))
    return {"rows": rows, "rejected": rejected}


MAX_BOXES, MAX_PALLETS = 30, 40  # мест в поставку, больше Ozon не примет


def _boxes_match_size(box_units, size):
    """Коробки поставки совпадают с укладкой на руках `size`: нет коробок больше `size` и не больше одной неполной."""
    return size <= 0 or (all(u <= size for u in box_units) and sum(1 for u in box_units if u < size) <= 1)


def _nearest_sums(quantities, target, base=0):
    """Ближайшие достижимые суммы целых поставок ниже и выше `base + target` (если `target` недостижим или неточён)."""
    qs = [int(v) for v in quantities if int(v) > 0]
    if not qs or target <= 0:
        return None, None
    g = 0
    for v in qs:
        g = math.gcd(g, v)
    limit = min(sum(qs), target + max(qs))
    cap = limit // g
    if cap > 200000:
        return None, None
    reach, mask = 1, (1 << (cap + 1)) - 1
    for v in qs:
        reach = (reach | (reach << (v // g))) & mask
    t_below = (target - 1) // g
    low_bits = reach & ((1 << (t_below + 1)) - 1)
    if base == 0:
        low_bits &= ~1
    below = base + (low_bits.bit_length() - 1) * g if low_bits else None
    t_above = target // g + 1
    hi_bits = reach >> t_above
    above = base + (t_above + (hi_bits & -hi_bits).bit_length() - 1) * g if hi_bits else None
    return below, above


def _repack(row, packing):
    """Как везти поставку `row`, если упаковка товара на руках (`packing`: {"type": "BOX" | "PALLET", "box_size",
    "pallet_size"}) другого типа или другой укладки коробок, чем её места; None — совпадает или упаковка не названа.
    Владелец, 09.11.2026 и 08.12.2026: предложить везти часть палетой, а часть коробками (`boxes_to_pallet`,
    `boxes_per_pallet` — своих коробок на каждую палету, None — не делится), разобрать палету на коробки
    (`pallet_to_boxes`) либо переупаковать в коробки другой фасовки (`repack_boxes`, например по 20 шт. вместо 12 шт.).
    Состав Super-поставки не меняют, а места — можно: тип и раскладка мест Super не снимают (09.11.2026), и `redeclare`
    — места той же поставки под упаковку на руках, если они в пределах Ozon (30 коробок, 40 палет), иначе
    `redeclare_blocked` с причиной."""
    kind = (packing or {}).get("type")
    if kind not in ("BOX", "PALLET"):
        return None
    places = row.get("places") or []
    if row.get("place_type") == kind:
        if kind != "BOX":
            return None
        size = int((packing or {}).get("box_size") or 0)
        box_units = sorted((p["units"] for p in places if p["type"] == "BOX"), reverse=True)
        if not box_units or _boxes_match_size(box_units, size):
            return None
        diff = [u for u in box_units if u != size]
        kept_units = [u for u in box_units if u == size]
        total_units = sum(box_units)
        out = {"action": "repack_boxes", "places": len(diff), "units": sum(diff),
               "units_per_place": sorted(set(diff)), "target_box_size": size, "redeclare": None}
        if kept_units:
            out.update({"kept_type": "BOX", "kept_places": len(kept_units), "kept_units": sum(kept_units),
                        "kept_units_per_place": [size]})
        if total_units % size:
            out["redeclare_blocked"] = f"количество {total_units} не делится на коробки по {size}"
        elif total_units // size > MAX_BOXES:
            out["redeclare_blocked"] = f"{total_units // size} коробок — больше {MAX_BOXES} в поставку"
        else:
            out["redeclare"] = {"type": "BOX", "places": total_units // size, "units_per_place": size}
        return out
    other = "PALLET" if kind == "BOX" else "BOX"
    units = sorted((p["units"] for p in places if p["type"] == other), reverse=True)
    kept_units = sorted((p["units"] for p in places if p["type"] == kind), reverse=True)
    kept = len(kept_units)  # места на руках того же типа остаются как есть
    out = {"action": "boxes_to_pallet" if kind == "BOX" else "pallet_to_boxes", "places": len(units),
           "units": sum(units), "units_per_place": sorted(set(units)), "redeclare": None}
    if kept:
        out.update({"kept_type": kind, "kept_places": kept, "kept_units": sum(kept_units),
                    "kept_units_per_place": sorted(set(kept_units))})
    if kind == "BOX":
        size = int((packing or {}).get("box_size") or 0)
        if size <= 0:
            out["redeclare_blocked"] = "размер коробки не назван"
            return out
        out["boxes_per_pallet"] = [u // size if u % size == 0 else None for u in units]
        total_units = sum(units) + sum(kept_units)
        kept_match = not kept or _boxes_match_size(kept_units, size)
        if any(u % size for u in units):
            out["redeclare_blocked"] = f"палета не делится на коробки по {size}"
        elif not kept_match and total_units % size:
            out["redeclare_blocked"] = f"количество {total_units} не делится на коробки по {size}"
        else:
            total_boxes = (kept + sum(units) // size) if kept_match else (total_units // size)
            if total_boxes > MAX_BOXES:
                out["redeclare_blocked"] = f"{total_boxes} коробок — больше {MAX_BOXES} в поставку"
            elif not kept_match or not kept or all(u == size for u in kept_units):
                out["redeclare"] = {"type": "BOX", "places": total_boxes, "units_per_place": size}
            else:
                out["redeclare"] = {"type": "BOX", "places": total_boxes,
                                    "units_per_place": sorted(set(kept_units) | {size})}
        return out
    size = int((packing or {}).get("pallet_size") or 0)
    total_units = sum(units) + sum(kept_units)
    pallets = -(-total_units // size) if size > 0 else 1
    if pallets > MAX_PALLETS:
        out["redeclare_blocked"] = f"{pallets} палет — больше {MAX_PALLETS} в поставку"
    else:
        out["redeclare"] = {"type": "PALLET", "places": pallets, "units": total_units}
    return out


def _packed(rows, packing, allow_repack=True):
    """Строки с `repack` по упаковке на руках; без `allow_repack` поставки другого типа мест не берутся (→ `held`)."""
    kept, held = [], []
    for r in rows:
        rp = _repack(r, packing)
        (held if rp and not allow_repack else kept).append(dict(r, repack=rp))
    return kept, held


def _free_rows(rows, exclude):
    """Свободные поставки; заявка, часть поставок которой уже взята в комплекты (exclude), — начатая."""
    excl = {str(x) for x in exclude}
    taken_orders = {str(r["order_id"]) for r in rows if str(r["supply_id"]) in excl}
    return [dict(r, started=bool(r.get("started")) or str(r["order_id"]) in taken_orders)
            for r in rows if str(r["supply_id"]) not in excl and int(r["quantity"]) > 0]


def _prepare(rows, exclude, packing, allow_repack, include_supply_ids=()):
    """Свободные кандидаты с `repack`, разделённые на обязательные (`included`), доступные (`free`) и отложенные (`held`)."""
    annotated = [dict(r, repack=_repack(r, packing)) for r in _free_rows(rows, exclude)]
    orig_started = {str(r["supply_id"]) for r in annotated if r.get("started")}
    incl_ids, seen_incl = [], set()
    for x in include_supply_ids:
        sx = str(x)
        if sx and sx not in seen_incl:
            seen_incl.add(sx)
            incl_ids.append(sx)
    by_sid = {str(r["supply_id"]): r for r in annotated}
    missing_incl = [sid for sid in incl_ids if sid not in by_sid]
    if missing_incl:
        raise KitError(f"Включённая поставка не найдена среди свободных кандидатов: {', '.join(missing_incl)}")
    included = [by_sid[sid] for sid in incl_ids]
    free, held = [], []
    for r in annotated:
        if str(r["supply_id"]) in seen_incl:
            continue
        (held if r.get("repack") and not allow_repack else free).append(r)
    return annotated, included, free, held, orig_started


def _normalize_wants(need):
    wants, seen = [], {}
    for idx, n in enumerate(need or ()):
        cid = str(n.get("cluster_id") or n.get("id") or "")
        raw = n.get("need", n.get("quantity", n.get("recommended_supply")))
        want = int(raw or 0)
        if not cid or want <= 0:
            continue
        if cid in seen:  # кластер назван дважды — одна потребность
            seen[cid]["need"] += want
            continue
        ads = n.get("ads")
        seen[cid] = {"idx": idx, "cluster_id": cid, "name": n.get("name"), "need": want,
                     "ads": None if ads is None else float(ads)}
        wants.append(seen[cid])
    return wants, seen


def _alt_supply(r):
    out = {"order_id": r["order_id"], "order_number": r.get("order_number"), "supply_id": r["supply_id"],
           "quantity": int(r["quantity"]), "place_type": r.get("place_type"), "places": r.get("places"),
           "started": bool(r.get("started")), "timeslot_from": r.get("timeslot_from"),
           "timeslot_local": r.get("timeslot_local"), "needs_timeslot": r.get("needs_timeslot")}
    if r.get("repack"):
        out["repack"] = r["repack"]
    return out


def _alt_sort_key(r):
    return (not r.get("started"), _slot_key(r.get("timeslot_from")), -int(r["quantity"]),
            str(r["order_id"]), str(r["supply_id"]))


def _need_gaps(annotated, picked, wants, budget, packing):
    """Пропущенные и недобранные кластеры потребности: отдельно с поставками другого типа мест
    (`packing_alternatives`) и с поставками подходящей фасовки (`skipped_same_type`)."""
    picked_ids = {str(r["supply_id"]) for r in picked}
    taken_by_cid = {}
    for r in picked:
        cid = str(r["cluster_id"])
        taken_by_cid[cid] = taken_by_cid.get(cid, 0) + int(r["quantity"])
    by_cid = {}
    for r in annotated:
        if str(r["supply_id"]) not in picked_ids:
            by_cid.setdefault(str(r["cluster_id"]), []).append(r)
    has_pack = (packing or {}).get("type") in ("BOX", "PALLET")
    want_idx = {w["cluster_id"]: w["idx"] for w in wants}
    packing_alts, same_type_skips = [], []
    for w in wants:
        cid = w["cluster_id"]
        taken_c = taken_by_cid.get(cid, 0)
        short_c = max(0, w["need"] - taken_c)
        if short_c <= 0:
            continue
        unused_c = [r for r in by_cid.get(cid, ()) if budget is None or int(r["quantity"]) <= budget]
        same = sorted((r for r in unused_c if not r.get("repack")), key=_alt_sort_key)
        other = sorted((r for r in unused_c if r.get("repack")), key=_alt_sort_key)
        if same:
            same_type_skips.append({
                "cluster_id": cid, "name": w["name"] or same[0].get("cluster"),
                "need": w["need"], "ads": w["ads"], "taken": taken_c, "short": short_c,
                "supplies": [_alt_supply(r) for r in same],
            })
        if has_pack and other:
            same_avail = sum(int(r["quantity"]) for r in same)
            if same_avail < short_c:
                packing_alts.append({
                    "cluster_id": cid, "name": w["name"] or other[0].get("cluster"),
                    "need": w["need"], "ads": w["ads"], "taken": taken_c, "short": short_c,
                    "same_type_available": same_avail, "supplies": [_alt_supply(r) for r in other],
                })
    same_type_skips.sort(key=lambda x: (-(x["ads"] or 0), -x["short"], want_idx[x["cluster_id"]]))
    packing_alts.sort(key=lambda x: (-(x["ads"] or 0), -x["short"], want_idx[x["cluster_id"]]))
    return packing_alts, same_type_skips


def _select_packing_alts(annotated, picked, target, packing):
    """Без таблицы потребности (`select` без `need`): невыбранные кластеры, где есть только поставки другого типа."""
    if (packing or {}).get("type") not in ("BOX", "PALLET"):
        return []
    picked_ids = {str(r["supply_id"]) for r in picked}
    picked_clusters = {str(r["cluster_id"]) for r in picked}
    by_cid = {}
    for r in annotated:
        if str(r["supply_id"]) not in picked_ids:
            by_cid.setdefault(str(r["cluster_id"]), []).append(r)
    out = []
    for cid in sorted(by_cid):
        if cid in picked_clusters:
            continue
        unused_c = [r for r in by_cid[cid] if int(r["quantity"]) <= target]
        same = [r for r in unused_c if not r.get("repack")]
        other = sorted((r for r in unused_c if r.get("repack")), key=_alt_sort_key)
        if other and not same:
            out.append({"cluster_id": cid, "name": other[0].get("cluster"),
                        "supplies": [_alt_supply(r) for r in other]})
    return out


def _search(groups, score, target=None, prune=None, arrange=None, node_limit=300000):
    """Перебор с пределом шагов — общий для `select` и `by_need`.

    `groups` — по группе список вариантов (штук, элемент, ключ): из группы берётся не больше одного, два варианта с
    одним ключом (не None) вместе не берутся. `target` — точная сумма штук (недостижимые суммы отсекают битовые маски),
    None — набор любой суммы, лист — после последней группы. `score(chosen)` — кортеж, больше — лучше, при равенстве
    остаётся найденный первым. `prune(g, chosen, remaining, best_score)` → True отсекает ветку. `arrange(g, варианты,
    chosen, remaining, best_score)` — варианты группы по порядку, None среди них — «из группы ничего»; без `arrange` —
    все варианты, затем «ничего». → (лучший набор элементов или None, его оценка, шагов: 0 — `target` недостижим; больше
    `node_limit` — перебор оборван, оптимум не доказан)."""
    n = len(groups)
    reach = None
    if target is not None:
        mask = (1 << (target + 1)) - 1
        reach = [0] * (n + 1)
        reach[n] = 1
        for g in range(n - 1, -1, -1):  # суммы, достижимые группами g… (биты), чтобы не ходить в тупики
            r = reach[g + 1]
            for q, _, _ in groups[g]:
                r |= reach[g + 1] << q
            reach[g] = r & mask
        if not (reach[0] >> target) & 1:
            return None, None, 0
    best, best_score, nodes, chosen, used = None, None, 0, [], {}

    def dfs(g, remaining):
        nonlocal best, best_score, nodes
        nodes += 1
        if nodes > node_limit:
            return
        if (remaining == 0) if target is not None else (g == n):
            s = score(chosen)
            if s is not None and (best_score is None or s > best_score):
                best, best_score = list(chosen), s
            return
        if g == n or (reach is not None and not (reach[g] >> remaining) & 1):
            return
        if prune is not None and prune(g, chosen, remaining, best_score):
            return
        for opt in (groups[g] + [None]) if arrange is None else arrange(g, groups[g], chosen, remaining, best_score):
            if opt is None:
                dfs(g + 1, remaining)
                continue
            q, item, key = opt
            if (target is not None and q > remaining) or (key is not None and used.get(key)):
                continue
            chosen.append(item)
            if key is not None:
                used[key] = used.get(key, 0) + 1
            dfs(g + 1, remaining - q if target is not None else remaining)
            if key is not None:
                used[key] -= 1
            chosen.pop()

    sys.setrecursionlimit(max(1000, 4 * n + 100))
    dfs(0, 0 if target is None else target)
    return best, best_score, nodes


def select(rows, target, allow_repeats=True, exclude=(), node_limit=300000, packing=None, allow_repack=True,
           include_supply_ids=(), include_clusters=(), need=None):
    if isinstance(target, bool) or not isinstance(target, int) or target <= 0:
        raise KitError("Нужно целое количество больше нуля")
    annotated, included, rows, held, orig_started = _prepare(rows, exclude, packing, allow_repack, include_supply_ids)
    by_sid = {str(r["supply_id"]): r for r in annotated}
    incl_sum = sum(int(r["quantity"]) for r in included)
    if incl_sum > target:
        raise KitError(f"Сумма включённых поставок ({incl_sum}) больше target ({target})")
    incl_clusters = [str(r["cluster_id"]) for r in included]
    if not allow_repeats and len(incl_clusters) != len(set(incl_clusters)):
        raise KitError("Включённые поставки повторяют кластер при allow_repeats=false")
    incl_cset = set(incl_clusters)
    req_clusters = {str(c) for c in include_clusters if str(c)} - incl_cset
    if incl_sum == target:
        if req_clusters:
            raise KitError(f"Обязательные кластеры не помещаются в target ({target})")
        picked, proven = list(included), True
    else:
        incl_orders = {str(r["order_id"]) for r in included}
        cand_rows = [dict(r, started=bool(r.get("started")) or str(r["order_id"]) in incl_orders)
                     for r in rows if allow_repeats or str(r["cluster_id"]) not in incl_cset]
        if not cand_rows:
            raise KitError("Нет свободных подходящих поставок")
        if req_clusters:
            cand_cids = {str(r["cluster_id"]) for r in cand_rows}
            missing_req = sorted(c for c in req_clusters if c not in cand_cids)
            if missing_req:
                raise KitError(f"Нет подходящих свободных поставок для обязательного кластера: {', '.join(missing_req)}")
        # Поставки своего типа мест и ранний слот — первыми (без слота — в конце): последний разрыв ничьей берёт поставки
        # с меньшими номерами строк. При обязательных кластерах их строки идут в переборе первыми, сохраняя тот же ранг.
        cand_rows.sort(key=lambda r: (bool(r.get("repack")), not r.get("started"), _slot_key(r.get("timeslot_from")),
                                      str(r["order_id"]), -int(r["quantity"]), str(r["supply_id"])))
        rank_by_sid = {str(r["supply_id"]): idx for idx, r in enumerate(cand_rows)}
        if req_clusters:
            cand_rows.sort(key=lambda r: (0 if str(r["cluster_id"]) in req_clusters else 1,
                                          rank_by_sid[str(r["supply_id"])]))
        orig_rank = [rank_by_sid[str(r["supply_id"])] for r in cand_rows]
        q = [int(r["quantity"]) for r in cand_rows]
        rep = [1 if r.get("repack") else 0 for r in cand_rows]
        n = len(cand_rows)
        rem_target = target - incl_sum
        started_orders = {}
        for i, r in enumerate(cand_rows):
            if r.get("started"):
                started_orders.setdefault(str(r["order_id"]), []).append(i)
        req_list = sorted(req_clusters)
        req_bit = {c: 1 << idx for idx, c in enumerate(req_list)}
        full_req = (1 << len(req_list)) - 1
        row_req = [req_bit.get(str(r["cluster_id"]), 0) for r in cand_rows]
        avail_req = [0] * (n + 1)
        for i in range(n - 1, -1, -1):
            avail_req[i] = avail_req[i + 1] | row_req[i]
        inf = rem_target + 1
        min_req_q = [[inf] * (n + 1) for _ in req_list]
        for idx, c in enumerate(req_list):
            arr = min_req_q[idx]
            for i in range(n - 1, -1, -1):
                arr[i] = min(arr[i + 1], q[i]) if str(cand_rows[i]["cluster_id"]) == c else arr[i + 1]

        def score(chosen):
            if full_req:
                have = 0
                for k in chosen:
                    have |= row_req[k]
                if have != full_req:
                    return None
            ids = set(chosen)
            completed = sum(1 for ix in started_orders.values() if all(i in ids for i in ix))
            units_started = sum(q[i] for i in chosen if cand_rows[i].get("started"))
            clusters = len({cand_rows[i]["cluster_id"] for i in chosen} | incl_cset)
            new_orders = len({cand_rows[i]["order_id"] for i in chosen if not cand_rows[i].get("started")})
            return (-sum(rep[i] for i in chosen), completed, units_started, clusters, -new_orders, -len(chosen),
                    -sum(orig_rank[i] for i in chosen))

        started_left = [0] * (n + 1)
        for i in range(n - 1, -1, -1):
            started_left[i] = started_left[i + 1] + (q[i] if cand_rows[i].get("started") else 0)

        def prune(i, chosen, remaining, best_score):
            if full_req:
                have = 0
                for k in chosen:
                    have |= row_req[k]
                if (have | avail_req[i]) != full_req:
                    return True
                miss = full_req ^ have
                if miss:
                    need_min = 0
                    for idx in range(len(req_list)):
                        if (miss >> idx) & 1:
                            need_min += min_req_q[idx][i]
                            if need_min > remaining:
                                return True
            if best_score is None:
                return False
            repacked = -sum(rep[k] for k in chosen)  # больше поставок другого типа набор уже не станет меньше
            if repacked != best_score[0]:
                return repacked < best_score[0]
            if best_score[1] != len(started_orders):
                return False
            # все начатые взяты до конца — штук начатых больше не набрать
            done = sum(q[k] for k in chosen if cand_rows[k].get("started"))
            return done + min(remaining, started_left[i]) < best_score[2]

        # Группа — одна поставка; без повторов ключ — кластер.
        groups = [[(q[i], i, None if allow_repeats else cand_rows[i]["cluster_id"])] for i in range(n)]
        best, _, nodes = _search(groups, score, rem_target, prune, node_limit=node_limit)
        if not nodes:
            hint = ""
            if allow_repeats and not req_clusters:
                below, above = _nearest_sums(q, rem_target, incl_sum)
                parts = ([f"{below} (−{target - below})"] if below is not None else []) + (
                    [f"{above} (+{above - target})"] if above is not None else [])
                if parts:
                    hint = f"; ближайшие достижимые суммы: {', '.join(parts)}"
            raise KitError(f"Точной комбинации целых поставок на {target} шт нет{hint}")
        if best is None:
            if req_clusters and nodes <= node_limit:
                raise KitError(f"Точной комбинации на {target} шт с обязательными кластерами нет")
            raise KitError(f"Точной комбинации на {target} шт без повторов кластеров нет" if not allow_repeats
                           else f"Точной комбинации на {target} шт не найдено за {node_limit} шагов")
        picked = list(included) + [by_sid[str(cand_rows[i]["supply_id"])] for i in best]
        proven = nodes <= node_limit
    assert sum(int(r["quantity"]) for r in picked) == target
    picked_ids = {str(r["supply_id"]) for r in picked}
    touched = {str(r["order_id"]) for r in included}
    from_started = sum(int(r["quantity"]) for r in picked if str(r["supply_id"]) in orig_started)
    leftovers = [r for r in rows if (str(r["supply_id"]) in orig_started or str(r["order_id"]) in touched)
                 and str(r["supply_id"]) not in picked_ids]
    wants, _ = _normalize_wants(need)
    if wants:
        packing_alts, skipped_same_type = _need_gaps(annotated, picked, wants, target, packing)
    else:
        packing_alts, skipped_same_type = _select_packing_alts(annotated, picked, target, packing), []
    return {"target": target, "proven": proven, "supplies": picked,
            "from_started_orders": from_started, "from_other_orders": target - from_started,
            "clusters": len({r["cluster_id"] for r in picked}),
            "repeated_clusters": len(picked) - len({r["cluster_id"] for r in picked}),
            "orders": sorted({r["order_id"] for r in picked}),
            "slots": sorted({r.get("timeslot_from") for r in picked}, key=lambda v: (_slot_key(v), str(v))),
            "started_leftovers_not_taken": leftovers, "repack": _repacks(picked), "held_for_packing": held,
            "packing_alternatives": packing_alts, "skipped_same_type": skipped_same_type}


def _repacks(picked):
    """Взятые поставки, которые везти не так, как упакован товар на руках: что спросить у пользователя."""
    return [{"cluster_id": r["cluster_id"], "cluster": r.get("cluster"), "supply_id": r["supply_id"],
             "order_id": r["order_id"], "order_number": r.get("order_number"), "quantity": int(r["quantity"]),
             "place_type": r.get("place_type"), **r["repack"]} for r in picked if r.get("repack")]


def select_many(rows, targets, allow_repeats=True, exclude=(), node_limit=300000, packing=None, allow_repack=True):
    """Несколько комплектов из непересекающихся поставок: по порядку пользователя, а если так не выходит —
    в другом порядке (первый удачный); поставки взятых комплектов исключаются из следующих."""
    if not targets or len(targets) > 6:
        raise KitError("Нужно от 1 до 6 объёмов")
    order, last = list(range(len(targets))), None
    for perm in itertools.permutations(order):
        taken, kits = list(exclude), {}
        try:
            for i in perm:
                kits[i] = select(rows, targets[i], allow_repeats, taken, node_limit, packing, allow_repack)
                taken += [r["supply_id"] for r in kits[i]["supplies"]]
        except KitError as e:
            last = e
            continue
        return {"targets": list(targets), "order_used": [targets[i] for i in perm],
                "kits": [kits[i] for i in order], "proven": all(k["proven"] for k in kits.values())}
    raise KitError(f"Непересекающихся комплектов на {targets} нет ни в каком порядке: {last}")


# Вариант поставки в кластере для `by_need`: q — штук; st — штук начатой заявки (q или 0); order — заявка; units —
# перебор сверх потребности в кластере без продаж (штук); days — перебор в днях запаса по ADS, ×10⁶ (целые — суммы
# точные); cov — покрытая потребность кластера; gi — номер кластера в переборе; row — строка-кандидат; rep — 1, если
# её места другого типа, чем упаковка на руках (`repack`).
_Opt = namedtuple("_Opt", "q st order units days cov gi row rep")


def by_need(rows, need, exclude=(), total=None, node_limit=1000000, packing=None, allow_repack=True,
            include_supply_ids=(), include_clusters=()):
    """Целые поставки по потребности кластеров; что не покрыто готовыми поставками — остаток новой заявкой.

    Подбор идёт кругами. Круг берёт не больше одной поставки на кластер, у которого потребность ещё не покрыта, по
    приоритетам ниже; следующий круг — то же по непокрытому остатку и остатку `total`, а заявки, взятые раньше,
    в нём уже начатые: круг сначала добирает их, а не начинает новую. Круги идут, пока потребность не покрыта,
    `total` не набран и кандидаты есть. Отчёт 12.11.2026: при объёме больше одной заявки потребность кластера больше
    одной его поставки, и одна поставка на кластер взяла 1176 из 5760, отдав остальное новой заявке.

    Владелец, 08.11.2026: «Давай приоритетно брать такие поставки, чтобы потребность максимально покрыть. Лучше будет
    если суперами покроем потребность, чем новые заявки подавать. Новые заявки хуже того если мы не будем брать
    сгорающие поставки.» Поэтому подборы сравниваются по порядку:
    1. больше покрыто готовыми поставками — меньше `left_for_new_order`: с `total` взятое не больше него и ровно
       `total` — лучше всего (`exact`); без `total` — в каждом кластере больше покрытой потребности;
    2. затем меньше поставок, места которых другого типа, чем упаковка на руках (`packing`; владелец, 09.11.2026:
       «пусть предлагается часть отправить палетой, а часть коробками», когда по-другому потребность кластера не
       покрыть) — такая поставка берётся, только если без неё покрыто меньше, и её `repack` спрашивают у пользователя;
    3. затем больше штук начатых заявок: слот частично отгруженной заявки не перенести, её невзятые поставки сгорят;
    4. затем меньше заявок (слотов) — лучше одна; затем меньше перебора сверх потребности (сначала штуки в кластерах
       без продаж, затем дни запаса по ADS); затем более ранние слоты.
    Перебор — общий с `select` (`_search`): точная сумма по битовым маскам, границы по каждому критерию, предел
    `node_limit` шагов. Покрытие, поставки другого типа мест и штуки начатых считаются точно до перебора, и любой
    найденный подбор их держит; оборван перебор — `proven: false`: не доказано лишь, что меньше заявок, перебора и
    раньше слоты не найти.

    `total` — общий объём, который назвал пользователь («ровно 1128»): взятое + `left_for_new_order` = total, кластер
    с поставками, ни одна из которых не вошла в подбор, — в `over_total`. Без `total` кластер берёт поставки целиком, и
    взятое бывает больше потребности. По кластеру — `supplies`, все взятые поставки, и их сумма `quantity`. Остаток новой заявки (`new_order`) — только в кластеры потребности с продажами
    (`ads` > 0): по непокрытой потребности, больший — первым; излишек сверх неё при `total` — в кластер с наибольшим
    ADS. Непокрытое там, где продаж нет, — `no_sales`, новой заявке не отдаётся. `ads` не передан ни одному кластеру —
    продаж не проверить: `sales_checked: false`, остаток — по непокрытой потребности всех кластеров.
    `started_leftovers_not_taken` — невзятые поставки начатых заявок и заявок, взятых подбором частично (назвать
    пользователю); `from_started_orders` — штук из заявок, начатых до подбора; `repack` — взятые
    поставки другого типа мест, как их везти; `held_for_packing` — такие поставки, не взятые без `allow_repack`;
    `packing_alternatives` — пропущенные или недобранные кластеры, где есть поставки другого типа мест;
    `skipped_same_type` — пропущенные или недобранные кластеры с готовыми поставками подходящей фасовки."""
    annotated, included, free, held, orig_started = _prepare(rows, exclude, packing, allow_repack, include_supply_ids)
    budget = None if total is None else int(total)
    if budget is not None and budget < 0:
        raise KitError("total — целое число не меньше нуля")
    wants, seen = _normalize_wants(need)
    incl_sum = sum(int(r["quantity"]) for r in included)
    if budget is not None and incl_sum > budget:
        raise KitError(f"Сумма включённых поставок ({incl_sum}) больше total ({budget})")
    picked, used, touched, got, proven = [], set(), set(), {}, True  # picked — [(кластер, _Opt)] всех кругов
    for r in included:
        cid = str(r["cluster_id"])
        w = seen.get(cid)
        if w is None:
            w = {"idx": len(wants), "cluster_id": cid, "name": r.get("cluster"), "need": 0, "ads": None}
            seen[cid] = w
            wants.append(w)
        q = int(r["quantity"])
        rem_need = max(0, w["need"] - got.get(cid, 0))
        sells = (w["ads"] or 0) > 0
        over = max(0, q - rem_need)
        opt = _Opt(q, q if str(r["supply_id"]) in orig_started else 0, str(r["order_id"]),
                   0 if sells else over, round(over * 1e6 / w["ads"]) if sells else 0,
                   min(q, rem_need), -1, r, 1 if r.get("repack") else 0)
        picked.append((w, opt))
        used.add(str(r["supply_id"]))
        touched.add(str(r["order_id"]))
        got[cid] = got.get(cid, 0) + q
    req_clusters = {str(c) for c in include_clusters if str(c)} - set(got)
    if req_clusters:
        free_cids = {str(r["cluster_id"]) for r in free}
        missing_need = sorted(c for c in req_clusters if c not in seen)
        if missing_need:
            raise KitError(f"Обязательного кластера нет в потребности: {', '.join(missing_need)}")
        missing_cand = sorted(c for c in req_clusters if c not in free_cids)
        if missing_cand:
            raise KitError(f"Нет подходящих свободных поставок для обязательного кластера: {', '.join(missing_cand)}")
    while True:
        left = None if budget is None else budget - sum(x.q for _, x in picked)
        if left == 0:
            if any(got.get(c, 0) == 0 for c in req_clusters):
                raise KitError("Обязательные кластеры не помещаются в total")
            break
        round_wants = [dict(w, need=w["need"] - got.get(w["cluster_id"], 0)) for w in wants
                       if w["need"] > got.get(w["cluster_id"], 0)]
        # Заявка, поставку которой уже взяли, — начатая: следующий круг сначала добирает её, а не начинает новую.
        round_rows = [dict(r, started=bool(r.get("started")) or str(r["order_id"]) in touched)
                      for r in free if str(r["supply_id"]) not in used]
        round_req = [c for c in req_clusters if got.get(c, 0) == 0]
        if not round_wants or not round_rows:
            if round_req:
                raise KitError("Обязательные кластеры не помещаются в total")
            break
        best, nodes = _by_need_round(round_rows, round_wants, left, node_limit, round_req)
        proven = proven and nodes <= node_limit
        if best is None and len(picked) == len(included):
            raise KitError(f"Подбор по потребности не уложился в {node_limit} шагов")
        if not best:
            break
        for w, x in best:
            picked.append((w, x))
            used.add(str(x.row["supply_id"]))
            touched.add(x.order)
            got[w["cluster_id"]] = got.get(w["cluster_id"], 0) + x.q
    cand = {}
    for r in included + free:
        cand.setdefault(str(r["cluster_id"]), []).append(r)
    by_cluster = {}
    for w, x in picked:
        by_cluster.setdefault(w["cluster_id"], []).append(x)
    rows_taken = [x.row for _, x in picked]
    out, over_total = [], []
    for w in sorted(wants, key=lambda w: w["idx"]):
        xs = by_cluster.get(w["cluster_id"])
        if not xs:
            if cand.get(w["cluster_id"]):
                over_total.append({"cluster_id": w["cluster_id"], "name": w["name"], "need": w["need"]})
            continue
        q, ads = sum(x.q for x in xs), w["ads"] or 0
        out.append({"cluster_id": w["cluster_id"], "name": w["name"] or xs[0].row.get("cluster"), "need": w["need"],
                    "supplies": [x.row for x in xs], "quantity": q, "over": max(0, q - w["need"]),
                    "short": max(0, w["need"] - q),
                    "over_days": round((q - w["need"]) / ads, 1) if ads > 0 and q > w["need"] else None,
                    "repack": [x.row["repack"] for x in xs if x.row.get("repack")]})
    missing = [{"cluster_id": w["cluster_id"], "name": w["name"], "need": w["need"]}
               for w in wants if not cand.get(w["cluster_id"])]
    taken = sum(x.q for _, x in picked)
    # Остаток новой заявки — только туда, где товар продаётся (без данных о продажах — везде).
    need_left = {w["cluster_id"]: max(0, w["need"] - got.get(w["cluster_id"], 0)) for w in wants}
    sales_checked = any(w["ads"] is not None for w in wants)
    sells = [w for w in wants if not sales_checked or (w["ads"] or 0) > 0]
    selling = {w["cluster_id"] for w in sells}
    tail = {}
    if budget is None:
        tail = {w["cluster_id"]: need_left[w["cluster_id"]] for w in sells if need_left[w["cluster_id"]]}
        left = sum(tail.values())
    else:
        left = rest = budget - taken
        for w in sorted((w for w in sells if need_left[w["cluster_id"]]),
                        key=lambda w: (-need_left[w["cluster_id"]], -(w["ads"] or 0), w["idx"])):
            if not rest:
                break
            tail[w["cluster_id"]] = min(rest, need_left[w["cluster_id"]])
            rest -= tail[w["cluster_id"]]
        if rest and sells:  # продающая потребность покрыта, а штуки остались — туда, где продаж больше всего
            top_w = max(sells, key=lambda w: ((w["ads"] or 0), -w["idx"]))
            tail[top_w["cluster_id"]] = tail.get(top_w["cluster_id"], 0) + rest
    new_order = [{"cluster_id": w["cluster_id"],
                  "name": w["name"] or (cand.get(w["cluster_id"]) or [{}])[0].get("cluster"),
                  "quantity": tail[w["cluster_id"]], "ads": w["ads"]} for w in wants if w["cluster_id"] in tail]
    no_sales = [{"cluster_id": w["cluster_id"], "name": w["name"], "need_left": need_left[w["cluster_id"]],
                 "ads": w["ads"]} for w in wants if w["cluster_id"] not in selling and need_left[w["cluster_id"]]]
    # Невзятые поставки начатых заявок и заявок, взятых этим подбором частично: их слот не перенести, они сгорят.
    leftovers = sorted((r for r in free if (str(r["supply_id"]) in orig_started or str(r["order_id"]) in touched)
                        and str(r["supply_id"]) not in used),
                       key=lambda r: (_slot_key(r.get("timeslot_from")), str(r["order_id"]), str(r["supply_id"])))
    packing_alts, skipped_same_type = _need_gaps(annotated, rows_taken, wants, budget, packing)
    result = {"clusters": out, "missing": missing, "taken_units": taken,
              "need_units": sum(w["need"] for w in wants), "left_for_new_order": left,
              "new_order": new_order, "no_sales": no_sales, "sales_checked": sales_checked,
              "from_started_orders": sum(x.q for _, x in picked if str(x.row["supply_id"]) in orig_started), "started_leftovers_not_taken": leftovers,
              "orders": sorted({r["order_id"] for r in rows_taken}),
              "slots": sorted({r.get("timeslot_from") for r in rows_taken}, key=lambda v: (_slot_key(v), str(v))),
              "proven": proven, "repack": _repacks(rows_taken), "held_for_packing": held,
              "packing_alternatives": packing_alts, "skipped_same_type": skipped_same_type}
    if budget is not None:
        nearest_above = None
        if taken < budget:
            cand_qs = [int(r["quantity"]) for r in free if str(r["cluster_id"]) in seen]
            _, nearest_above = _nearest_sums(cand_qs, budget - incl_sum, incl_sum)
        result.update({"total": budget, "over_total": over_total, "exact": taken == budget,
                       "nearest_above": nearest_above})
    return result


def _by_need_round(free, wants, budget, node_limit, required_clusters=()):
    """Один круг `by_need`: не больше одной поставки на кластер `wants` (их `need` — ещё не покрытое), взятое
    не больше `budget` (None — без предела). Кластеры из `required_clusters` берутся обязательно. → ([(кластер, _Opt)]
    или None — перебор не нашёл ни одного подбора, шагов)."""
    cand = {}
    for r in free:
        cand.setdefault(str(r["cluster_id"]), []).append(r)
    groups = [w for w in wants if cand.get(w["cluster_id"])]
    req_set = {str(c) for c in required_clusters if str(c)}
    slot_rank = {k: i for i, k in enumerate(sorted({_slot_key(r.get("timeslot_from")) for r in free}))}
    order_rank, spread = {}, {}  # место слота заявки (раньше — меньше); в скольких кластерах у заявки есть поставка
    for w in groups:
        for r in cand[w["cluster_id"]]:
            o = str(r["order_id"])
            order_rank[o] = min(order_rank.get(o, len(slot_rank)), slot_rank[_slot_key(r.get("timeslot_from"))])
        for o in {str(r["order_id"]) for r in cand[w["cluster_id"]]}:
            spread[o] = spread.get(o, 0) + 1
    opts = []
    for gi, w in enumerate(groups):
        sells = (w["ads"] or 0) > 0
        o = []
        for r in cand[w["cluster_id"]]:
            q = int(r["quantity"])
            over = max(0, q - w["need"])
            o.append(_Opt(q, q if r.get("started") else 0, str(r["order_id"]), 0 if sells else over,
                          round(over * 1e6 / w["ads"]) if sells else 0, min(q, w["need"]), gi, r,
                          1 if r.get("repack") else 0))
        if budget is None:  # без total кластеры не связаны: в каждом — больше покрытия, затем своего типа мест,
            top = max(x.cov for x in o)  # затем больше штук начатых
            o = [x for x in o if x.cov == top]
            low = min(x.rep for x in o)
            o = [x for x in o if x.rep == low]
            top = max(x.st for x in o)
            o = [x for x in o if x.st == top]
        o.sort(key=lambda x: (x.rep, -x.st, -spread[x.order], x.units, x.days, order_rank[x.order], x.order,
                              str(x.row["supply_id"])))
        opts.append(o)
    # Перебор — с обязательных кластеров и тех, где выбрать заявку не из чего; при равенстве выше спрос — раньше.
    seq = sorted(range(len(groups)), key=lambda i: (0 if groups[i]["cluster_id"] in req_set else 1,
                                                    len({x.order for x in opts[i]}),
                                                    -(groups[i]["ads"] or 0), -groups[i]["need"], groups[i]["idx"]))
    groups, opts = [groups[i] for i in seq], [[x._replace(gi=g) for x in opts[i]] for g, i in enumerate(seq)]
    is_req = [w["cluster_id"] in req_set for w in groups]
    n = len(groups)

    def ranks(orders):
        return sum(order_rank[o] for o in orders)

    def score(chosen):
        orders = {x.order for x in chosen}
        return (sum(x.cov if budget is None else x.q for x in chosen), -sum(x.rep for x in chosen),
                sum(x.st for x in chosen), -len(orders), -sum(x.units for x in chosen), -sum(x.days for x in chosen),
                -ranks(orders))

    def split(options, chosen, best_score):  # сначала поставки уже взятых заявок; новые — пока заявок меньше лучшего
        orders = {x.order for x in chosen}
        cap = None if best_score is None else -best_score[3]
        same = [t for t in options if t[1].order in orders]
        other = [] if cap is not None and len(orders) >= cap else [t for t in options if t[1].order not in orders]
        return same, other

    if budget is not None:
        reach, mask = 1, (1 << (budget + 1)) - 1
        for g, o in enumerate(opts):
            r = 0 if is_req[g] else reach
            for q in {x.q for x in o}:
                r |= reach << q
            reach = r & mask
        if reach == 0:
            raise KitError("Обязательные кластеры не помещаются в total")
        target, step = reach.bit_length() - 1, 0  # больше всего штук, не больше total
        for o in opts:
            for x in o:
                step = math.gcd(step, x.q)
        step, mask = step or 1, (1 << (target + 1)) - 1
        top = target // step
        # dp[g][s] — по кластерам g… ровно s·step штук: (больше штук начатых, меньше перебора без продаж, меньше дней
        # перебора), каждое — отдельная граница; None — такой суммы не набрать.
        dp = [None] * (n + 1)
        dp[n] = [(0, 0, 0)] + [None] * top
        for g in range(n - 1, -1, -1):
            nxt = dp[g + 1]
            cur = [None] * (top + 1) if is_req[g] else list(nxt)
            for x in opts[g]:
                k = x.q // step
                for s in range(k, top + 1):
                    b = nxt[s - k]
                    if b is not None:
                        c, v = cur[s], (b[0] + x.st, b[1] + x.units, b[2] + x.days)
                        cur[s] = v if c is None else (max(c[0], v[0]), min(c[1], v[1]), min(c[2], v[2]))
            dp[g] = cur
        # lex[g][s] — по кластерам g… ровно s·step штук: меньше поставок другого типа мест, при них больше штук
        # начатых (точно, в этом порядке); None — такой суммы не набрать.
        lex = [None] * (n + 1)
        lex[n] = [(0, 0)] + [None] * top
        for g in range(n - 1, -1, -1):
            nxt = lex[g + 1]
            cur = [None] * (top + 1) if is_req[g] else list(nxt)
            for x in opts[g]:
                k = x.q // step
                for s in range(k, top + 1):
                    b = nxt[s - k]
                    if b is not None:
                        c, v = cur[s], (b[0] + x.rep, b[1] + x.st)
                        if c is None or (v[0], -v[1]) < (c[0], -c[1]):
                            cur[s] = v
            lex[g] = cur
        best_rep, best_started = lex[0][top]
        sizes = [{} for _ in range(n)]  # кластер → заявка → штук в её поставках
        for g, o in enumerate(opts):
            for x in o:
                sizes[g].setdefault(x.order, []).append(x.q)
        memo = {}  # alone() в пределах этого подбора

        def alone(g, orders):  # суммы кластеров g…, которые набирают поставки только этих заявок (по одной на кластер)
            r = memo.get((g, orders))
            if r is None:
                if g == n:
                    r = 1
                else:
                    nxt = alone(g + 1, orders)
                    r = 0 if is_req[g] else nxt
                    for o in orders:
                        for q in sizes[g].get(o, ()):
                            r |= nxt << q
                    r &= mask
                if len(memo) > 50000:
                    memo.clear()
                memo[(g, orders)] = r
            return r

        def completes(g, orders, remaining):  # взятые заявки сами наберут остаток
            return (alone(g, frozenset(orders)) >> remaining) & 1

        def fits(g, rp, st, remaining):  # ещё можно набрать наибольшую сумму с наименьшим числом поставок другого
            b = lex[g][remaining // step]  # типа мест и при нём наибольшее число штук начатых
            return b is not None and rp + b[0] == best_rep and st + b[1] >= best_started

        def arrange(g, options, chosen, remaining, best_score):
            rp, st = sum(x.rep for x in chosen), sum(x.st for x in chosen)
            same, other = split([t for t in options if t[0] <= remaining
                                 and fits(g + 1, rp + t[1].rep, st + t[1].st, remaining - t[0])], chosen, best_score)
            if other:  # новая заявка, с которой взятые наберут остаток, — первой
                orders = {x.order for x in chosen}
                other.sort(key=lambda t: not completes(g + 1, orders | {t[1].order}, remaining - t[0]))
            skip = [] if is_req[g] else ([None] if fits(g + 1, rp, st, remaining) else [])
            return same + skip + other if chosen else other + skip

        def prune(g, chosen, remaining, best_score):
            b = dp[g][remaining // step]
            if b is None:
                return True
            if best_score is None:
                return False
            orders = {x.order for x in chosen}
            k = len(orders)  # заявок будет не меньше; ещё одна, если взятые заявки остаток не наберут
            if k + 1 >= -best_score[3] and remaining and not completes(g, orders, remaining):
                k += 1
            return (target, -best_rep, best_started, -k, -sum(x.units for x in chosen) - b[1],
                    -sum(x.days for x in chosen) - b[2], -ranks(orders)) <= best_score
    else:
        target = None
        low = [(0, 0)] * (n + 1)  # наименьший перебор кластеров g…: (штук без продаж, дней)
        for g in range(n - 1, -1, -1):
            low[g] = (low[g + 1][0] + min(x.units for x in opts[g]), low[g + 1][1] + min(x.days for x in opts[g]))
        group_orders = [{x.order for x in o} for o in opts]
        order_groups = {}
        for g, orders in enumerate(group_orders):
            for o in orders:
                order_groups.setdefault(o, set()).add(g)
        best_cov, best_rep = sum(o[0].cov for o in opts), sum(o[0].rep for o in opts)
        best_started = sum(o[0].st for o in opts)

        def uncovered(g, orders):  # кластеры g…, где у взятых заявок нет поставки
            return {h for h in range(g, n) if not group_orders[h] & orders}

        def arrange(g, options, chosen, remaining, best_score):  # каждый кластер с поставками берёт одну
            same, other = split(options, chosen, best_score)
            if other:  # новая заявка, что закроет больше оставшихся кластеров, — первой
                rest = uncovered(g + 1, {x.order for x in chosen})
                other.sort(key=lambda t: -len(order_groups[t[1].order] & rest))
            return same + other

        def prune(g, chosen, remaining, best_score):
            if best_score is None:
                return False
            orders = {x.order for x in chosen}
            k = len(orders)  # где взятых заявок нет, нужны ещё: не меньше «кластеров ÷ наибольшее, что закроет одна»
            rest = uncovered(g, orders)
            if rest:  # кластеры без общих заявок — каждому своя
                apart, seen_orders = 0, set()
                for h in sorted(rest, key=lambda h: (len(group_orders[h]), h)):
                    if not group_orders[h] & seen_orders:
                        apart, seen_orders = apart + 1, seen_orders | group_orders[h]
                most = max(len(order_groups[o] & rest) for h in rest for o in group_orders[h])
                k += max(apart, -(-len(rest) // most))
            return (best_cov, -best_rep, best_started, -k, -sum(x.units for x in chosen) - low[g][0],
                    -sum(x.days for x in chosen) - low[g][1], -ranks(orders)) <= best_score

    best, _, nodes = _search([[(x.q, x, None) for x in o] for o in opts], score, target, prune, arrange, node_limit)
    return (None if best is None else [(groups[x.gi], x) for x in best]), nodes


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["rows", "select", "by_need"])
    ap.add_argument("input")
    a = ap.parse_args()
    d = json.loads(sys.stdin.read() if a.input == "-" else open(a.input, encoding="utf-8").read())
    packing, allow_repack = d.get("packing"), d.get("allow_repack", True) is not False
    include_ids = d.get("include_supply_ids") or ()
    include_clusters = d.get("include_clusters") or ()
    try:
        if packing is not None and (not isinstance(packing, dict) or packing.get("type") not in ("BOX", "PALLET")):
            raise KitError('packing — {"type": "BOX" | "PALLET", "box_size", "pallet_size"} или null')
        if a.command == "rows":
            r = rows_from_orders(d["orders"], d["sku"], d.get("now"), d.get("dropoff_ids"))
        elif a.command == "by_need":
            r = by_need(d["rows"], d["need"], d.get("exclude_supply_ids") or (), d.get("total"),
                        int(d.get("node_limit", 1000000)), packing, allow_repack, include_ids, include_clusters)
        elif d.get("targets"):
            r = select_many(d["rows"], d["targets"], d.get("allow_repeats", True), d.get("exclude_supply_ids") or (),
                            int(d.get("node_limit", 300000)), packing, allow_repack)
        else:
            r = select(d["rows"], d["target"], d.get("allow_repeats", True), d.get("exclude_supply_ids") or (),
                       int(d.get("node_limit", 300000)), packing, allow_repack, include_ids, include_clusters,
                       d.get("need"))
    except (KitError, KeyError) as e:
        print(f"Ошибка: {e}", file=sys.stderr)
        sys.exit(2)
    print(json.dumps(r, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    # Windows пишет в кодовой странице консоли (cp1251), и «→» роняет скрипт (отчёт 10.11.2026): всегда UTF-8.
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    main()

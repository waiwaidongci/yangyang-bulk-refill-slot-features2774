"""Point-in-time dispenser capacity with unit compatibility and staleness fallbacks."""
from fractions import Fraction

from ..errors import ServiceError
from . import catalog, revisions, signals

ACTION = "rank-refill-slots"
OBSERVATIONS = {"capacity", "downtime"}
DISPOSITIONS = {"reserved", "passed"}


def candidate(data):
    return catalog.require_features(data, {"product": (1, 99), "fallback_ml": (0, 50000),
                                           "station": (1, 1000), "walk_seconds": (0, 7200),
                                           "serving_ml": (1, 5000)})


def validate(data):
    return catalog.require_features(data, {"contract": (1, 2), "max_age": (1, 3600),
                                           "fallback_pct": (0, 100), "uptime_grace": (0, 600),
                                           "soon_minutes": (0, 240), "window_minutes": (1, 720),
                                           "walk_weight": (0, 100)})


def check_signal(db, data):
    entry = signals.Observation.parse(data)
    listing = revisions.load(db, "catalog", entry.details["key"])
    item = listing.content["candidates"].get(entry.subject)
    if item is None:
        raise ServiceError(404, "station_missing", "Observation references an unknown refill slot")
    if entry.details["station"] != item["facets"]["station"]:
        raise ServiceError(409, "station_reassigned", "Observation does not match station identity")
    if entry.kind == "downtime":
        revisions.number(entry.value, 0, 86400)
        return
    unit_revision = revisions.number(entry.details["contract"], 1, 2)
    maximum = 50000 if unit_revision == 2 else 500
    revisions.number(entry.value, 0, maximum)


def online_capacity(db, item, now, rules, key):
    features = item["facets"]
    cutoff = max(0, now-rules["max_age"])
    candidates = signals.window(db, item["id"], "capacity", cutoff, now)
    current = [r for r in candidates if r["details"]["key"] == key
               and r["details"]["station"] == features["station"]]
    for row in current:
        contract = row["details"]["contract"]
        if contract == rules["contract"]:
            scale = 100 if contract == 1 else 1
            return row["value"] * scale, "native", row["event"]
        if contract == 1 and rules["contract"] == 2:
            return row["value"] * 100, "converted", row["event"]
    # An older consumer cannot losslessly interpret arbitrary millilitre readings.
    reason = "incompatible" if current else "missing_or_stale"
    return features["fallback_ml"] * rules["fallback_pct"] // 100, reason, None


def outage(db, item, when, duration, key, as_of=None):
    as_of = when if as_of is None else as_of
    cutoff = max(0, when-86400-duration)
    if as_of < cutoff:
        return False
    rows = signals.window(db, item["id"], "downtime", cutoff, as_of)
    return any(row["details"]["key"] == key and row["details"]["station"] == item["facets"]["station"]
               and row["time"] + row["value"] + duration > when for row in rows)


def requested(data):
    quantity = revisions.number(data["quantity_ml"], 1, 50000)
    product = revisions.number(data["product"], 1, 99)
    minimum = revisions.number(data.get("minimum_ml", quantity), 1, quantity)
    return product, quantity, minimum


def recommendation(db, listing, rules, data, now):
    product, quantity, minimum = requested(data)
    horizon = now + rules["window_minutes"] * 60
    options = []
    suppressed = {"outside_window": 0, "down": 0, "capacity": 0}
    for row in listing.content["candidates"].values():
        facets = row["facets"]
        if facets["product"] != product:
            continue
        if row["end"] <= now or row["begin"] > horizon:
            suppressed["outside_window"] += 1
            continue
        when = max(row["begin"], now)
        if outage(db, row, when, rules["uptime_grace"], listing.key, now):
            suppressed["down"] += 1
            continue
        capacity, source, event = online_capacity(db, row, now, rules, listing.key)
        available = min(quantity, capacity) // facets["serving_ml"] * facets["serving_ml"]
        if available < minimum:
            suppressed["capacity"] += 1
            continue
        wait = when - now
        penalty = max(0, wait - rules["soon_minutes"] * 60) + facets["walk_seconds"] * rules["walk_weight"]
        rank = (Fraction(quantity-available, quantity), penalty, source not in {"native", "converted"}, row["id"])
        options.append((rank, {"id": row["id"], "time": when, "capacity_ml": capacity,
                               "serving_ml": available, "source": source, "event": event}))
    options.sort()
    return [value for _, value in options[:10]], suppressed


def compute(db, listing, current, when, data):
    options, suppressed = recommendation(db, listing, current.content, data, when)
    return {"recommendations": options, "suppressed": suppressed,
            "contract": current.content["contract"], "as_of": when, "count": len(options)}


def inspect_slot(db, data):
    listing = revisions.load(db, "catalog", data["key"])
    policy = revisions.load(db, "policy", data["key"])
    record = listing.content["candidates"].get(revisions.identifier(data["slot"]))
    if not record:
        raise ServiceError(404, "slot_missing", "No such dispenser slot")
    now = revisions.number(data["time"])
    capacity, source, event = online_capacity(db, record, now, policy.content, listing.key)
    return {"capacity_ml": capacity, "source": source, "measurement": event,
            "outage": outage(db, record, now, policy.content["uptime_grace"], listing.key),
            "source_generation": policy.generation}


EXTRA_ACTIONS = {"explain-slot-capacity": inspect_slot}


def capacity_coverage(db, data):
    listing = revisions.load(db, "catalog", data["key"])
    policy = revisions.load(db, "policy", data["key"])
    product = revisions.number(data["product"], 1, 99)
    now = revisions.number(data["time"])
    available = []
    counts = {"native": 0, "converted": 0, "incompatible": 0, "missing_or_stale": 0}
    for item in listing.content["candidates"].values():
        if item["facets"]["product"] != product or item["end"] <= now:
            continue
        capacity, source, _ = online_capacity(db, item, now, policy.content, listing.key)
        counts[source] += 1
        if outage(db, item, now, policy.content["uptime_grace"], listing.key):
            continue
        complete = capacity // item["facets"]["serving_ml"]
        if complete:
            available.append((item["id"], complete))
    available.sort()
    return {"contract": policy.content["contract"], "product": product, "coverage": counts,
            "usable": [{"slot": key, "servings": count} for key, count in available],
            "policy_generation": policy.generation}


EXTRA_ACTIONS["audit-refill-coverage"] = capacity_coverage

"""Weekly sealed household search terms with privacy-safe prefix completion.

Households search for terms during a week.  Once the week is sealed its records
are frozen.  A prefix request publishes the matching terms it returns, but a
term may only become public while every nonempty group of households that
shares the same set of public search terms still holds at least five
households.  Previously published terms join the public set before every new
decision, so two prefixes answered close together can never jointly isolate
four households: the later request re-selects its terms.  The answer for a
``(week, prefix)`` pair is stored, so a retry after a dropped connection reads
the original answer back and publishes nothing new.
"""
from collections import Counter

from ..codec import decode, encode, payload_hash
from ..errors import ServiceError
from . import catalog, revisions

MIN_HOUSEHOLDS = 5
MAX_SUGGESTIONS = 10
MAX_BATCH = 5000


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS search_record (
            week INTEGER NOT NULL,
            household TEXT NOT NULL,
            term TEXT NOT NULL,
            PRIMARY KEY (week, household, term)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS search_week (
            week INTEGER PRIMARY KEY,
            sealed INTEGER NOT NULL,
            digest TEXT NOT NULL,
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS search_answer (
            week INTEGER NOT NULL,
            prefix TEXT NOT NULL,
            body TEXT NOT NULL,
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (week, prefix)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS published_term (
            week INTEGER NOT NULL,
            term TEXT NOT NULL,
            households INTEGER NOT NULL,
            PRIMARY KEY (week, term)
        )
    """)


def _term(value):
    words = catalog.tokens(value)
    if not words:
        raise ValueError("Search terms must contain letters or numbers")
    return " ".join(words)


def _prefix(value):
    words = catalog.tokens(value)
    if not words or len(words) > 4:
        raise ValueError("Use an incomplete prefix of at most four tokens")
    return " ".join(words)


def _household(value):
    if not isinstance(value, str):
        raise ValueError("Households must be identified by text")
    name = value.strip()
    if not name or len(name) > 80 or any(ord(char) < 32 for char in name):
        raise ValueError("Use a household name of at most 80 printable characters")
    return name


def _records(data):
    """Accept a batch of records, a household-to-terms map, or a single record."""
    rows = data.get("records", data.get("searches"))
    if rows is not None:
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_BATCH:
            raise ValueError("Provide one to five thousand search records")
        items = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Each search record must be an object")
            items.append((_household(row["household"]), _term(row["term"])))
        return items
    if "households" in data:
        rows = data["households"]
        if not isinstance(rows, dict) or not 1 <= len(rows) <= MAX_BATCH:
            raise ValueError("Provide one to five thousand households")
        items = []
        for household, terms in rows.items():
            if not isinstance(terms, list) or not terms:
                raise ValueError("Each household must list at least one search term")
            items.extend((_household(household), _term(term)) for term in terms)
        if len(items) > MAX_BATCH:
            raise ValueError("Provide one to five thousand search records")
        return items
    return [(_household(data["household"]), _term(data["term"]))]


def _state(db, week):
    return db.execute("SELECT sealed FROM search_week WHERE week=?", (week,)).fetchone()


def _counts(db, week):
    return db.execute(
        "SELECT count(*), count(DISTINCT household) FROM search_record WHERE week=?", (week,),
    ).fetchone()


def _week_digest(db, week):
    rows = db.execute(
        "SELECT household, term FROM search_record WHERE week=? ORDER BY household, term", (week,),
    )
    return payload_hash({"week": week, "records": [[row["household"], row["term"]] for row in rows]})


def record(db, data):
    """Append household/term observations to a week that is not yet sealed."""
    week = revisions.number(data["week"])
    items = _records(data)
    seal_after = data.get("seal", data.get("sealed", False))
    if type(seal_after) is not bool:
        raise ValueError("seal must be a boolean")
    state = _state(db, week)
    if state is not None and state["sealed"]:
        known = {(row["household"], row["term"]) for row in db.execute(
            "SELECT household, term FROM search_record WHERE week=?", (week,)
        )}
        if any(item not in known for item in items):
            raise ServiceError(409, "week_sealed", "This week is sealed and cannot accept more records")
        records, households = _counts(db, week)
        return {"week": week, "inserted": 0, "changed": False, "sealed": True,
                "records": records, "households": households}
    inserted = 0
    for household, term in items:
        inserted += db.execute(
            "INSERT OR IGNORE INTO search_record(week,household,term) VALUES(?,?,?)",
            (week, household, term),
        ).rowcount
    if state is None:
        db.execute("INSERT INTO search_week(week,sealed,digest) VALUES(?,0,'')", (week,))
    records, households = _counts(db, week)
    result = {"week": week, "inserted": inserted, "changed": bool(inserted), "sealed": False,
              "records": records, "households": households}
    if seal_after:
        return result | seal_week(db, week)
    return result


def seal_week(db, week):
    state = _state(db, week)
    if state is None:
        raise ServiceError(404, "week_missing", "No search records exist for this week")
    records, households = _counts(db, week)
    if state["sealed"]:
        return {"sealed": True, "changed": False, "records": records, "households": households}
    db.execute("UPDATE search_week SET sealed=1, digest=? WHERE week=?", (_week_digest(db, week), week))
    return {"sealed": True, "changed": True, "records": records, "households": households}


def seal(db, data):
    """Seal a week's records, freezing the view used by prefix completion."""
    week = revisions.number(data["week"])
    expected = data.get("expected_records")
    if expected is not None:
        records, _ = _counts(db, week)
        if records != revisions.number(expected):
            raise ServiceError(409, "record_count_changed",
                               "The week does not hold the expected number of records")
    return {"week": week} | seal_week(db, week)


def _history(db, week):
    """Map each term to the households that searched it, and vice versa."""
    by_term = {}
    by_household = {}
    for row in db.execute("SELECT household, term FROM search_record WHERE week=?", (week,)):
        by_term.setdefault(row["term"], set()).add(row["household"])
        by_household.setdefault(row["household"], set()).add(row["term"])
    return by_term, by_household


def _groups_are_safe(by_household, public):
    """True when every nonempty class of households sharing the same public terms is large."""
    sizes = Counter(frozenset(terms & public) for terms in by_household.values())
    sizes.pop(frozenset(), None)
    return all(size >= MIN_HOUSEHOLDS for size in sizes.values())


def _stored_answer(db, week, prefix):
    row = db.execute(
        "SELECT body FROM search_answer WHERE week=? AND prefix=?", (week, prefix),
    ).fetchone()
    return None if row is None else decode(row["body"].encode())


def _public_terms(db, week):
    return {row["term"]: row["households"] for row in db.execute(
        "SELECT term, households FROM published_term WHERE week=?", (week,)
    )}


def suggest(db, data):
    """Complete a prefix with up to ten matching terms and their household counts."""
    week = revisions.number(data["week"])
    prefix = _prefix(data["prefix"])

    stored = _stored_answer(db, week, prefix)
    if stored is not None:
        return stored  # A retry reads the original answer; no new term becomes public.

    state = _state(db, week)
    if state is None:
        raise ServiceError(404, "week_missing", "No search records exist for this week")
    if not state["sealed"]:
        raise ServiceError(409, "week_not_sealed", "Seal the weekly search records before suggesting terms")

    by_term, by_household = _history(db, week)
    published = _public_terms(db, week)
    public = set(published)

    reused = sorted((term for term in published if term.startswith(prefix)),
                    key=lambda term: (-published[term], term))[:MAX_SUGGESTIONS]
    selected = []
    candidates = sorted(
        (term for term in by_term if term.startswith(prefix) and term not in published),
        key=lambda term: (-len(by_term[term]), term),
    )
    for term in candidates:
        if len(reused) + len(selected) >= MAX_SUGGESTIONS:
            break
        if not _groups_are_safe(by_household, public | {term}):
            continue  # Publishing it would isolate a group below five households.
        public.add(term)
        selected.append(term)

    counts = {term: len(by_term[term]) for term in {*reused, *selected}}
    shown = sorted(counts, key=lambda term: (-counts[term], term))
    body = {"week": week, "prefix": prefix,
            "suggestions": [{"term": term, "count": counts[term]} for term in shown],
            "published": selected}
    db.execute("INSERT INTO search_answer(week,prefix,body) VALUES(?,?,?)",
               (week, prefix, encode(body)))
    for term in selected:
        db.execute("INSERT INTO published_term(week,term,households) VALUES(?,?,?)",
                   (week, term, len(by_term[term])))
    return body


def publications(db, data):
    """Inspect the public terms and stored answers for a week."""
    week = revisions.number(data["week"])
    state = _state(db, week)
    if state is None:
        raise ServiceError(404, "week_missing", "No search records exist for this week")
    terms = [{"term": row["term"], "count": row["households"]} for row in db.execute(
        "SELECT term, households FROM published_term WHERE week=? ORDER BY term", (week,)
    )]
    answers = []
    for row in db.execute("SELECT prefix, body FROM search_answer WHERE week=? ORDER BY prefix",
                          (week,)):
        body = decode(row["body"].encode())
        answers.append({"prefix": row["prefix"], "suggestions": body["suggestions"]})
    records, households = _counts(db, week)
    return {"week": week, "sealed": bool(state["sealed"]), "records": records,
            "households": households, "terms": terms, "answers": answers}

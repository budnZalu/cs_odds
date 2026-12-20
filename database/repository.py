import json

from config.settings import Settings
from core.discrepancies import compare, spreads
from core.latency import movement
from core.matching import match
from core.models import SOURCES, Event, Market, Quote, Update, now_ms
from core.normalization import clean, team
from core.probability import fair_probability
from database.models import connect
from database.quota import DAY_MS, REFRESH_COST, reserve


class Repository:
    """Single writer. Runtime serializes calls on a dedicated worker thread."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.db = connect(settings.db_path)
        self.rules: dict[str, str] = json.loads(settings.rules_path.read_text())
        if not isinstance(self.rules, dict) or not all(isinstance(v, str) and v for v in self.rules.values()):
            raise ValueError("Invalid settlement profile mapping")
        with self.db:
            for name in SOURCES:
                self.db.execute(
                    """INSERT INTO bookmakers VALUES(?,'connecting','Ожидание запуска',NULL)
                    ON CONFLICT(name) DO UPDATE SET status=excluded.status,detail=excluded.detail,updated_ms=NULL""",
                    (name,),
                )
        self._catalog: dict[tuple[str, str, str], tuple] = {}

    def rows(self, sql: str, args: tuple = ()) -> list[dict]:
        return [dict(row) for row in self.db.execute(sql, args)]

    def one(self, sql: str, args: tuple = ()):
        return self.db.execute(sql, args).fetchone()

    def status(self, name: str, state: str, detail: str) -> str:
        with self.db:
            previous = self.one("SELECT status,detail FROM bookmakers WHERE name=?", (name,))
            at = now_ms()
            self.db.execute(
                "UPDATE bookmakers SET status=?,detail=?,updated_ms=? WHERE name=?", (state, detail, at, name)
            )
            if previous["status"] != state or previous["detail"] != detail:
                self.db.execute(
                    "INSERT INTO system_logs(time_ms,source,level,message) VALUES(?,?,?,?)",
                    (at, name, "warning" if state == "error" else "info", detail),
                )
        return previous["status"]

    def reserve_api_sport(self, amount: int = 1) -> int:
        return reserve(self.db, self.settings.api_sport_daily_limit, now_ms(), amount)

    def pause_api_sport(self, until_ms: int) -> None:
        with self.db:
            self.db.execute(
                """INSERT INTO api_sport_pause VALUES(1,?) ON CONFLICT(id)
                DO UPDATE SET until_ms=max(until_ms,excluded.until_ms)""",
                (until_ms,),
            )

    def listed_books(self, sources: list[str]) -> list[dict]:
        return self.rows(
            """SELECT source,external_id,json_extract(payload,'$.status') AS status FROM source_events WHERE listed=1
            AND source IN (SELECT value FROM json_each(?))""",
            (json.dumps(sources),),
        )

    def retire_book_events(self, sources: list[str], ids: list[str], ended: bool) -> None:
        if not ids:
            return
        at = now_ms()
        with self.db:
            rows = self.rows(
                """SELECT s.*,m.event_id FROM source_events s JOIN event_mappings m
                ON m.source_event_id=s.id WHERE listed=1 AND s.source IN (SELECT value FROM json_each(?))
                AND s.external_id IN (SELECT value FROM json_each(?))""",
                (json.dumps(sources), json.dumps(ids)),
            )
            for row in rows:
                for leg in self.rows(
                    """SELECT q.outcome_id FROM quote_view q WHERE source=? AND source_event_id=?
                    AND json_extract(payload,'$.active')=1""",
                    (row["source"], row["external_id"]),
                ):
                    self._quote(leg["outcome_id"], Quote(side=0, received_ms=at, active=False))
                payload = json.loads(row["payload"])
                if ended:
                    payload["status"] = "ended"
                self.db.execute(
                    "UPDATE source_events SET listed=0,payload=? WHERE id=?", (json.dumps(payload), row["id"])
                )
                self.db.execute(
                    """UPDATE discrepancies SET ended_ms=min(expires_ms,?)
                    WHERE event_id=? AND bookmaker=? AND ended_ms IS NULL""",
                    (at, row["event_id"], row["source"]),
                )
                self._refresh_event(row["event_id"])
        retired = {(r["source"], r["external_id"]) for r in rows}
        self._catalog = {k: v for k, v in self._catalog.items() if k[:2] not in retired}

    def history_prices(self, entries: list[tuple[str, int, float]]) -> None:
        with self.db:
            received = now_ms()
            self.db.executemany(
                "INSERT OR IGNORE INTO prices_history(token_id,time_ms,price,received_ms) VALUES(?,?,?,?)",
                ((*row, received) for row in entries),
            )

    def _team(self, name: str) -> int:
        canonical = team(name)
        alias = self.one("SELECT team_id FROM team_aliases WHERE alias=?", (canonical,))
        if alias:
            identity = alias[0]
        else:
            self.db.execute("INSERT OR IGNORE INTO teams(name) VALUES(?)", (name,))
            identity = self.one("SELECT id FROM teams WHERE name=?", (name,))[0]
        self.db.executemany(
            "INSERT OR IGNORE INTO team_aliases VALUES(?,?)",
            [(alias, identity) for alias in (clean(name), canonical)],
        )
        return identity

    def _tournament(self, name: str) -> int:
        self.db.execute("INSERT OR IGNORE INTO tournaments(name) VALUES(?)", (name,))
        return self.one("SELECT id FROM tournaments WHERE name=?", (name,))[0]

    def _event(self, event: Event, alerts: list) -> tuple[int, int, int]:
        key = (event.source, event.external_id)
        existing = self.one(
            """SELECT s.id,s.payload,m.event_id,m.flipped FROM source_events s
            JOIN event_mappings m ON m.source_event_id=s.id WHERE s.source=? AND s.external_id=?""",
            key,
        )
        payload = event.model_dump_json()
        if existing:
            self.db.execute("UPDATE source_events SET listed=1 WHERE id=? AND listed=0", (existing["id"],))
            if existing["payload"] != payload:
                before = json.loads(existing["payload"])
                self.db.execute("UPDATE source_events SET payload=? WHERE id=?", (payload, existing["id"]))
                if before["status"] == "prematch" and event.status == "live":
                    alerts.append(
                        ("start", str(existing["event_id"]), f"Начался матч {event.home} — {event.away}")
                    )
                self._refresh_event(existing["event_id"])
            return existing["id"], existing["event_id"], existing["flipped"]

        native = self.db.execute(
            "INSERT INTO source_events(source,external_id,payload) VALUES(?,?,?)", (*key, payload)
        ).lastrowid
        candidates = []
        for record in self.rows(
            """SELECT * FROM event_view e WHERE start_ms BETWEEN ? AND ?
                AND NOT EXISTS (SELECT 1 FROM event_mappings m WHERE m.event_id=e.event_id AND m.source=?)
                AND EXISTS (SELECT 1 FROM event_mappings m WHERE m.event_id=e.event_id)
                AND NOT EXISTS (SELECT 1 FROM reviews r JOIN event_mappings m ON m.source_event_id=r.source_event_id
                                WHERE m.event_id=e.event_id AND r.status='pending')""",
            (event.start_ms - 7_200_000, event.start_ms + 7_200_000, event.source),
        ):
            result = match(event, Event(**{**record, "source": event.source, "external_id": "candidate"}))
            if result.score >= 74:
                candidates.append((result.score, record["event_id"], result))
        candidates.sort(reverse=True, key=lambda x: x[0])
        if (
            candidates
            and candidates[0][2].automatic
            and (len(candidates) == 1 or candidates[0][0] - candidates[1][0] >= 5)
        ):
            score, canonical, best = candidates[0]
            flipped = int(best.flipped)
        else:
            canonical = self.db.execute(
                """INSERT INTO events(home_id,away_id,tournament_id,start_ms,status,best_of,sport)
                    VALUES(?,?,?,?,?,?,?)""",
                (
                    self._team(event.home),
                    self._team(event.away),
                    self._tournament(event.tournament),
                    event.start_ms,
                    event.status,
                    event.best_of,
                    event.sport,
                ),
            ).lastrowid
            score, flipped = 100.0, 0
            self.db.executemany(
                "INSERT INTO reviews(source_event_id,candidate_id,score,flipped) VALUES(?,?,?,?)",
                [
                    (native, candidate, confidence, int(result.flipped))
                    for confidence, candidate, result in candidates
                ],
            )
        self.db.execute(
            "INSERT INTO event_mappings VALUES(?,?,?,?,?)", (native, canonical, event.source, flipped, score)
        )
        self._refresh_event(canonical)
        return native, canonical, flipped

    def _refresh_event(self, canonical: int) -> None:
        record = self.one(
            """SELECT s.payload FROM source_events s JOIN event_mappings m ON m.source_event_id=s.id
            WHERE m.event_id=? ORDER BY s.listed DESC,s.source='polymarket' DESC,s.id LIMIT 1""",
            (canonical,),
        )
        if record:
            event = Event.model_validate_json(record[0])
            tournament = event.tournament
            if event.sport == "tennis" and event.source == "polymarket":
                # Preserve the location and edition of matches Gamma labels simply "UTR".
                detail = self.one(
                    """SELECT json_extract(s.payload,'$.tournament') AS name FROM source_events s
                    JOIN event_mappings m ON m.source_event_id=s.id
                    WHERE m.event_id=? AND s.listed=1 AND s.source!='polymarket'
                    ORDER BY length(name) DESC,s.id LIMIT 1""",
                    (canonical,),
                )
                if detail and detail["name"] and len(detail["name"]) > len(tournament):
                    tournament = detail["name"]
            self.db.execute(
                "UPDATE events SET start_ms=?,status=?,best_of=coalesce(?,best_of),tournament_id=?,sport=? WHERE id=?",
                (event.start_ms, event.status, event.best_of, self._tournament(tournament), event.sport, canonical),
            )

    def review(self, review_id: int, approve: bool) -> None:
        with self.db:
            r = self.one("SELECT * FROM reviews WHERE id=? AND status='pending'", (review_id,))
            if not r:
                raise KeyError(review_id)
            if approve:
                self.db.execute(
                    "UPDATE event_mappings SET event_id=?,flipped=?,confidence=? WHERE source_event_id=?",
                    (r["candidate_id"], r["flipped"], r["score"], r["source_event_id"]),
                )
                self.db.execute(
                    "UPDATE reviews SET status='rejected' WHERE source_event_id=? AND status='pending'",
                    (r["source_event_id"],),
                )
                self._refresh_event(r["candidate_id"])
            self.db.execute(
                "UPDATE reviews SET status=? WHERE id=?", ("approved" if approve else "rejected", review_id)
            )
        self._catalog.clear()

    def _market(self, event: Event, market: Market, alerts: list) -> tuple:
        key = (event.source, event.external_id, market.external_id)
        cached = self._catalog.get(key)
        if cached and cached[:2] == (event, market):
            return cached[2:]
        native, canonical, flipped = self._event(event, alerts)
        meta = market.model_dump_json()
        market_id = self.db.execute(
            """INSERT INTO markets(source_event_id,external_id,number,rule,metadata)
            VALUES(?,?,?,?,?) ON CONFLICT(source_event_id,external_id) DO UPDATE SET
            rule=excluded.rule,metadata=excluded.metadata RETURNING id""",
            (native, market.external_id, market.number, market.rule, meta),
        ).fetchone()[0]
        outcomes = []
        for side in range(2):
            token = market.token_ids[side] if market.token_ids else None
            row = self.db.execute(
                """INSERT INTO outcomes(market_id,side,token_id) VALUES(?,?,?)
                ON CONFLICT(market_id,side) DO UPDATE SET token_id=excluded.token_id RETURNING id""",
                (market_id, side, token),
            )
            outcomes.append(row.fetchone()[0])
        previous = self.one(
            "SELECT id,metadata FROM market_history WHERE market_id=? ORDER BY id DESC LIMIT 1", (market_id,)
        )
        if previous and previous["metadata"] == meta:
            revision = previous["id"]
        else:
            revision = self.db.execute(
                "INSERT INTO market_history(market_id,received_ms,metadata) VALUES(?,?,?)",
                (market_id, now_ms(), meta),
            ).lastrowid
        result = (canonical, flipped, outcomes, revision)
        self._catalog[key] = (event, market, *result)
        return result

    def _quote(self, outcome: int, q: Quote, revision: int | None = None) -> tuple[int, int, float] | None:
        prev = self.one("SELECT * FROM odds_current WHERE outcome_id=?", (outcome,))
        if prev and (
            prev["received_ms"] > q.received_ms
            or (q.source_ms and prev["source_ms"] and q.source_ms < prev["source_ms"] and q.active)
        ):
            return None
        payload = q.model_dump_json(exclude={"bids", "asks", "received_ms", "source_ms", "side"})
        changed_ms, speed = q.received_ms, None
        direction, pct, tick = 0, 0.0, 0
        if prev:
            old = json.loads(prev["payload"])
            changed_ms, speed = prev["changed_ms"], prev["speed"]
            if q.decimal != old["decimal"] or q.active != old["active"]:
                if (
                    q.active
                    and old["active"]
                    and q.received_ms - (old.get("book_received_ms") or prev["received_ms"])
                    <= self.settings.stale_s * 1000
                ):
                    direction, speed, pct = movement(old["decimal"], q.decimal, q.received_ms - changed_ms)
                else:
                    speed = None
                changed_ms = q.received_ms

        def economic(data: dict) -> dict:
            return {
                k: v
                for k, v in data.items()
                if k not in ("book_received_ms", "trade_received_ms", "provider_ms")
            }

        if not prev or economic(old) != economic(json.loads(payload)):
            tick = self.db.execute(
                """INSERT INTO odds_history(outcome_id,received_ms,source_ms,payload,direction,revision_id)
                VALUES(?,?,?,?,?,?)""",
                (outcome, q.received_ms, q.source_ms, payload, direction, revision),
            ).lastrowid
        self.db.execute(
            "INSERT OR REPLACE INTO odds_current VALUES(?,?,?,?,?,?)",
            (outcome, q.received_ms, q.source_ms, payload, changed_ms, speed),
        )
        if q.bids is not None and q.asks is not None:
            levels = json.dumps([q.bids, q.asks], separators=(",", ":"))
            last = self.one(
                "SELECT levels FROM polymarket_orderbooks WHERE outcome_id=? ORDER BY id DESC LIMIT 1",
                (outcome,),
            )
            if not last or last[0] != levels:
                self.db.execute(
                    "INSERT INTO polymarket_orderbooks(outcome_id,received_ms,source_ms,levels) VALUES(?,?,?,?)",
                    (outcome, q.received_ms, q.source_ms, levels),
                )
        return tick, direction, pct

    def ingest(self, updates: list[Update], snapshots: dict | None = None) -> list:
        alerts = []
        has_peers = {}
        try:
            with self.db:
                for update in updates:
                    event, market = update.event, update.market
                    canonical, flipped, outcomes, revision = self._market(event, market, alerts)
                    changed, moves = False, []
                    for q in update.quotes:
                        saved = self._quote(outcomes[q.side], q, revision)
                        if saved is None:
                            continue
                        changed = True
                        tick, direction, pct = saved
                        if direction:
                            side = (q.side + flipped) % 2
                            moves.append(
                                (canonical, market.number, side, event.source, tick, direction, q.received_ms)
                            )
                            if pct >= self.settings.move_pct:
                                alerts.append(
                                    (
                                        "move",
                                        str(outcomes[q.side]),
                                        f"{event.source} · {event.home} / {event.away} · изменение {pct:.1f}%",
                                    )
                                )
                    # A second source can first appear halfway through an input batch.
                    pair_key = (canonical, event.source)
                    if pair_key not in has_peers or not has_peers[pair_key]:
                        has_peers[pair_key] = (
                            self.one(
                                "SELECT 1 FROM event_mappings WHERE event_id=? AND source!=? LIMIT 1",
                                pair_key,
                            )
                            is not None
                        )
                    if changed and has_peers[pair_key]:
                        at = now_ms()
                        rows = self._board_rows(at, canonical, market.number)
                        if snapshots is not None:
                            snapshots[canonical, market.number] = rows
                        self._episodes(rows, at, alerts)
                        for move in moves:
                            self._reaction(rows, move, alerts)
        except Exception:
            self._catalog.clear()
            raise
        return alerts

    def _board_rows(self, at: int, event_id: int | None = None, market: int | None = None) -> list[dict]:
        where, args = [], []
        if event_id is None:
            where.append("s.listed=1")
            where.extend(["e.status!='ended'", "e.start_ms>=?"])
            args.append(at - 43_200_000)
        else:
            where.append("e.event_id=?")
            args.append(event_id)
        if market is not None:
            where.append("q.market=?")
            args.append(market)
        data = self.db.execute(
            "SELECT e.*,q.*,s.payload native_event,s.listed FROM quote_view q JOIN event_view e USING(event_id) "
            "JOIN source_events s ON s.source=q.source AND s.external_id=q.source_event_id WHERE "
            + " AND ".join(where)
            + " ORDER BY e.start_ms,e.event_id,q.market,q.side,q.received_ms",
            args,
        )
        groups = {}
        for record in data:
            key = record["event_id"], record["market"], record["side"]
            if key not in groups:
                row = {
                    k: record[k]
                    for k in (
                        "event_id",
                        "home",
                        "away",
                        "tournament",
                        "start_ms",
                        "best_of",
                        "sport",
                        "status",
                        "market",
                        "side",
                    )
                }
                groups[key] = dict(
                    row,
                    outcome=record["home"] if not record["side"] else record["away"],
                    quotes={},
                    comparisons=[],
                )
            q = json.loads(record["payload"])
            meta = json.loads(record["metadata"])
            q.update(
                {
                    k: meta.get(k)
                    for k in (
                        "metadata_source_ms",
                        "liquidity",
                        "volume",
                        "fee_rate",
                        "fee_exponent",
                        "terms",
                        "condition_id",
                    )
                }
            )
            q.update(
                {
                    k: record[k]
                    for k in (
                        "source_ms",
                        "received_ms",
                        "speed",
                        "token_id",
                        "confidence",
                        "outcome_id",
                        "market_id",
                        "source_event_id",
                    )
                }
            )
            native = json.loads(record["native_event"])
            q["event_status"] = native["status"]
            q["source_best_of"] = native["best_of"]
            q["source_start_ms"] = native["start_ms"]
            q["active"] = bool(q["active"] and record["listed"])
            q["rule_id"] = record["rule"]
            q["rule"] = self.rules.get(record["rule"], record["rule"])
            q["observed_ms"] = q.get("book_received_ms") or q["received_ms"]
            q["stale_s"] = (
                self.settings.prematch_stale_s
                if native["status"] == "prematch" and record["source"] != "polymarket"
                else self.settings.stale_s
            )
            q["stale"] = at - q["observed_ms"] > q["stale_s"] * 1000
            quotes = groups[key]["quotes"]
            previous = quotes.get(record["source"])
            if previous and previous["active"] and not q["active"]:
                continue
            if previous and previous["active"] and q["active"]:
                q["ambiguous"] = True
            quotes[record["source"]] = q
        for (eid, number, side), row in groups.items():
            poly = row["quotes"].get("polymarket")
            other = groups.get((eid, number, 1 - side))
            row["spreads"] = spreads(row, other)
            opposite = other["quotes"] if other else {}
            for source, quote in row["quotes"].items():
                if source == "polymarket" or source not in opposite:
                    continue
                opposing = opposite[source]
                if (
                    quote.get("ambiguous")
                    or opposing.get("ambiguous")
                    or (poly and poly.get("ambiguous"))
                    or quote["market_id"] != opposing["market_id"]
                    or quote["source_event_id"] != opposing["source_event_id"]
                ):
                    continue
                if (
                    quote["decimal"]
                    and opposing["decimal"]
                    and all(q["active"] and not q["stale"] for q in (quote, opposing))
                ):
                    quote["fair_prob"] = fair_probability(quote["decimal"], opposing["decimal"])
                if poly is None or row["status"] == "ended" or poly["event_status"] != quote["event_status"]:
                    continue
                if (
                    poly["source_best_of"]
                    and quote["source_best_of"]
                    and poly["source_best_of"] != quote["source_best_of"]
                    or abs(poly["source_start_ms"] - quote["source_start_ms"]) > 7_200_000
                ):
                    continue
                metrics = compare(poly, quote, opposing, self.settings.min_ask_size)
                if metrics:
                    metrics.update(
                        bookmaker=source,
                        confidence=min(quote["confidence"], poly["confidence"]),
                        duration_s=0,
                    )
                    row["comparisons"].append(metrics)
        return list(groups.values())

    def _episodes(self, rows: list[dict], at: int, alerts: list) -> None:
        for row in rows:
            key = row["event_id"], row["market"], row["side"]
            previous = {
                r["bookmaker"]: r
                for r in self.rows(
                    """SELECT * FROM discrepancies
                WHERE event_id=? AND market=? AND side=? AND ended_ms IS NULL""",
                    key,
                )
            }
            for c in row["comparisons"]:
                gap, name = c["gap_pp"], c["bookmaker"]
                if abs(gap) < self.settings.threshold_pp:
                    continue
                poly, book = row["quotes"]["polymarket"], row["quotes"][name]
                opposing = next(r["quotes"][name] for r in rows if r["side"] != row["side"])
                expires = min(
                    poly["observed_ms"] + poly.get("stale_s", self.settings.stale_s) * 1000,
                    book["observed_ms"] + book.get("stale_s", self.settings.stale_s) * 1000,
                    opposing["observed_ms"] + opposing.get("stale_s", self.settings.stale_s) * 1000,
                )
                old = previous.pop(name, None)
                if old and old["gap_pp"] * gap > 0 and old["expires_ms"] >= at:
                    self.db.execute(
                        "UPDATE discrepancies SET last_ms=?,expires_ms=?,gap_pp=?,peak_pp=max(peak_pp,?) WHERE id=?",
                        (at, expires, gap, abs(gap), old["id"]),
                    )
                else:
                    if old:
                        self.db.execute(
                            "UPDATE discrepancies SET ended_ms=min(expires_ms,?) WHERE id=?", (at, old["id"])
                        )
                    self.db.execute(
                        """INSERT INTO discrepancies(event_id,market,side,bookmaker,started_ms,last_ms,
                        expires_ms,gap_pp,peak_pp) VALUES(?,?,?,?,?,?,?,?,?)""",
                        (*key, name, at, at, expires, gap, abs(gap)),
                    )
                    alerts.append(
                        ("gap", f"{key}/{name}", f"{row['outcome']} · {name} / Polymarket · {gap:+.2f} п.п.")
                    )
            for old in previous.values():
                self.db.execute(
                    "UPDATE discrepancies SET ended_ms=min(expires_ms,?) WHERE id=?", (at, old["id"])
                )

    def _reaction(self, rows: list[dict], move: tuple, alerts: list) -> None:
        event, market, side, source, tick, direction, at = move
        row = next(r for r in rows if r["side"] == side)
        for comparison in row["comparisons"]:
            book = comparison["bookmaker"]
            if source not in ("polymarket", book):
                continue
            other = book if source == "polymarket" else "polymarket"
            leader = self.one(
                """SELECT id,direction,received_ms FROM odds_history WHERE outcome_id=?
                AND direction!=0 AND received_ms BETWEEN ? AND ? ORDER BY received_ms DESC,id DESC LIMIT 1""",
                (row["quotes"][other]["outcome_id"], at - self.settings.reaction_s * 1000, at - 1),
            )
            if not leader or leader["direction"] != direction:
                continue
            used = self.one(
                "SELECT 1 FROM latency_history WHERE follower_tick=? AND leader=?", (leader["id"], source)
            )
            if used:
                continue
            lag = at - leader["received_ms"]
            added = self.db.execute(
                """INSERT OR IGNORE INTO latency_history(event_id,market,side,leader,follower,
                leader_tick,follower_tick,lag_ms,observed_ms) VALUES(?,?,?,?,?,?,?,?,?)""",
                (event, market, side, other, source, leader["id"], tick, lag, at),
            ).rowcount
            if added and lag >= 5000:
                alerts.append(
                    (
                        "lag",
                        f"{event}/{other}/{source}",
                        f"{row['outcome']} · {other} → {source}, наблюдаемый интервал {lag / 1000:.1f} с",
                    )
                )

    def retire_poly(self, tokens: list[str], events: list[str], ended: list[str]) -> None:
        known = set(tokens)
        removed = self.rows("""SELECT o.id,o.token_id,em.event_id,m.number FROM outcomes o JOIN odds_current c ON c.outcome_id=o.id
            JOIN markets m ON m.id=o.market_id JOIN source_events s ON s.id=m.source_event_id
            JOIN event_mappings em ON em.source_event_id=s.id
            WHERE s.source='polymarket' AND s.listed=1 AND json_extract(c.payload,'$.active')=1""")
        at = now_ms()
        with self.db:
            affected = set()
            for row in removed:
                if row["token_id"] not in known:
                    self._quote(row["id"], Quote(side=0, received_ms=at, active=False))
                    affected.add((row["event_id"], row["number"]))
            active_ids = set(events)
            for row in self.rows(
                "SELECT id,external_id,payload FROM source_events WHERE source='polymarket' AND listed=1"
            ):
                if row["external_id"] not in active_ids:
                    self.db.execute("UPDATE source_events SET listed=0 WHERE id=?", (row["id"],))
                    if row["external_id"] in ended:
                        data = json.loads(row["payload"])
                        data["status"] = "ended"
                        self.db.execute(
                            "UPDATE source_events SET payload=? WHERE id=?", (json.dumps(data), row["id"])
                        )
                        canonical = self.one(
                            "SELECT event_id FROM event_mappings WHERE source_event_id=?", (row["id"],)
                        )[0]
                        self._refresh_event(canonical)
            for eid, number in affected:
                self._episodes(self._board_rows(at, eid, number), at, [])
        self._catalog = {k: v for k, v in self._catalog.items() if k[0] != "polymarket" or k[1] in active_ids}

    def api_sport_quota(self) -> dict:
        at = now_ms()
        limit = self.settings.api_sport_daily_limit
        stamps = self.rows(
            "SELECT reserved_ms FROM api_sport_requests WHERE reserved_ms>? ORDER BY reserved_ms",
            (at - DAY_MS,),
        )
        pause = self.one("SELECT until_ms FROM api_sport_pause WHERE id=1 AND until_ms>?", (at,))
        until = pause[0] if pause else 0
        needed = len(stamps) + REFRESH_COST - limit
        if limit >= REFRESH_COST and needed > 0:
            until = max(until, stamps[needed - 1]["reserved_ms"] + DAY_MS)
        return {
            "used": len(stamps), "limit": limit, "available_at": until or None, "refresh_cost": REFRESH_COST,
            "configured": bool(self.settings.api_sport_key.get_secret_value()),
            "collect": self.settings.collect, "auto_poll": self.settings.api_sport_auto_poll,
        }

    def sources(self, quota: dict | None = None) -> list[dict]:
        rows = self.rows("SELECT * FROM bookmakers")
        quota = quota or self.api_sport_quota()
        for row in rows:
            if row["name"] in ("betboom", "pari"):
                row["rest_quota"] = {"used": quota["used"], "limit": quota["limit"]}
        return rows

    def orderbook(self, token: str, at_ms: int | None) -> dict | None:
        row = self.one(
            """SELECT p.received_ms,p.source_ms,p.levels FROM outcomes o JOIN polymarket_orderbooks p
            ON p.outcome_id=o.id WHERE o.token_id=? AND p.received_ms<=? ORDER BY p.id DESC LIMIT 1""",
            (token, at_ms if at_ms is not None else 2**63 - 1),
        )
        if row is None:
            return None
        book = dict(row)
        book["bids"], book["asks"] = json.loads(book.pop("levels"))
        return book

    def archive(self, offset: int, limit: int, query: str) -> dict:
        where = """ FROM event_view e WHERE EXISTS (SELECT 1 FROM event_mappings m WHERE m.event_id=e.event_id)
            AND (instr(lower(home),lower(?)) OR instr(lower(away),lower(?)) OR instr(lower(tournament),lower(?)))"""
        args = (query, query, query)
        return {
            "total": self.one("SELECT count(*)" + where, args)[0],
            "events": self.rows(
                "SELECT *" + where + " ORDER BY start_ms DESC,event_id DESC LIMIT ? OFFSET ?",
                (*args, limit, offset),
            ),
        }

    def expire(self) -> None:
        with self.db:
            self.db.execute(
                "UPDATE discrepancies SET ended_ms=expires_ms WHERE ended_ms IS NULL AND expires_ms<?",
                (now_ms(),),
            )

    def _durations(self, rows: list[dict], at: int) -> None:
        live = {
            (r["event_id"], r["market"], r["side"], r["bookmaker"]): r["started_ms"]
            for r in self.rows("SELECT * FROM discrepancies WHERE ended_ms IS NULL AND expires_ms>=?", (at,))
        }
        for row in rows:
            for c in row["comparisons"]:
                start = live.get((row["event_id"], row["market"], row["side"], c["bookmaker"]))
                c["duration_s"] = (at - start) / 1000 if start else 0

    def board(self) -> dict:
        at = now_ms()
        quota = self.api_sport_quota()
        rows = self._board_rows(at)
        self._durations(rows, at)
        reviews = self.rows("""SELECT r.id,s.source,s.external_id,json_extract(s.payload,'$.home') home,
            json_extract(s.payload,'$.away') away,json_extract(s.payload,'$.start_ms') start_ms,
            json_extract(s.payload,'$.tournament') tournament,e.tournament candidate_tournament,e.start_ms candidate_start_ms,e.home || ' — ' || e.away candidate,r.score
            FROM reviews r JOIN source_events s ON s.id=r.source_event_id JOIN event_view e ON e.event_id=r.candidate_id
            WHERE r.status='pending' ORDER BY r.score DESC""")
        return {
            "now_ms": at,
            "stale_s": self.settings.stale_s,
            "prematch_stale_s": self.settings.prematch_stale_s,
            "rows": rows,
            "sources": self.sources(quota),
            "api_sport": quota,
            "reviews": reviews,
            "review_count": len(reviews),
        }

    def event(self, identity: int) -> dict | None:
        event = self.one("SELECT * FROM event_view WHERE event_id=?", (identity,))
        if not event:
            return None
        data = self.export_page(identity, 0, 1500, latest=True)
        prices = self.rows(
            """SELECT p.*,m.number market,(o.side+em.flipped)%2 side FROM event_mappings em
            JOIN markets m ON m.source_event_id=em.source_event_id JOIN outcomes o ON o.market_id=m.id
            JOIN prices_history p ON p.token_id=o.token_id WHERE em.event_id=? ORDER BY p.time_ms DESC LIMIT 4000""",
            (identity,),
        )
        at = now_ms()
        rows = self._board_rows(at, identity)
        self._durations(rows, at)
        return {
            "event": dict(event),
            "rows": rows,
            "history": data[::-1],
            "prices": prices[::-1],
            "latency": self.rows(
                "SELECT * FROM latency_history WHERE event_id=? ORDER BY id DESC LIMIT 300", (identity,)
            ),
            "discrepancies": self.rows(
                "SELECT * FROM discrepancies WHERE event_id=? ORDER BY id DESC LIMIT 300", (identity,)
            ),
        }

    def export_page(
        self, event: int | None, after: int, limit: int, latest: bool = False, ceiling: int = 2**63 - 1
    ) -> list:
        sql = """SELECT h.*,e.home,e.away,e.tournament,e.start_ms,CASE h.side WHEN 0 THEN e.home ELSE e.away END outcome
                 FROM history_view h JOIN event_view e USING(event_id) WHERE h.id>? AND h.id<=?"""
        args = [after, ceiling]
        if event is not None:
            sql += " AND h.event_id=?"
            args.append(event)
        sql += (" ORDER BY id DESC" if latest else " ORDER BY id") + " LIMIT ?"
        result = self.rows(sql, tuple(args + [limit]))
        for row in result:
            row.update(json.loads(row.pop("payload")))
        return result

    def high_water(self) -> int:
        return self.one("SELECT coalesce(max(id),0) FROM odds_history")[0]

    def alert_allowed(self, key: str, at: int) -> bool:
        prev = self.one("SELECT sent_ms FROM alert_state WHERE key=?", (key,))
        return not prev or at - prev[0] >= self.settings.alert_cooldown_s * 1000

    def alert_sent(self, key: str, at: int) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO alert_state VALUES(?,?)", (key, at))

    def close(self) -> None:
        self.db.close()

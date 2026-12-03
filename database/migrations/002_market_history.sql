BEGIN IMMEDIATE;
CREATE TABLE market_history(
    id INTEGER PRIMARY KEY,
    market_id INTEGER NOT NULL REFERENCES markets,
    received_ms INTEGER NOT NULL,
    metadata TEXT NOT NULL
);
CREATE INDEX market_history_latest ON market_history(market_id,id DESC);
ALTER TABLE odds_history ADD COLUMN revision_id INTEGER REFERENCES market_history;
ALTER TABLE prices_history ADD COLUMN received_ms INTEGER;
DROP VIEW history_view;
CREATE VIEW history_view AS
    SELECT h.id,em.event_id,se.source,se.external_id source_event_id,m.external_id market_id,m.number market,
        (o.side+em.flipped)%2 side,coalesce(json_extract(v.metadata,'$.token_ids['||o.side||']'),o.token_id) token_id,
        h.received_ms,h.source_ms,h.payload,h.revision_id,json_extract(v.metadata,'$.rule') rule_id,
        json_extract(v.metadata,'$.fee_rate') fee_rate,json_extract(v.metadata,'$.fee_exponent') fee_exponent,
        json_extract(v.metadata,'$.liquidity') liquidity,json_extract(v.metadata,'$.volume') volume
    FROM odds_history h JOIN outcomes o ON o.id=h.outcome_id JOIN markets m ON m.id=o.market_id
    JOIN source_events se ON se.id=m.source_event_id JOIN event_mappings em ON em.source_event_id=se.id
    LEFT JOIN market_history v ON v.id=h.revision_id;
PRAGMA user_version=2;
COMMIT;

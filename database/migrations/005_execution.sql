BEGIN IMMEDIATE;
CREATE TABLE simulation (
    id INTEGER PRIMARY KEY CHECK(id=1),
    poly INTEGER NOT NULL CHECK(poly>=0),
    book INTEGER NOT NULL CHECK(book>=0),
    halted TEXT NOT NULL DEFAULT ''
);
INSERT INTO simulation(id,poly,book) VALUES(1,5000000,5000000);
CREATE TABLE operations (
    id TEXT PRIMARY KEY, signal_key TEXT NOT NULL UNIQUE,
    detected_ms INTEGER NOT NULL, state TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX operations_time ON operations(detected_ms DESC);
PRAGMA user_version=5;
COMMIT;

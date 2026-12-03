BEGIN IMMEDIATE;
CREATE TABLE api_sport_requests (reserved_ms INTEGER NOT NULL);
CREATE INDEX api_sport_request_time ON api_sport_requests(reserved_ms);
CREATE TABLE api_sport_pause (id INTEGER PRIMARY KEY CHECK(id=1), until_ms INTEGER NOT NULL);
PRAGMA user_version=3;
COMMIT;

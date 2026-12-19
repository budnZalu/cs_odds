BEGIN IMMEDIATE;
ALTER TABLE events ADD COLUMN sport TEXT NOT NULL DEFAULT 'cs2';
DROP VIEW event_view;
CREATE VIEW event_view AS SELECT e.id event_id,h.name home,a.name away,t.name tournament,e.start_ms,e.status,e.best_of,e.sport FROM events e JOIN teams h ON h.id=e.home_id JOIN teams a ON a.id=e.away_id JOIN tournaments t ON t.id=e.tournament_id;
PRAGMA user_version=4;
COMMIT;

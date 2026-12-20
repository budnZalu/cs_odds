"""Executed on the scanner's SQLite worker. Reserve both legs before dispatch."""

import json
from math import ceil
from statistics import mean, median

from execution.state_machine import Operation, State


def latency_stats(samples):
    if not samples:
        return {}
    values = sorted(samples)
    return {
        "mean": round(mean(values), 2),
        "median": round(median(values), 2),
        "p95": values[ceil(0.95 * len(values)) - 1],
        "p99": values[ceil(0.99 * len(values)) - 1],
    }


class Journal:
    def __init__(self, db):
        self.db = db

    def recover(self):
        with self.db:
            for row in self.db.execute(
                "SELECT payload FROM operations WHERE state IN ('DETECTED','VALIDATING','READY','PENDING')"
            ).fetchall():
                op = Operation.model_validate_json(row[0])
                if op.state == State.PENDING:
                    op.state = State.UNKNOWN
                    for leg in (op.poly, op.book):
                        if not leg.confirmed_ms:
                            leg.state = "UNKNOWN"
                    self.halt("Неизвестный результат после перезапуска")
                else:
                    op.state = State.FAILED
                op.reason = "Перезапуск во время операции"
                self._write(op)
        return self.snapshot()

    def halt(self, reason):
        self.db.execute("UPDATE simulation SET halted=? WHERE id=1", (reason,))

    def set_halt(self, reason):
        with self.db:
            self.halt(reason)

    def insert(self, op):
        with self.db:
            return (
                self.db.execute(
                    """INSERT INTO operations VALUES(?,?,?,?,?)
                ON CONFLICT(signal_key) DO NOTHING""",
                    (op.id, op.signal.key, op.signal.detected_ms, op.state, op.model_dump_json()),
                ).rowcount
                == 1
            )

    def _write(self, op):
        self.db.execute(
            "UPDATE operations SET state=?,payload=? WHERE id=?", (op.state, op.model_dump_json(), op.id)
        )

    def save(self, op, poly_delta=0, book_delta=0):
        with self.db:
            if poly_delta or book_delta:
                self.db.execute(
                    "UPDATE simulation SET poly=poly+?, book=book+? WHERE id=1", (poly_delta, book_delta)
                )
            self._write(op)
            if op.state in (State.UNKNOWN, State.UNHEDGED, State.PARTIALLY_FILLED):
                self.halt(op.reason)
        return self.funds()

    def funds(self):
        return dict(self.db.execute("SELECT * FROM simulation").fetchone())

    def snapshot(self):
        history = [
            json.loads(row[0])
            for row in self.db.execute(
                "SELECT payload FROM operations ORDER BY detected_ms DESC,rowid DESC LIMIT 100"
            )
        ]
        stats = dict(
            self.db.execute("""SELECT count(*) total, count(*) FILTER(WHERE state='COMPLETED') completed,
            coalesce(sum(json_extract(payload,'$.pnl')),0) pnl FROM operations""").fetchone()
        )
        stats["latency"] = latency_stats([op["latency_ms"] for op in history if op["latency_ms"] is not None])
        return {"funds": self.funds(), "history": history, "stats": stats}

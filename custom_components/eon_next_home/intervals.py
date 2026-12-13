"""Durable supplier intervals, independent of recorder's hourly statistics."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import callback
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from .const import DOMAIN


class IntervalStore:
    """Entry-scoped SQLite store; all disk work runs in HA's executor.

    UTC boundaries and property identity form the key. Re-fetches replace a
    reading, including a cost becoming pending again. No invented zero costs.
    The cursor is committed atomically with each batch, never before its rows.
    """

    def __init__(self, hass, entry_id, account_number=None):
        self.hass = hass
        # A reconfigured entry keeps its entry ID. Include a one-way account
        # fingerprint so changing accounts cannot reuse another account's rows.
        account_key = hashlib.sha256(str(account_number or "").encode()).hexdigest()[
            :12
        ]
        self.path = hass.config.path(
            ".storage", f"{DOMAIN}_intervals_{entry_id}_{account_key}.sqlite3"
        )

    @contextmanager
    def _connect(self):
        db = self._open()
        try:
            with db:
                yield db
        finally:
            db.close()

    def _open(self):
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=15)
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1):
            db.close()
            raise sqlite3.DatabaseError("Unsupported interval store schema")
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE IF NOT EXISTS intervals (
                fuel TEXT NOT NULL, property_id TEXT NOT NULL,
                start TEXT NOT NULL, end TEXT NOT NULL,
                kwh REAL NOT NULL, cost REAL,
                PRIMARY KEY (fuel, property_id, start, end)
            );
            CREATE INDEX IF NOT EXISTS intervals_start ON intervals(fuel, start);
            CREATE INDEX IF NOT EXISTS intervals_end ON intervals(fuel, end);
            PRAGMA user_version=1;
            CREATE TABLE IF NOT EXISTS progress (
                fuel TEXT PRIMARY KEY, cursor TEXT, complete INTEGER DEFAULT 0
            );
        """)
        return db

    def _status(self, fuel):
        with self._connect() as db:
            progress = db.execute(
                "SELECT * FROM progress WHERE fuel=?", (fuel,)
            ).fetchone()
            through = db.execute(
                "SELECT MAX(end) FROM intervals WHERE fuel=?", (fuel,)
            ).fetchone()[0]
            return {**(dict(progress) if progress else {}), "readings_through": through}

    async def async_status(self, fuel):
        return await self.hass.async_add_executor_job(self._status, fuel)

    def _upsert(self, fuel, readings, cursor):
        with self._connect() as db:
            db.executemany(
                """INSERT INTO intervals VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(fuel, property_id, start, end)
                DO UPDATE SET kwh=excluded.kwh, cost=excluded.cost""",
                [
                    (
                        fuel,
                        r.property_id,
                        r.start.isoformat(),
                        r.end.isoformat(),
                        r.kwh,
                        r.cost,
                    )
                    for r in readings
                ],
            )
            if cursor is not None:
                db.execute(
                    """INSERT INTO progress(fuel, cursor) VALUES (?, ?)
                    ON CONFLICT(fuel) DO UPDATE SET cursor=MAX(progress.cursor, excluded.cursor)""",
                    (fuel, cursor.isoformat()),
                )

    async def async_upsert(self, fuel, readings, cursor):
        await self.hass.async_add_executor_job(self._upsert, fuel, readings, cursor)

    def _complete(self, fuel, cursor):
        with self._connect() as db:
            db.execute(
                """INSERT INTO progress VALUES (?, ?, 1)
                ON CONFLICT(fuel) DO UPDATE SET cursor=MAX(progress.cursor, excluded.cursor), complete=1""",
                (fuel, cursor.isoformat()),
            )

    async def async_complete(self, fuel, cursor):
        await self.hass.async_add_executor_job(self._complete, fuel, cursor)

    def _query(self, start, end):
        with self._connect() as db:
            rows = [
                dict(r)
                for r in db.execute(
                    """SELECT property_id, start, end, kwh, cost
                FROM intervals WHERE fuel='electricity' AND start>=? AND start<?
                ORDER BY start, property_id""",
                    (start.isoformat(), end.isoformat()),
                )
            ]
        for row in rows:
            row["local_start"] = dt_util.as_local(
                dt_util.parse_datetime(row["start"])
            ).isoformat()
            row["local_end"] = dt_util.as_local(
                dt_util.parse_datetime(row["end"])
            ).isoformat()
            row["cost_status"] = "pending" if row["cost"] is None else "available"
            row["effective_p_per_kwh"] = (
                100 * row["cost"] / row["kwh"]
                if row["cost"] is not None and row["kwh"] > 0
                else None
            )
        return rows

    async def async_query_day(self, day, expected_properties=None):
        start = dt_util.as_utc(dt_util.start_of_local_day(day))
        end = dt_util.as_utc(dt_util.start_of_local_day(day + timedelta(days=1)))
        rows = await self.hass.async_add_executor_job(self._query, start, end)
        status = await self.async_status("electricity")
        # Explicit gaps: an empty response must never masquerade as zero usage.
        expected = int((end - start).total_seconds() / 1800)
        properties = sorted(
            set(expected_properties or ()) | {r["property_id"] for r in rows}
        )
        gaps = {}
        for prop in properties:
            starts = {r["start"] for r in rows if r["property_id"] == prop}
            gaps[prop] = [
                (start + timedelta(minutes=30 * i)).isoformat()
                for i in range(expected)
                if (start + timedelta(minutes=30 * i)).isoformat() not in starts
            ]
        usage_complete = bool(rows) and all(not missing for missing in gaps.values())
        cost_complete = usage_complete and all(r["cost"] is not None for r in rows)
        return {
            "usage_complete": usage_complete,
            "cost_complete": cost_complete,
            "date": day.isoformat(),
            "timezone": str(dt_util.DEFAULT_TIME_ZONE),
            "currency": "GBP",
            "intervals": rows,
            "expected_intervals_per_property": expected,
            "missing_intervals": gaps,
            "has_readings": bool(rows),
            "readings_through": status["readings_through"],
            "backfill_complete": bool(status.get("complete")),
            "kwh": sum(r["kwh"] for r in rows) if rows else None,
            "known_cost": sum(r["cost"] for r in rows if r["cost"] is not None)
            if rows
            else None,
            "cost": sum(r["cost"] for r in rows)
            if rows and all(r["cost"] is not None for r in rows)
            else None,
            "pending_cost_count": sum(r["cost"] is None for r in rows),
        }


@callback
def async_register_interval_query(hass):
    """Register an authenticated, local-only, bounded one-day query."""

    @websocket_api.websocket_command(
        {
            vol.Required("type"): f"{DOMAIN}/electricity_intervals",
            vol.Required("config_entry_id"): str,
            vol.Required("date"): str,
            vol.Optional("refresh", default=False): bool,
        }
    )
    @websocket_api.async_response
    async def query(hass, connection, msg):
        data = hass.data.get(DOMAIN, {}).get(msg["config_entry_id"])
        if data is None:
            connection.send_error(msg["id"], "not_found", "Account is not loaded")
            return
        # A query must not silently opt an account into new storage behavior.
        # Old files may exist after switching back; leave them untouched.
        if data.consumption.intervals is None:
            connection.send_error(
                msg["id"],
                "storage_disabled",
                "Enable Half-hour only or Both in integration options",
            )
            return
        try:
            day = date.fromisoformat(msg["date"])
            if day == date.max or day.year < 1900 or day.isoformat() != msg["date"]:
                raise ValueError
        except ValueError:
            connection.send_error(msg["id"], "invalid_date", "Use YYYY-MM-DD")
            return
        if msg["refresh"] and not connection.user.is_admin:
            connection.send_error(
                msg["id"], "unauthorized", "Administrator required for refresh"
            )
            return
        try:
            if msg["refresh"]:
                await data.consumption.async_reconcile_day(day)
            result = await data.consumption.intervals.async_query_day(
                day, data.tariffs.property_ids
            )
        except (OSError, sqlite3.Error, UpdateFailed):
            connection.send_error(
                msg["id"], "store_unavailable", "Interval store unavailable"
            )
            return
        connection.send_result(msg["id"], result)

    websocket_api.async_register_command(hass, query)

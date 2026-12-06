"""Persistent, edge-triggered alarm states for the WX-system gateway.

Uses a separate SQLite database. Does not change WeeWX or its archive.
Email is disabled unless explicitly configured. Delivery is at-least-once on
ambiguous SMTP/crash outcomes, not guaranteed exactly-once.
"""
from __future__ import annotations

import json
import logging
import math
import os
import smtplib
import sqlite3
import time
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path


@dataclass(frozen=True)
class Rule:
    key: str
    field: str
    direction: str  # 'low', 'high', 'invalid', 'missing'
    trigger: float
    clear: float
    units: str


DEFAULT_RULES = (
    Rule('station_battery_low', 'station_battery_voltage', 'low', 11.8, 12.2, 'V'),
    Rule('midpoint_battery_low', 'relay_battery_voltage', 'low', 3.0, 3.2, 'V'),
    Rule('cabinet_high', 'cabinet_temperature', 'high', 45.0, 40.0, 'C'),
    Rule('cabinet_low', 'cabinet_temperature', 'low', -10.0, -5.0, 'C'),
    # A reported ~0.207 V is an ADC/sensor wiring issue, not proof of battery depletion.
    Rule('midpoint_battery_invalid', 'relay_battery_voltage', 'invalid', 2.0, 3.7, 'V'),
)


class PersistentAlarmManager:
    def __init__(self, db_path: str, logger: logging.Logger,
                 *, trigger_count: int = 3, clear_count: int = 3,
                 email_enabled: bool = False, recovery_email: bool = False,
                 smtp_host: str = '', smtp_port: int = 587,
                 smtp_username: str = '', smtp_password: str = '',
                 smtp_tls: bool = True, from_addr: str = '',
                 to_addrs: list[str] | None = None,
                 retry_seconds: int = 300, missing_seconds: float = 1800,
                 rules: tuple[Rule, ...] = DEFAULT_RULES,
                 send_func=None, now_func=None):
        self.log = logger
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('PRAGMA busy_timeout=5000')
        self.conn.execute('PRAGMA journal_mode=WAL')
        self.conn.executescript('''
          CREATE TABLE IF NOT EXISTS alarm_state (
            name TEXT PRIMARY KEY, phase TEXT NOT NULL DEFAULT 'NORMAL',
            bad_count INTEGER NOT NULL DEFAULT 0,
            good_count INTEGER NOT NULL DEFAULT 0,
            active_cycles INTEGER NOT NULL DEFAULT 0,
            first_bad REAL, activated REAL, last_value REAL,
            last_update REAL, event_id INTEGER NOT NULL DEFAULT 0
          );
          CREATE TABLE IF NOT EXISTS alarm_notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL, event_id INTEGER NOT NULL,
            kind TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL,
            queued_at REAL NOT NULL, delivered_at REAL,
            tries INTEGER NOT NULL DEFAULT 0, next_try REAL NOT NULL,
            last_error TEXT,
            UNIQUE(name, event_id, kind)
          );
          CREATE TABLE IF NOT EXISTS alarm_meta (
            key TEXT PRIMARY KEY, value TEXT NOT NULL
          );
        ''')
        self.conn.commit()
        self.trigger_count = max(1, int(trigger_count))
        self.clear_count = max(1, int(clear_count))
        self.email_enabled = email_enabled
        self.recovery_email = recovery_email
        self.smtp_host = smtp_host
        self.smtp_port = smtp_port
        self.smtp_username = smtp_username
        self.smtp_password = smtp_password
        self.smtp_tls = smtp_tls
        self.from_addr = from_addr
        self.to_addrs = to_addrs or []
        self.retry_seconds = max(10, int(retry_seconds))
        self.missing_seconds = float(missing_seconds)
        self.rules = rules
        self.now = now_func or time.time
        self.send_func = send_func or self._smtp_send
        if self.email_enabled and not (self.smtp_host and self.from_addr and self.to_addrs):
            raise ValueError('email enabled but SMTP host/from/to are not configured')
        self.rule_map = {r.key: r for r in rules}
        self.rule_map['communications_lost'] = Rule('communications_lost', '', 'missing',
                                                   self.missing_seconds, 0.0, 's')
        with self.conn:
            for name in self.rule_map:
                self.conn.execute('INSERT OR IGNORE INTO alarm_state(name) VALUES (?)', (name,))
            if self._meta('created_at') is None:
                self._set_meta('created_at', str(self.now()))

    def _meta(self, key):
        row = self.conn.execute('SELECT value FROM alarm_meta WHERE key=?', (key,)).fetchone()
        return row['value'] if row else None

    def _set_meta(self, key, value):
        self.conn.execute('INSERT INTO alarm_meta(key,value) VALUES(?,?) '
                          'ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, str(value)))

    def _queue(self, name, event_id, kind, value, now, duration, cycles):
        unit = self.rule_map[name].units
        shown = 'no recent weather packet' if value is None else f'{value:.3f} {unit}'
        subject = f'WX Station {"ALARM" if kind == "START" else "RECOVERY"}: {name}'
        body = (f'West Howe Sound Weather Station\n'
                f'Event: {kind}\nCondition: {name}\nReading: {shown}\n'
                f'Event ID: {event_id}\nTime (UTC): {time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now))}\n'
                f'Active duration (seconds): {int(duration)}\nActive observations: {cycles}\n'
                'This notification is generated by the gateway; check the latest data.\n')
        self.conn.execute('''INSERT OR IGNORE INTO alarm_notifications
            (name,event_id,kind,subject,body,queued_at,next_try)
            VALUES(?,?,?,?,?,?,?)''', (name, event_id, kind, subject, body, now, now))

    def _step(self, name, status: str, value: float | None, now: float):
        """status is BAD, GOOD, or UNKNOWN. UNKNOWN never clears an alarm."""
        old = self.conn.execute('SELECT * FROM alarm_state WHERE name=?', (name,)).fetchone()
        phase = old['phase']
        bad, good, cycles = old['bad_count'], old['good_count'], old['active_cycles']
        first_bad, activated, event_id = old['first_bad'], old['activated'], old['event_id']
        if status == 'BAD':
            bad += 1
            good = 0
            if phase == 'NORMAL':
                phase, first_bad, bad = 'PENDING', now, 1
            if phase == 'PENDING' and bad >= self.trigger_count:
                phase, activated, event_id, cycles = 'ACTIVE', now, event_id + 1, 0
                self._queue(name, event_id, 'START', value, now, 0, 0)
                self.log.warning('ALARM ACTIVATED: %s reading=%s', name, value)
            if phase == 'ACTIVE':
                cycles += 1
        elif status == 'GOOD':
            bad = 0
            if phase == 'PENDING':
                phase, first_bad, good = 'NORMAL', None, 0
            elif phase == 'ACTIVE':
                good += 1
                if good >= self.clear_count:
                    if self.recovery_email:
                        self._queue(name, event_id, 'CLEAR', value, now,
                                    max(0, now - (activated or now)), cycles)
                    self.log.info('ALARM RECOVERED: %s duration=%.0fs cycles=%s',
                                  name, max(0, now - (activated or now)), cycles)
                    phase, good, cycles, first_bad, activated = 'NORMAL', 0, 0, None, None
            else:
                good = 0
        else:  # UNKNOWN: do not treat missing/deadband data as a good reading.
            if phase == 'PENDING':
                phase, bad, good, first_bad = 'NORMAL', 0, 0, None
            elif phase == 'ACTIVE':
                good = 0  # Recovery requires consecutive good packets.
        self.conn.execute('''UPDATE alarm_state SET phase=?,bad_count=?,good_count=?,
            active_cycles=?,first_bad=?,activated=?,last_value=?,last_update=?,event_id=?
            WHERE name=?''', (phase, bad, good, cycles, first_bad, activated,
                             value, now, event_id, name))

    def _status(self, rule: Rule, packet):
        value = getattr(packet, rule.field, None)
        if value is None or not math.isfinite(float(value)):
            return 'UNKNOWN', None
        value = float(value)
        if rule.direction == 'invalid':
            return ('BAD' if value < rule.trigger or value > rule.clear else 'GOOD'), value
        # Don't classify physically impossible midpoint measurements as low battery.
        if rule.field == 'relay_battery_voltage' and not 2.0 <= value <= 3.7:
            return 'UNKNOWN', value
        phase = self.conn.execute('SELECT phase FROM alarm_state WHERE name=?',
                                  (rule.key,)).fetchone()['phase']
        if rule.direction == 'low':
            if value < rule.trigger: return 'BAD', value
            if value > rule.clear: return 'GOOD', value
        else:
            if value > rule.trigger: return 'BAD', value
            if value < rule.clear: return 'GOOD', value
        # In hysteresis band, leave current state unchanged; don't count toward recovery.
        return 'UNKNOWN', value

    def on_packet(self, packet, *, received_at: float | None = None):
        now = self.now() if received_at is None else received_at
        with self.conn:
            self._set_meta('last_valid_received', now)
            for rule in self.rules:
                status, value = self._status(rule, packet)
                self._step(rule.key, status, value, now)
            self._step('communications_lost', 'GOOD', 0.0, now)
        self.process_notifications()

    def tick(self):
        now = self.now()
        with self.conn:
            last = self._meta('last_valid_received')
            start = float(last) if last is not None else float(self._meta('created_at'))
            elapsed = max(0.0, now - start)
            state = self.conn.execute('SELECT phase FROM alarm_state WHERE name=?',
                                      ('communications_lost',)).fetchone()['phase']
            # Communication loss is clock-duration based, not dependent on incoming packets.
            if elapsed >= self.missing_seconds and state not in ('ACTIVE',):
                # Immediate activation after timeout, without requiring 3 missing samples.
                old_trigger = self.trigger_count
                try:
                    self.trigger_count = 1
                    self._step('communications_lost', 'BAD', elapsed, now)
                finally:
                    self.trigger_count = old_trigger
            elif elapsed >= self.missing_seconds and state == 'ACTIVE':
                # Maintain alarm status without repeatedly counting each polling cycle.
                pass
        self.process_notifications()

    def process_notifications(self):
        if not self.email_enabled:
            return
        now = self.now()
        rows = self.conn.execute('''SELECT * FROM alarm_notifications
            WHERE delivered_at IS NULL AND next_try<=? ORDER BY id LIMIT 10''', (now,)).fetchall()
        for row in rows:
            try:
                self.send_func(row['subject'], row['body'])
            except Exception as exc:
                self.log.error('Email failed for %s (%s): %s', row['name'], row['kind'], exc)
                with self.conn:
                    self.conn.execute('''UPDATE alarm_notifications
                        SET tries=tries+1, next_try=?, last_error=? WHERE id=?''',
                        (now + self.retry_seconds, str(exc)[:1000], row['id']))
            else:
                with self.conn:
                    self.conn.execute('''UPDATE alarm_notifications SET delivered_at=?,
                        tries=tries+1, last_error=NULL WHERE id=?''', (self.now(), row['id']))
                self.log.warning('Email accepted by SMTP: %s (%s)', row['name'], row['kind'])


    def _smtp_send(self, subject, body):
        message = EmailMessage()
        message['Subject'] = subject
        message['From'] = self.from_addr
        message['To'] = ', '.join(self.to_addrs)
        message.set_content(body)

        if self.smtp_port == 465:
            # Implicit SSL/TLS, used by HostPapa
            import ssl
            context = ssl.create_default_context()

            with smtplib.SMTP_SSL(
                self.smtp_host,
                self.smtp_port,
                timeout=20,
                context=context
            ) as smtp:
                if self.smtp_username:
                    smtp.login(
                        self.smtp_username,
                        self.smtp_password
                    )
                smtp.send_message(message)

        elif self.smtp_tls:
            # STARTTLS, typically port 587
            with smtplib.SMTP(
                self.smtp_host,
                self.smtp_port,
                timeout=20
            ) as smtp:
                smtp.starttls(
                    context=ssl.create_default_context()
                )
                if self.smtp_username:
                    smtp.login(
                        self.smtp_username,
                        self.smtp_password
                    )
                smtp.send_message(message)

        else:
            # Unencrypted SMTP, retained for compatibility
            with smtplib.SMTP(
                self.smtp_host,
                self.smtp_port,
                timeout=20
            ) as smtp:
                if self.smtp_username:
                    smtp.login(
                        self.smtp_username,
                        self.smtp_password
                    )
                smtp.send_message(message)

    def close(self):
        self.conn.close()

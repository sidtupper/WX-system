#!/usr/bin/env python3
"""
gateway.py

Read weather packets from esp32_gateway over serial, verify CRC16-MODBUS,
parse fields, detect anomalies, optionally send email alarms, and write the
latest good packet to a JSON file for downstream consumers such as a weeWX driver.

Expected packet format:

@epoch,wind_speed,wind_direction,wind_gust,temperature,humidity,barometric_pressure,
rainfall,sea_temperature,cabinet_temperature,station_battery_voltage,uv,al,
relay_battery_voltage*CRC\r\n

Where CRC is 4 hex digits of CRC16-MODBUS computed over the payload only
(the text between '@' and '*').

Example:
@1713800000,1.2,180,2.1,11.4,84,1013.2,0.0,8.7,15.2,12.6,123,456,12.1*ABCD
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from wx_alarms import PersistentAlarmManager, Rule

try:
    import serial  # pyserial
    from serial import SerialException
except ImportError:
    print("Missing dependency: pyserial. Install with: pip install pyserial", file=sys.stderr)
    raise


# -----------------------------
# Packet model
# -----------------------------

FIELD_NAMES = [
    "epoch",
    "wind_speed",
    "wind_direction",
    "wind_gust",
    "temperature",
    "humidity",
    "barometric_pressure",
    "rainfall",
    "sea_temperature",
    "cabinet_temperature",
    "station_battery_voltage",
    "uv",
    "al",
    "relay_battery_voltage",
]


@dataclass
class WeatherPacket:
    epoch: int
    wind_speed: float
    wind_direction: float
    wind_gust: float
    temperature: float
    humidity: float
    barometric_pressure: float
    rainfall: float
    sea_temperature: float
    cabinet_temperature: float
    station_battery_voltage: float
    uv: float
    al: float
    relay_battery_voltage: float

    @classmethod
    def from_payload(cls, payload: str) -> "WeatherPacket":
        parts = payload.split(",")
        if len(parts) != len(FIELD_NAMES):
            raise ValueError(
                f"Expected {len(FIELD_NAMES)} fields, got {len(parts)}. Payload={payload!r}"
            )

        try:
            values: dict[str, Any] = {
                "epoch": int(parts[0]),
                "wind_speed": float(parts[1]),
                "wind_direction": float(parts[2]),
                "wind_gust": float(parts[3]),
                "temperature": float(parts[4]),
                "humidity": float(parts[5]),
                "barometric_pressure": float(parts[6]),
                "rainfall": float(parts[7]),
                "sea_temperature": float(parts[8]),
                "cabinet_temperature": float(parts[9]),
                "station_battery_voltage": float(parts[10]),
                "uv": float(parts[11]),
                "al": float(parts[12]),
                "relay_battery_voltage": float(parts[13]),
            }
        except ValueError as exc:
            raise ValueError(f"Failed numeric conversion: {exc}") from exc

        return cls(**values)


# -----------------------------
# CRC16-MODBUS
# -----------------------------

def crc16_modbus(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc & 0xFFFF


# -----------------------------
# Packet parsing
# -----------------------------

def parse_packet_line(line: str) -> tuple[str, WeatherPacket]:
    """
    Parse one line of text in the form @payload*ABCD
    Returns (payload, WeatherPacket) if valid.
    """
    text = line.strip()
    if not text:
        raise ValueError("Empty line")

    if not text.startswith("@"):
        raise ValueError(f"Missing '@': {text!r}")

    star = text.rfind("*")
    if star == -1:
        raise ValueError(f"Missing '*': {text!r}")

    payload = text[1:star]
    crc_text = text[star + 1 :]

    if len(crc_text) != 4:
        raise ValueError(f"CRC field must be 4 hex chars, got {crc_text!r}")

    try:
        rx_crc = int(crc_text, 16)
    except ValueError as exc:
        raise ValueError(f"CRC is not valid hex: {crc_text!r}") from exc

    calc_crc = crc16_modbus(payload.encode("ascii", errors="strict"))
    if rx_crc != calc_crc:
        raise ValueError(f"CRC mismatch: rx=0x{rx_crc:04X} calc=0x{calc_crc:04X}")

    packet = WeatherPacket.from_payload(payload)
    return payload, packet


# -----------------------------
# Atomic JSON write
# -----------------------------

def atomic_write_json(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# -----------------------------
# Logging
# -----------------------------

def configure_logging(log_level: str, log_file: str | None) -> logging.Logger:
    logger = logging.getLogger("gateway")
    logger.setLevel(getattr(logging, log_level.upper()))
    logger.handlers.clear()

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s",
        "%Y-%m-%d %H:%M:%S",
    )

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(formatter)
    logger.addHandler(sh)

    if log_file:
        fh = logging.FileHandler(log_file)
        fh.setFormatter(formatter)
        logger.addHandler(fh)

    return logger


# -----------------------------
# Main loop
# -----------------------------

def build_serial(port: str, baud: int, timeout: float) -> serial.Serial:
    return serial.Serial(
        port=port,
        baudrate=baud,
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        timeout=timeout,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Read, validate, and bridge weather packets from esp32_gateway.")
    parser.add_argument("--port", default="/dev/serial0", help="Serial device path")
    parser.add_argument("--baud", type=int, default=9600, help="Serial baud rate")
    parser.add_argument("--timeout", type=float, default=2.0, help="Serial read timeout in seconds")
    parser.add_argument("--latest-json", default="/var/tmp/gateway_latest.json", help="Path to latest good packet JSON")
    parser.add_argument("--log-file", default=None, help="Optional log file path")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    parser.add_argument("--email-enable", action="store_true", help="Enable email alarms")
    parser.add_argument("--smtp-host", default="")
    parser.add_argument("--smtp-port", type=int, default=587)
    parser.add_argument("--smtp-username", default="")
    parser.add_argument("--smtp-password", default=None, help="Deprecated: prefer WX_SMTP_PASSWORD environment variable")
    parser.add_argument("--smtp-no-tls", action="store_true")
    parser.add_argument("--from-addr", default="")
    parser.add_argument("--to-addr", action="append", default=[], help="Alarm recipient; may be given multiple times")
    parser.add_argument("--alarm-reminder-seconds", type=int, default=6 * 3600, help="Deprecated; no reminder emails are sent")
    parser.add_argument("--low-station-battery", type=float, default=11.8)
    parser.add_argument("--low-relay-battery", type=float, default=3.0)
    parser.add_argument("--recover-station-battery", type=float, default=12.2)
    parser.add_argument("--recover-relay-battery", type=float, default=3.2)
    parser.add_argument("--high-cabinet-temperature", type=float, default=45.0)
    parser.add_argument("--recover-high-cabinet", type=float, default=40.0)
    parser.add_argument("--low-cabinet-temperature", type=float, default=-10.0)
    parser.add_argument("--recover-low-cabinet", type=float, default=-5.0)
    parser.add_argument("--alarm-db", default="/home/pi/wx-alarm-data/alarms.sqlite3")
    parser.add_argument("--alarm-trigger-count", type=int, default=3)
    parser.add_argument("--alarm-clear-count", type=int, default=3)
    parser.add_argument("--alarm-email-recovery", action="store_true")
    parser.add_argument("--alarm-retry-seconds", type=int, default=300)
    parser.add_argument("--missing-packet-seconds", type=float, default=1800.0)
    args = parser.parse_args()

    logger = configure_logging(args.log_level, args.log_file)
    rules = (
        Rule("station_battery_low", "station_battery_voltage", "low",
             args.low_station_battery, args.recover_station_battery, "V"),
        Rule("midpoint_battery_low", "relay_battery_voltage", "low",
             args.low_relay_battery, args.recover_relay_battery, "V"),
        Rule("cabinet_high", "cabinet_temperature", "high",
             args.high_cabinet_temperature, args.recover_high_cabinet, "C"),
        Rule("cabinet_low", "cabinet_temperature", "low",
             args.low_cabinet_temperature, args.recover_low_cabinet, "C"),
        Rule("midpoint_battery_invalid", "relay_battery_voltage", "invalid",
             2.0, 3.7, "V"),
    )
    if not (args.low_station_battery < args.recover_station_battery
            and args.low_relay_battery < args.recover_relay_battery
            and args.recover_high_cabinet < args.high_cabinet_temperature
            and args.low_cabinet_temperature < args.recover_low_cabinet):
        parser.error("Alarm recovery thresholds must provide hysteresis")
    alarms = PersistentAlarmManager(
        args.alarm_db, logger, rules=rules,
        trigger_count=args.alarm_trigger_count,
        clear_count=args.alarm_clear_count,
        email_enabled=args.email_enable,
        recovery_email=args.alarm_email_recovery,
        smtp_host=args.smtp_host or os.environ.get("WX_SMTP_HOST", ""),
        smtp_port=args.smtp_port,
        smtp_username=args.smtp_username or os.environ.get("WX_SMTP_USERNAME", ""),
        smtp_password=args.smtp_password if args.smtp_password is not None
                      else os.environ.get("WX_SMTP_PASSWORD", ""),
        smtp_tls=not args.smtp_no_tls,
        from_addr=args.from_addr or os.environ.get("WX_SMTP_FROM", ""),
        to_addrs=args.to_addr or [v.strip() for v in
                  os.environ.get("WX_SMTP_TO", "").split(",") if v.strip()],
        retry_seconds=args.alarm_retry_seconds,
        missing_seconds=args.missing_packet_seconds,
    )

    latest_json = Path(args.latest_json)

    logger.info("Opening serial port %s at %d baud", args.port, args.baud)

    try:
        ser = build_serial(args.port, args.baud, args.timeout)
    except SerialException:
        logger.exception("Failed to open serial port")
        return 2

    bad_count = 0
    good_count = 0

    try:
        while True:
            try:
                raw = ser.readline()
            except SerialException:
                logger.exception("Serial read failure")
                alarms.tick()
                time.sleep(2)
                continue

            if not raw:
                alarms.tick()
                continue

            try:
                line = raw.decode("ascii", errors="strict")
            except UnicodeDecodeError:
                bad_count += 1
                logger.warning("Discarding non-ASCII line: %r", raw)
                alarms.tick()
                continue

            try:
                payload, packet = parse_packet_line(line)
            except ValueError as exc:
                bad_count += 1
                logger.warning("Discarding bad packet: %s ; raw=%r", exc, line.rstrip("\r\n"))
                alarms.tick()
                continue

            good_count += 1
            packet_dict = asdict(packet)
            packet_dict["received_at"] = time.time()
            packet_dict["raw_payload"] = payload
            packet_dict["raw_line"] = line.rstrip("\r\n")
            packet_dict["good_packets"] = good_count
            packet_dict["bad_packets"] = bad_count

            atomic_write_json(latest_json, packet_dict)
            alarms.on_packet(packet, received_at=packet_dict["received_at"])

            logger.info(
                "OK epoch=%d wind=%.2f gust=%.2f temp=%.2fC hum=%.1f%% press=%.2f "
                "rain=%.2f station_batt=%.2fV uv=%.2f al=%.2f relay_batt=%.2fV alarms=%d",
                packet.epoch,
                packet.wind_speed,
                packet.wind_gust,
                packet.temperature,
                packet.humidity,
                packet.barometric_pressure,
                packet.rainfall,
                packet.station_battery_voltage,
                packet.uv,
                packet.al,
                packet.relay_battery_voltage,
                len(alarms.conn.execute("SELECT name FROM alarm_state WHERE phase='ACTIVE'").fetchall()),
            )
    except KeyboardInterrupt:
        logger.info("Stopping on keyboard interrupt")
        return 0
    finally:
        ser.close()
        alarms.close()


if __name__ == "__main__":
    raise SystemExit(main())

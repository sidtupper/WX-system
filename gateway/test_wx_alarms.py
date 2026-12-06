import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from wx_alarms import PersistentAlarmManager


class AlarmTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / 'alarms.db')
        self.clock = [10000.0]
        self.sent = []
        self.make()

    def make(self, **overrides):
        cfg = dict(email_enabled=True, smtp_host='test', from_addr='wx@test',
                   to_addrs=['receiver@test'], now_func=lambda: self.clock[0],
                   send_func=lambda subject, body: self.sent.append(subject),
                   missing_seconds=90, trigger_count=3, clear_count=3,
                   recovery_email=True)
        cfg.update(overrides)
        self.m = PersistentAlarmManager(self.db, logging.getLogger('test'), **cfg)

    def packet(self, **kw):
        values = dict(station_battery_voltage=12.7, relay_battery_voltage=3.3,
                      cabinet_temperature=20.0)
        values.update(kw)
        self.clock[0] += 30
        self.m.on_packet(SimpleNamespace(**values))

    def phase(self, name):
        return self.m.conn.execute('SELECT phase FROM alarm_state WHERE name=?',
                                   (name,)).fetchone()[0]

    def test_once_restart_hysteresis_recovery(self):
        for _ in range(3): self.packet(station_battery_voltage=11.7)
        self.assertEqual(self.phase('station_battery_low'), 'ACTIVE')
        self.assertEqual(len(self.sent), 1)
        self.m.close()
        self.make()
        for _ in range(5): self.packet(station_battery_voltage=12.0)
        self.assertEqual(self.phase('station_battery_low'), 'ACTIVE')
        self.assertEqual(len(self.sent), 1)
        for _ in range(3): self.packet(station_battery_voltage=12.3)
        self.assertEqual(self.phase('station_battery_low'), 'NORMAL')
        self.assertEqual(len(self.sent), 2)
        for _ in range(3): self.packet(station_battery_voltage=11.7)
        self.assertEqual(len(self.sent), 3)

    def test_bad_midpoint_sensor_not_low_battery(self):
        for _ in range(3): self.packet(relay_battery_voltage=0.207)
        self.assertEqual(self.phase('midpoint_battery_invalid'), 'ACTIVE')
        self.assertEqual(self.phase('midpoint_battery_low'), 'NORMAL')
        self.assertEqual(len(self.sent), 1)

    def test_missing_packets_and_recovery(self):
        self.packet()
        self.clock[0] += 91
        self.m.tick()
        self.assertEqual(self.phase('communications_lost'), 'ACTIVE')
        self.assertEqual(len(self.sent), 1)
        for _ in range(3): self.packet()
        self.assertEqual(self.phase('communications_lost'), 'NORMAL')
        self.assertEqual(len(self.sent), 2)

    def test_no_spurious_email_before_three_samples(self):
        self.packet(cabinet_temperature=46)
        self.packet(cabinet_temperature=46)
        self.assertEqual(len(self.sent), 0)
        self.packet(cabinet_temperature=39)
        self.assertEqual(self.phase('cabinet_high'), 'NORMAL')
        self.assertEqual(len(self.sent), 0)

    def test_email_retry_persists(self):
        def fail(*a): raise RuntimeError('temporary outage')
        self.m.send_func = fail
        for _ in range(3): self.packet(cabinet_temperature=46)
        self.assertEqual(len(self.sent), 0)
        self.m.close()
        self.make(missing_seconds=900)
        self.clock[0] += 400
        self.m.tick()
        self.assertEqual(len(self.sent), 1)
        self.m.tick()
        self.assertEqual(len(self.sent), 1)

    def tearDown(self):
        self.m.close()
        self.tmp.cleanup()

if __name__ == '__main__':
    unittest.main()

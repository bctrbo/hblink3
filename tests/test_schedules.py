#!/usr/bin/env python
#
# Scheduled talkgroups (schedules.py, bridge.apply_schedules): a part-time member held on
# for a window; a keyup inside the window cannot shorten it; afterwards it is ordinary
# part time. Driven through the frame-replay harness against the real routing core.
#
# Run from the repo root:   python -m unittest discover -s tests

import copy
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

from dmr_utils3.utils import bytes_3, bytes_4
import harness
import bridge
import schedules

VAN = ZoneInfo('America/Vancouver')


def member(system, tgid, ts=1, active=True, to_type='NONE', timeout=2):
    return {'SYSTEM': system, 'TS': ts, 'TGID': tgid, 'ACTIVE': active,
            'TIMEOUT': timeout, 'TO_TYPE': to_type, 'ON': [tgid] if to_type == 'ON' else [],
            'OFF': [], 'RESET': []}


def sched(**kw):
    s = {'SYSTEM': 'REPEATER-1', 'TS': 1, 'TGID': 3200, 'NAME': 'Test net', 'TZ': 'America/Vancouver',
         'FREQ': 'weekly', 'DAYS': [4], 'MONTH_DAY': None, 'NTH': None, 'DATE': None,
         'START': '20:00', 'MINUTES': 60, 'LEAD': 0, 'LAG': 0, 'SKIP': []}
    s.update(kw)
    return s


def at(*a):
    return datetime(*a, tzinfo=VAN).timestamp()


SPEC = {'NET': [member('SERVER-1', 3200),
                member('REPEATER-1', 3200, active=False, to_type='ON', timeout=15)]}


class TestWindows(unittest.TestCase):
    def test_weekly_with_lead_lag_and_a_skipped_date(self):
        s = sched(LEAD=10, LAG=5, SKIP=['2026-12-11'])
        self.assertIsNone(schedules.window_end(s, at(2026, 12, 4, 19, 49)))
        self.assertEqual(schedules.window_end(s, at(2026, 12, 4, 19, 50)), at(2026, 12, 4, 21, 5))
        self.assertEqual(schedules.window_end(s, at(2026, 12, 4, 21, 4)), at(2026, 12, 4, 21, 5))
        self.assertIsNone(schedules.window_end(s, at(2026, 12, 4, 21, 5)))
        self.assertIsNone(schedules.window_end(s, at(2026, 12, 11, 20, 30)))     # skipped

    def test_monthly_and_once_and_past_midnight(self):
        self.assertIsNotNone(schedules.window_end(sched(FREQ='monthly_day', MONTH_DAY=24, START='10:00'), at(2026, 12, 24, 10, 30)))
        self.assertIsNotNone(schedules.window_end(sched(FREQ='monthly_nth', NTH=-1, DAYS=[5], START='09:00'), at(2027, 1, 30, 9, 15)))
        self.assertIsNone(schedules.window_end(sched(FREQ='monthly_nth', NTH=-1, DAYS=[5], START='09:00'), at(2027, 1, 23, 9, 15)))
        self.assertIsNotNone(schedules.window_end(sched(FREQ='once', DATE='2026-12-05', DAYS=[]), at(2026, 12, 5, 20, 1)))
        late = sched(DAYS=[5], START='23:30', MINUTES=120)                          # Saturday night
        self.assertEqual(schedules.window_end(late, at(2026, 12, 6, 0, 45)), at(2026, 12, 6, 1, 30))
        early = sched(DAYS=[6], START='00:10', LEAD=30)                             # Sunday, opens Saturday 23:40
        self.assertIsNotNone(schedules.window_end(early, at(2026, 12, 5, 23, 45)))

    def test_check_says_what_is_wrong(self):
        self.assertEqual(schedules.check([sched()], {'REPEATER-1'}), [])
        errs = schedules.check([sched(SYSTEM='NOPE', TS=3, TZ='Mars/Base', DAYS=[], MINUTES=0, LEAD=999)], {'REPEATER-1'})
        joined = '; '.join(errs)
        for words in ('not enabled', 'TS must be 1 or 2', "unknown time zone 'Mars/Base'",
                      'needs DAYS', 'MINUTES must be', 'LEAD must be'):
            self.assertIn(words, joined)
        self.assertIn('missing', schedules.check([{'SYSTEM': 'REPEATER-1'}], {'REPEATER-1'})[0])


class TestRouting(unittest.TestCase):
    def setUp(self):
        self.w = harness.World(copy.deepcopy(SPEC))
        bridge.report_server = None
        self.w.clock.t = at(2026, 12, 4, 19, 59)          # a Friday, a minute before the window
        self.kw = dict(rf_src=bytes_3(312000), peer=bytes_4(312000), slot=1)
        self.n = 0

    def call(self, src, tgid=3200):
        self.n += 1
        kw = dict(self.kw, dst=bytes_3(tgid), stream_id=bytes_4(0x5000 + self.n))
        self.w.feed_group_header(src, **kw)
        for b in range(1, 4):
            self.w.clock.tick(0.06)
            self.w.feed_group_burst(src, b, **kw)
        self.w.clock.tick(0.06)
        self.w.feed_group_terminator(src, **kw)

    def rep(self):
        return next(m for m in bridge.BRIDGES['NET'] if m['SYSTEM'] == 'REPEATER-1')

    def heard(self):
        return [p for p in self.w.emitted_to('REPEATER-1') if p[8:11] == bytes_3(3200)]

    def test_the_window_opens_holds_and_closes(self):
        bridge.SCHEDULES = [sched()]
        bridge.rule_timer_loop()
        self.assertFalse(self.rep()['ACTIVE'])            # not yet
        self.w.clock.t = at(2026, 12, 4, 20, 0, 5)
        bridge.rule_timer_loop()
        self.assertTrue(self.rep()['ACTIVE'])
        self.assertEqual(self.rep()['TIMER'], at(2026, 12, 4, 21, 0))
        self.w.clock.tick(5)
        self.call('SERVER-1')                              # the net reaches the repeater
        self.assertTrue(self.heard())

        # A keyup at 20:10 sets TIMER to 20:25; the window still holds it to 21:00.
        self.w.clock.t = at(2026, 12, 4, 20, 10)
        self.call('REPEATER-1')
        self.assertLess(self.rep()['TIMER'], at(2026, 12, 4, 21, 0))
        self.w.clock.t = at(2026, 12, 4, 20, 40)
        bridge.rule_timer_loop()
        self.assertTrue(self.rep()['ACTIVE'])
        self.assertEqual(self.rep()['TIMER'], at(2026, 12, 4, 21, 0))

        # Nothing since 20:10: it drops at the end of the window.
        self.w.clock.t = at(2026, 12, 4, 21, 0, 5)
        bridge.rule_timer_loop()
        self.assertFalse(self.rep()['ACTIVE'])

    def test_a_keyup_near_the_end_keeps_it_on_past_the_end(self):
        bridge.SCHEDULES = [sched()]
        self.w.clock.t = at(2026, 12, 4, 20, 0, 5)
        bridge.rule_timer_loop()
        self.w.clock.t = at(2026, 12, 4, 20, 55)
        self.call('REPEATER-1')                            # TIMER 21:10
        self.w.clock.t = at(2026, 12, 4, 20, 58)
        bridge.rule_timer_loop()
        self.w.clock.t = at(2026, 12, 4, 21, 5)
        bridge.rule_timer_loop()
        self.assertTrue(self.rep()['ACTIVE'])              # 15 minutes after the last keyup
        self.w.clock.t = at(2026, 12, 4, 21, 10, 30)
        bridge.rule_timer_loop()
        self.assertFalse(self.rep()['ACTIVE'])

    def test_only_its_own_repeater_slot_and_talkgroup(self):
        bridge.SCHEDULES = [sched(TS=2), sched(TGID=9999), sched(SYSTEM='SERVER-1')]
        self.w.clock.t = at(2026, 12, 4, 20, 30)
        bridge.rule_timer_loop()
        self.assertFalse(self.rep()['ACTIVE'])

    def test_a_reload_inside_the_window_applies_at_once_and_bad_lists_are_refused(self):
        self.w.clock.t = at(2026, 12, 4, 20, 30)
        rules = copy.deepcopy(SPEC)
        path = self.rules_file(rules, [sched()])
        self.assertTrue(bridge.reload_rules(path))
        self.assertTrue(self.rep()['ACTIVE'])
        self.assertEqual(len(bridge.SCHEDULES), 1)
        bad = self.rules_file(copy.deepcopy(SPEC), [sched(TZ='Mars/Base')])
        self.assertFalse(bridge.reload_rules(bad))
        self.assertEqual(bridge.SCHEDULES[0]['TZ'], 'America/Vancouver')   # kept

    def rules_file(self, bridges, sch):
        f = tempfile.NamedTemporaryFile('w', suffix='.py', delete=False)
        f.write('BRIDGES = %r\nOBP_BRIDGES = {}\nUNIT = []\nSCHEDULES = %r\n' % (bridges, sch))
        f.close()
        self.addCleanup(os.unlink, f.name)
        return f.name


if __name__ == '__main__':
    unittest.main()

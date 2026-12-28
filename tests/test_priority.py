#!/usr/bin/env python
#
# Talkgroup priority (priority.py, routerHBP.contended): which network call gets a
# repeater's timeslot. Driven through the frame-replay harness against the real routing
# core. SERVER-1 is the repeater under test; calls reach it from OBP-1.
#
# Run from the repo root:   python -m unittest discover -s tests

import os
import sys
import tempfile
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

from dmr_utils3.utils import bytes_3, bytes_4, int_id
import harness
import bridge
import priority

EM, HI, MID, LOW, LOCAL = 8771, 3027, 3026, 9998, 3183
LEVELS = {(1, EM): 0, (1, HI): 20, (1, MID): 50, (1, LOW): 80}


def member(system, tgid):
    return {'SYSTEM': system, 'TS': 1, 'TGID': tgid, 'ACTIVE': True, 'TIMEOUT': 0,
            'TO_TYPE': 'NONE', 'ON': [], 'OFF': [], 'RESET': []}


class Base(unittest.TestCase):
    def world(self, **table):
        w = harness.World({'B{}'.format(t): [member('SERVER-1', t), member('OBP-1', t)]
                           for t in (EM, HI, MID, LOW)})
        if table.pop('ranked', True):
            bridge.PRIORITY = priority.Table(dict({'SYSTEMS': {'SERVER-1': LEVELS}}, **table))
        self.w, self.events = w, []
        w.CONFIG['REPORTS']['REPORT'] = True
        for r in bridge.systems.values():
            r._report = self
        return w

    # the report server
    def send_denied(self, e): self.events.append(e)
    def send_bridge_event(self, e): self.events.append(e.decode())

    def kw(self, tg, src=1, sid=None):
        return dict(rf_src=bytes_3(3027000 + src), dst=bytes_3(tg), peer=bytes_4(1), slot=1,
                    stream_id=bytes_4(sid or tg))

    def burst(self, tg, secs=0.06, src='OBP-1', **k):
        """Voice for `secs`; the TGIDs that reached the repeater."""
        self.w.drain()
        for i in range(max(1, round(secs / 0.06))):
            self.w.feed_group_burst(src, i % 6, **self.kw(tg, **k))
            self.w.clock.tick(0.06)
        return self.got()

    def got(self):
        out = [int_id(p[8:11]) for p in self.w.emitted_to('SERVER-1')]
        self.w.drain()
        return out

    def end(self, tg, src='OBP-1', **k):
        self.w.feed_group_terminator(src, **self.kw(tg, **k))
        self.w.drain()

    def over(self, tg, **k):
        got = self.burst(tg, 0.3, **k)
        self.end(tg, **k)
        return got

    def denied(self):
        self.w.clock.tick(3)
        bridge.trim_denied(self.w.clock())
        return [e for e in self.events if isinstance(e, dict)]


class TestWithoutPriority(Base):
    def test_first_come_first_served_and_the_hang_time_holds(self):
        self.world(ranked=False)
        self.assertTrue(self.burst(LOW))
        self.assertEqual(self.burst(EM), [])
        self.end(LOW)
        self.assertEqual(self.burst(EM), [])
        self.w.clock.tick(5)
        self.assertEqual(self.burst(EM), [EM])
        self.assertEqual([(e['dst'], e['why'], e['by'], e['joined']) for e in self.events if isinstance(e, dict)],
                         [(EM, 'busy', LOW, True)])

    def test_another_repeater_without_a_table_is_unchanged(self):
        self.world()
        bridge.PRIORITY = priority.Table({'SYSTEMS': {'SERVER-2': LEVELS}})
        self.over(LOW)
        self.assertEqual(self.burst(HI), [])


class TestSlot(Base):
    def test_a_more_important_call_skips_the_hang_time_but_waits_for_the_over(self):
        self.world()
        self.burst(MID, 0.6)
        self.assertEqual(self.burst(HI, 0.6), [])           # mid-transmission: waits
        self.end(MID)
        self.assertEqual(self.burst(HI), [HI])              # joined at once, no 5 s
        self.assertEqual(self.denied()[0]['joined'], True)

    def test_equal_and_lower_wait_out_the_hang_time(self):
        self.world(MUTE=0)
        self.over(MID)
        self.assertEqual(self.burst(LOW), [])
        self.w.clock.tick(5)
        self.assertEqual(self.burst(LOW), [LOW])
        bridge.PRIORITY = priority.Table({'SYSTEMS': {'SERVER-1': {}}})      # all DEFAULT
        self.end(LOW)
        self.assertEqual(self.burst(HI), [])

    def test_a_radio_keyed_locally_is_never_cut(self):
        w = self.world(INTERRUPT=True)
        self.burst(MID, 0.6, src='SERVER-1')
        self.assertEqual(self.burst(EM), [])
        self.end(MID, src='SERVER-1')
        self.assertEqual(self.burst(EM), [EM])

    def test_an_unranked_local_talkgroup_keeps_its_hang_time(self):
        self.world(INTERRUPT=True)
        self.over(LOCAL, src='SERVER-1')
        self.assertEqual(self.burst(EM), [])
        self.w.clock.tick(5)
        self.assertEqual(self.burst(EM), [EM])

    def test_data_takes_no_slot(self):
        w = self.world(INTERRUPT=True)
        self.burst(MID)
        w.feed('OBP-1', call_type='group', frame_type=2, dtype_vseq=6, **self.kw(EM))
        self.assertEqual(self.got(), [])
        self.assertEqual(self.burst(MID), [MID])
        self.assertEqual(self.denied(), [])


class TestMute(Base):
    def test_a_high_call_mutes_less_important_ones_for_three_minutes(self):
        self.world()
        self.over(HI)
        self.w.clock.tick(170)
        self.assertEqual(self.burst(MID), [])
        self.assertEqual(self.burst(EM), [EM])
        self.assertEqual(self.denied()[0]['why'], 'muted')

    def test_it_ends(self):
        self.world()
        self.over(HI)
        self.w.clock.tick(181)
        self.assertEqual(self.burst(MID), [MID])

    def test_normal_calls_mute_nothing(self):
        self.world()
        self.over(MID)
        self.w.clock.tick(6)
        self.assertEqual(self.burst(LOW), [LOW])

    def test_a_local_high_call_mutes_too(self):
        self.world()
        self.over(HI, src='SERVER-1')
        self.w.clock.tick(60)
        self.assertEqual(self.burst(MID), [])

    def test_keying_a_muted_talkgroup_lets_it_through(self):
        self.world()
        self.over(HI)
        self.w.clock.tick(10)
        self.over(MID, src='SERVER-1')
        self.w.clock.tick(0.5)
        self.assertEqual(self.burst(MID, sid=77), [MID])
        self.w.clock.tick(6)
        self.assertEqual(self.burst(LOW), [])               # only the one keyed
        self.over(HI, sid=78)                               # a new high call mutes it again
        self.w.clock.tick(10)
        self.assertEqual(self.burst(MID, sid=79), [])

    def test_but_not_through_an_emergency_mute(self):
        self.world()
        self.over(EM)
        self.w.clock.tick(10)
        self.over(MID, src='SERVER-1')
        self.assertEqual(self.burst(MID, sid=77), [])
        self.w.clock.tick(6)
        self.assertEqual(self.burst(HI), [])


class TestInterrupt(Base):
    def test_off_by_default(self):
        self.world()
        self.burst(MID)
        self.assertEqual(self.burst(EM, 0.6), [])

    def test_only_an_emergency_interrupts(self):
        self.world(INTERRUPT=True)
        self.burst(LOW)
        self.assertEqual(self.burst(HI, 0.6), [])
        self.assertEqual(self.burst(LOW), [LOW])

    def test_the_cut_call_is_ended_then_silence_then_the_emergency(self):
        w = self.world(INTERRUPT=True)
        self.burst(MID, 0.6)
        w.feed_group_header('OBP-1', **self.kw(EM))
        out = w.emitted_to('SERVER-1')
        self.assertEqual(len(out), 1)
        p = out[0]
        self.assertEqual((len(p), int_id(p[8:11]), p[15], p[16:20]), (55, MID, 0x22, bytes_4(MID)))
        dec = bridge.decode.voice_head_term(p[20:53])
        self.assertEqual(dec['LC'][3:], bytes_3(MID) + bytes_3(3027001))
        self.assertEqual(self.burst(EM, 0.9), [])           # the gap
        self.w.clock.tick(0.2)
        self.assertEqual(self.burst(EM), [EM])
        self.assertEqual(self.burst(MID, 0.6), [])          # its talker is still going
        self.end(EM)
        self.w.clock.tick(6)
        self.assertEqual(self.burst(MID, 0.6), [])          # muted, not resumed
        ends = [e for e in self.events if isinstance(e, str) and ',END,TX,SERVER-1,' in e]
        self.assertEqual(len(ends), 2)
        d = self.denied()
        self.assertEqual([(e['dst'], e['why'], e['by']) for e in d], [(MID, 'interrupted', EM)])
        self.assertEqual(set(d[0]), {'type', 'system', 'stream_id', 'peer', 'src', 'slot', 'dst', 'why',
                                     'by', 'duration', 'joined'})

    def test_without_a_mute_the_cut_call_still_cannot_talk_over_the_emergency(self):
        self.world(INTERRUPT=True, MUTE=0)
        self.burst(MID)
        for _ in range(40):
            self.w.feed_group_burst('OBP-1', 1, **self.kw(EM))
            self.w.feed_group_burst('OBP-1', 1, **self.kw(MID))
            self.w.clock.tick(0.06)
        out = [int_id(p[8:11]) for p in self.w.emitted_to('SERVER-1')]
        self.assertEqual(out.count(MID), 1)                 # its terminator
        self.assertEqual(out[1:], [EM] * len(out[1:]))
        self.assertGreater(len(out), 15)

    def test_two_emergencies_do_not_cut_each_other(self):
        self.world(INTERRUPT=True, SYSTEMS={'SERVER-1': {(1, EM): 0, (1, HI): 0}})
        self.burst(HI)
        self.assertEqual(self.burst(EM, 0.6), [])


class TestTable(unittest.TestCase):
    def test_check_says_what_is_wrong(self):
        ok = {'SYSTEMS': {'SERVER-1': LEVELS}}
        self.assertEqual(priority.check(ok, {'SERVER-1'}), [])
        self.assertEqual(priority.check({}, set()), [])
        bad = '; '.join(priority.check(
            {'MUTE': -1, 'GAP': 60, 'INTERRUPT': 1, 'HIGH': 5, 'NOPE': 1,
             'SYSTEMS': {'X': {(3, 1): 1, (1, 2): 100}}}, {'SERVER-1'}))
        for words in ('MUTE must be', 'GAP must be', 'INTERRUPT must be', "unknown key 'NOPE'",
                      '"X" is not configured', 'is not (timeslot, tgid)', 'level must be'):
            self.assertIn(words, bad)

    def test_a_reload_takes_a_new_table_and_refuses_a_bad_one(self):
        harness.World({'B': [member('SERVER-1', HI), member('OBP-1', HI)]})
        rules = ("BRIDGES = {'B': [" + repr(member('SERVER-1', HI)) + "]}\nUNIT = []\nPRIORITY = {'SYSTEMS': "
                 "{'SERVER-1': {(1, 3027): %s}}}\n")
        with tempfile.NamedTemporaryFile('w', suffix='.py') as f:
            for level, want in (('7', True), ('700', False)):
                f.seek(0); f.truncate(); f.write(rules % level); f.flush()
                self.assertEqual(bridge.reload_rules(f.name), want)
                self.assertEqual(bridge.PRIORITY.level('SERVER-1', 1, bytes_3(3027)), 7)


if __name__ == '__main__':
    unittest.main()

#!/usr/bin/env python
#
# Blocked source IDs (rules.py BLOCKS, blocks.py; bridge.check_blocked): a call from a
# blocked ID is dropped where it enters -- routed nowhere -- and reported as blocked, by
# system or everywhere, until UNTIL; reloaded live with the rest of rules.py.
#
# Run from the repo root:   python3 -m unittest discover -s tests

import os
import sys
import tempfile
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

from dmr_utils3.utils import bytes_3, bytes_4
import harness
import bridge
import blocks
from baseline_scenarios import _full_call, _full_unit_call, _member

BAD = 3027666            # the radio being blocked
GOOD = 3027004


class FakeReport:
    def __init__(self):
        self.events = []
        self.blocked = []

    def send_bridge_event(self, data):
        self.events.append(data.decode() if isinstance(data, bytes) else data)

    def send_blocked(self, evt):
        self.blocked.append(evt)

    def send_bridge(self):
        pass


def entry(id_, src, systems=(), until=None):
    return {'ID': id_, 'SRC': [tuple(r) for r in src], 'SYSTEMS': list(systems), 'UNTIL': until}


def world():
    # TG 3100 on every system: a call entering anywhere is bridged to the other three.
    w = harness.World({'B': [_member('SERVER-1', 1, 3100), _member('SERVER-2', 1, 3100),
                             _member('OBP-1', 1, 3100), _member('OBP-2', 1, 3100)]},
                      unit_systems=['SERVER-1', 'SERVER-2'])
    rep = FakeReport()
    w.CONFIG['REPORTS']['REPORT'] = True
    for r in bridge.systems.values():
        r._report = rep
    return w, rep


def set_blocks(*entries):
    bridge.BLOCKS = blocks.Table(list(entries))


_sid = [0]


def call(w, src, rf_src, tg=3100, unit=False):
    _sid[0] += 1
    w.clock.tick(10)
    kw = dict(rf_src=bytes_3(rf_src), dst=bytes_3(tg), peer=bytes_4(302719), slot=1,
              stream_id=_sid[0].to_bytes(4, 'big'))
    (_full_unit_call if unit else _full_call)(w, src, **kw)
    return _sid[0]


def reached(w):
    out = sorted({name for name, _ in w.captures})
    w.captures.clear()
    return out


def rules_file(blocks_list):
    f = tempfile.NamedTemporaryFile('w', suffix='.py', delete=False)
    bridges = {'B': [_member('SERVER-1', 1, 3100), _member('SERVER-2', 1, 3100)]}
    obp = {'OBP-1': {'B': 3100}, 'OBP-2': {'B': 3100}}      # v3: OpenBridge members live here
    f.write('BRIDGES = %r\nOBP_BRIDGES = %r\nUNIT = %r\nBLOCKS = %r\n'
            % (bridges, obp, ['SERVER-1', 'SERVER-2'], blocks_list))
    f.close()
    return f.name


class TestWhereABlockApplies(unittest.TestCase):
    def setUp(self):
        self.w, self.rep = world()

    def test_network_wide_stops_it_from_every_entry(self):
        set_blocks(entry(1, [(BAD, BAD)]))
        for src in ('SERVER-1', 'SERVER-2', 'OBP-1', 'OBP-2'):
            call(self.w, src, BAD)
            self.assertEqual(reached(self.w), [], 'blocked call left via %s' % src)
        call(self.w, 'SERVER-1', GOOD)
        self.assertEqual(reached(self.w), ['OBP-1', 'OBP-2', 'SERVER-2'])

    def test_a_range(self):
        set_blocks(entry(1, [(3027600, 3027699)]))
        call(self.w, 'SERVER-1', 3027600)
        call(self.w, 'SERVER-1', 3027699)
        self.assertEqual(reached(self.w), [])
        call(self.w, 'SERVER-1', 3027700)
        self.assertEqual(reached(self.w), ['OBP-1', 'OBP-2', 'SERVER-2'])

    def test_from_one_repeater_only(self):
        set_blocks(entry(1, [(BAD, BAD)], systems=['SERVER-1']))
        call(self.w, 'SERVER-1', BAD)
        self.assertEqual(reached(self.w), [])
        # The same radio on another repeater, or arriving from a partner, still passes,
        # and traffic from elsewhere still reaches SERVER-1 (it is not an egress block).
        call(self.w, 'SERVER-2', BAD)
        self.assertEqual(reached(self.w), ['OBP-1', 'OBP-2', 'SERVER-1'])

    def test_from_one_partner_only(self):
        set_blocks(entry(1, [(BAD, BAD)], systems=['OBP-1']))
        call(self.w, 'OBP-1', BAD)
        self.assertEqual(reached(self.w), [])
        call(self.w, 'OBP-2', BAD)
        self.assertEqual(reached(self.w), ['OBP-1', 'SERVER-1', 'SERVER-2'])

    def test_private_calls_are_blocked_too(self):
        set_blocks(entry(1, [(BAD, BAD)]))
        call(self.w, 'SERVER-1', BAD, tg=GOOD, unit=True)
        self.assertEqual(reached(self.w), [])
        call(self.w, 'SERVER-1', GOOD, tg=BAD, unit=True)          # *to* it is not blocked
        self.assertEqual(reached(self.w), ['SERVER-2'])


class TestUntil(unittest.TestCase):
    def setUp(self):
        self.w, self.rep = world()

    def test_an_expired_block_is_ignored(self):
        set_blocks(entry(1, [(BAD, BAD)], until=bridge.time() - 1))
        call(self.w, 'SERVER-1', BAD)
        self.assertEqual(reached(self.w), ['OBP-1', 'OBP-2', 'SERVER-2'])

    def test_a_block_lifts_on_time_without_a_reload(self):
        set_blocks(entry(1, [(BAD, BAD)], until=bridge.time() + 60))
        call(self.w, 'SERVER-1', BAD)
        self.assertEqual(reached(self.w), [])
        self.w.clock.tick(60)
        call(self.w, 'SERVER-1', BAD)
        self.assertEqual(reached(self.w), ['OBP-1', 'OBP-2', 'SERVER-2'])


class TestReports(unittest.TestCase):
    def setUp(self):
        self.w, self.rep = world()

    def test_one_start_and_one_end_and_never_a_call_event(self):
        set_blocks(entry(42, [(BAD, BAD)], systems=['SERVER-1']))
        sid = call(self.w, 'SERVER-1', BAD)
        self.assertEqual([e['phase'] for e in self.rep.blocked], ['start', 'end'])
        start, end = self.rep.blocked
        self.assertEqual((start['type'], start['system'], start['src'], start['dst'], start['block'],
                          start['stream_id'], start['call_type'], start['trx']),
                         ('stream_blocked', 'SERVER-1', BAD, 3100, 42, sid, 'GROUP VOICE', 'RX'))
        self.assertEqual(end['why'], 'terminator')
        self.assertGreaterEqual(end['duration'], 0)
        self.assertFalse([e for e in self.rep.events if ',%d,' % sid in e],
                         'a blocked key-up produced a call event')

    def test_a_stream_without_a_terminator_closes_after_a_timeout(self):
        set_blocks(entry(1, [(BAD, BAD)]))
        kw = dict(rf_src=bytes_3(BAD), dst=bytes_3(3100), peer=bytes_4(302719), slot=1,
                  stream_id=b'\x00\x0b\x0b\x0b')
        self.w.feed_group_header('SERVER-1', **kw)
        self.w.feed_group_burst('SERVER-1', 1, **kw)
        bridge.trim_blocked(bridge.time() + 1)
        self.assertEqual(len(self.rep.blocked), 1)                   # still keyed
        bridge.trim_blocked(bridge.time() + bridge.BLOCKED_TIMEOUT + 1)
        self.assertEqual([(e['phase'], e.get('why')) for e in self.rep.blocked],
                         [('start', None), ('end', 'timeout')])
        self.assertEqual(bridge.systems['SERVER-1'].BLOCKED, {})


class TestReload(unittest.TestCase):
    def setUp(self):
        self.w, self.rep = world()

    def test_a_block_added_and_lifted_by_reload(self):
        self.assertTrue(bridge.reload_rules(rules_file([entry(1, [(BAD, BAD)])])))
        call(self.w, 'SERVER-1', BAD)
        self.assertEqual(reached(self.w), [])
        self.assertTrue(bridge.reload_rules(rules_file([])))
        call(self.w, 'SERVER-1', BAD)
        self.assertEqual(reached(self.w), ['OBP-1', 'OBP-2', 'SERVER-2'])

    def test_a_block_added_mid_call_stops_the_rest_of_it(self):
        kw = dict(rf_src=bytes_3(BAD), dst=bytes_3(3100), peer=bytes_4(302719), slot=1,
                  stream_id=b'\x00\x0c\x0c\x0c')
        self.w.clock.tick(10)
        self.w.feed_group_header('SERVER-1', **kw)
        self.assertTrue(reached(self.w))                              # routed so far
        self.assertTrue(bridge.reload_rules(rules_file([entry(1, [(BAD, BAD)])])))
        for b in (1, 2, 3):
            self.w.clock.tick(0.06)
            self.w.feed_group_burst('SERVER-1', b, **kw)
        self.w.feed_group_terminator('SERVER-1', **kw)
        self.assertEqual(reached(self.w), [])

    def test_a_bad_list_keeps_the_running_blocks(self):
        set_blocks(entry(1, [(BAD, BAD)]))
        running = bridge.BLOCKS
        self.assertFalse(bridge.reload_rules(rules_file([entry(1, [(5, 1)])])))
        self.assertIs(bridge.BLOCKS, running)
        call(self.w, 'SERVER-1', BAD)
        self.assertEqual(reached(self.w), [])

    def test_no_blocks_in_rules_py_means_none(self):
        set_blocks(entry(1, [(BAD, BAD)]))
        f = tempfile.NamedTemporaryFile('w', suffix='.py', delete=False)
        f.write('BRIDGES = %r\nOBP_BRIDGES = {}\nUNIT = []\n' % {'B': [_member('SERVER-1', 1, 3100), _member('SERVER-2', 1, 3100)]})
        f.close()
        self.assertTrue(bridge.reload_rules(f.name))
        self.assertFalse(bridge.BLOCKS)


class TestCheck(unittest.TestCase):
    KNOWN = {'SERVER-1', 'OBP-1'}

    def errs(self, *entries):
        return blocks.check(list(entries), self.KNOWN)

    def test_a_good_list(self):
        self.assertEqual(self.errs(entry(1, [(1, 1), (3027000, 3027099)], ['SERVER-1'], 1765500000),
                                   entry(2, [(16777215, 16777215)])), [])

    def test_problems_are_named(self):
        self.assertIn('BLOCKS must be a list', blocks.check({}, self.KNOWN))
        cases = [
            ({'ID': 1, 'SRC': [(1, 1)], 'SYSTEMS': []}, 'missing UNTIL'),
            (entry(True, [(1, 1)]), 'ID must be an int'),
            (entry(1, []), 'non-empty list'),
            (entry(1, [(5, 1)]), 'first <= last'),
            (entry(1, [(0, 1)]), 'first <= last'),
            (entry(1, [(1, 16777216)]), 'first <= last'),
            (entry(1, [(1,)]), 'is not (first, last)'),
            (entry(1, [(1, 1)], ['NOPE']), 'not configured'),
            (entry(1, [(1, 1)], until='soon'), 'UNTIL must be'),
        ]
        for e, words in cases:
            got = self.errs(e)
            self.assertTrue(any(words in g for g in got), '%r -> %r' % (e, got))
        self.assertTrue(any('used twice' in g for g in self.errs(entry(1, [(1, 1)]), entry(1, [(2, 2)]))))

    def test_overlapping_ranges_merge(self):
        t = blocks.Table([entry(1, [(10, 20), (15, 30), (31, 31), (50, 60)])])
        e = t.everywhere[0]
        self.assertEqual((e.starts, e.ends), ([10, 50], [31, 60]))
        self.assertEqual([t.match('X', s, 0) for s in (9, 10, 31, 32, 50, 61)],
                         [None, 1, 1, None, 1, None])


if __name__ == '__main__':
    unittest.main()

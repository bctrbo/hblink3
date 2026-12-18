#!/usr/bin/env python
#
# One-way data routes (rules.py DATA_ROUTES, data_routes.py; bridge.route_data): a data
# call to a routed destination goes to the one data service named and nowhere else,
# reported as GROUP DATA / UNIT DATA; data calls elsewhere are reported as data too.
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
import data_routes
from baseline_scenarios import _full_call, _member

CSBK, DATA_HEADER, RATE_12 = 3, 6, 7
GPS = 'SERVER-2'                     # the data service's SERVER system in these tests


class FakeReport:
    def __init__(self):
        self.events = []

    def send_bridge_event(self, data):
        self.events.append(data.decode() if isinstance(data, bytes) else data)

    def send_blocked(self, evt):
        pass

    def send_bridge(self):
        pass


def world():
    # TG 3100 bridged everywhere, so a stray data call would be seen going out.
    w = harness.World({'B': [_member('SERVER-1', 1, 3100), _member('SERVER-2', 1, 3100),
                             _member('OBP-1', 1, 3100), _member('OBP-2', 1, 3100)]},
                      unit_systems=['SERVER-1'])
    rep = FakeReport()
    w.CONFIG['REPORTS']['REPORT'] = True
    for r in bridge.systems.values():
        r._report = rep
    return w, rep


def route(dst, call='any', slots=(1, 2), to=GPS):
    return {'DST': dst, 'CALL': call, 'SLOTS': list(slots), 'TO': to}


def set_routes(*entries):
    bridge.DATA_ROUTES = data_routes.Table(list(entries))


_sid = [0]


def data_call(w, src, dst, *, unit=False, slot=1, rf_src=3027083, blocks=5):
    """Two CSBK preambles, a data header and `blocks` rate-1/2 blocks (the DM-32UV's)."""
    _sid[0] += 1
    w.clock.tick(10)
    kw = dict(rf_src=bytes_3(rf_src), dst=bytes_3(dst), peer=bytes_4(302719), slot=slot,
              stream_id=_sid[0].to_bytes(4, 'big'), call_type='unit' if unit else 'group',
              frame_type=2)
    for seq, dt in enumerate([CSBK, CSBK, DATA_HEADER] + [RATE_12] * blocks):
        w.feed(src, dtype_vseq=dt, seq=seq, **kw)
    return _sid[0]


def reached(w):
    out = sorted({name for name, _ in w.captures})
    n = len(w.captures)
    w.captures.clear()
    return out, n


class TestCheck(unittest.TestCase):
    SERVERS = {'SERVER-1', 'SERVER-2'}

    def test_good(self):
        self.assertEqual(data_routes.check([route(302999), route(5057, 'unit', [1])], self.SERVERS), [])

    def test_problems(self):
        errs = data_routes.check([
            {'DST': 0, 'CALL': 'voice', 'SLOTS': [3], 'TO': 'OBP-1'},
            {'DST': 302999, 'CALL': 'any', 'SLOTS': [1]},
            route(302999, 'group', [1]), route(302999, 'any', [1, 2]),
            dict(route(5057), EXTRA=1)], self.SERVERS)
        text = ' | '.join(errs)
        for want in ('DST must be', 'CALL must be', 'SLOTS must be', "'OBP-1' is not a SERVER",
                     'missing TO', 'routed twice', 'unknown key'):
            self.assertIn(want, text)

    def test_not_a_list(self):
        self.assertEqual(data_routes.check({}, set()), ['DATA_ROUTES must be a list'])


class TestRouting(unittest.TestCase):

    def setUp(self):
        self.w, self.rep = world()

    def test_group_data_goes_only_to_the_service(self):
        set_routes(route(302999))
        data_call(self.w, 'SERVER-1', 302999)
        self.assertEqual(reached(self.w), ([GPS], 8))     # every frame, unchanged, once

    def test_frames_are_unchanged(self):
        set_routes(route(302999))
        _sid[0] += 1
        sid = _sid[0].to_bytes(4, 'big')
        data = harness.mk_dmrd(0, bytes_3(3020190), bytes_3(302999), bytes_4(302261), 2, 'group', 2, DATA_HEADER, sid)
        bridge.systems['SERVER-1'].dmrd_received(bytes_4(302261), bytes_3(3020190), bytes_3(302999), 0, 2,
                                                 'group', 2, DATA_HEADER, sid, data)
        self.assertEqual(self.w.captures, [(GPS, data)])

    def test_private_data_needs_no_unit_system(self):
        set_routes(route(5057, 'unit', [1]))
        data_call(self.w, 'OBP-1', 5057, unit=True)
        self.assertEqual(reached(self.w), ([GPS], 8))

    def test_wrong_slot_or_call_type_is_not_routed(self):
        set_routes(route(5057, 'unit', [1]))
        data_call(self.w, 'SERVER-1', 5057, unit=True, slot=2)
        data_call(self.w, 'SERVER-1', 5057, unit=False, slot=1)
        names, _ = reached(self.w)
        self.assertNotIn(GPS, names)

    def test_never_back_to_the_service(self):
        set_routes(route(302999))
        data_call(self.w, GPS, 302999)
        names, _ = reached(self.w)
        self.assertNotIn(GPS, names)

    def test_a_bridged_talkgroup_still_bridges_when_not_routed(self):
        set_routes(route(302999))
        data_call(self.w, 'SERVER-1', 3100)
        names, _ = reached(self.w)
        self.assertEqual(names, ['OBP-1', 'OBP-2', 'SERVER-2'])

    def test_voice_unaffected(self):
        set_routes(route(302999))
        _sid[0] += 1
        self.w.clock.tick(10)
        _full_call(self.w, 'SERVER-1', rf_src=bytes_3(3027001), dst=bytes_3(4000), peer=bytes_4(302719),
                   slot=1, stream_id=_sid[0].to_bytes(4, 'big'))
        self.assertEqual(reached(self.w), ([], 0))


class TestReply(unittest.TestCase):
    """The reply path: the service's private data to a radio goes where the radio was heard."""

    def setUp(self):
        self.w, self.rep = world()
        bridge.DATA_REPLY.clear()
        set_routes(route(302999))

    def hear(self, radio=3027083, src='SERVER-1', slot=1):
        data_call(self.w, src, 302999, unit=True, slot=slot, rf_src=radio)
        self.w.captures.clear()

    def reply(self, radio=3027083, slot=1, blocks=3):
        return data_call(self.w, GPS, radio, unit=True, slot=slot, rf_src=302999, blocks=blocks)

    def test_reply_goes_to_where_the_radio_was_heard(self):
        self.hear(src='OBP-1')
        self.reply()
        self.assertEqual(reached(self.w), (['OBP-1'], 6))

    def test_reply_takes_the_radios_slot(self):
        self.hear(slot=2)
        self.reply(slot=1)
        self.assertEqual({name for name, _ in self.w.captures}, {'SERVER-1'})
        self.assertTrue(all(pkt[15] & 0x80 for _, pkt in self.w.captures))
        self.assertTrue(all(pkt[15] & 0x40 for _, pkt in self.w.captures))

    def test_frames_otherwise_unchanged(self):
        self.hear()
        sid = self.reply(blocks=1)
        self.assertTrue(all(pkt[16:20] == sid.to_bytes(4, 'big') for _, pkt in self.w.captures))

    def test_a_radio_never_heard_is_not_reached(self):
        self.reply(radio=3029999)
        self.assertEqual(reached(self.w), ([], 0))

    def test_a_radio_heard_too_long_ago_is_not_reached(self):
        self.hear()
        self.w.clock.tick(bridge.REPLY_TIME + 1)
        self.reply()
        self.assertEqual(reached(self.w), ([], 0))

    def test_a_busy_slot_drops_the_reply(self):
        self.hear()
        self.w.clock.tick(10)
        _sid[0] += 1
        _full_call(self.w, 'SERVER-1', rf_src=bytes_3(3027001), dst=bytes_3(3100), peer=bytes_4(302719),
                   slot=1, stream_id=_sid[0].to_bytes(4, 'big'))
        self.w.captures.clear()
        sid = _sid[0] + 1
        _sid[0] = sid
        kw = dict(rf_src=bytes_3(302999), dst=bytes_3(3027083), peer=bytes_4(13027162), slot=1,
                  stream_id=sid.to_bytes(4, 'big'), call_type='unit', frame_type=2)
        self.w.feed(GPS, dtype_vseq=DATA_HEADER, seq=0, **kw)     # no tick: the voice call just ended
        self.assertEqual(reached(self.w), ([], 0))

    def test_only_from_the_service(self):
        self.hear()
        data_call(self.w, 'SERVER-2' if GPS != 'SERVER-2' else 'OBP-2', 3027083, unit=True, rf_src=302999)
        names, _ = reached(self.w)
        self.assertNotIn('SERVER-1', names)

    def test_a_reply_is_reported_as_a_tx_leg_on_the_repeater(self):
        self.hear()
        self.rep.events.clear()
        sid = self.reply()
        self.assertEqual(self.rep.events, ['UNIT DATA,START,TX,SERVER-1,{},302999,302999,1,3027083'.format(sid)])
        self.w.clock.tick(bridge.DATA_TIMEOUT + 1)
        bridge.trim_data(self.w.clock())
        tx = [e for e in self.rep.events if ',TX,' in e]     # the heard call's RX END too
        self.assertEqual(len(tx), 2)
        self.assertTrue(tx[1].startswith('UNIT DATA,END,TX,SERVER-1,{},302999,302999,1,3027083,'.format(sid)))

    def test_a_dropped_reply_is_not_reported(self):
        self.rep.events.clear()
        self.reply(radio=3029999)
        self.assertEqual(self.rep.events, [])

    def test_a_reply_never_reaches_the_service_or_the_bridges(self):
        self.hear()
        self.reply()
        names, _ = reached(self.w)
        self.assertEqual(names, ['SERVER-1'])


class TestReports(unittest.TestCase):

    def setUp(self):
        self.w, self.rep = world()

    def test_routed_start_and_end(self):
        set_routes(route(302999))
        sid = data_call(self.w, 'SERVER-1', 302999)
        self.assertEqual(self.rep.events, ['GROUP DATA,START,RX,SERVER-1,{},302719,3027083,1,302999'.format(sid)])
        self.w.clock.tick(bridge.DATA_TIMEOUT + 1)
        bridge.trim_data(self.w.clock())
        self.assertEqual(len(self.rep.events), 2)
        self.assertTrue(self.rep.events[1].startswith('GROUP DATA,END,RX,SERVER-1,{},302719,3027083,1,302999,'.format(sid)))
        self.assertEqual(bridge.systems['SERVER-1'].DATA_STREAMS, {})

    def test_routed_unit(self):
        set_routes(route(5057))
        data_call(self.w, 'SERVER-1', 5057, unit=True)
        self.assertTrue(self.rep.events[0].startswith('UNIT DATA,START,RX,SERVER-1,'))

    def test_unrouted_data_is_reported_as_data(self):
        data_call(self.w, 'SERVER-1', 302999)
        self.assertTrue(self.rep.events[0].startswith('GROUP DATA,START,RX,SERVER-1,'), self.rep.events)

    def test_voice_is_still_voice(self):
        _sid[0] += 1
        self.w.clock.tick(10)
        _full_call(self.w, 'SERVER-1', rf_src=bytes_3(3027001), dst=bytes_3(3100), peer=bytes_4(302719),
                   slot=1, stream_id=_sid[0].to_bytes(4, 'big'))
        self.assertTrue(self.rep.events[0].startswith('GROUP VOICE,START,RX,SERVER-1,'))


class TestReload(unittest.TestCase):

    def setUp(self):
        self.w, self.rep = world()
        bridge.cli_args = type('A', (), {'RULES_FILE': None})()

    def _rules(self, body):
        f = tempfile.NamedTemporaryFile('w', suffix='.py', delete=False)
        f.write("BRIDGES = {'B': [{'SYSTEM': 'SERVER-1', 'TS': 1, 'TGID': 3100, 'ACTIVE': True, "
                "'TIMEOUT': 2, 'TO_TYPE': 'NONE', 'ON': [], 'OFF': [], 'RESET': []}]}\n"
                "UNIT = []\n" + body)
        f.close()
        self.addCleanup(os.unlink, f.name)
        return f.name

    def test_reload_takes_routes(self):
        self.assertTrue(bridge.reload_rules(self._rules(
            "DATA_ROUTES = [{'DST': 302999, 'CALL': 'any', 'SLOTS': [1, 2], 'TO': 'SERVER-2'}]\n")))
        self.assertEqual(bridge.DATA_ROUTES.match('SERVER-1', 302999, 'group', 2), 'SERVER-2')

    def test_bad_routes_keep_the_old(self):
        set_routes(route(302999))
        self.assertFalse(bridge.reload_rules(self._rules(
            "DATA_ROUTES = [{'DST': 302999, 'CALL': 'any', 'SLOTS': [1, 2], 'TO': 'OBP-1'}]\n")))
        self.assertEqual(bridge.DATA_ROUTES.match('SERVER-1', 302999, 'group', 1), GPS)

    def test_absent_is_none(self):
        set_routes(route(302999))
        self.assertTrue(bridge.reload_rules(self._rules('')))
        self.assertFalse(bridge.DATA_ROUTES)


if __name__ == '__main__':
    unittest.main()

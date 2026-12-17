#!/usr/bin/env python
#
# BC-TRBO fork behaviour kept across the upstream merge (2026-12):
#
#  * RSSI_TRAILER: upstream's send_system cuts every OpenBridge frame to 53 bytes
#    (4b57828). A RSSI_TRAILER link keeps the 55-byte body, HMAC over all 55, and a
#    55-byte body arriving on one is not padded a second time.
#  * BOTH_SLOTS: upstream removed it (9e3a4d4). Here it is kept for private (unit)
#    calls only: admitted on TS2 at ingress, and the slot bit kept at egress. Group
#    traffic is TS1 either way.
#
# Run from the repo root:   venv/bin/python -m unittest discover -s tests

import copy
import os
import sys
import unittest
from hashlib import sha1
from hmac import new as hmac_new

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

import config
import hblink
import harness
from const import DMRD, HBPF_SLT_VHEAD
from dmr_utils3.utils import bytes_3, bytes_4

CFG = config.build_config(os.path.join(_HERE, 'harness.cfg'))


class _Transport:
    def __init__(self):
        self.sent = []

    def sendto(self, data, addr):
        self.sent.append(data)


def _obp(both_slots=False, rssi_trailer=False):
    cfg = copy.deepcopy(CFG)
    sc = cfg['SYSTEMS']['OBP-1']
    sc['BOTH_SLOTS'] = both_slots
    sc['RSSI_TRAILER'] = rssi_trailer
    obp = hblink.OPENBRIDGE('OBP-1', cfg, None)
    obp.transport = _Transport()
    seen = []
    obp.dmrd_received = lambda *a: seen.append(a)
    return obp, sc, seen


def _body(slot, unit, extra=b''):
    bits = (0x80 if slot == 2 else 0) | (0x40 if unit else 0) | 0x20 | HBPF_SLT_VHEAD
    return b''.join([DMRD, b'\x00', bytes_3(3027004), bytes_3(3027083), bytes_4(302719),
                     bytes([bits]), b'\x00\x00\x00\x01', bytes(33)]) + extra


def _signed(sc, body):
    return body + hmac_new(sc['PASSPHRASE'], body, sha1).digest()


class TestRssiTrailerEgress(unittest.TestCase):

    def test_trailer_kept_and_signed_on_a_trailer_link(self):
        obp, sc, _ = _obp(rssi_trailer=True)
        obp.send_system(_body(1, False, b'\x05\x6c'))
        (sent,) = obp.transport.sent
        self.assertEqual(len(sent), 55 + 20)
        self.assertEqual(sent[53:55], b'\x05\x6c')
        self.assertEqual(sent[55:], hmac_new(sc['PASSPHRASE'], sent[:55], sha1).digest())

    def test_53_byte_frame_on_a_trailer_link_stays_53(self):
        # Unit calls go out without a trailer; the peer accepts 53 bytes too.
        obp, sc, _ = _obp(rssi_trailer=True)
        obp.send_system(_body(1, True))
        (sent,) = obp.transport.sent
        self.assertEqual(len(sent), 53 + 20)

    def test_trailer_stripped_on_a_standard_link(self):
        obp, sc, _ = _obp(rssi_trailer=False)
        obp.send_system(_body(1, False, b'\x05\x6c'))
        (sent,) = obp.transport.sent
        self.assertEqual(len(sent), 53 + 20)


class TestRssiTrailerIngress(unittest.TestCase):

    def test_55_byte_body_not_padded_again(self):
        obp, sc, seen = _obp(rssi_trailer=True)
        obp.datagram_received(_signed(sc, _body(1, False, b'\x05\x6c')), sc['TARGET_SOCK'])
        (call,) = seen
        self.assertEqual(len(call[-1]), 55)
        self.assertEqual(call[-1][53:55], b'\x05\x6c')


class TestBothSlotsIngress(unittest.TestCase):

    def test_unit_on_ts2_admitted_with_both_slots(self):
        obp, sc, seen = _obp(both_slots=True)
        obp.datagram_received(_signed(sc, _body(2, True)), sc['TARGET_SOCK'])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][4], 2)            # _slot
        self.assertEqual(seen[0][5], 'unit')

    def test_group_on_ts2_rejected_even_with_both_slots(self):
        obp, sc, seen = _obp(both_slots=True)
        obp.datagram_received(_signed(sc, _body(2, False)), sc['TARGET_SOCK'])
        self.assertEqual(seen, [])

    def test_unit_on_ts2_rejected_without_both_slots(self):
        obp, sc, seen = _obp(both_slots=False)
        obp.datagram_received(_signed(sc, _body(2, True)), sc['TARGET_SOCK'])
        self.assertEqual(seen, [])


class TestBothSlotsEgress(unittest.TestCase):

    def _bridge_unit(self, both_slots):
        w = harness.World({}, extra_systems=['OBP-1', 'SERVER-1'])
        obp = harness.bridge.systems['OBP-1']
        obp._config['BOTH_SLOTS'] = both_slots
        src = harness.bridge.systems['SERVER-1']
        data = harness.mk_dmrd(0, bytes_3(3027004), bytes_3(3027083), bytes_4(302719), 2,
                               'unit', harness._FT_DATA_SYNC, harness._VHEAD, b'\x00\x00\x03\x01')
        obp.bridge_unit(src, bytes_4(302719), bytes_3(3027004), bytes_3(3027083),
                        b'\x00\x00\x03\x01', 2, harness._FT_DATA_SYNC, harness._VHEAD,
                        data, w.clock())
        (pkt,) = w.emitted_to('OBP-1')
        return pkt[15] & 0x80

    def test_slot_kept_with_both_slots(self):
        self.assertTrue(self._bridge_unit(True))

    def test_slot_cleared_without_both_slots(self):
        self.assertFalse(self._bridge_unit(False))


if __name__ == '__main__':
    unittest.main()

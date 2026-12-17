#!/usr/bin/env python
#
# How a received DMRD frame's call type is read from byte 15 (slot, call type, frame
# type, data type), on every system type. 'vcsbk' (not processed, not bridged) is a CSBK
# only: data sync with data type exactly 3. The old test, (bits & 0x23) == 0x23, also
# caught rate 1/2 data blocks (type 7) and unified single block data (type 11), so a
# GROUP data call lost every rate 1/2 block before routing: a raw short data position
# report from 3020190 via VE7RUC (MMDVM) reached the GPS service as its header alone
# (2026-12-17). Unit calls were never affected: their unit bit is tested first.
#
# Run from the repo root:   python3 -m unittest discover -s tests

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
from const import DMRD
from dmr_utils3.utils import bytes_3, bytes_4

CFG = config.build_config(os.path.join(_HERE, 'harness.cfg'))

VOICE, VOICE_SYNC, DATA_SYNC = 0, 1, 2
CSBK, DATA_HEADER, RATE_12, RATE_34, RATE_1, USBD = 3, 6, 7, 8, 10, 11
PEER = bytes_4(302261)


def _frame(frame_type, dtype, unit=False, slot=1):
    bits = (0x80 if slot == 2 else 0) | (0x40 if unit else 0) | frame_type << 4 | dtype
    return b''.join([DMRD, b'\x00', bytes_3(3020190), bytes_3(302999), PEER, bytes([bits]),
                     b'\x00\x00\x00\x01', bytes(33), b'\x00\x00'])


class _Seen:
    def __init__(self, sysobj):
        self.types = []
        sysobj.dmrd_received = lambda *a: self.types.append(a[5])     # _call_type


class TestServer(unittest.TestCase):

    def _server(self):
        cfg = copy.deepcopy(CFG)
        srv = hblink.HBSYSTEM('SERVER-1', cfg, None)
        srv._repeaters[PEER] = {'CONNECTION': 'YES', 'SOCKADDR': ('203.0.113.5', 50000)}
        srv.dmrd_acl_check = lambda *a: False
        return srv, _Seen(srv)

    def _types(self, frames):
        srv, seen = self._server()
        for f in frames:
            srv.datagram_received(f, ('203.0.113.5', 50000))
        return seen.types

    def test_group_data_blocks_are_group(self):
        self.assertEqual(self._types([_frame(DATA_SYNC, t) for t in
                                      (DATA_HEADER, RATE_12, RATE_34, RATE_1, USBD)]),
                         ['group'] * 5)

    def test_csbk_is_vcsbk(self):
        self.assertEqual(self._types([_frame(DATA_SYNC, CSBK)]), ['vcsbk'])

    def test_voice_with_burst_d_is_group(self):
        # Voice burst D (vseq 3) has the same low bits as a CSBK: not a CSBK.
        self.assertEqual(self._types([_frame(VOICE, 3), _frame(VOICE_SYNC, 0)]), ['group', 'group'])

    def test_unit_data_is_unit(self):
        self.assertEqual(self._types([_frame(DATA_SYNC, t, unit=True) for t in (CSBK, RATE_12)]),
                         ['unit', 'unit'])


class TestOpenBridge(unittest.TestCase):

    def test_group_rate_half_block_is_group(self):
        cfg = copy.deepcopy(CFG)
        obp = hblink.OPENBRIDGE('OBP-1', cfg, None)
        seen = _Seen(obp)
        sc = cfg['SYSTEMS']['OBP-1']
        for t in (RATE_12, CSBK):
            body = _frame(DATA_SYNC, t)[:53]
            obp.datagram_received(body + hmac_new(sc['PASSPHRASE'], body, sha1).digest(), sc['TARGET_SOCK'])
        self.assertEqual(seen.types, ['group', 'vcsbk'])


if __name__ == '__main__':
    unittest.main()

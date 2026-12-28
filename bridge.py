#!/usr/bin/env python
#
###############################################################################
#   Copyright (C) 2016-2019 Cortney T. Buffington, N0MJS <n0mjs@me.com>
#
#   This program is free software; you can redistribute it and/or modify
#   it under the terms of the GNU General Public License as published by
#   the Free Software Foundation; either version 3 of the License, or
#   (at your option) any later version.
#
#   This program is distributed in the hope that it will be useful,
#   but WITHOUT ANY WARRANTY; without even the implied warranty of
#   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#   GNU General Public License for more details.
#
#   You should have received a copy of the GNU General Public License
#   along with this program; if not, write to the Free Software Foundation,
#   Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301  USA
###############################################################################

'''
This application, in conjuction with it's rule file (rules.py) will
work like a "conference bridge". This is similar to what most hams think of as a
reflector. You define conference bridges and any system joined to that conference
bridge will both receive traffic from, and send traffic to any other system
joined to the same conference bridge. It does not provide end-to-end connectivity
as each end system must individually be joined to a conference bridge (a name
you create in the configuraiton file) to pass traffic.

This program currently only works with group voice calls.
'''

# Python modules we need
import sys
from bitarray import bitarray
from datetime import datetime, timezone
from time import time
import importlib.util
import asyncio

# Things we import from the main hblink module
from hblink import HBSYSTEM, OPENBRIDGE, systems, hblink_handler, ReportServer, config_reports, REPORT_OPCODES, mk_aliases, run_periodic
from dmr_utils3.utils import bytes_3, int_id, get_alias
from dmr_utils3 import decode, bptc, const
from dmr_utils3.const import SLOT_TYPE, BS_DATA_SYNC
import config
import log
import schedules
import blocks
import data_routes
import priority
from const import *
# The module needs logging, but handlers, etc. are controlled by the parent
import logging
logger = logging.getLogger(__name__)


# Does anybody read this stuff? There's a PEP somewhere that says I should do this.
__author__     = 'Cortney T. Buffington, N0MJS'
__copyright__  = 'Copyright (c) 2016-2019 Cortney T. Buffington, N0MJS and the K0USY Group'
__credits__    = 'Colin Durbridge, G4EML, Steve Zingman, N4IRS; Mike Zingman, N4IRR; Jonathan Naylor, G4KLX; Hans Barthen, DL5DI; Torsten Shultze, DG1HT'
__license__    = 'GNU GPLv3'
__maintainer__ = 'Cort Buffington, N0MJS'
__email__      = 'n0mjs@me.com'

# Module gobal varaibles

# Dictionary for dynamically mapping unit (subscriber) to a system.
# This is for pruning unit-to-uint calls to not broadcast once the
# target system for a unit is identified
# format 'unit_id': ('SYSTEM', time)
UNIT_MAP = {}
# rules.py's SCHEDULES (schedules.py): part-time members held on for a window.
SCHEDULES = []
# rules.py's BLOCKS (blocks.py): source IDs dropped where they enter, compiled for lookup.
BLOCKS = blocks.Table()
# rules.py's DATA_ROUTES (data_routes.py): data calls handed one way to a data service.
DATA_ROUTES = data_routes.Table()
# rules.py's PRIORITY (priority.py): who gets a repeater's timeslot, compiled for lookup.
PRIORITY = priority.Table()

# Routing indexes derived from BRIDGES once at startup by index_bridges(). They
# turn the per-frame "which bridges does this source feed?" question into an O(1)
# dict lookup instead of a full scan of every bridge and member on every packet.
# Keys (system, ts, tgid / system) are immutable per member; ACTIVE is read live
# at packet time, so the indexes only need rebuilding if bridge MEMBERSHIP changes.
BRIDGE_SRC_INDEX = {}
BRIDGE_BY_SYSTEM = {}

# The reporting server manager; assigned in async_main when REPORT is enabled.
# Module-global so the rule-timer and stream-trimmer loops can reach it.
report_server = None


# Generate the full (header & terminator) and embedded Link Control for a
# re-targeted group stream. Returns (H_LC, T_LC, EMB_LC). Pure -- no side effects.
def gen_lcs(_dst_lc):
    return bptc.encode_header_lc(_dst_lc), bptc.encode_terminator_lc(_dst_lc), bptc.encode_emblc(_dst_lc)


# Rewrite the DMR payload's embedded/full Link Control for a re-targeted group
# stream and return the new 33-byte payload. The middle (voice/sync) bits are
# preserved from the source packet; only the LC portions are replaced. Pure.
def embed_lc(_dmrpkt, _frame_type, _dtype_vseq, _h_lc, _t_lc, _emb_lc):
    dmrbits = bitarray(endian='big')
    dmrbits.frombytes(_dmrpkt)
    # Create a voice header packet (FULL LC)
    if _frame_type == HBPF_DATA_SYNC and _dtype_vseq == HBPF_SLT_VHEAD:
        dmrbits = _h_lc[0:98] + dmrbits[98:166] + _h_lc[98:197]
    # Create a voice terminator packet (FULL LC)
    elif _frame_type == HBPF_DATA_SYNC and _dtype_vseq == HBPF_SLT_VTERM:
        dmrbits = _t_lc[0:98] + dmrbits[98:166] + _t_lc[98:197]
    # Create a Burst B-E packet (Embedded LC)
    elif _dtype_vseq in [1,2,3,4]:
        dmrbits = dmrbits[0:116] + _emb_lc[_dtype_vseq] + dmrbits[148:264]
    return dmrbits.tobytes()




# Import Bridging rules
# Note: A stanza *must* exist for any SERVER or OUTBOUND system configured in
# the main configuration file and listed as "active". It can be empty,
# but it has to exist.
def make_bridges(_rules):
    # Convert integer GROUP ID numbers from the config into hex strings
    # we need to send in the actual data packets.
    for _bridge in _rules:
        for _system in _rules[_bridge]:
            if _system['SYSTEM'] not in CONFIG['SYSTEMS']:
                sys.exit('ERROR: Conference bridge "{}" references a system named "{}" that is not enabled in the main configuration'.format(_bridge, _system['SYSTEM']))

            _system['TGID']    = bytes_3(_system['TGID'])
            _system['ON']      = frozenset(bytes_3(x) for x in _system['ON'])
            _system['OFF']     = frozenset(bytes_3(x) for x in _system['OFF'])
            _system['RESET']   = frozenset(bytes_3(x) for x in _system['RESET'])
            _system['TIMEOUT'] = _system['TIMEOUT']*60
            if _system['ACTIVE'] == True:
                _system['TIMER']  = time() + _system['TIMEOUT']
            else:
                _system['TIMER']  = time()
    return _rules


# OBP systems are configured in a separate per-OBP table (OBP_BRIDGES in rules.py),
# NOT as inline bridge members: {obp_system: {bridge_name: tgid_or_(tgid, ts)}}.
# Each row means "on THIS OpenBridge, this TGID *is* this bridge" -- the route in
# both directions and, because an unmapped TGID is never a routing key, the
# fail-closed filter too. We expand each row into an ordinary synthetic bridge
# member and append it to the named bridge, so the forwarding path runs unchanged.
# Triggers (TO_TYPE/TIMEOUT/ON/OFF) are meaningless for a trunk -- there is no RF
# user to key them up -- so they are hard-wired inert and a TGID-heavy trunk costs
# no rule-timer work. Runs before make_bridges() (operates on raw int TGIDs).
#
# Validation at load (design spec §3.3/§3.5):
#   * intra-OBP 1:1 -- a TGID mapped to >1 bridge on one OBP (ingress fork) is a hard
#     startup ERROR; it would duplicate the stream into multiple bridges. (The mirror
#     case, a bridge holding >1 TGID for one OBP, is structurally impossible here --
#     {bridge: tgid} keys a bridge to exactly one TGID -- so it needs no check.)
#   * inter-OBP renumber -- a bridge carrying different TGIDs on two OBPs is a
#     non-blocking WARNING (legit backbone translation, but often a typo).
#   * an OBP system left as an old-style inline BRIDGES member is a hard ERROR.
def expand_obp_bridges(_bridges, _obp_bridges):
    def _is_obp(_sys):
        return _sys in CONFIG['SYSTEMS'] and CONFIG['SYSTEMS'][_sys]['MODE'] == 'OPENBRIDGE'

    # Reject old-style inline OBP membership -- moving it out is the whole point.
    for _bridge, _members in _bridges.items():
        for _m in _members:
            if _is_obp(_m['SYSTEM']):
                sys.exit('ERROR: OpenBridge system "{}" is an inline member of bridge "{}". '
                         'OBP systems now belong in the OBP_BRIDGES table in rules.py, not in BRIDGES.'
                         .format(_m['SYSTEM'], _bridge))

    _bridge_obp_tgid = {}   # bridge -> {obp: tgid}, for the inter-OBP renumber lint

    for _obp, _table in _obp_bridges.items():
        if not _is_obp(_obp):
            sys.exit('ERROR: OBP_BRIDGES entry "{}" is not an enabled OPENBRIDGE system in the main configuration'.format(_obp))
        _tgid_to_bridge = {}   # intra-OBP 1:1 ingress-fork check
        for _bridge, _val in _table.items():
            _tgid, _ts = _val if isinstance(_val, (tuple, list)) else (_val, 1)

            if _tgid in _tgid_to_bridge and _tgid_to_bridge[_tgid] != _bridge:
                sys.exit('ERROR: OBP "{}" TGID {} maps to more than one bridge ("{}" and "{}") -- '
                         'an ingress fork would duplicate the stream'
                         .format(_obp, _tgid, _tgid_to_bridge[_tgid], _bridge))
            _tgid_to_bridge[_tgid] = _bridge

            _bridges.setdefault(_bridge, []).append({
                'SYSTEM': _obp, 'TS': _ts, 'TGID': _tgid, 'ACTIVE': True,
                'TIMEOUT': 2, 'TO_TYPE': 'NONE', 'ON': [], 'OFF': [], 'RESET': [],
            })
            _bridge_obp_tgid.setdefault(_bridge, {})[_obp] = _tgid

    for _bridge, _obp_tgids in _bridge_obp_tgid.items():
        if len(set(_obp_tgids.values())) > 1:
            _detail = ', '.join('{}={}'.format(o, t) for o, t in sorted(_obp_tgids.items()))
            logger.warning('(ROUTER) Bridge "%s" renumbers TGID across OpenBridges (%s) -- '
                           'legal but unusual; confirm intentional', _bridge, _detail)

    return _bridges


# Build the routing indexes from the processed BRIDGES structure. Call once after
# make_bridges() (and again only if bridge membership is ever rebuilt at runtime).
# src_index: (system, ts, tgid) -> [(bridge_name, source_member, sibling_members), ...]
# by_system: system -> [(bridge_name, member), ...]   (for the in-band signalling pass)
def index_bridges(_bridges):
    src_index = {}
    by_system = {}
    for _bridge in _bridges:
        _members = _bridges[_bridge]
        for _member in _members:
            src_index.setdefault((_member['SYSTEM'], _member['TS'], _member['TGID']), []).append((_bridge, _member, _members))
            by_system.setdefault(_member['SYSTEM'], []).append((_bridge, _member))
    return src_index, by_system


# Live routing reload (SIGHUP): re-read rules.py and swap the routing in place, with no
# restart -- every system stays connected and calls on unaffected talkgroups carry on.
#
# Safe because the forwarding path looks routing up from BRIDGE_SRC_INDEX /
# BRIDGE_BY_SYSTEM on every packet and holds nothing across packets, and everything
# runs on one asyncio loop: the three globals are replaced between two packets, so a
# packet sees either the old routing or the new, never a mix.
#
# The new rules pass the same checks as at startup (make_bridges / expand_obp_bridges
# call sys.exit on bad rules; here that is caught). If anything fails, the running
# routing is kept untouched and the reason logged. Only BRIDGES/OBP_BRIDGES/UNIT are
# reloaded: systems (hblink.cfg) still need a restart.
#
# Runtime state carries over for a member that exists before and after (same bridge,
# system, slot, TGID and TO_TYPE): ACTIVE, and TIMER -- shortened, never lengthened, if
# its TIMEOUT changed -- so a part-time talkgroup someone just keyed stays up.
def load_rules_module(_path):
    _spec = importlib.util.spec_from_file_location('module.name', _path)
    _module = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_module)
    return _module


def rebuild_bridges(_rules_module, _old_bridges):
    _new = make_bridges(expand_obp_bridges(_rules_module.BRIDGES,
                                           getattr(_rules_module, 'OBP_BRIDGES', {})))
    _old = {}
    for _bridge, _members in _old_bridges.items():
        for _m in _members:
            _old[(_bridge, _m['SYSTEM'], _m['TS'], _m['TGID'])] = _m
    _kept = 0
    _now = time()
    for _bridge, _members in _new.items():
        for _m in _members:
            _o = _old.get((_bridge, _m['SYSTEM'], _m['TS'], _m['TGID']))
            if _o is None or _o['TO_TYPE'] != _m['TO_TYPE'] or _m['TO_TYPE'] not in ('ON', 'OFF'):
                continue
            _m['ACTIVE'] = _o['ACTIVE']
            if _o['TIMEOUT'] == _m['TIMEOUT']:
                _m['TIMER'] = _o['TIMER']
            else:
                _m['TIMER'] = min(_o['TIMER'], _now + _m['TIMEOUT'])
            _kept += 1
    return _new, _kept


def load_schedules(_rules_module):
    # rules.py's optional SCHEDULES (schedules.py): a bad list is a bad rules file.
    _sched = list(getattr(_rules_module, 'SCHEDULES', []) or [])
    _errs = schedules.check(_sched, {s for s in CONFIG['SYSTEMS'] if CONFIG['SYSTEMS'][s]['ENABLED']})
    if _errs:
        sys.exit('ERROR: SCHEDULES in rules.py: ' + '; '.join(_errs))
    return _sched


def load_blocks(_rules_module):
    # rules.py's optional BLOCKS (blocks.py): a bad list is a bad rules file.
    _blocks = list(getattr(_rules_module, 'BLOCKS', []) or [])
    _errs = blocks.check(_blocks, set(CONFIG['SYSTEMS']))
    if _errs:
        sys.exit('ERROR: BLOCKS in rules.py: ' + '; '.join(_errs))
    return blocks.Table(_blocks)


def load_data_routes(_rules_module):
    # rules.py's optional DATA_ROUTES (data_routes.py): a bad list is a bad rules file.
    _routes = list(getattr(_rules_module, 'DATA_ROUTES', []) or [])
    _servers = {s for s in CONFIG['SYSTEMS'] if CONFIG['SYSTEMS'][s]['MODE'] == 'SERVER'}
    _errs = data_routes.check(_routes, _servers)
    if _errs:
        sys.exit('ERROR: DATA_ROUTES in rules.py: ' + '; '.join(_errs))
    return data_routes.Table(_routes)


def load_priority(_rules_module):
    # rules.py's optional PRIORITY (priority.py): a bad table is a bad rules file.
    _table = getattr(_rules_module, 'PRIORITY', {}) or {}
    _errs = priority.check(_table, set(CONFIG['SYSTEMS']))
    if _errs:
        sys.exit('ERROR: PRIORITY in rules.py: ' + '; '.join(_errs))
    return priority.Table(_table)


def reload_rules(_path=None):
    global BRIDGES, BRIDGE_SRC_INDEX, BRIDGE_BY_SYSTEM, UNIT, SCHEDULES, BLOCKS, DATA_ROUTES, PRIORITY
    _path = _path or cli_args.RULES_FILE
    try:
        _module = load_rules_module(_path)
        _new, _kept = rebuild_bridges(_module, BRIDGES)
        _src, _by = index_bridges(_new)
        _unit = _module.UNIT
        _sched = load_schedules(_module)
        _blocks = load_blocks(_module)
        _droutes = load_data_routes(_module)
        _prio = load_priority(_module)
    except SystemExit as _exc:
        logger.error('(ROUTER) RULES RELOAD FAILED: %s -- keeping the previous rules', _exc)
        return False
    except Exception as _exc:
        logger.error('(ROUTER) RULES RELOAD FAILED: %s: %s -- keeping the previous rules',
                     type(_exc).__name__, _exc)
        return False
    BRIDGES, BRIDGE_SRC_INDEX, BRIDGE_BY_SYSTEM, UNIT, SCHEDULES, BLOCKS = _new, _src, _by, _unit, _sched, _blocks
    DATA_ROUTES, PRIORITY = _droutes, _prio
    logger.info('(ROUTER) RULES RELOADED from %s: %s bridges, %s members, %s timers carried over, %s schedules, %s blocks, %s data routes',
                _path, len(_new), sum(len(_m) for _m in _new.values()), _kept, len(_sched), len(_blocks), len(_droutes))
    apply_schedules(time())               # a window already open takes effect now, not next pass
    if report_server is not None:
        try:
            report_server.send_bridge()
        except Exception:
            pass
    return True


# Run this every minute for rule timer updates
def apply_schedules(_now):
    # SCHEDULES (schedules.py): while a window is open, hold its part-time member ACTIVE
    # with TIMER at least the window's end. Runs before the timeouts in each pass, so a
    # keyup in the window (TIMER = now + TIMEOUT) never lets it lapse early; afterwards
    # the member is plain part time, dropping TIMEOUT after the last keyup. True: a member
    # was switched on.
    _changed = False
    for _s in SCHEDULES:
        try:
            _end = schedules.window_end(_s, _now)
        except Exception as _exc:
            logger.error('(ROUTER) SCHEDULE %s skipped: %s: %s', _s.get('NAME') or _s.get('TGID'), type(_exc).__name__, _exc)
            continue
        if _end is None:
            continue
        _tgid = bytes_3(_s['TGID'])
        for _bridge in BRIDGES:
            for _system in BRIDGES[_bridge]:
                if (_system['SYSTEM'] != _s['SYSTEM'] or _system['TS'] != _s['TS']
                        or _system['TGID'] != _tgid or _system['TO_TYPE'] != 'ON'):
                    continue
                if not _system['ACTIVE']:
                    _system['ACTIVE'] = True
                    _system['TIMER'] = _end
                    _changed = True
                    logger.info('(ROUTER) Conference Bridge SCHEDULE: ACTIVATE System: %s, Bridge: %s, TS: %s, TGID: %s, until %s (%s)',
                                _system['SYSTEM'], _bridge, _system['TS'], _s['TGID'],
                                datetime.fromtimestamp(_end, timezone.utc).strftime('%Y-%m-%d %H:%M UTC'), _s.get('NAME', ''))
                elif _system['TIMER'] < _end:
                    _system['TIMER'] = _end
    return _changed


def rule_timer_loop():
    global UNIT_MAP
    logger.debug('(ROUTER) routerHBP Rule timer loop started')
    _now = time()
    _changed = apply_schedules(_now)

    for _bridge in BRIDGES:
        for _system in BRIDGES[_bridge]:
            if _system['TO_TYPE'] == 'ON':
                if _system['ACTIVE'] == True:
                    if _system['TIMER'] < _now:
                        sys_obj = systems.get(_system['SYSTEM'])
                        _st = sys_obj.STATUS[_system['TS']] if sys_obj else None
                        if _st and not _st['RX_TERMINATED'] and _st['RX_TGID'] == _system['TGID']:
                            _system['TIMER'] = _now + _system['TIMEOUT']
                            logger.info('(ROUTER) Conference Bridge TIMEOUT deferred (call in progress): System: %s, Bridge: %s, TS: %s, TGID: %s', _system['SYSTEM'], _bridge, _system['TS'], int_id(_system['TGID']))
                        else:
                            _system['ACTIVE'] = False
                            _changed = True
                            logger.info('(ROUTER) Conference Bridge TIMEOUT: DEACTIVATE System: %s, Bridge: %s, TS: %s, TGID: %s', _system['SYSTEM'], _bridge, _system['TS'], int_id(_system['TGID']))
                    else:
                        timeout_in = _system['TIMER'] - _now
                        logger.debug('(ROUTER) Conference Bridge ACTIVE (ON timer running): System: %s Bridge: %s, TS: %s, TGID: %s, Timeout in: %.2fs,', _system['SYSTEM'], _bridge, _system['TS'], int_id(_system['TGID']),  timeout_in)
                elif _system['ACTIVE'] == False:
                    logger.debug('(ROUTER) Conference Bridge INACTIVE (no change): System: %s Bridge: %s, TS: %s, TGID: %s', _system['SYSTEM'], _bridge, _system['TS'], int_id(_system['TGID']))
            elif _system['TO_TYPE'] == 'OFF':
                if _system['ACTIVE'] == False:
                    if _system['TIMER'] < _now:
                        _system['ACTIVE'] = True
                        _changed = True
                        logger.info('(ROUTER) Conference Bridge TIMEOUT: ACTIVATE System: %s, Bridge: %s, TS: %s, TGID: %s', _system['SYSTEM'], _bridge, _system['TS'], int_id(_system['TGID']))
                    else:
                        timeout_in = _system['TIMER'] - _now
                        logger.debug('(ROUTER) Conference Bridge INACTIVE (OFF timer running): System: %s Bridge: %s, TS: %s, TGID: %s, Timeout in: %.2fs,', _system['SYSTEM'], _bridge, _system['TS'], int_id(_system['TGID']),  timeout_in)
                elif _system['ACTIVE'] == True:
                    logger.debug('(ROUTER) Conference Bridge ACTIVE (no change): System: %s Bridge: %s, TS: %s, TGID: %s', _system['SYSTEM'], _bridge, _system['TS'], int_id(_system['TGID']))
            else:
                logger.debug('(ROUTER) Conference Bridge NO ACTION: System: %s, Bridge: %s, TS: %s, TGID: %s', _system['SYSTEM'], _bridge, _system['TS'], int_id(_system['TGID']))

    _then = _now - CONFIG['GLOBAL'].get('UNIT_TIME', 60)
    remove_list = []
    for unit in UNIT_MAP:
        if UNIT_MAP[unit][1] < (_then):
            remove_list.append(unit)

    for unit in remove_list:
        del UNIT_MAP[unit]

    logger.debug('Removed unit(s) %s from UNIT_MAP', remove_list)

    # Push bridge state when something changed; the periodic reporting loop
    # covers the rest so we don't need to send on every no-op pass.
    if _changed and CONFIG['REPORTS']['REPORT'] and report_server:
        report_server.send_bridge()


# run this every 10 seconds to trim orphaned stream ids
def stream_trimmer_loop():
    # Runs once a second -- intentionally silent per-pass; it only logs when it
    # actually times out a stream.
    _now = time()
    trim_blocked(_now)
    trim_data(_now)
    trim_denied(_now)

    for system in systems:
        # HBP systems, server and outbound
        if CONFIG['SYSTEMS'][system]['MODE'] != 'OPENBRIDGE':
            for slot in range(1,3):
                _slot  = systems[system].STATUS[slot]

                # RX slot check -- time out a stream with no audio for STREAM_TIMEOUT
                if not _slot['RX_TERMINATED'] and _slot['RX_TIME'] <  _now - STREAM_TIMEOUT:
                    logger.info('(%s) *TIME OUT*  RX STREAM ID: %s SUB: %s TGID %s, TS %s, Duration: %.2f', \
                        system, int_id(_slot['RX_STREAM_ID']), int_id(_slot['RX_RFS']), int_id(_slot['RX_TGID']), slot, _slot['RX_TIME'] - _slot['RX_START'])
                    systems[system]._end_slot_stream(slot)

                # TX slot check
                if not _slot['TX_TERMINATED'] and _slot['TX_TIME'] <  _now - STREAM_TIMEOUT:
                    _slot['TX_TERMINATED'] = True
                    logger.info('(%s) *TIME OUT*  TX STREAM ID: %s SUB: %s TGID %s, TS %s, Duration: %.2f', \
                        system, int_id(_slot['TX_STREAM_ID']), int_id(_slot['TX_RFS']), int_id(_slot['TX_TGID']), slot, _slot['TX_TIME'] - _slot['TX_START'])
                    if CONFIG['REPORTS']['REPORT']:
                        systems[system]._report.send_bridge_event('GROUP VOICE,END,TX,{},{},{},{},{},{},{:.2f}'.format(system, int_id(_slot['TX_STREAM_ID']), int_id(_slot['TX_PEER']), int_id(_slot['TX_RFS']), slot, int_id(_slot['TX_TGID']), _slot['TX_TIME'] - _slot['TX_START']).encode(encoding='utf-8', errors='ignore'))

        # OBP systems
        # We can't delete items from a dictionary that's being iterated, so build a removal list first
        if CONFIG['SYSTEMS'][system]['MODE'] == 'OPENBRIDGE':
            remove_list = []
            for stream_id in systems[system].STATUS:
                if systems[system].STATUS[stream_id]['LAST'] < _now - STREAM_TIMEOUT:
                    remove_list.append(stream_id)
            for stream_id in remove_list:
                if stream_id in systems[system].STATUS:
                    _stream = systems[system].STATUS[stream_id]
                    _sysconfig = CONFIG['SYSTEMS'][system]
                    # Only a stream that never saw its terminator (still ACTIVE) timed out
                    # and needs an END here; a terminated one already reported its END
                    # (with any RSSI) when the terminator arrived.
                    if systems[system].STATUS[stream_id]['ACTIVE']:
                        logger.info('(%s) *TIME OUT*   STREAM ID: %s SUB: %s PEER: %s TYPE: %s DST ID: %s TS 1 Duration: %.2f', \
                        system, int_id(stream_id), get_alias(int_id(_stream['RFS']), subscriber_ids), get_alias(int_id(_stream.get('PEER', _sysconfig['NETWORK_ID'])), peer_ids), _stream['TYPE'], get_alias(int_id(_stream['DST']), talkgroup_ids), _stream['LAST'] - _stream['START'])
                        if CONFIG['REPORTS']['REPORT']:
                            if _stream['TYPE'] == 'GROUP':
                                systems[system]._report.send_bridge_event('GROUP VOICE,END,RX,{},{},{},{},{},{},{:.2f}{}'.format(system, int_id(stream_id), int_id(_stream.get('PEER', _sysconfig['NETWORK_ID'])), int_id(_stream['RFS']), 1, int_id(_stream['DST']), _stream['LAST'] - _stream['START'], event_extras('', loss_code_pct(_stream.get('RX_LOSS', 0)))).encode(encoding='utf-8', errors='ignore'))
                            elif _stream['TYPE'] == 'UNIT':
                                systems[system]._report.send_bridge_event('UNIT VOICE,END,RX,{},{},{},{},{},{},{:.2f}'.format(system, int_id(stream_id), int_id(_stream.get('PEER', _sysconfig['NETWORK_ID'])), int_id(_stream['RFS']), 1, int_id(_stream['DST']), _stream['LAST'] - _stream['START']).encode(encoding='utf-8', errors='ignore'))
                    removed = systems[system].STATUS.pop(stream_id)
                else:
                    logger.error('(%s) Attemped to remove OpenBridge Stream ID %s not in the Stream ID list: %s', system, int_id(stream_id), [id for id in systems[system].STATUS])

# ---- per-stream voice loss ----
# Loss is measured where real sequence numbers exist -- ipsc2hbp (the repeater's IPSC
# RTP sequence) and cc2obp (the CC-CC RTP sequence, then the c-Bridge's own figure) --
# and arrives in the DMRD BER byte as a loss code: 0 = not measured, else
# 1 + 10 x percent (0.1 % steps, 255 = 25.4 % or more). Read only where the sender uses
# that convention (LOSS_IN_BER on an HBP server system, RSSI_TRAILER on OpenBridge);
# elsewhere the byte is a real bit error rate (MMDVM). Frames between forwarders are
# renumbered, so hblink3 can't measure loss itself.
def loss_code_pct(_code):
    return '{:.1f}'.format((_code - 1) / 10.0) if _code else ''

# Optional trailing CSV fields of a stream event, after the duration:
# rssi, loss, loss_src -- trailing empty fields dropped, so an event with none
# of them reads exactly as before.
def event_extras(*_fields):
    _f = list(_fields)
    while _f and not _f[-1]:
        _f.pop()
    return ''.join(',' + x for x in _f)


# ---- blocked source IDs (rules.py BLOCKS, blocks.py) ----
# Checked on every frame a system receives, before anything else in the routing core: a
# stream from a blocked ID is held in the router's BLOCKED table for its whole length and
# never handed to a target, so it reaches no other system. A stream already being routed
# when its block arrives (a reload mid-call) stops there; its RX state times out as usual.
# A blocked stream stays blocked to its end, even if the block lifts meanwhile.
#
# Reported as a 'stream_blocked' event (phase start / end), never as a call: the call
# event vocabulary treats an unknown action as an END, and a blocked key-up is not a call.
BLOCKED_TIMEOUT = 5.0        # seconds without a frame before a blocked stream is closed


def check_blocked(_router, _peer_id, _rf_src, _dst_id, _slot, _call_type, _frame_type, _dtype_vseq, _stream_id):
    if _call_type not in ('group', 'unit'):
        return False
    _held = _router.BLOCKED.get(_stream_id)
    if _held is None:
        if not BLOCKS:
            return False
        _now = time()
        _rule = BLOCKS.match(_router._system, int_id(_rf_src), _now)
        if _rule is None:
            return False
        _held = _router.BLOCKED[_stream_id] = {
            'RULE': _rule, 'START': _now, 'LAST': _now, 'PEER': _peer_id, 'RFS': _rf_src,
            'DST': _dst_id, 'SLOT': _slot, 'TYPE': 'UNIT' if _call_type == 'unit' else 'GROUP'}
        logger.info('(%s) *CALL BLOCKED* STREAM ID: %s SUB: %s (%s) %s %s, TS %s, BLOCK %s',
                    _router._system, int_id(_stream_id), get_alias(_rf_src, subscriber_ids), int_id(_rf_src),
                    'UNIT' if _call_type == 'unit' else 'TGID', int_id(_dst_id), _slot, _rule)
        report_blocked(_router, _stream_id, _held, 'start')
    else:
        _held['LAST'] = time()
    if _frame_type == HBPF_DATA_SYNC and _dtype_vseq == HBPF_SLT_VTERM:
        _router.BLOCKED.pop(_stream_id, None)
        logger.info('(%s) *BLOCKED CALL END* STREAM ID: %s SUB: %s, Duration: %.2f',
                    _router._system, int_id(_stream_id), int_id(_rf_src), _held['LAST'] - _held['START'])
        report_blocked(_router, _stream_id, _held, 'end')
    return True


def report_blocked(_router, _stream_id, _held, _phase, _why='terminator'):
    if not CONFIG['REPORTS']['REPORT'] or _router._report is None:
        return
    _evt = {'type': 'stream_blocked', 'phase': _phase,
            'call_type': _held['TYPE'] + ' VOICE', 'trx': 'RX', 'system': _router._system,
            'stream_id': int_id(_stream_id), 'peer': int_id(_held['PEER']), 'src': int_id(_held['RFS']),
            'slot': _held['SLOT'], 'dst': int_id(_held['DST']), 'block': _held['RULE']}
    if _phase == 'end':
        _evt['duration'] = round(_held['LAST'] - _held['START'], 2)
        _evt['why'] = _why
    try:
        _router._report.send_blocked(_evt)
    except Exception:
        logger.exception('(REPORT) blocked-call event not sent')


def trim_blocked(_now):
    # Close blocked streams that stopped without a terminator (stream_trimmer_loop).
    for _name, _router in systems.items():
        _blocked = getattr(_router, 'BLOCKED', None)
        if not _blocked:
            continue
        for _sid in [k for k, v in _blocked.items() if v['LAST'] < _now - BLOCKED_TIMEOUT]:
            _held = _blocked.pop(_sid)
            logger.info('(%s) *BLOCKED CALL TIME OUT* STREAM ID: %s SUB: %s, Duration: %.2f',
                        _name, int_id(_sid), int_id(_held['RFS']), _held['LAST'] - _held['START'])
            report_blocked(_router, _sid, _held, 'end', 'timeout')


# ---- one-way data routes (rules.py DATA_ROUTES, data_routes.py) ----
# A data call to a routed destination is handed, frame for frame and unchanged, to the
# one SERVER system named (a data service logged in there) and to nothing else: it never
# enters the conference bridges, the private-call map or the in-band signalling. Data has
# no terminator, so a stream ends after DATA_TIMEOUT seconds without a frame. Reported as
# ordinary stream events with call type 'GROUP DATA' / 'UNIT DATA', so the monitor can
# tell data from voice.
DATA_TIMEOUT = 2.0
# Reply path: where each radio last sent a routed data call from (radio ID -> system,
# slot, service, time), kept REPLY_TIME seconds. A position-reporting radio refreshes it
# with every report; a MOTOTRBO radio at least with its ARS registration (~30 min).
REPLY_TIME = 3600
REPLY_BUSY_S = 1.0              # a slot that carried another stream this recently is busy
DATA_REPLY = {}


def is_data_frame(_frame_type, _dtype_vseq):
    # A data-sync frame that is not a voice LC header or terminator: CSBK (preamble),
    # data header, rate 1/2, 3/4 or 1 data blocks, and the like.
    return _frame_type == HBPF_DATA_SYNC and _dtype_vseq not in (HBPF_SLT_VHEAD, HBPF_SLT_VTERM)


def route_data(_router, _peer_id, _rf_src, _dst_id, _slot, _call_type, _frame_type, _dtype_vseq, _stream_id, _data):
    if _call_type not in ('group', 'unit'):
        return False
    _held = _router.DATA_STREAMS.get(_stream_id)
    if _held is not None and _held.get('REPLY'):
        return reply_data(_router, _rf_src, _dst_id, _slot, _call_type, _frame_type, _dtype_vseq, _stream_id, _data)
    if _held is None:
        if not DATA_ROUTES:
            return False
        if _router._system in DATA_ROUTES.services():
            if _call_type == 'unit' and is_data_frame(_frame_type, _dtype_vseq):
                return reply_data(_router, _rf_src, _dst_id, _slot, _call_type, _frame_type, _dtype_vseq,
                                  _stream_id, _data)
            return False
        _to = DATA_ROUTES.match(_router._system, int_id(_dst_id), _call_type, _slot)
        if _to is None:
            return False
        _now = time()
        DATA_REPLY[int_id(_rf_src)] = {'SYSTEM': _router._system, 'SLOT': _slot, 'SERVICE': _to, 'TIME': _now}
        _held = _router.DATA_STREAMS[_stream_id] = {
            'TO': _to, 'START': _now, 'LAST': _now, 'PEER': _peer_id, 'RFS': _rf_src,
            'DST': _dst_id, 'SLOT': _slot, 'FRAMES': 0,
            'TYPE': 'UNIT DATA' if _call_type == 'unit' else 'GROUP DATA'}
        logger.info('(%s) *DATA ROUTED* STREAM ID: %s SUB: %s (%s) %s %s, TS %s -> %s',
                    _router._system, int_id(_stream_id), get_alias(_rf_src, subscriber_ids), int_id(_rf_src),
                    'UNIT' if _call_type == 'unit' else 'TGID', int_id(_dst_id), _slot, _to)
        report_data(_router, _stream_id, _held, 'START')
    _held['LAST'] = time()
    _held['FRAMES'] += 1
    _target = systems.get(_held['TO'])
    if _target is not None:
        _target.send_system(_data)
    return True


def reply_data(_router, _rf_src, _dst_id, _slot, _call_type, _frame_type, _dtype_vseq, _stream_id, _data):
    # A data service's private data call to a radio (rules.py DATA_ROUTES reply path): to
    # the system and slot the radio last sent routed data from, frame for frame, the slot
    # bit set to that slot. Never bridged, never anywhere else: a radio not heard within
    # REPLY_TIME, heard through another service, or a busy slot drops the call (the
    # service sends again).
    _held = _router.DATA_STREAMS.get(_stream_id)
    _now = time()
    if _held is None:
        _radio = int_id(_dst_id)
        _where = DATA_REPLY.get(_radio)
        _why = None
        if _where is None or _where['TIME'] < _now - REPLY_TIME:
            _why = 'radio not heard within {} s'.format(REPLY_TIME)
        elif _where['SERVICE'] != _router._system:
            _why = 'radio last heard through {}'.format(_where['SERVICE'])
        elif _where['SYSTEM'] not in systems:
            _why = 'system {} gone'.format(_where['SYSTEM'])
        else:
            _st = getattr(systems[_where['SYSTEM']], 'STATUS', {}).get(_where['SLOT'])
            if _st and ((_st['RX_TIME'] > _now - REPLY_BUSY_S and _st['RX_STREAM_ID'] != _stream_id)
                        or (_st['TX_TIME'] > _now - REPLY_BUSY_S and _st['TX_STREAM_ID'] != _stream_id)):
                _why = '{} TS{} busy'.format(_where['SYSTEM'], _where['SLOT'])
        _held = _router.DATA_STREAMS[_stream_id] = {
            'REPLY': True, 'TO': None if _why else _where['SYSTEM'], 'SLOT': _where['SLOT'] if _where else _slot,
            'START': _now, 'LAST': _now, 'PEER': b'', 'RFS': _rf_src, 'DST': _dst_id, 'FRAMES': 0,
            'TYPE': 'UNIT DATA'}
        if _why:
            logger.info('(%s) *DATA REPLY DROPPED* STREAM ID: %s SUB: %s -> UNIT %s: %s', _router._system,
                        int_id(_stream_id), int_id(_rf_src), _radio, _why)
        else:
            logger.info('(%s) *DATA REPLY* STREAM ID: %s SUB: %s -> UNIT %s (%s), %s TS%s', _router._system,
                        int_id(_stream_id), int_id(_rf_src), _radio, get_alias(_dst_id, subscriber_ids),
                        _where['SYSTEM'], _where['SLOT'])
            report_reply(_router, _stream_id, _held, 'START')
    _held['LAST'] = _now
    _held['FRAMES'] += 1
    _target = systems.get(_held['TO']) if _held['TO'] else None
    if _target is not None:
        _out = bytearray(_data)
        _out[15] = (_out[15] & 0x7F) | (0x80 if _held['SLOT'] == 2 else 0)
        _target.send_system(bytes(_out))
    return True


def report_reply(_router, _stream_id, _held, _action):
    # A data service's call that went out to a repeater (the reply path): a TX leg on that
    # repeater's system, as a bridged call's, so the monitor can show what a data service
    # put on the air. A dropped reply never went out and is not reported. peer = the
    # service's own radio ID (the call's origin).
    if not CONFIG['REPORTS']['REPORT'] or _router._report is None or not _held.get('TO'):
        return
    _csv = 'UNIT DATA,{},TX,{},{},{},{},{},{}'.format(
        _action, _held['TO'], int_id(_stream_id), int_id(_held['RFS']), int_id(_held['RFS']),
        _held['SLOT'], int_id(_held['DST']))
    if _action == 'END':
        _csv += ',{:.2f}'.format(_held['LAST'] - _held['START'])
    try:
        _router._report.send_bridge_event(_csv.encode(encoding='utf-8', errors='ignore'))
    except Exception:
        logger.exception('(REPORT) data reply event not sent')


def report_data(_router, _stream_id, _held, _action):
    if not CONFIG['REPORTS']['REPORT'] or _router._report is None:
        return
    _csv = '{},{},RX,{},{},{},{},{},{}'.format(
        _held['TYPE'], _action, _router._system, int_id(_stream_id), int_id(_held['PEER']),
        int_id(_held['RFS']), _held['SLOT'], int_id(_held['DST']))
    if _action == 'END':
        _csv += ',{:.2f}'.format(_held['LAST'] - _held['START'])
    try:
        _router._report.send_bridge_event(_csv.encode(encoding='utf-8', errors='ignore'))
    except Exception:
        logger.exception('(REPORT) data-call event not sent')


def trim_data(_now):
    # Close data streams quiet for DATA_TIMEOUT (stream_trimmer_loop).
    for _name, _router in systems.items():
        _streams = getattr(_router, 'DATA_STREAMS', None)
        if not _streams:
            continue
        for _sid in [k for k, v in _streams.items() if v['LAST'] < _now - DATA_TIMEOUT]:
            _held = _streams.pop(_sid)
            if _held.get('REPLY'):              # logged at its start; not a received call
                report_reply(_router, _sid, _held, 'END')
                continue
            logger.info('(%s) *DATA END* STREAM ID: %s SUB: %s -> %s, %s frames, Duration: %.2f',
                        _name, int_id(_sid), int_id(_held['RFS']), _held['TO'], _held['FRAMES'],
                        _held['LAST'] - _held['START'])
            report_data(_router, _sid, _held, 'END')


# ---- calls a repeater did not get (contention and priority) ----
# A network voice call kept off a repeater's timeslot, or cut there, because of another
# talkgroup. One 'stream_denied' event per call and repeater, sent once it is over: how
# long it was kept off, why, which talkgroup had the slot, and whether the repeater got
# the rest of it after all ('joined'). Never a stream event: nothing was transmitted.
#   busy         another talkgroup's network call was on the slot
#   local        a radio was keyed into the repeater on another talkgroup
#   hold         another talkgroup's hang time
#   muted        a more important talkgroup was there within PRIORITY's MUTE
#   interrupted  it was on the air, and an emergency call cut it
#   gap          an emergency call that ended within the silence before it
GAP_GUARD = 1.0              # an interruption's mute outlasts its gap by this, even with MUTE 0
DENIED_TIMEOUT = 2.0         # seconds without a frame before a denied call is over


def is_voice_frame(_frame_type, _dtype_vseq):
    return _frame_type in (HBPF_VOICE, HBPF_VOICE_SYNC) or (
        _frame_type == HBPF_DATA_SYNC and _dtype_vseq == HBPF_SLT_VHEAD)


def close_denied(_router, _key, _joined):
    _d = _router.DENIED.pop(_key, None)
    if _d is None:
        return
    _slot, _stream_id = _key
    if _joined and _d['WHY'] == 'gap':
        return                      # an emergency call that waited out its own gap
    _secs = _d['LAST'] - _d['START']
    logger.info('(%s) *CALL NOT CARRIED* STREAM ID: %s SUB: %s TGID %s, TS %s, %s by TGID %s, %.2f s%s',
                _router._system, int_id(_stream_id), int_id(_d['RFS']), int_id(_d['DST']), _slot,
                _d['WHY'], int_id(_d['BY']), _secs, ', then joined' if _joined else '')
    if not CONFIG['REPORTS']['REPORT'] or _router._report is None:
        return
    try:
        _router._report.send_denied({
            'type': 'stream_denied', 'system': _router._system, 'stream_id': int_id(_stream_id),
            'peer': int_id(_d['PEER']), 'src': int_id(_d['RFS']), 'slot': _slot,
            'dst': int_id(_d['DST']), 'why': _d['WHY'], 'by': int_id(_d['BY']),
            'duration': round(_secs, 2), 'joined': _joined})
    except Exception:
        logger.exception('(REPORT) denied-call event not sent')


def trim_denied(_now):
    for _router in systems.values():
        _denied = getattr(_router, 'DENIED', None)
        if _denied:
            for _key in [k for k, v in _denied.items() if v['LAST'] < _now - DENIED_TIMEOUT]:
                close_denied(_router, _key, False)


class routerOBP(OPENBRIDGE):

    def __init__(self, _name, _config, _report):
        OPENBRIDGE.__init__(self, _name, _config, _report)
        self.name = _name
        self.STATUS = {}
        self.BLOCKED = {}           # stream id -> a blocked stream (check_blocked)
        self.DATA_STREAMS = {}      # stream id -> a data call being handed to a data service (route_data)
        
        # list of self._targets for unit (subscriber, private) calls
        self._targets = []

    def group_received(self, _peer_id, _rf_src, _dst_id, _seq, _slot, _frame_type, _dtype_vseq, _stream_id, _data):
        pkt_time = time()
        dmrpkt = _data[20:53]
        _bits = _data[15]

        # A subscriber heard over an OpenBridge in rules.UNIT (a link between our own
        # servers) is reachable for private calls that way (ve7cnc fork).
        if self._system in UNIT:
            UNIT_MAP[_rf_src] = (self.name, pkt_time)

        # Is this a new call stream?
        if (_stream_id not in self.STATUS):
            # This is a new call stream
            self.STATUS[_stream_id] = {
                'START':     pkt_time,
                'CONTENTION':False,
                'RFS':       _rf_src,
                'PEER':      _peer_id,      # remember source peer so the timeout-cleanup report matches START
                'TYPE':      'GROUP',
                'DST':       _dst_id,
                'ACTIVE':    True,
                'RX_UPD':    0.0,
                'RX_LOSS':   0,            # latest loss code from the sender (see loss_code_pct)
            }

            # If we can, use the LC from the voice header as to keep all options intact
            if _frame_type == HBPF_DATA_SYNC and _dtype_vseq == HBPF_SLT_VHEAD:
                decoded = decode.voice_head_term(dmrpkt)
                self.STATUS[_stream_id]['LC'] = decoded['LC']

            # If we don't have a voice header then don't wait to decode the Embedded LC
            # just make a new one from the HBP header. This is good enough, and it saves lots of time
            else:
                self.STATUS[_stream_id]['LC'] = LC_OPT + _dst_id + _rf_src


            logger.info('(%s) *GROUP CALL START* OBP STREAM ID: %s SUB: %s (%s) PEER: %s (%s) TGID %s (%s), TS %s', \
                    self._system, int_id(_stream_id), get_alias(_rf_src, subscriber_ids), int_id(_rf_src), get_alias(_peer_id, peer_ids), int_id(_peer_id), get_alias(_dst_id, talkgroup_ids), int_id(_dst_id), _slot)
            if CONFIG['REPORTS']['REPORT']:
                self._report.send_bridge_event('GROUP VOICE,START,RX,{},{},{},{},{},{}'.format(self._system, int_id(_stream_id), int_id(_peer_id), int_id(_rf_src), _slot, int_id(_dst_id)).encode(encoding='utf-8', errors='ignore'))

        self.STATUS[_stream_id]['LAST'] = pkt_time

        # Running loss from the sender (cc2obp: the CC-CC leg), with a live report about
        # once a second during voice
        _st = self.STATUS[_stream_id]
        if self._config['RSSI_TRAILER'] and len(_data) > 53 and _data[53]:
            _st['RX_LOSS'] = _data[53]
        if _frame_type in (HBPF_VOICE, HBPF_VOICE_SYNC):
            if CONFIG['REPORTS']['REPORT'] and pkt_time - _st['RX_UPD'] >= LIVE_UPDATE_SECS:
                _st['RX_UPD'] = pkt_time
                self._report.send_bridge_event('GROUP VOICE,UPDATE,RX,{},{},{},{},{},{},{:.2f}{}'.format(self._system, int_id(_stream_id), int_id(_peer_id), int_id(_rf_src), _slot, int_id(_dst_id), pkt_time - _st['START'], event_extras('', loss_code_pct(_st['RX_LOSS']))).encode(encoding='utf-8', errors='ignore'))


        # Hand each active target the frame; the target system applies its own
        # admission/contention policy and egress framing (see bridge_group).
        _src_lc = self.STATUS[_stream_id]['LC']
        for _bridge, _system, _members in BRIDGE_SRC_INDEX.get((self._system, _slot, _dst_id), ()):
            if _system['ACTIVE'] == True:
                for _target in _members:
                    if (_target['SYSTEM'] != self._system) and (_target['ACTIVE']):
                        systems[_target['SYSTEM']].bridge_group(
                            self, _bridge, _target, _system['TS'], _src_lc, b'\x00\x00',
                            _peer_id, _rf_src, _dst_id, _stream_id, _slot,
                            _frame_type, _dtype_vseq, _data, pkt_time)


        # Final actions - Is this a voice terminator?
        if (_frame_type == HBPF_DATA_SYNC) and (_dtype_vseq == HBPF_SLT_VTERM):
            call_duration = pkt_time - self.STATUS[_stream_id]['START']
            # End-of-call RSSI on the terminator's BER/RSSI trailer (RSSI_TRAILER peers
            # only, e.g. cc2obp relaying the c-Bridge's B-off); '' when not reported.
            _rssi = '{:.1f}'.format(-_data[54]) if len(_data) > 54 and _data[54] else ''
            # Loss: the terminator carries the upstream's own figure (cc2obp relays the
            # c-Bridge's B-off LOSS), already folded into RX_LOSS above.
            _loss = loss_code_pct(self.STATUS[_stream_id]['RX_LOSS'])
            _loss_src = 'c-bridge' if self._config['RSSI_TRAILER'] and len(_data) > 53 and _data[53] else ''
            logger.info('(%s) *GROUP CALL END*   STREAM ID: %s SUB: %s (%s) PEER: %s (%s) TGID %s (%s), TS %s, Duration: %.2f%s%s', \
                    self._system, int_id(_stream_id), get_alias(_rf_src, subscriber_ids), int_id(_rf_src), get_alias(_peer_id, peer_ids), int_id(_peer_id), get_alias(_dst_id, talkgroup_ids), int_id(_dst_id), _slot, call_duration, ', RSSI: {} dBm'.format(_rssi) if _rssi else '', ', Loss: {}%{}'.format(_loss, ' (c-Bridge)' if _loss_src else '') if _loss else '')
            if CONFIG['REPORTS']['REPORT']:
               self._report.send_bridge_event('GROUP VOICE,END,RX,{},{},{},{},{},{},{:.2f}{}'.format(self._system, int_id(_stream_id), int_id(_peer_id), int_id(_rf_src), _slot, int_id(_dst_id), call_duration, event_extras(_rssi, _loss, _loss_src)).encode(encoding='utf-8', errors='ignore'))
            self.STATUS[_stream_id]['ACTIVE'] = False
            logger.debug('(%s) OpenBridge sourced call stream end, remove terminated Stream ID: %s', self._system, int_id(_stream_id))


    # Contention-log gate (source side): log a target-contention message once per
    # source stream. Called by an HBP target's bridge_group.
    def should_log_contention(self, _stream_id, _slot, _frame_type, _dtype_vseq):
        if self.STATUS[_stream_id]['CONTENTION'] == False:
            self.STATUS[_stream_id]['CONTENTION'] = True
            return True
        return False

    # Forward a bridged group frame INTO this OpenBridge (this system is the
    # target). OpenBridge carries unlimited concurrent streams (keyed by stream
    # id), is effectively TS1, and carries no BER/RSSI trailer -- unless this
    # system sets RSSI_TRAILER, a private extension for peers that expect the
    # Homebrew 55-byte body (e.g. cc2obp, which forwards RSSI to a c-Bridge).
    def bridge_group(self, _src, _bridge, _target, _src_ts, _src_lc, _ber_rssi,
                     _peer_id, _rf_src, _dst_id, _stream_id, _slot,
                     _frame_type, _dtype_vseq, _data, _pkt_time):
        _bits = _data[15]
        _dmrpkt = _data[20:53]
        _target_status = self.STATUS
        # Is this a new call stream on the target?
        if (_stream_id not in _target_status):
            _target_status[_stream_id] = {
                'START':     _pkt_time,
                'CONTENTION':False,
                'RFS':       _rf_src,
                'TYPE':      'GROUP',
                'DST':       _dst_id,
                'ACTIVE':    True
            }
            # Generate LCs (full and EMB) for the TX stream
            dst_lc = b''.join([_src_lc[0:3], _target['TGID'], _rf_src])
            _target_status[_stream_id]['H_LC'], _target_status[_stream_id]['T_LC'], _target_status[_stream_id]['EMB_LC'] = gen_lcs(dst_lc)
            logger.info('(%s) Conference Bridge: %s, Call Bridged to OBP System: %s TS: %s, TGID: %s', _src._system, _bridge, _target['SYSTEM'], _target['TS'], int_id(_target['TGID']))
            if CONFIG['REPORTS']['REPORT']:
                self._report.send_bridge_event('GROUP VOICE,START,TX,{},{},{},{},{},{}'.format(_target['SYSTEM'], int_id(_stream_id), int_id(_peer_id), int_id(_rf_src), _target['TS'], int_id(_target['TGID'])).encode(encoding='utf-8', errors='ignore'))

        # Record the time of this packet so we can later identify a stale stream
        _target_status[_stream_id]['LAST'] = _pkt_time
        # Clear the TS bit -- all OpenBridge streams are effectively on TS1
        _tmp_bits = _bits & ~(1 << 7)
        _tmp_data = b''.join([_data[:8], _target['TGID'], _data[11:15], _tmp_bits.to_bytes(1, 'big'), _data[16:20]])
        _dmrpkt = embed_lc(_dmrpkt, _frame_type, _dtype_vseq, _target_status[_stream_id]['H_LC'], _target_status[_stream_id]['T_LC'], _target_status[_stream_id]['EMB_LC'])
        # On the voice terminator, finalize the target stream and report the call end
        if _frame_type == HBPF_DATA_SYNC and _dtype_vseq == HBPF_SLT_VTERM and CONFIG['REPORTS']['REPORT']:
            call_duration = _pkt_time - _target_status[_stream_id]['START']
            _target_status[_stream_id]['ACTIVE'] = False
            self._report.send_bridge_event('GROUP VOICE,END,TX,{},{},{},{},{},{},{:.2f}'.format(_target['SYSTEM'], int_id(_stream_id), int_id(_peer_id), int_id(_rf_src), _target['TS'], int_id(_target['TGID']), call_duration).encode(encoding='utf-8', errors='ignore'))
        _tmp_data = b''.join([_tmp_data, _dmrpkt])
        if self._config['RSSI_TRAILER']:
            _tmp_data = b''.join([_tmp_data, _ber_rssi if len(_ber_rssi) == 2 else b'\x00\x00'])
        self.send_system(_tmp_data)
        # Drop the target stream on the terminator (the trimmer also cleans up)
        if _frame_type == HBPF_DATA_SYNC and _dtype_vseq == HBPF_SLT_VTERM and _stream_id in _target_status:
            _target_status.pop(_stream_id)

    def unit_received(self, _peer_id, _rf_src, _dst_id, _seq, _slot, _frame_type, _dtype_vseq, _stream_id, _data):
        global UNIT_MAP
        pkt_time = time()
        dmrpkt = _data[20:53]
        _bits = _data[15]
 
        # Make/update this unit in the UNIT_MAP cache
        UNIT_MAP[_rf_src] = (self.name, pkt_time)
        
        
        # Is this a new call stream?
        if (_stream_id not in self.STATUS):
            # This is a new call stream
            self.STATUS[_stream_id] = {
                'START':     pkt_time,
                'CONTENTION':False,
                'RFS':       _rf_src,
                'PEER':      _peer_id,      # remember source peer so the timeout-cleanup report matches START
                'TYPE':      'UNIT',
                'DST':       _dst_id,
                'ACTIVE':    True
            }
                
            # Create a destination list for the call:                
            if _dst_id in UNIT_MAP:
                if UNIT_MAP[_dst_id][0] != self._system:
                    self._targets = [UNIT_MAP[_dst_id][0]]
                else:
                    self._targets = []
                    logger.error('UNIT call to a subscriber on the same system, send nothing')
            elif CONFIG['GLOBAL'].get('UNIT_FLOOD', True):
                self._targets = list(UNIT)
                self._targets.remove(self._system)
            else:
                # Not heard within UNIT_TIME: send nowhere rather than tie up a timeslot
                # on every repeater on the network (ve7cnc fork).
                self._targets = []
                logger.info('(%s) UNIT call to %s not forwarded: not heard in the last %ss',
                            self._system, int_id(_dst_id), CONFIG['GLOBAL'].get('UNIT_TIME', 60))
            
            
            # This is a new call stream, so log & report
            logger.info('(%s) *UNIT CALL START* STREAM ID: %s SUB: %s (%s) PEER: %s (%s) UNIT: %s (%s), TS: %s, FORWARD: %s', \
                    self._system, int_id(_stream_id), get_alias(_rf_src, subscriber_ids), int_id(_rf_src), get_alias(_peer_id, peer_ids), int_id(_peer_id), get_alias(_dst_id, talkgroup_ids), int_id(_dst_id), _slot, self._targets)
            if CONFIG['REPORTS']['REPORT']:
                self._report.send_bridge_event('UNIT VOICE,START,RX,{},{},{},{},{},{},{}'.format(self._system, int_id(_stream_id), int_id(_peer_id), int_id(_rf_src), _slot, int_id(_dst_id), self._targets).encode(encoding='utf-8', errors='ignore'))

        # Record the time of this packet so we can later identify a stale stream
        self.STATUS[_stream_id]['LAST'] = pkt_time

        for _target in self._targets:
            systems[_target].bridge_unit(
                self, _peer_id, _rf_src, _dst_id, _stream_id, _slot,
                _frame_type, _dtype_vseq, _data, pkt_time)


        # Final actions - Is this a voice terminator?
        if (_frame_type == HBPF_DATA_SYNC) and (_dtype_vseq == HBPF_SLT_VTERM):
            self._targets = []
            call_duration = pkt_time - self.STATUS[_stream_id]['START']
            logger.info('(%s) *UNIT CALL END*   STREAM ID: %s SUB: %s (%s) PEER: %s (%s) UNIT %s (%s), TS %s, Duration: %.2f', \
                    self._system, int_id(_stream_id), get_alias(_rf_src, subscriber_ids), int_id(_rf_src), get_alias(_peer_id, peer_ids), int_id(_peer_id), get_alias(_dst_id, talkgroup_ids), int_id(_dst_id), _slot, call_duration)
            if CONFIG['REPORTS']['REPORT']:
               self._report.send_bridge_event('UNIT VOICE,END,RX,{},{},{},{},{},{},{:.2f}'.format(self._system, int_id(_stream_id), int_id(_peer_id), int_id(_rf_src), _slot, int_id(_dst_id), call_duration).encode(encoding='utf-8', errors='ignore'))


    # Forward a bridged unit (private) call INTO this OpenBridge (this system is
    # the target). Unit calls are not TGID/LC rewritten; the slot bit is cleared
    # unless BOTH_SLOTS is set, and there is no BER/RSSI trailer.
    def bridge_unit(self, _src, _peer_id, _rf_src, _dst_id, _stream_id, _slot,
                    _frame_type, _dtype_vseq, _data, _pkt_time):
        _bits = _data[15]
        _dmrpkt = _data[20:53]
        _target_status = self.STATUS
        if (_stream_id not in _target_status):
            _target_status[_stream_id] = {
                'START':     _pkt_time,
                'CONTENTION':False,
                'RFS':       _rf_src,
                'TYPE':      'UNIT',
                'DST':       _dst_id,
                'ACTIVE':    True
            }
            logger.info('(%s) Unit call bridged to OBP System: %s TS: %s, UNIT: %s', _src._system, self._system, _slot if self._config['BOTH_SLOTS'] else 1, int_id(_dst_id))
            if CONFIG['REPORTS']['REPORT']:
                self._report.send_bridge_event('UNIT VOICE,START,TX,{},{},{},{},{},{}'.format(self._system, int_id(_stream_id), int_id(_peer_id), int_id(_rf_src), _slot, int_id(_dst_id)).encode(encoding='utf-8', errors='ignore'))

        # Record the time of this packet so we can later identify a stale stream
        _target_status[_stream_id]['LAST'] = _pkt_time
        # Clear the TS bit and follow proper OBP definition, unless BOTH_SLOTS is set
        if self._config['BOTH_SLOTS']:
            _tmp_bits = _bits
        else:
            _tmp_bits = _bits & ~(1 << 7)
        _out = b''.join([_data[:15], _tmp_bits.to_bytes(1, 'big'), _data[16:20], _dmrpkt])
        if (_frame_type == HBPF_DATA_SYNC) and (_dtype_vseq == HBPF_SLT_VTERM):
            _target_status[_stream_id]['ACTIVE'] = False
        self.send_system(_out)
        # Drop the target stream on the terminator (the trimmer also cleans up)
        if (_frame_type == HBPF_DATA_SYNC) and (_dtype_vseq == HBPF_SLT_VTERM) and _stream_id in _target_status:
            _target_status.pop(_stream_id)

    def dmrd_received(self, _peer_id, _rf_src, _dst_id, _seq, _slot, _call_type, _frame_type, _dtype_vseq, _stream_id, _data):
        if check_blocked(self, _peer_id, _rf_src, _dst_id, _slot, _call_type, _frame_type, _dtype_vseq, _stream_id):
            return
        if route_data(self, _peer_id, _rf_src, _dst_id, _slot, _call_type, _frame_type, _dtype_vseq, _stream_id, _data):
            return

        if _call_type == 'group':
            self.group_received(_peer_id, _rf_src, _dst_id, _seq, _slot, _frame_type, _dtype_vseq, _stream_id, _data)
        elif _call_type == 'unit':
            # Only an OpenBridge listed in rules.UNIT takes private calls in, as on the
            # server side: the talkgroup ACL no longer stops them (hblink.py).
            if self._system not in UNIT:
                logger.debug('(%s) *UNIT CALL NOT FORWARDED* UNIT calling is disabled for this system (INGRESS)', self._system)
            else:
                self.unit_received(_peer_id, _rf_src, _dst_id, _seq, _slot, _frame_type, _dtype_vseq, _stream_id, _data)
        elif _call_type == 'vcsbk':
            logger.debug('CSBK recieved, but HBlink does not process them currently')
        else:
            logger.error('Unknown call type recieved -- not processed')


class routerHBP(HBSYSTEM):

    def __init__(self, _name, _config, _report):
        HBSYSTEM.__init__(self, _name, _config, _report)
        self.name = _name
        self.BLOCKED = {}           # stream id -> a blocked stream (check_blocked)
        self.DATA_STREAMS = {}      # stream id -> a data call being handed to a data service (route_data)
        self.DENIED = {}            # (slot, stream id) -> a call kept off this repeater (deny)
        # Per timeslot, what PRIORITY remembers: the mute a high or emergency call left
        # (its level, talkgroup, stream, when it ends, the talkgroups keyed locally since),
        # and until when the slot is kept silent after an interruption.
        self.MUTE = {1: None, 2: None}
        self.GAP_UNTIL = {1: 0.0, 2: 0.0}

        # list of self._targets for unit (subscriber, private) calls
        self._targets = []

        # Status information for the system, TS1 & TS2
        # 1 & 2 are "timeslot"
        # In TX_EMB_LC, 2-5 are burst B-E
        self.STATUS = {
            1: {
                'RX_START':     time(),
                'TX_START':     time(),
                'RX_SEQ':       0,
                'RX_RFS':       b'\x00',
                'TX_RFS':       b'\x00',
                'RX_PEER':      b'\x00',
                'TX_PEER':      b'\x00',
                'RX_STREAM_ID': b'\x00',
                'TX_STREAM_ID': b'\x00',
                'RX_TGID':      b'\x00\x00\x00',
                'TX_TGID':      b'\x00\x00\x00',
                'RX_TIME':      time(),
                'TX_TIME':      time(),
                'RX_TYPE':      HBPF_SLT_VTERM,
                'TX_TYPE':      HBPF_SLT_VTERM,
                # Explicit "stream has ended" flags. RX_/TX_TYPE hold the last
                # frame's _dtype_vseq, which for voice bursts cycles 0..5 and so
                # collides with HBPF_SLT_VTERM (==2) -- using it as the terminated
                # sentinel drops the END of any stream whose last burst was vseq 2.
                'RX_TERMINATED': True,
                'TX_TERMINATED': True,
                # Last stream-id we logged a slot collision for, so a contending
                # stream is reported once -- not once per colliding frame.
                'RX_COLLISION_SID': b'\x00',
                'RX_CT':        'GROUP VOICE',
                # Sum/count of the HBP RSSI byte (-dBm; 0 = not reported) over
                # the current RX stream, for the call-end report.
                'RX_RSSI_SUM':  0,
                'RX_RSSI_N':    0,
                # Latest RSSI byte, and when the last live UPDATE was sent.
                'RX_RSSI_CUR':  0,
                'RX_UPD':       0.0,
                # Latest loss code from the sender (LOSS_IN_BER; see loss_code_pct).
                'RX_LOSS':      0,
                'RX_LC':        b'\x00',
                'TX_H_LC':      b'\x00',
                'TX_T_LC':      b'\x00',
                'TX_EMB_LC': {
                    1: b'\x00',
                    2: b'\x00',
                    3: b'\x00',
                    4: b'\x00',
                    }
                },
            2: {
                'RX_START':     time(),
                'TX_START':     time(),
                'RX_SEQ':       0,
                'RX_RFS':       b'\x00',
                'TX_RFS':       b'\x00',
                'RX_PEER':      b'\x00',
                'TX_PEER':      b'\x00',
                'RX_STREAM_ID': b'\x00',
                'TX_STREAM_ID': b'\x00',
                'RX_TGID':      b'\x00\x00\x00',
                'TX_TGID':      b'\x00\x00\x00',
                'RX_TIME':      time(),
                'TX_TIME':      time(),
                'RX_TYPE':      HBPF_SLT_VTERM,
                'TX_TYPE':      HBPF_SLT_VTERM,
                # Explicit "stream has ended" flags. RX_/TX_TYPE hold the last
                # frame's _dtype_vseq, which for voice bursts cycles 0..5 and so
                # collides with HBPF_SLT_VTERM (==2) -- using it as the terminated
                # sentinel drops the END of any stream whose last burst was vseq 2.
                'RX_TERMINATED': True,
                'TX_TERMINATED': True,
                # Last stream-id we logged a slot collision for, so a contending
                # stream is reported once -- not once per colliding frame.
                'RX_COLLISION_SID': b'\x00',
                'RX_CT':        'GROUP VOICE',
                # Sum/count of the HBP RSSI byte (-dBm; 0 = not reported) over
                # the current RX stream, for the call-end report.
                'RX_RSSI_SUM':  0,
                'RX_RSSI_N':    0,
                # Latest RSSI byte, and when the last live UPDATE was sent.
                'RX_RSSI_CUR':  0,
                'RX_UPD':       0.0,
                # Latest loss code from the sender (LOSS_IN_BER; see loss_code_pct).
                'RX_LOSS':      0,
                'RX_LC':        b'\x00',
                'TX_H_LC':      b'\x00',
                'TX_T_LC':      b'\x00',
                'TX_EMB_LC': {
                    1: b'\x00',
                    2: b'\x00',
                    3: b'\x00',
                    4: b'\x00',
                    }
                }
            }


    # If a timeslot is holding a stream that never sent a terminator (it was
    # superseded by a new stream, or it timed out on the trimmer), declare it
    # ended and emit a matching END so consumers don't leak it. No-op if the slot
    # already ended cleanly. Used by both the new-stream path and the trimmer.
    def _end_slot_stream(self, _slot):
        st = self.STATUS[_slot]
        if st['RX_TERMINATED']:
            return
        st['RX_TERMINATED'] = True
        if CONFIG['REPORTS']['REPORT'] and self._report:
            duration = st['RX_TIME'] - st['RX_START']
            self._report.send_bridge_event('{},END,RX,{},{},{},{},{},{},{:.2f}{}'.format(
                st.get('RX_CT', 'GROUP VOICE'), self._system, int_id(st['RX_STREAM_ID']),
                int_id(st['RX_PEER']), int_id(st['RX_RFS']), _slot, int_id(st['RX_TGID']),
                duration, event_extras(self._rx_rssi(_slot), loss_code_pct(st['RX_LOSS']))).encode(encoding='utf-8', errors='ignore'))

    # Average RX RSSI (dBm, one decimal) of the slot's current stream, or '' if
    # the source never reported one (the HBP RSSI byte was always 0).
    def _rx_rssi(self, _slot):
        st = self.STATUS[_slot]
        if not st['RX_RSSI_N']:
            return ''
        return '{:.1f}'.format(-st['RX_RSSI_SUM'] / st['RX_RSSI_N'])



    def group_received(self, _peer_id, _rf_src, _dst_id, _seq, _slot, _frame_type, _dtype_vseq, _stream_id, _data):
        global UNIT_MAP
        pkt_time = time()
        dmrpkt = _data[20:53]
        _bits = _data[15]
        
        # Make/update an entry in the UNIT_MAP for this subscriber: only where private
        # calls may be sent (rules.UNIT), or one could be routed to a partner (ve7cnc fork).
        if self._system in UNIT:
            UNIT_MAP[_rf_src] = (self.name, pkt_time)

        # Is this a new call stream?
        if (_stream_id != self.STATUS[_slot]['RX_STREAM_ID']):
            if (not self.STATUS[_slot]['RX_TERMINATED']) and (pkt_time < (self.STATUS[_slot]['RX_TIME'] + STREAM_TO)) and (_rf_src != self.STATUS[_slot]['RX_RFS']):
                if self.STATUS[_slot]['RX_COLLISION_SID'] != _stream_id:
                    self.STATUS[_slot]['RX_COLLISION_SID'] = _stream_id
                    logger.warning('(%s) Packet received with STREAM ID: %s <FROM> SUB: %s PEER: %s <TO> TGID %s, SLOT %s collided with existing call', self._system, int_id(_stream_id), int_id(_rf_src), int_id(_peer_id), int_id(_dst_id), _slot)
                return

            # A new stream is taking the slot: end any prior un-terminated stream first
            self._end_slot_stream(_slot)

            # This is a new call stream
            self.STATUS[_slot]['RX_START'] = pkt_time
            self.STATUS[_slot]['RX_TERMINATED'] = False
            # A stream that starts with data (CSBK preamble, data header) is a data call,
            # not voice: reported as GROUP DATA so the monitor can tell them apart.
            self.STATUS[_slot]['RX_CT'] = 'GROUP DATA' if is_data_frame(_frame_type, _dtype_vseq) else 'GROUP VOICE'
            self.STATUS[_slot]['RX_RSSI_SUM'] = 0
            self.STATUS[_slot]['RX_RSSI_N'] = 0
            self.STATUS[_slot]['RX_RSSI_CUR'] = 0
            self.STATUS[_slot]['RX_UPD'] = 0.0
            self.STATUS[_slot]['RX_LOSS'] = 0
            logger.info('(%s) *GROUP CALL START* STREAM ID: %s SUB: %s (%s) PEER: %s (%s) TGID %s (%s), TS %s', \
                    self._system, int_id(_stream_id), get_alias(_rf_src, subscriber_ids), int_id(_rf_src), get_alias(_peer_id, peer_ids), int_id(_peer_id), get_alias(_dst_id, talkgroup_ids), int_id(_dst_id), _slot)
            if CONFIG['REPORTS']['REPORT']:
                self._report.send_bridge_event('{},START,RX,{},{},{},{},{},{}'.format(self.STATUS[_slot]['RX_CT'], self._system, int_id(_stream_id), int_id(_peer_id), int_id(_rf_src), _slot, int_id(_dst_id)).encode(encoding='utf-8', errors='ignore'))

            # If we can, use the LC from the voice header as to keep all options intact
            if _frame_type == HBPF_DATA_SYNC and _dtype_vseq == HBPF_SLT_VHEAD:
                decoded = decode.voice_head_term(dmrpkt)
                self.STATUS[_slot]['RX_LC'] = decoded['LC']

            # If we don't have a voice header then don't wait to decode it from the Embedded LC
            # just make a new one from the HBP header. This is good enough, and it saves lots of time
            else:
                self.STATUS[_slot]['RX_LC'] = LC_OPT + _dst_id + _rf_src

            # In-band signalling on call START: fire ACTIVATION triggers now so the
            # header frame and all subsequent frames route to newly-connected targets.
            _bridge_state_changed = False
            for _bridge, _system in BRIDGE_BY_SYSTEM.get(self._system, ()):
                if (_dst_id in _system['ON'] or _dst_id in _system['RESET']) and _slot == _system['TS']:
                    if _dst_id in _system['ON']:
                        if _system['ACTIVE'] == False:
                            _system['ACTIVE'] = True
                            _bridge_state_changed = True
                            _system['TIMER'] = pkt_time + _system['TIMEOUT']
                            logger.info('(%s) Bridge: %s, connection changed to state: %s', self._system, _bridge, _system['ACTIVE'])
                            if _system['TO_TYPE'] == 'OFF':
                                _system['TIMER'] = pkt_time
                                logger.info('(%s) Bridge: %s set to "OFF" with an on timer rule: timeout timer cancelled', self._system, _bridge)
                    if _system['ACTIVE'] == True and _system['TO_TYPE'] == 'ON':
                        _system['TIMER'] = pkt_time + _system['TIMEOUT']
                        logger.info('(%s) Bridge: %s, timeout timer reset to: %s', self._system, _bridge, _system['TIMER'] - pkt_time)
            if _bridge_state_changed and CONFIG['REPORTS']['REPORT'] and report_server:
                report_server.send_bridge()

        _st = self.STATUS[_slot]
        # RSSI byte of the HBP BER/RSSI trailer (-dBm; 0 = not reported)
        if len(_data) > 54 and _data[54]:
            _st['RX_RSSI_SUM'] += _data[54]
            _st['RX_RSSI_N'] += 1
            _st['RX_RSSI_CUR'] = _data[54]
        # Running loss from the sender (ipsc2hbp: the repeater -> us leg), only where
        # it uses the BER byte that way (LOSS_IN_BER)
        if self._config.get('LOSS_IN_BER') and len(_data) > 53 and _data[53]:
            _st['RX_LOSS'] = _data[53]
        # Live report (latest RSSI, loss so far) about once a second during voice
        if _frame_type in (HBPF_VOICE, HBPF_VOICE_SYNC):
            if CONFIG['REPORTS']['REPORT'] and pkt_time - _st['RX_UPD'] >= LIVE_UPDATE_SECS:
                _st['RX_UPD'] = pkt_time
                _cur = '{:.1f}'.format(-_st['RX_RSSI_CUR']) if _st['RX_RSSI_CUR'] else ''
                self._report.send_bridge_event('GROUP VOICE,UPDATE,RX,{},{},{},{},{},{},{:.2f}{}'.format(self._system, int_id(_stream_id), int_id(_peer_id), int_id(_rf_src), _slot, int_id(_dst_id), pkt_time - _st['RX_START'], event_extras(_cur, loss_code_pct(_st['RX_LOSS']))).encode(encoding='utf-8', errors='ignore'))

        if is_voice_frame(_frame_type, _dtype_vseq):
            self.note_mute(_slot, _dst_id, _stream_id, pkt_time, _local=True)

        # Hand each active target the frame; the target system applies its own
        # admission/contention policy and egress framing (see bridge_group).
        _src_lc = self.STATUS[_slot]['RX_LC']
        for _bridge, _system, _members in BRIDGE_SRC_INDEX.get((self._system, _slot, _dst_id), ()):
            if _system['ACTIVE'] == True:
                for _target in _members:
                    if _target['SYSTEM'] != self._system and _target['ACTIVE']:
                        systems[_target['SYSTEM']].bridge_group(
                            self, _bridge, _target, _system['TS'], _src_lc, _data[53:55],
                            _peer_id, _rf_src, _dst_id, _stream_id, _slot,
                            _frame_type, _dtype_vseq, _data, pkt_time)


        # Final actions - Is this a voice terminator?
        if (_frame_type == HBPF_DATA_SYNC) and (_dtype_vseq == HBPF_SLT_VTERM) and (not self.STATUS[_slot]['RX_TERMINATED']):
            self.STATUS[_slot]['RX_TERMINATED'] = True
            call_duration = pkt_time - self.STATUS[_slot]['RX_START']
            _rssi = self._rx_rssi(_slot)
            _loss = loss_code_pct(self.STATUS[_slot]['RX_LOSS'])
            logger.info('(%s) *GROUP CALL END*   STREAM ID: %s SUB: %s (%s) PEER: %s (%s) TGID %s (%s), TS %s, Duration: %.2f%s%s', \
                    self._system, int_id(_stream_id), get_alias(_rf_src, subscriber_ids), int_id(_rf_src), get_alias(_peer_id, peer_ids), int_id(_peer_id), get_alias(_dst_id, talkgroup_ids), int_id(_dst_id), _slot, call_duration, ', RSSI: {} dBm'.format(_rssi) if _rssi else '', ', Loss: {}%'.format(_loss) if _loss else '')
            if CONFIG['REPORTS']['REPORT']:
               self._report.send_bridge_event('GROUP VOICE,END,RX,{},{},{},{},{},{},{:.2f}{}'.format(self._system, int_id(_stream_id), int_id(_peer_id), int_id(_rf_src), _slot, int_id(_dst_id), call_duration, event_extras(_rssi, _loss)).encode(encoding='utf-8', errors='ignore'))

            #
            # Begin in-band signalling for call end. This has nothign to do with routing traffic directly.
            #

            # Iterate the rules dictionary

            # Indexed lookup of this system's bridge memberships for in-band signalling.
            _bridge_state_changed = False
            for _bridge, _system in BRIDGE_BY_SYSTEM.get(self._system, ()):

                # TGID matches a rule source, reset its timer
                if _slot == _system['TS'] and _dst_id == _system['TGID'] and ((_system['TO_TYPE'] == 'ON' and (_system['ACTIVE'] == True)) or (_system['TO_TYPE'] == 'OFF' and _system['ACTIVE'] == False)):
                    _system['TIMER'] = pkt_time + _system['TIMEOUT']
                    logger.info('(%s) Transmission match for Bridge: %s. Reset timeout to %s', self._system, _bridge, _system['TIMER'])

                # TGID matches an DE-ACTIVATION trigger
                if (_dst_id in _system['OFF']  or _dst_id in _system['RESET']) and _slot == _system['TS']:
                    # Set the matching rule as ACTIVE
                    if _dst_id in _system['OFF']:
                        if _system['ACTIVE'] == True:
                            _system['ACTIVE'] = False
                            _bridge_state_changed = True
                            logger.info('(%s) Bridge: %s, connection changed to state: %s', self._system, _bridge, _system['ACTIVE'])
                            # Cancel the timer if we've enabled an "ON" type timeout
                            if _system['TO_TYPE'] == 'ON':
                                _system['TIMER'] = pkt_time
                                logger.info('(%s) Bridge: %s set to ON with and "OFF" timer rule: timeout timer cancelled', self._system, _bridge)
                    # Reset the timer for the rule
                    if _system['ACTIVE'] == False and _system['TO_TYPE'] == 'OFF':
                        _system['TIMER'] = pkt_time + _system['TIMEOUT']
                        logger.info('(%s) Bridge: %s, timeout timer reset to: %s', self._system, _bridge, _system['TIMER'] - pkt_time)
                    # Cancel the timer if we've enabled an "ON" type timeout
                    if _system['ACTIVE'] == True and _system['TO_TYPE'] == 'ON' and _dst_id in _system['OFF']:
                        _system['TIMER'] = pkt_time
                        logger.info('(%s) Bridge: %s set to ON with and "OFF" timer rule: timeout timer cancelled', self._system, _bridge)

            if _bridge_state_changed and CONFIG['REPORTS']['REPORT'] and report_server:
                report_server.send_bridge()

        #
        # END IN-BAND SIGNALLING
        #
        # Mark status variables for use later
        self.STATUS[_slot]['RX_PEER']      = _peer_id
        self.STATUS[_slot]['RX_SEQ']       = _seq
        self.STATUS[_slot]['RX_RFS']       = _rf_src
        self.STATUS[_slot]['RX_TYPE']      = _dtype_vseq
        self.STATUS[_slot]['RX_TGID']      = _dst_id
        self.STATUS[_slot]['RX_TIME']      = pkt_time
        self.STATUS[_slot]['RX_STREAM_ID'] = _stream_id


    # Contention-log gate (source side): log once on the new stream's voice header.
    def should_log_contention(self, _stream_id, _slot, _frame_type, _dtype_vseq):
        return _frame_type == HBPF_DATA_SYNC and _dtype_vseq == HBPF_SLT_VHEAD and self.STATUS[_slot]['RX_STREAM_ID'] != _stream_id

    # ---- PRIORITY (priority.py) on one of this repeater's timeslots ----

    # Why a network frame for _tgid may not have the slot now: (reason, the talkgroup in
    # the way), or None. Interrupts a call on the way if that is what PRIORITY says.
    # Without a PRIORITY for this system: busy or in hang time = no, whoever it is.
    def contended(self, _tgid, _ts, _voice, _now):
        _st = self.STATUS[_ts]
        _hang = self._config['GROUP_HANGTIME']
        _ranked = PRIORITY.covers(self._system)
        _level = PRIORITY.level(self._system, _ts, _tgid) if _ranked else None

        if _ranked:
            _mute = self.MUTE[_ts]
            if (_mute and _now < _mute['UNTIL'] and _tgid != _mute['TGID']
                    and _level > _mute['LEVEL'] and _tgid not in _mute['LIFTED']):
                return 'muted', _mute['TGID']

        # A radio keyed into the repeater, or its talkgroup's hang time
        if _tgid != _st['RX_TGID'] and (_now - _st['RX_TIME']) < _hang:
            if not _st['RX_TERMINATED']:
                return 'local', _st['RX_TGID']
            if not (_ranked and _voice and self.outranks(_level, _ts, _st['RX_TGID'])):
                return 'hold', _st['RX_TGID']

        # Another talkgroup's network call, or its hang time
        if _tgid != _st['TX_TGID'] and (_now - _st['TX_TIME']) < _hang:
            _wins = _ranked and _voice and self.outranks(_level, _ts, _st['TX_TGID'])
            if not _st['TX_TERMINATED']:
                if not (_wins and PRIORITY.interrupt and _level <= PRIORITY.emergency):
                    return 'busy', _st['TX_TGID']
                self.interrupt(_ts, _tgid, _level, _now)
            elif not _wins:
                return 'hold', _st['TX_TGID']

        # The silence after an interruption: the emergency call itself waits it out
        if _now < self.GAP_UNTIL[_ts]:
            return 'gap', _st['TX_TGID']
        return None

    # Is _level more important than the talkgroup _held on this slot? Never for one that is
    # on none of this system's bridges (a local talkgroup): PRIORITY does not rank it.
    def outranks(self, _level, _ts, _held):
        return ((self._system, _ts, _held) in BRIDGE_SRC_INDEX
                and _level < PRIORITY.level(self._system, _ts, _held))

    # A voice frame of _tgid is on the slot, keyed locally or sent to it: start or extend
    # the mute if it is high or emergency; a less important one keyed locally is let
    # through a mute that is not an emergency's.
    def note_mute(self, _ts, _tgid, _stream_id, _now, _local=False):
        if not PRIORITY.mute or not PRIORITY.covers(self._system):
            return
        _level = PRIORITY.level(self._system, _ts, _tgid)
        _mute = self.MUTE[_ts]
        if _mute and _now >= _mute['UNTIL']:
            _mute = self.MUTE[_ts] = None
        if _mute and _level > _mute['LEVEL']:
            if _local and _mute['LEVEL'] > PRIORITY.emergency:
                _mute['LIFTED'].add(_tgid)
            return
        if _level > PRIORITY.high or (self._system, _ts, _tgid) not in BRIDGE_SRC_INDEX:
            return
        if _mute and _mute['TGID'] == _tgid and _mute['STREAM'] == _stream_id:
            _mute['UNTIL'] = _now + PRIORITY.mute
            return
        self.MUTE[_ts] = {'LEVEL': _level, 'TGID': _tgid, 'STREAM': _stream_id,
                          'UNTIL': _now + PRIORITY.mute, 'LIFTED': set()}

    # Remember that a call was kept off this repeater (reported once it is over).
    def deny(self, _ts, _stream_id, _peer_id, _rf_src, _tgid, _why, _by, _now):
        _d = self.DENIED.get((_ts, _stream_id))
        if _d is None:
            self.DENIED[(_ts, _stream_id)] = {'START': _now, 'LAST': _now, 'PEER': _peer_id, 'RFS': _rf_src,
                                              'DST': _tgid, 'WHY': _why, 'BY': _by}
        else:
            _d['LAST'] = _now

    # An emergency call takes the slot from the network call being sent: end that call
    # properly (a voice terminator, so the repeater does not see two calls run together),
    # then keep the slot silent for GAP seconds. The mute starts here, so what is left of
    # the call that was cut cannot come back in the gap or before the mute is over.
    def interrupt(self, _ts, _tgid, _level, _now):
        _st = self.STATUS[_ts]
        _old, _stream_id = _st['TX_TGID'], _st['TX_STREAM_ID']
        logger.info('(%s) *CALL INTERRUPTED* STREAM ID: %s SUB: %s TGID %s, TS %s, by emergency TGID %s',
                    self._system, int_id(_stream_id), int_id(_st['TX_RFS']), int_id(_old), _ts, int_id(_tgid))
        _t = _st['TX_T_LC']
        _pkt = _t[0:98] + SLOT_TYPE['VOICE_LC_TERM'][:10] + BS_DATA_SYNC + SLOT_TYPE['VOICE_LC_TERM'][-10:] + _t[98:197]
        self.send_system(b''.join([b'DMRD', b'\x00', _st['TX_RFS'], _old, _st['TX_PEER'],
                                   bytes([(0x80 if _ts == 2 else 0) | HBPF_DATA_SYNC << 4 | HBPF_SLT_VTERM]),
                                   _stream_id, _pkt.tobytes(), b'\x00\x00']))
        _st['TX_TERMINATED'] = True
        if CONFIG['REPORTS']['REPORT']:
            self._report.send_bridge_event('GROUP VOICE,END,TX,{},{},{},{},{},{},{:.2f}'.format(self._system, int_id(_stream_id), int_id(_st['TX_PEER']), int_id(_st['TX_RFS']), _ts, int_id(_old), _now - _st['TX_START']).encode(encoding='utf-8', errors='ignore'))
        self.deny(_ts, _stream_id, _st['TX_PEER'], _st['TX_RFS'], _old, 'interrupted', _tgid, _now)
        self.GAP_UNTIL[_ts] = _now + PRIORITY.gap
        self.MUTE[_ts] = {'LEVEL': _level, 'TGID': _tgid, 'STREAM': None,
                          'UNTIL': _now + max(PRIORITY.mute, PRIORITY.gap + GAP_GUARD), 'LIFTED': set()}

    # Forward a bridged group frame INTO this HBP repeater system (this system is
    # the target). HBP timeslots carry one stream at a time, so this applies the
    # contention/group-hangtime policy and preserves the BER/RSSI trailer.
    def bridge_group(self, _src, _bridge, _target, _src_ts, _src_lc, _ber_rssi,
                     _peer_id, _rf_src, _dst_id, _stream_id, _slot,
                     _frame_type, _dtype_vseq, _data, _pkt_time):
        # If this target is an OUTBOUND client not logged into its upstream server,
        # don't forward -- the frames would just be dropped there, and it would
        # falsely show as an active call/forward on the dashboard.
        if not self.egress_ready():
            return
        _bits = _data[15]
        _dmrpkt = _data[20:53]
        _target_status = self.STATUS
        _ts = _target['TS']
        # BEGIN STANDARD CONTENTION HANDLING -- drop the frame if the target slot
        # is busy with, or in group hangtime for, a different call. PRIORITY decides
        # whether a more important call may have it anyway (contended).
        _voice = is_voice_frame(_frame_type, _dtype_vseq)
        _refused = self.contended(_target['TGID'], _ts, _voice, _pkt_time)
        if _refused:
            _why, _by = _refused
            if _voice:
                self.deny(_ts, _stream_id, _peer_id, _rf_src, _target['TGID'], _why, _by, _pkt_time)
            if _src.should_log_contention(_stream_id, _slot, _frame_type, _dtype_vseq):
                logger.info('(%s) Call not routed to TGID %s, target %s: HBSystem: %s, TS: %s, TGID: %s', _src._system, int_id(_target['TGID']), 'in group hangtime' if _why == 'hold' else _why, _target['SYSTEM'], _ts, int_id(_by))
            return
        if (_target['TGID'] == _target_status[_ts]['RX_TGID']) and ((_pkt_time - _target_status[_ts]['RX_TIME']) < STREAM_TO):
            if _src.should_log_contention(_stream_id, _slot, _frame_type, _dtype_vseq):
                logger.info('(%s) Call not routed to TGID%s, matching call already active on target: HBSystem: %s, TS: %s, TGID: %s', _src._system, int_id(_target['TGID']), _target['SYSTEM'], _ts, int_id(_target_status[_ts]['RX_TGID']))
            return
        if (_target['TGID'] == _target_status[_ts]['TX_TGID']) and (_rf_src != _target_status[_ts]['TX_RFS']) and ((_pkt_time - _target_status[_ts]['TX_TIME']) < STREAM_TO):
            if _src.should_log_contention(_stream_id, _slot, _frame_type, _dtype_vseq):
                logger.info('(%s) Call not routed for subscriber %s, call route in progress on target: HBSystem: %s, TS: %s, TGID: %s, SUB: %s', _src._system, int_id(_rf_src), _target['SYSTEM'], _ts, int_id(_target_status[_ts]['TX_TGID']), int_id(_target_status[_ts]['TX_RFS']))
            return

        if self.DENIED and (_ts, _stream_id) in self.DENIED:
            close_denied(self, (_ts, _stream_id), True)
        if _voice:
            self.note_mute(_ts, _target['TGID'], _stream_id, _pkt_time)

        # Is this a new call stream on the target slot?
        if (_target_status[_ts]['TX_STREAM_ID'] != _stream_id):
            _target_status[_ts]['TX_START'] = _pkt_time
            _target_status[_ts]['TX_TERMINATED'] = False
            _target_status[_ts]['TX_TGID'] = _target['TGID']
            _target_status[_ts]['TX_STREAM_ID'] = _stream_id
            _target_status[_ts]['TX_RFS'] = _rf_src
            _target_status[_ts]['TX_PEER'] = _peer_id
            # Generate LCs (full and EMB) for the TX stream
            dst_lc = b''.join([_src_lc[0:3], _target['TGID'], _rf_src])
            _target_status[_ts]['TX_H_LC'], _target_status[_ts]['TX_T_LC'], _target_status[_ts]['TX_EMB_LC'] = gen_lcs(dst_lc)
            logger.debug('(%s) Generating TX FULL and EMB LCs for HomeBrew destination: System: %s, TS: %s, TGID: %s', _src._system, _target['SYSTEM'], _ts, int_id(_target['TGID']))
            logger.info('(%s) Conference Bridge: %s, Call Bridged to HBP System: %s TS: %s, TGID: %s', _src._system, _bridge, _target['SYSTEM'], _ts, int_id(_target['TGID']))
            if CONFIG['REPORTS']['REPORT']:
                self._report.send_bridge_event('GROUP VOICE,START,TX,{},{},{},{},{},{}'.format(_target['SYSTEM'], int_id(_stream_id), int_id(_peer_id), int_id(_rf_src), _ts, int_id(_target['TGID'])).encode(encoding='utf-8', errors='ignore'))

        # Set values for the contention handler to test on the next frame
        _target_status[_ts]['TX_TIME'] = _pkt_time
        _target_status[_ts]['TX_TYPE'] = _dtype_vseq

        # Flip the TS bit if the source and target timeslots differ
        if _src_ts != _ts:
            _tmp_bits = _bits ^ 1 << 7
        else:
            _tmp_bits = _bits
        _tmp_data = b''.join([_data[:8], _target['TGID'], _data[11:15], _tmp_bits.to_bytes(1, 'big'), _data[16:20]])
        _dmrpkt = embed_lc(_dmrpkt, _frame_type, _dtype_vseq, _target_status[_ts]['TX_H_LC'], _target_status[_ts]['TX_T_LC'], _target_status[_ts]['TX_EMB_LC'])
        # On the voice terminator, mark the TX stream ended and report the call end
        if _frame_type == HBPF_DATA_SYNC and _dtype_vseq == HBPF_SLT_VTERM and not _target_status[_ts]['TX_TERMINATED']:
            _target_status[_ts]['TX_TERMINATED'] = True
            if CONFIG['REPORTS']['REPORT']:
                call_duration = _pkt_time - _target_status[_ts]['TX_START']
                self._report.send_bridge_event('GROUP VOICE,END,TX,{},{},{},{},{},{},{:.2f}'.format(_target['SYSTEM'], int_id(_stream_id), int_id(_peer_id), int_id(_rf_src), _ts, int_id(_target['TGID']), call_duration).encode(encoding='utf-8', errors='ignore'))
        _tmp_data = b''.join([_tmp_data, _dmrpkt, _ber_rssi])
        self.send_system(_tmp_data)

    def unit_received(self, _peer_id, _rf_src, _dst_id, _seq, _slot, _frame_type, _dtype_vseq, _stream_id, _data):
        global UNIT_MAP
        pkt_time = time()
        dmrpkt = _data[20:53]
        _bits = _data[15]
 
        # Make/update this unit in the UNIT_MAP cache
        UNIT_MAP[_rf_src] = (self.name, pkt_time)
        
        
        # Is this a new call stream?
        if (_stream_id != self.STATUS[_slot]['RX_STREAM_ID']):
            
            # Collision in progress, bail out!
            if (not self.STATUS[_slot]['RX_TERMINATED']) and (pkt_time < (self.STATUS[_slot]['RX_TIME'] + STREAM_TO)) and (_rf_src != self.STATUS[_slot]['RX_RFS']):
                if self.STATUS[_slot]['RX_COLLISION_SID'] != _stream_id:
                    self.STATUS[_slot]['RX_COLLISION_SID'] = _stream_id
                    logger.warning('(%s) Packet received with STREAM ID: %s <FROM> SUB: %s PEER: %s <TO> UNIT %s, SLOT %s collided with existing call', self._system, int_id(_stream_id), int_id(_rf_src), int_id(_peer_id), int_id(_dst_id), _slot)
                return
                
            # A new stream is taking the slot: end any prior un-terminated stream first
            self._end_slot_stream(_slot)

            # Create a destination list for the call:
            if _dst_id in UNIT_MAP:
                if UNIT_MAP[_dst_id][0] != self._system:
                    self._targets = [UNIT_MAP[_dst_id][0]]
                else:
                    self._targets = []
                    logger.error('UNIT call to a subscriber on the same system, send nothing')
            elif CONFIG['GLOBAL'].get('UNIT_FLOOD', True):
                self._targets = list(UNIT)
                self._targets.remove(self._system)
            else:
                # Not heard within UNIT_TIME: send nowhere rather than tie up a timeslot
                # on every repeater on the network (ve7cnc fork).
                self._targets = []
                logger.info('(%s) UNIT call to %s not forwarded: not heard in the last %ss',
                            self._system, int_id(_dst_id), CONFIG['GLOBAL'].get('UNIT_TIME', 60))
            
            # This is a new call stream, so log & report
            self.STATUS[_slot]['RX_START'] = pkt_time
            self.STATUS[_slot]['RX_TERMINATED'] = False
            self.STATUS[_slot]['RX_CT'] = 'UNIT VOICE'
            logger.info('(%s) *UNIT CALL START* STREAM ID: %s SUB: %s (%s) PEER: %s (%s) UNIT: %s (%s), TS: %s, FORWARD: %s', \
                    self._system, int_id(_stream_id), get_alias(_rf_src, subscriber_ids), int_id(_rf_src), get_alias(_peer_id, peer_ids), int_id(_peer_id), get_alias(_dst_id, talkgroup_ids), int_id(_dst_id), _slot, self._targets)
            if CONFIG['REPORTS']['REPORT']:
                self._report.send_bridge_event('UNIT VOICE,START,RX,{},{},{},{},{},{},{}'.format(self._system, int_id(_stream_id), int_id(_peer_id), int_id(_rf_src), _slot, int_id(_dst_id), self._targets).encode(encoding='utf-8', errors='ignore'))

        for _target in self._targets:
            systems[_target].bridge_unit(
                self, _peer_id, _rf_src, _dst_id, _stream_id, _slot,
                _frame_type, _dtype_vseq, _data, pkt_time)


        # Final actions - Is this a voice terminator?
        if (_frame_type == HBPF_DATA_SYNC) and (_dtype_vseq == HBPF_SLT_VTERM) and (not self.STATUS[_slot]['RX_TERMINATED']):
            self.STATUS[_slot]['RX_TERMINATED'] = True
            self._targets = []
            call_duration = pkt_time - self.STATUS[_slot]['RX_START']
            logger.info('(%s) *UNIT CALL END*   STREAM ID: %s SUB: %s (%s) PEER: %s (%s) UNIT %s (%s), TS %s, Duration: %.2f', \
                    self._system, int_id(_stream_id), get_alias(_rf_src, subscriber_ids), int_id(_rf_src), get_alias(_peer_id, peer_ids), int_id(_peer_id), get_alias(_dst_id, talkgroup_ids), int_id(_dst_id), _slot, call_duration)
            if CONFIG['REPORTS']['REPORT']:
               self._report.send_bridge_event('UNIT VOICE,END,RX,{},{},{},{},{},{},{:.2f}'.format(self._system, int_id(_stream_id), int_id(_peer_id), int_id(_rf_src), _slot, int_id(_dst_id), call_duration).encode(encoding='utf-8', errors='ignore'))

        # Mark status variables for use later
        self.STATUS[_slot]['RX_PEER']      = _peer_id
        self.STATUS[_slot]['RX_SEQ']       = _seq
        self.STATUS[_slot]['RX_RFS']       = _rf_src
        self.STATUS[_slot]['RX_TYPE']      = _dtype_vseq
        self.STATUS[_slot]['RX_TGID']      = _dst_id
        self.STATUS[_slot]['RX_TIME']      = pkt_time
        self.STATUS[_slot]['RX_STREAM_ID'] = _stream_id


    # Forward a bridged unit (private) call INTO this HBP repeater system (this
    # system is the target). Unit calls are sent as-is (no TGID/LC rewrite); the
    # timeslot's contention policy still applies. Only the two stream-timeout
    # checks are active for unit calls (the group-hangtime checks are disabled).
    def bridge_unit(self, _src, _peer_id, _rf_src, _dst_id, _stream_id, _slot,
                    _frame_type, _dtype_vseq, _data, _pkt_time):
        # Don't forward to an OUTBOUND client that isn't logged into its upstream server.
        if not self.egress_ready():
            return
        _target_status = self.STATUS
        if (_dst_id == _target_status[_slot]['RX_TGID']) and ((_pkt_time - _target_status[_slot]['RX_TIME']) < STREAM_TO):
            if _src.should_log_contention(_stream_id, _slot, _frame_type, _dtype_vseq):
                logger.info('(%s) Call not routed to destination %s, matching call already active on target: HBSystem: %s, TS: %s, DEST: %s', _src._system, int_id(_dst_id), self._system, _slot, int_id(_target_status[_slot]['RX_TGID']))
            return
        if (_dst_id == _target_status[_slot]['TX_TGID']) and (_rf_src != _target_status[_slot]['TX_RFS']) and ((_pkt_time - _target_status[_slot]['TX_TIME']) < STREAM_TO):
            if _src.should_log_contention(_stream_id, _slot, _frame_type, _dtype_vseq):
                logger.info('(%s) Call not routed for subscriber %s, call route in progress on target: HBSystem: %s, TS: %s, DEST: %s, SUB: %s', _src._system, int_id(_rf_src), self._system, _slot, int_id(_target_status[_slot]['TX_TGID']), int_id(_target_status[_slot]['TX_RFS']))
            return

        # Record target information if this is a new call stream on the slot
        if (_target_status[_slot]['TX_STREAM_ID'] != _stream_id):
            _target_status[_slot]['TX_START'] = _pkt_time
            _target_status[_slot]['TX_TERMINATED'] = False
            _target_status[_slot]['TX_TGID'] = _dst_id
            _target_status[_slot]['TX_STREAM_ID'] = _stream_id
            _target_status[_slot]['TX_RFS'] = _rf_src
            _target_status[_slot]['TX_PEER'] = _peer_id
            logger.info('(%s) Unit call bridged to HBP System: %s TS: %s, UNIT: %s', _src._system, self._system, _slot, int_id(_dst_id))
            if CONFIG['REPORTS']['REPORT']:
                self._report.send_bridge_event('UNIT VOICE,START,TX,{},{},{},{},{},{}'.format(self._system, int_id(_stream_id), int_id(_peer_id), int_id(_rf_src), _slot, int_id(_dst_id)).encode(encoding='utf-8', errors='ignore'))

        # On the voice terminator, mark the TX stream ended so the stream-trimmer
        # doesn't later synthesize a duplicate timeout END for a cleanly-ended call.
        if _frame_type == HBPF_DATA_SYNC and _dtype_vseq == HBPF_SLT_VTERM:
            _target_status[_slot]['TX_TERMINATED'] = True

        # Set values for the contention handler to test on the next frame
        _target_status[_slot]['TX_TIME'] = _pkt_time
        _target_status[_slot]['TX_TYPE'] = _dtype_vseq
        self.send_system(_data)

    def dmrd_received(self, _peer_id, _rf_src, _dst_id, _seq, _slot, _call_type, _frame_type, _dtype_vseq, _stream_id, _data):
        if check_blocked(self, _peer_id, _rf_src, _dst_id, _slot, _call_type, _frame_type, _dtype_vseq, _stream_id):
            return
        if route_data(self, _peer_id, _rf_src, _dst_id, _slot, _call_type, _frame_type, _dtype_vseq, _stream_id, _data):
            return
        if _call_type == 'group':
            self.group_received(_peer_id, _rf_src, _dst_id, _seq, _slot, _frame_type, _dtype_vseq, _stream_id, _data)
        elif _call_type == 'unit':
            if self._system not in UNIT:
                logger.error('(%s) *UNIT CALL NOT FORWARDED* UNIT calling is disabled for this system (INGRESS)', self._system)
            else:
                self.unit_received(_peer_id, _rf_src, _dst_id, _seq, _slot, _frame_type, _dtype_vseq, _stream_id, _data)
        elif _call_type == 'vcsbk':
            logger.debug('CSBK recieved, but HBlink does not process them currently')
        else:
            logger.error('Unknown call type recieved -- not processed')

#
#

# Build a JSON-serializable view of the BRIDGES (conference bridge) structure.
def json_bridges(_bridges):
    out = {}
    for bridge, members in _bridges.items():
        out[bridge] = [{
            'SYSTEM':  m['SYSTEM'],
            'TS':      m['TS'],
            'TGID':    int_id(m['TGID']),
            'ACTIVE':  m['ACTIVE'],
            'TO_TYPE': m['TO_TYPE'],
            'TIMER':   m['TIMER'],
            'TIMEOUT': m['TIMEOUT'],
            'ON':      [int_id(t) for t in m['ON']],
            'OFF':     [int_id(t) for t in m['OFF']],
        } for m in members]
    return out


class BridgeReportServer(ReportServer):

    def send_bridge(self):
        self._send_json({'type': 'bridges', 'bridges': json_bridges(BRIDGES)})

    def send_blocked(self, _event):
        # A blocked key-up (check_blocked): its own event type, never a stream event.
        self._send_json(_event)

    def send_denied(self, _event):
        # A call kept off a repeater (close_denied): likewise its own event type.
        self._send_json(_event)

    def send_bridge_event(self, _data):
        # Call sites pass a CSV string; convert to a JSON stream event.
        # CSV: call_type,action,trx,system,stream_id,peer,src,slot,dst[,duration[,rssi[,loss[,loss_src]]]]
        # action START/END, or UPDATE: a live mid-call reading (latest rssi, loss so far)
        if isinstance(_data, (bytes, bytearray)):
            _data = _data.decode('utf-8', errors='ignore')
        p = _data.split(',')
        try:
            event = {
                # Canonical vocabulary: 'stream_start' / 'stream_end'. The 'action'
                # field is retained (START/END) -- the dashboard uses it for the
                # log label and hang-time handling.
                'type':      {'START': 'stream_start', 'UPDATE': 'stream_update'}.get(p[1], 'stream_end'),
                'call_type': p[0],
                'action':    p[1],
                'trx':       p[2],
                'system':    p[3],
                'stream_id': int(p[4]),
                'peer':      int(p[5]),
                'src':       int(p[6]),
                'slot':      int(p[7]),
                'dst':       int(p[8]),
            }
            # A START carries nothing after dst but, on a unit call, its target list
            # (with commas of its own), so the optional fields are read on UPDATE/END only.
            if len(p) > 9 and p[1] != 'START':
                event['duration'] = float(p[9])
            if len(p) > 10 and p[10] and p[1] != 'START':
                event['rssi'] = float(p[10])     # dBm: latest on UPDATE, call average on END
            if len(p) > 11 and p[11] and p[1] != 'START':
                event['loss'] = float(p[11])     # voice loss so far / for the call, percent
            if len(p) > 12 and p[12] and p[1] != 'START':
                event['loss_src'] = p[12]        # who measured it, if not this core ('c-bridge')
        except (IndexError, ValueError):
            logger.error('(REPORT) malformed bridge event: %s', _data)
            return
        self._send_json(event)

    def periodic_push(self):
        # Full config+bridge only on the resync tick; heartbeat otherwise (base
        # class). Bridge changes already propagate on-change via rule_timer_loop.
        if self._resync_due():
            self.send_config()
            self.send_bridge()


#************************************************
#      MAIN PROGRAM LOOP STARTS HERE
#************************************************

if __name__ == '__main__':

    import argparse
    import sys
    import os
    import signal

    # Change the current directory to the location of the application
    os.chdir(os.path.dirname(os.path.realpath(sys.argv[0])))

    # CLI argument parser - handles picking up the config file from the command line, and sending a "help" message
    parser = argparse.ArgumentParser()
    parser.add_argument('-c', '--config', action='store', dest='CONFIG_FILE', help='/full/path/to/config.file (usually hblink.cfg)')
    parser.add_argument('-r', '--rules', action='store', dest='RULES_FILE', help='/full/path/to/rules.file (usually rules.py)')
    parser.add_argument('-l', '--logging', action='store', dest='LOG_LEVEL', help='Override config file logging level.')
    cli_args = parser.parse_args()

    # Ensure we have a path for the config file, if one wasn't specified, then use the default (top of file)
    if not cli_args.CONFIG_FILE:
        cli_args.CONFIG_FILE = os.path.dirname(os.path.abspath(__file__))+'/hblink.cfg'

    # Call the external routine to build the configuration dictionary
    CONFIG = config.build_config(cli_args.CONFIG_FILE)

    # Ensure we have a path for the rules file, if one wasn't specified, then use the default (top of file)
    if not cli_args.RULES_FILE:
        cli_args.RULES_FILE = os.path.dirname(os.path.abspath(__file__))+'/rules.py'

    # Start the system logger
    if cli_args.LOG_LEVEL:
        CONFIG['LOGGER']['LOG_LEVEL'] = cli_args.LOG_LEVEL
    logger = log.config_logging(CONFIG['LOGGER'])
    logger.info('\n\nCopyright (c) 2013, 2014, 2015, 2016, 2018, 2019, 2020, 2021, 2026\n\tThe Regents of the K0USY Group. All rights reserved.\n')
    logger.debug('(GLOBAL) Logging system started, anything from here on gets logged')

    # Create the name-number mapping dictionaries
    peer_ids, subscriber_ids, talkgroup_ids = mk_aliases(CONFIG)

    # Import the ruiles file as a module, and create BRIDGES from it
    spec = importlib.util.spec_from_file_location("module.name", cli_args.RULES_FILE)
    rules_module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(rules_module)
        logger.info('(ROUTER) Routing bridges file found and bridges imported: %s', cli_args.RULES_FILE)
    except (ImportError, FileNotFoundError):
        sys.exit('(ROUTER) TERMINATING: Routing bridges file not found or invalid: {}'.format(cli_args.RULES_FILE))

    # Expand the per-OBP TGID<->bridge table (rules.OBP_BRIDGES, optional) into
    # synthetic bridge members, then build the routing rules file.
    _obp_bridges = getattr(rules_module, 'OBP_BRIDGES', {})
    BRIDGES = make_bridges(expand_obp_bridges(rules_module.BRIDGES, _obp_bridges))

    # Build the per-frame routing lookup indexes from the rules
    BRIDGE_SRC_INDEX, BRIDGE_BY_SYSTEM = index_bridges(BRIDGES)

    # Get rule parameter for private calls
    UNIT = rules_module.UNIT

    # Scheduled talkgroups (optional; schedules.py)
    SCHEDULES = load_schedules(rules_module)
    logger.info('(ROUTER) %s talkgroup schedule(s) loaded', len(SCHEDULES))

    # Blocked source IDs (optional; blocks.py)
    BLOCKS = load_blocks(rules_module)
    logger.info('(ROUTER) %s block(s) loaded', len(BLOCKS))

    # One-way data routes (optional; data_routes.py)
    DATA_ROUTES = load_data_routes(rules_module)
    logger.info('(ROUTER) %s data route(s) loaded', len(DATA_ROUTES))

    # Talkgroup priorities (optional; priority.py)
    PRIORITY = load_priority(rules_module)
    logger.info('(ROUTER) talkgroup priorities loaded for %s system(s)', len(PRIORITY))

    # The asyncio entry point: signal handling, reporting, a UDP endpoint for each
    # enabled system, and the rule-timer / stream-trimmer periodic tasks.
    async def async_main():
        global report_server
        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()

        def shutdown(signum):
            logger.info('(GLOBAL) SHUTDOWN: CONFBRIDGE IS TERMINATING WITH SIGNAL %s', signum)
            hblink_handler(signum, None)
            logger.info('(GLOBAL) SHUTDOWN: ALL SYSTEM HANDLERS EXECUTED - STOPPING')
            stop_event.set()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, shutdown, sig)
        # SIGHUP reloads rules.py in place (reload_rules): no restart, nobody dropped.
        loop.add_signal_handler(signal.SIGHUP, reload_rules)
        logger.info('(ROUTER) SIGHUP reloads the routing rules without a restart')

        # INITIALIZE THE REPORTING LOOP
        if CONFIG['REPORTS']['REPORT']:
            report_server = config_reports(CONFIG, BridgeReportServer)
        else:
            report_server = None
            logger.info('(REPORT) TCP Socket reporting not configured')

        # HBlink instance creation
        logger.info('(GLOBAL) HBlink \'bridge.py\' -- SYSTEM STARTING...')
        for system in CONFIG['SYSTEMS']:
            if CONFIG['SYSTEMS'][system]['ENABLED']:
                if CONFIG['SYSTEMS'][system]['MODE'] == 'OPENBRIDGE':
                    systems[system] = routerOBP(system, CONFIG, report_server)
                else:
                    systems[system] = routerHBP(system, CONFIG, report_server)
                await loop.create_datagram_endpoint(
                    lambda s=systems[system]: s,
                    local_addr=(CONFIG['SYSTEMS'][system]['IP'], CONFIG['SYSTEMS'][system]['PORT']))
                logger.debug('(GLOBAL) %s instance created: %s, %s', CONFIG['SYSTEMS'][system]['MODE'], system, systems[system])

        # Initialize the rule timer (user-activated stuff) and the stream trimmer
        loop.create_task(run_periodic(10, rule_timer_loop, '(ROUTER) rule timer'))
        loop.create_task(run_periodic(1, stream_trimmer_loop, '(ROUTER) stream trimmer'))

        await stop_event.wait()

    asyncio.run(async_main())

###############################################################################
# Talkgroup priority: rules.py's optional PRIORITY (Trestle writes it). On a repeater,
# which talkgroup gets a timeslot that two of them want. It decides about NETWORK calls
# only -- what bridge.routerHBP.bridge_group sends to a repeater. What a radio keys into
# the repeater is never refused or cut here: that is RF, before any core sees it.
#
#   PRIORITY = {
#       'DEFAULT': 50, 'EMERGENCY': 9, 'HIGH': 39, 'MUTE': 180,
#       'INTERRUPT': False, 'GAP': 1.0,
#       'SYSTEMS': {'VE7ABC-302123': {(1, 3027): 20, (1, 8771): 0}},
#   }
#
# Levels are 0 (most important) to 99. A lower number wins; equal numbers are first come,
# first served, as without priorities.
#
# DEFAULT    the level of a talkgroup SYSTEMS does not give one.
# EMERGENCY  levels 0..EMERGENCY are emergency traffic.
# HIGH       levels up to HIGH (emergency included) mute the slot after them.
# MUTE       seconds after the last frame of such a call during which network calls of a
#            higher number stay off that slot (0 = no mute). A talkgroup keyed locally
#            meanwhile is let through again, unless the mute is an emergency's.
# INTERRUPT  True: an emergency call cuts a less important network call mid-transmission.
#            False: it waits for that transmission to end, like any other.
# GAP        seconds of silence between the end sent for the call that was cut and the
#            emergency call, for the repeater to free the slot.
# SYSTEMS    {system: {(timeslot, tgid): level}}. A system that is not listed keeps plain
#            first come, first served.
#
# A less important talkgroup's GROUP_HANGTIME does not hold the slot against a more
# important one -- except a talkgroup that is on none of this system's bridges (a local
# one): nothing here ranks it, so its hold stands.
#
# Reloaded with the rest of rules.py on SIGHUP (bridge.reload_rules): a bad table keeps
# the running rules.
###############################################################################

LOWEST = 99
DEFAULTS = {'DEFAULT': 50, 'EMERGENCY': 9, 'HIGH': 39, 'MUTE': 180, 'INTERRUPT': False,
            'GAP': 1.0, 'SYSTEMS': {}}
MAX_MUTE = 3600
MAX_GAP = 5


def _level(v):
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= LOWEST


def _seconds(v, top):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= top


def check(table, known_systems):
    """Every problem with a PRIORITY table, in words (empty: fine)."""
    if not isinstance(table, dict):
        return ['PRIORITY must be a dict']
    errs = ['PRIORITY: unknown key {!r}'.format(k) for k in table if k not in DEFAULTS]
    t = dict(DEFAULTS, **table)
    for k in ('DEFAULT', 'EMERGENCY', 'HIGH'):
        if not _level(t[k]):
            errs.append('PRIORITY: {} must be 0 to {}'.format(k, LOWEST))
    if not errs and t['EMERGENCY'] > t['HIGH']:
        errs.append('PRIORITY: EMERGENCY must not be above HIGH')
    if not _seconds(t['MUTE'], MAX_MUTE):
        errs.append('PRIORITY: MUTE must be 0 to {} seconds'.format(MAX_MUTE))
    if not _seconds(t['GAP'], MAX_GAP):
        errs.append('PRIORITY: GAP must be 0 to {} seconds'.format(MAX_GAP))
    if not isinstance(t['INTERRUPT'], bool):
        errs.append('PRIORITY: INTERRUPT must be True or False')
    if not isinstance(t['SYSTEMS'], dict):
        return errs + ['PRIORITY: SYSTEMS must be a dict']
    for name, levels in t['SYSTEMS'].items():
        if name not in known_systems:
            errs.append('PRIORITY: system "{}" is not configured'.format(name))
        if not isinstance(levels, dict):
            errs.append('PRIORITY: {} must be a dict'.format(name))
            continue
        for key, level in levels.items():
            if not (isinstance(key, tuple) and len(key) == 2 and key[0] in (1, 2)
                    and isinstance(key[1], int) and 1 <= key[1] <= 16777215):
                errs.append('PRIORITY: {}: {!r} is not (timeslot, tgid)'.format(name, key))
            elif not _level(level):
                errs.append('PRIORITY: {} TS{} {}: level must be 0 to {}'.format(name, key[0], key[1], LOWEST))
    return errs


class Table:
    """PRIORITY compiled for the per-frame lookup: talkgroups as the 3 bytes on the wire."""

    def __init__(self, table=None):
        t = dict(DEFAULTS, **(table or {}))
        self.default, self.emergency, self.high = t['DEFAULT'], t['EMERGENCY'], t['HIGH']
        self.mute, self.interrupt, self.gap = t['MUTE'], t['INTERRUPT'], t['GAP']
        self.systems = {name: {(ts, tgid.to_bytes(3, 'big')): level
                               for (ts, tgid), level in levels.items()}
                        for name, levels in t['SYSTEMS'].items()}

    def __len__(self):
        return len(self.systems)

    def covers(self, system):
        return system in self.systems

    def level(self, system, ts, tgid):
        return self.systems[system].get((ts, tgid), self.default)

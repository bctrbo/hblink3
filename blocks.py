###############################################################################
# Blocked radio IDs: rules.py's optional BLOCKS (Trestle writes it). A call whose source
# ID matches an entry is dropped where it enters this core -- never routed to another
# system, so it reaches no repeater, hotspot or partner -- and reported as blocked
# instead (bridge.check_blocked). The radio is still heard on the repeater it keyed: that
# is RF, before any core sees it.
#
# One entry:
#   {'ID': 12, 'SRC': [(3027001, 3027001), (3020000, 3020099)],
#    'SYSTEMS': ['VE7ABC-302123'], 'UNTIL': 1765500000}
#
# ID       Trestle's rule id, an int, reported with each blocked call.
# SRC      inclusive (first, last) source ID ranges, 1..16777215.
# SYSTEMS  the systems whose ingress it applies to; empty = every system.
# UNTIL    Unix time the block ends (None = permanent). An entry past it is ignored, so a
#          block lifts on time without a new rules.py.
#
# Reloaded with the rest of rules.py on SIGHUP (bridge.reload_rules): a bad list keeps the
# running rules, as for BRIDGES and SCHEDULES.
###############################################################################

from bisect import bisect_right

MAX_ID = 16777215
KEYS = ('ID', 'SRC', 'SYSTEMS', 'UNTIL')


def check(blocks, known_systems):
    """Every problem with a BLOCKS list, in words (empty: fine). A system that is
    configured but disabled is accepted: the entry simply never matches there."""
    errs = []
    if not isinstance(blocks, (list, tuple)):
        return ['BLOCKS must be a list']
    seen = set()
    for i, b in enumerate(blocks):
        where = 'BLOCKS[{}]'.format(i)
        if not isinstance(b, dict):
            errs.append('{}: not a dict'.format(where))
            continue
        missing = [k for k in KEYS if k not in b]
        if missing:
            errs.append('{}: missing {}'.format(where, ', '.join(missing)))
            continue
        if not isinstance(b['ID'], int) or isinstance(b['ID'], bool):
            errs.append('{}: ID must be an int'.format(where))
        elif b['ID'] in seen:
            errs.append('{}: ID {} used twice'.format(where, b['ID']))
        else:
            seen.add(b['ID'])
        src = b['SRC']
        if not isinstance(src, (list, tuple)) or not src:
            errs.append('{}: SRC must be a non-empty list of (first, last) ranges'.format(where))
        else:
            for r in src:
                if (not isinstance(r, (list, tuple)) or len(r) != 2
                        or not all(isinstance(x, int) and not isinstance(x, bool) for x in r)):
                    errs.append('{}: SRC range {!r} is not (first, last)'.format(where, r))
                elif not 1 <= r[0] <= r[1] <= MAX_ID:
                    errs.append('{}: SRC range {!r} must be 1 <= first <= last <= {}'.format(where, tuple(r), MAX_ID))
        systems = b['SYSTEMS']
        if not isinstance(systems, (list, tuple)):
            errs.append('{}: SYSTEMS must be a list'.format(where))
        else:
            for s in systems:
                if s not in known_systems:
                    errs.append('{}: system "{}" is not configured'.format(where, s))
        until = b['UNTIL']
        if until is not None and (isinstance(until, bool) or not isinstance(until, (int, float))):
            errs.append('{}: UNTIL must be a Unix time or None'.format(where))
    return errs


class _Entry:
    __slots__ = ('id', 'starts', 'ends', 'until')

    def __init__(self, entry):
        self.id = entry['ID']
        self.until = entry['UNTIL']
        merged = []
        for first, last in sorted(tuple(r) for r in entry['SRC']):
            if merged and first <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], last)
            else:
                merged.append([first, last])
        self.starts = [r[0] for r in merged]
        self.ends = [r[1] for r in merged]

    def covers(self, src, now):
        if self.until is not None and now >= self.until:
            return False
        i = bisect_right(self.starts, src) - 1
        return i >= 0 and src <= self.ends[i]


class Table:
    """BLOCKS compiled for the per-call lookup: entries for one system, then the
    everywhere entries, each a bisect over its merged ranges."""

    def __init__(self, blocks=()):
        self.everywhere = []
        self.by_system = {}
        for b in blocks:
            e = _Entry(b)
            if b['SYSTEMS']:
                for s in b['SYSTEMS']:
                    self.by_system.setdefault(s, []).append(e)
            else:
                self.everywhere.append(e)
        self.count = len(blocks)

    def __bool__(self):
        return self.count > 0

    def __len__(self):
        return self.count

    def match(self, system, src, now):
        """The ID of the first block that stops `src` (an int) entering through
        `system` at `now`, else None."""
        for e in self.by_system.get(system, ()):
            if e.covers(src, now):
                return e.id
        for e in self.everywhere:
            if e.covers(src, now):
                return e.id
        return None

###############################################################################
# One-way data routes: rules.py's optional DATA_ROUTES (Trestle writes it). A data call
# (position reports: LRRP, the BrandMeister-style "302999" / "5057" destinations) whose
# destination matches an entry is handed, frame for frame, to exactly one SERVER system --
# a local data service that logs in there (Trestle's GPS/APRS decoder) -- and to nothing
# else: never bridged, so it is heard only on the repeater it was keyed on, wherever it
# came in (bridge.route_data).
#
# One entry:
#   {'DST': 302999, 'CALL': 'any', 'SLOTS': [1, 2], 'TO': 'GPS-13027162'}
#
# DST    the destination ID, 1..16777215: a talkgroup (group call) or a radio ID (private).
# CALL   'group', 'unit' (private) or 'any'.
# SLOTS  the timeslots it is accepted on, a non-empty subset of [1, 2].
# TO     the SERVER system the frames go to. A frame received on TO itself is never matched.
#
# The reply path (bridge.reply_data): a private (unit) data call that a service sends
# from its own system goes back to the radio it names -- to the system and slot that
# radio last sent a routed data call from, within REPLY_TIME -- and nowhere else. That is
# how gpsgate answers MOTOTRBO radios (ARS registration, link ACKs, LRRP requests). A
# radio never heard is not reached: the frames are dropped.
#
# Reloaded with the rest of rules.py on SIGHUP (bridge.reload_rules): a bad list keeps the
# running rules, as for BRIDGES, SCHEDULES and BLOCKS.
###############################################################################

MAX_ID = 16777215
KEYS = ('DST', 'CALL', 'SLOTS', 'TO')
CALLS = ('group', 'unit', 'any')


def check(routes, server_systems):
    """Every problem with a DATA_ROUTES list, in words (empty: fine). `server_systems` is
    the set of SERVER systems configured; TO must be one of them."""
    errs = []
    if not isinstance(routes, (list, tuple)):
        return ['DATA_ROUTES must be a list']
    seen = set()
    for i, r in enumerate(routes):
        where = 'DATA_ROUTES[{}]'.format(i)
        if not isinstance(r, dict):
            errs.append('{}: not a dict'.format(where))
            continue
        missing = [k for k in KEYS if k not in r]
        if missing:
            errs.append('{}: missing {}'.format(where, ', '.join(missing)))
            continue
        extra = sorted(set(r) - set(KEYS))
        if extra:
            errs.append('{}: unknown key(s) {}'.format(where, ', '.join(extra)))
        dst = r['DST']
        if not isinstance(dst, int) or isinstance(dst, bool) or not 1 <= dst <= MAX_ID:
            errs.append('{}: DST must be an int 1..{}'.format(where, MAX_ID))
        if r['CALL'] not in CALLS:
            errs.append('{}: CALL must be one of {}'.format(where, ', '.join(CALLS)))
        slots = r['SLOTS']
        if (not isinstance(slots, (list, tuple)) or not slots
                or any(s not in (1, 2) or isinstance(s, bool) for s in slots)):
            errs.append('{}: SLOTS must be a non-empty list of 1 and/or 2'.format(where))
        if r['TO'] not in server_systems:
            errs.append('{}: TO {!r} is not a SERVER system'.format(where, r['TO']))
        if isinstance(dst, int) and r['CALL'] in CALLS and isinstance(slots, (list, tuple)):
            for s in slots:
                for c in (('group', 'unit') if r['CALL'] == 'any' else (r['CALL'],)):
                    key = (dst, c, s)
                    if key in seen:
                        errs.append('{}: DST {} {} TS{} is routed twice'.format(where, dst, c, s))
                    seen.add(key)
    return errs


class Table:
    """DATA_ROUTES compiled for a per-frame lookup: (dst, call type, slot) -> TO."""

    def __init__(self, routes=()):
        self._map = {}
        for r in routes:
            calls = ('group', 'unit') if r['CALL'] == 'any' else (r['CALL'],)
            for s in r['SLOTS']:
                for c in calls:
                    self._map[(r['DST'], c, s)] = r['TO']
        self._n = len(list(routes))
        self._services = frozenset(self._map.values())

    def __len__(self):
        return self._n

    def __bool__(self):
        return bool(self._map)

    def services(self):
        """The systems data is routed to (the only ones whose data calls are replies)."""
        return self._services

    def match(self, system, dst, call_type, slot):
        """The SERVER system a frame goes to, or None. Never back to where it came from."""
        to = self._map.get((dst, call_type, slot))
        if to is None or to == system:
            return None
        return to

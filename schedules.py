###############################################################################
# Scheduled talkgroups: a part-time (TO_TYPE 'ON') bridge member held active for a
# window on the clock, as rules.py's optional SCHEDULES lists them (Trestle writes it;
# its recur.py is the same rule). bridge.rule_timer_loop() asks window_end() every pass
# and keeps the member ACTIVE with its TIMER at least the window's end, so a keyup inside
# the window cannot shorten it, a reload or a restart inside it picks it up again within
# a pass, and after the end the member is ordinary part time again (it drops TIMEOUT
# after the last keyup, or at the end if that was earlier).
#
# One entry:
#   {'SYSTEM': 'VE7ABC-302123', 'TS': 2, 'TGID': 3027, 'NAME': 'BC DMR Net',
#    'TZ': 'America/Vancouver', 'FREQ': 'weekly', 'DAYS': [4], 'MONTH_DAY': None,
#    'NTH': None, 'DATE': None, 'START': '20:00', 'MINUTES': 60, 'LEAD': 10, 'LAG': 0,
#    'SKIP': ['2026-12-25']}
#
# FREQ weekly (DAYS: 0 = Monday .. 6 = Sunday) | monthly_day (MONTH_DAY 1-31; a month
# without it has none) | monthly_nth (NTH 1-4 or -1 = last, DAYS[0]) | once (DATE,
# YYYY-MM-DD). START is HH:MM on TZ's wall clock; the window is START - LEAD minutes to
# START + MINUTES + LAG minutes of real time, less any SKIP dates (the date it starts).
###############################################################################

import calendar
from datetime import date, datetime, time, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:                                   # Python < 3.9
    ZoneInfo = None

FREQS = ('weekly', 'monthly_day', 'monthly_nth', 'once')
MAX_MINUTES = 24 * 60
MAX_PAD = 240                                         # LEAD / LAG, minutes
KEYS = ('SYSTEM', 'TS', 'TGID', 'TZ', 'FREQ', 'DAYS', 'START', 'MINUTES')


def check(schedules, enabled_systems):
    """Every problem with a SCHEDULES list, in words (empty: fine). The checks run at
    startup (exit) and at a reload (refused, previous rules kept), as for BRIDGES."""
    errs = []
    if not isinstance(schedules, (list, tuple)):
        return ['SCHEDULES must be a list']
    for i, s in enumerate(schedules):
        where = 'SCHEDULES[{}]'.format(i)
        if not isinstance(s, dict):
            errs.append('{}: not a dict'.format(where))
            continue
        missing = [k for k in KEYS if k not in s]
        if missing:
            errs.append('{}: missing {}'.format(where, ', '.join(missing)))
            continue
        if s['SYSTEM'] not in enabled_systems:
            errs.append('{}: system "{}" is not enabled'.format(where, s['SYSTEM']))
        if s['TS'] not in (1, 2):
            errs.append('{}: TS must be 1 or 2'.format(where))
        if ZoneInfo is None:
            errs.append('{}: this Python has no zoneinfo'.format(where))
        else:
            try:
                ZoneInfo(s['TZ'])
            except Exception:
                errs.append('{}: unknown time zone {!r}'.format(where, s['TZ']))
        if s['FREQ'] not in FREQS:
            errs.append('{}: FREQ must be one of {}'.format(where, ', '.join(FREQS)))
        days = s.get('DAYS') or []
        if any(d not in range(7) for d in days):
            errs.append('{}: DAYS are 0 (Monday) to 6 (Sunday)'.format(where))
        if s['FREQ'] == 'weekly' and not days:
            errs.append('{}: a weekly schedule needs DAYS'.format(where))
        if s['FREQ'] == 'monthly_day' and not (isinstance(s.get('MONTH_DAY'), int) and 1 <= s['MONTH_DAY'] <= 31):
            errs.append('{}: MONTH_DAY must be 1 to 31'.format(where))
        if s['FREQ'] == 'monthly_nth' and (s.get('NTH') not in (1, 2, 3, 4, -1) or len(days) != 1):
            errs.append('{}: monthly_nth needs NTH (1-4 or -1) and one day'.format(where))
        try:
            time.fromisoformat(s['START'])
            if s['FREQ'] == 'once':
                date.fromisoformat(s.get('DATE') or '')
            for d in s.get('SKIP') or []:
                date.fromisoformat(d)
        except (TypeError, ValueError):
            errs.append('{}: START is HH:MM, DATE and SKIP are YYYY-MM-DD'.format(where))
        if not (isinstance(s['MINUTES'], int) and 1 <= s['MINUTES'] <= MAX_MINUTES):
            errs.append('{}: MINUTES must be 1 to {}'.format(where, MAX_MINUTES))
        for k in ('LEAD', 'LAG'):
            v = s.get(k, 0)
            if not (isinstance(v, int) and 0 <= v <= MAX_PAD):
                errs.append('{}: {} must be 0 to {}'.format(where, k, MAX_PAD))
    return errs


def _nth_weekday(year, month, weekday, nth):
    days = [d for d in calendar.Calendar().itermonthdates(year, month)
            if d.month == month and d.weekday() == weekday]
    if nth == -1:
        return days[-1]
    return days[nth - 1] if nth <= len(days) else None


def on_day(s, d):
    """Does a window of this schedule start (before LEAD) on local date d?"""
    if d.isoformat() in (s.get('SKIP') or ()):
        return False
    f = s['FREQ']
    if f == 'weekly':
        return d.weekday() in s['DAYS']
    if f == 'monthly_day':
        return d.day == s['MONTH_DAY']
    if f == 'monthly_nth':
        return d == _nth_weekday(d.year, d.month, s['DAYS'][0], s['NTH'])
    if f == 'once':
        return d.isoformat() == s['DATE']
    return False


def window_end(s, now):
    """If `now` (Unix seconds) is inside one of this schedule's windows, the Unix time
    that window ends; else None. Windows that began up to two days earlier (a long one
    with LAG) and the next day's (LEAD before midnight) are looked at."""
    tz = ZoneInfo(s['TZ'])
    at = datetime.fromtimestamp(now, timezone.utc)
    today = at.astimezone(tz).date()
    start = time.fromisoformat(s['START'])
    best = None
    for delta in (-2, -1, 0, 1):
        d = today + timedelta(days=delta)
        if not on_day(s, d):
            continue
        st = datetime.combine(d, start, tzinfo=tz).astimezone(timezone.utc)
        begin = st - timedelta(minutes=s.get('LEAD', 0))
        end = st + timedelta(minutes=s['MINUTES'] + s.get('LAG', 0))
        if begin <= at < end and (best is None or end > best):
            best = end
    return best.timestamp() if best is not None else None

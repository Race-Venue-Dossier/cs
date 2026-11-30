"""Lympik course report (PDF from the Lympik app, training courses from Nov 2026 on).

Page 1 holds a text layer like
    TAP-000015 · 2026-11-30 15:42 UTC · Slalom            (or "· Giant slalom")
    Drop 61 m Total gates 25 Average pitch 26.6 %
    Length 230 m ...
    NO TYPE DISTANCE m OFFSET m PITCH % ANGLE ° [WIDTH m GAP m]
    1 Open — — —
    2 Open 10.88 2.84 35 −32
    5 HAIRPIN 10.33 1.78 29 27 5.83
    25 Open 10.16 — 8
    ...
    www.lympik.com
Row n: distance and pitch of the leg INTO gate n, offset and turn AT gate n (Lympik: "Distance and pitch are the
leg into the gate"). Gate 1 has no leg (no start point, stored as 0 m), the last gate no turn, and there is no
finish leg (stored as 0 m).

Conventions, checked on the first four reports (Copper Mountain, Nov 2026): the distance is the slope distance
(the gate distances add up to "Length"), the pitch is a gradient in % (tangent), angle and offset are in plan view
(the offset follows from the angle and the horizontal legs within 0.05 m). That is the convention of the surveyed
race documents except for the pitch, which those give as a sine: the pitch is converted, everything else is kept.
The figure types come from the report itself (HAIRPIN, VERTICAL, DELAYED), they are not inferred.
"""
import os, re, math, logging
import course, ks_lib
import gps_pdf

logging.getLogger('pdfminer').setLevel(logging.ERROR)   # Lympik PDFs trigger harmless colour warnings

HEAD = re.compile(r'TAP-\d+\s*·\s*(\d{4})-(\d{2})-(\d{2})\s+\d{1,2}:\d{2}\s*UTC\s*·\s*(Giant slalom|Slalom)\b', re.I)
ROW = re.compile(r'^(\d+)\s+(Open|Delayed|Hairpin|Vertical)\s+(.*)$', re.I)
TOTAL = re.compile(r'Total gates\s+(\d+)', re.I)
TYPES = {'open': 'Open', 'delayed': 'Delayed', 'hairpin': 'Hairpin', 'vertical': 'V.Comb'}


def is_lympik_text(text):
    return bool(text) and 'lympik.com' in text.lower() and HEAD.search(text) is not None


def fnum(t):
    t = t.replace('−', '-').replace('–', '-')
    return None if t in ('—', '-') else float(t)


def date_of(hm, fname):
    """date in the file name ('Copper Mountain GS 26.11.26 CS.pdf') when it fits the report, else the report's date.
    The report gives UTC: a course measured in the evening in America would otherwise move to the next day."""
    rep = '%s-%s-%s' % hm.group(1, 2, 3)
    tm = gps_pdf.TDATE.search(fname)
    if tm:
        d, m, y = int(tm.group(1)), int(tm.group(2)), int(tm.group(3))
        if y < 100: y += 2000
        if 1 <= d <= 31 and 1 <= m <= 12:
            fn = '%04d-%02d-%02d' % (y, m, d)
            import datetime
            try:
                gap = abs((datetime.date.fromisoformat(fn) - datetime.date.fromisoformat(rep)).days)
            except ValueError:
                gap = 99
            if gap <= 1: return fn
    return rep


def venue_from_folder(rel):
    """'Training/copper mountain 26 nov -4 dec/x.pdf' -> 'Copper Mountain' (folder name up to the first number)"""
    for part in reversed(os.path.dirname(rel).split('/')):
        name = re.split(r'\s*\d', part)[0].strip(' -_')
        if name and name.lower() not in ('training', 'trainings', 'race', 'races', 'past seasons'):
            return ' '.join(w.capitalize() for w in name.split())
    return ''


def from_pdf(path, rel):
    """-> (disc, course) ; raises when the file is not a readable Lympik course report.
    rel: path of the file in Dropbox (folder names help to find venue and label)."""
    import pdfplumber
    with pdfplumber.open(path) as pdf:
        text = '\n'.join((p.extract_text() or '') for p in pdf.pages[:2])
    hm = HEAD.search(text)
    assert hm and 'lympik.com' in text.lower(), 'not a Lympik course report'
    disc = 'GS' if hm.group(4).lower().startswith('giant') else 'SL'
    fname = os.path.basename(rel)
    date = date_of(hm, fname)
    raw = []
    for l in text.split('\n'):
        m = ROW.match(l.strip())
        if not m: continue
        v = [fnum(x) for x in m.group(3).split()[:4]]
        v += [None] * (4 - len(v))
        raw.append((int(m.group(1)), TYPES[m.group(2).lower()], v))
    # the course map on page 2 repeats the gate numbers but never with a type word, so only page-1 rows match
    assert [n for n, _, _ in raw] == list(range(1, len(raw) + 1)), 'rows not numbered 1..N'
    tm = TOTAL.search(text)
    assert tm and int(tm.group(1)) == len(raw), 'header says %s gates, found %d rows' % (tm and tm.group(1), len(raw))
    assert len(raw) >= 8, 'too few gates'
    sinp = lambda s: None if s is None else round(100 * math.sin(math.atan(s / 100.0)), 1)
    gates = []
    for n, t, (d, o, s, a) in raw:
        fl = 0
        if a is None: a = 0.0; fl |= 1
        if o is None: o = 0.0; fl |= 2
        gates.append({'n': n, 't': t, 'd': d, 'o': o, 'a': a, 'p': sinp(s), 'fl': fl})
    # gate 1: no leg into it (the report has no start point)
    g1 = gates[0]
    g1['d'] = 0.0
    if g1['p'] is None: g1['p'] = gates[1]['p']
    for g in gates:
        assert g['d'] is not None and g['p'] is not None, 'gate %d without distance or pitch' % g['n']
    venue, nat = gps_pdf.venue_of(fname, *reversed(os.path.dirname(rel).split('/')))
    if not venue:
        venue = venue_from_folder(rel) or re.split(r'\s+(?:sl|gs)\b', fname, flags=re.I)[0].strip().title()
        nat = ks_lib.NAT.get(venue, '')
    c = {'kind': 'T', 'season': course.season(date), 'date': date, 'venue': venue, 'nat': nat, 'series': '', 'tc': False,
         'run': 0, 'label': gps_pdf.label_of('', rel), 'piste': '', 'setter': '', 'src': 'G', 'tool': 'Lympik',
         'file': fname, 'gates': gates,
         # no finish leg in the report: a zero-length one keeps the page's course drawing as for every other course
         # and changes none of the values (length, drop and pitch add 0)
         'fin': {'d': 0.0, 'p': gates[-1]['p']}}
    c['m'] = course.metrics(c)
    assert c['m']['nreg'] >= 5, 'too few regular gates to compute values'
    return disc, c

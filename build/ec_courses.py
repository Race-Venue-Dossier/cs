"""Europa Cup page: course records of the men's EC slalom races from the survey files of the EC team.

Usage: python build/ec_courses.py <folder>   (searched recursively; writes data/ec/courses_sl.json)

Two file kinds, both from the same survey software as the World Cup documents:
- PDF  2024-11-24_Levi_EC_Men_SL_1Run.pdf (also *_pitch_final.pdf): table + plan, read exactly like the World Cup
  race PDFs (course.from_pdf)
- XLSX 2025-11-21_Levi_EC_Men_SL_1Run.xlsx: sheet "Gates" with the same gate table (colour, type, distance, offset,
  vertical drop, pitch = drop / distance, angle, hairpin width and distance, finish row) but no plan: the plan is
  rebuilt from distances, pitches and angles (ks_lib.recon, as for the World Cup courses without plan; checked on
  EC PDFs with plan: 1-3 m off over a 600 m course) and the course is flagged 'recon'.
Same rules as the World Cup page: course.metrics() (figures and strongly deviating gates never count as regular gates).
A run found twice (PDF and XLSX) is kept once, the PDF first (it carries the measured plan).
"""
import os, re, sys, json, glob, math
B = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(B)
sys.path.insert(0, B)
import course, ks_lib

RX = re.compile(r'(\d{4}-\d{2}-\d{2})_(.+?)_+(EC)_(Men|Women)_(SL|GS)_(\d)Run')
VENUE = {'Val-di-Fassa': 'Val di Fassa', 'Pozza': 'Val di Fassa', 'Pozza-di-Fassa': 'Val di Fassa', 'Gstaad-Saanenland': 'Gstaad', 'Klaeppen': 'Kläppen',
         'Klappen': 'Kläppen', 'Storklinten': 'Storklinten', 'Storklinton': 'Storklinten', 'Baqueira': 'Baqueira-Beret'}
NAT = {'Obereggen': 'ITA', 'Val di Fassa': 'ITA', 'Pozza di Fassa': 'ITA', 'Jaun': 'SUI', 'Berchtesgaden': 'GER', 'Levi': 'FIN',
       'Narvik': 'NOR', 'Gstaad': 'SUI', 'Kläppen': 'SWE', 'Hafjell': 'NOR', 'Baqueira-Beret': 'ESP', 'Norefjell': 'NOR',
       'Oppdal': 'NOR', 'Storklinten': 'SWE', 'Crans-Montana': 'SUI', 'Schladming': 'AUT'}
TYPES = {'open': 'Open', 'hairpin': 'Hairpin', 'v.comb': 'V.Comb', 'vertical': 'V.Comb', 'delayed': 'Delayed', 'finish': 'Finish'}


def info_of(path):
    b = re.sub(r'_pitch_final(?=\.(pdf|xlsx)$)', '', os.path.basename(path), flags=re.I)
    m = RX.match(b)
    if not m: return None
    raw = m.group(2); venue = VENUE.get(raw, raw.replace('-', ' ') if raw not in NAT else raw)
    return {'file': b, 'date': m.group(1), 'venue': venue, 'gen': 'M' if m.group(4) == 'Men' else 'W',
            'disc': m.group(5), 'run': int(m.group(6))}


def record(info, gates, fin, recon, src_file):
    out = {'kind': 'R', 'season': course.season(info['date']), 'date': info['date'], 'venue': info['venue'],
           'nat': NAT.get(info['venue'], ''), 'series': 'EC', 'tc': False, 'run': info['run'], 'label': '', 'piste': '',
           'setter': '', 'src': 'M', 'file': src_file, 'gates': gates, 'fin': fin, 'recon': recon}
    out['m'] = course.metrics(out)
    assert out['m']['nreg'] >= 5, 'too few regular gates to compute values'
    return out


def from_pdf(path, info):
    # course.from_pdf knows the World Cup series only: hand it the name with WC, then put the EC data back
    wc_name = info['file'].replace('_EC_', '_WC_').replace('.xlsx', '.pdf')
    ks_lib.VENUE.setdefault(info['venue'], info['venue']); ks_lib.NAT.setdefault(info['venue'], NAT.get(info['venue'], ''))
    gen, disc, c = course.from_pdf(path, wc_name)
    assert disc == info['disc'] and gen == info['gen']
    return record(info, c['gates'], c['fin'], False, info['file'])


def from_xlsx(path, info):
    import openpyxl, warnings
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        ws = openpyxl.load_workbook(path, data_only=True)['Gates']
    rows = list(ws.iter_rows(values_only=True))
    hdr = [str(h or '').replace('\n', ' ').lower() for h in rows[0]]
    col = lambda key: next(i for i, h in enumerate(hdr) if h.startswith(key))
    iN, iC, iT, iD, iO, iP, iA = col('gate no'), col('color'), col('type'), col('distance'), col('h. offset'), col('pitch'), col('angle')
    iW, iCD = col('hairpin width'), col('hairpin distance')
    f = lambda v: None if v in (None, '') else float(v)
    gates = []; fin = None
    for r in rows[1:]:
        t = TYPES.get(str(r[iT] or '').strip().lower())
        if not t: continue
        d = f(r[iD]); p = f(r[iP]); p = None if p is None else round(100 * p, 1)
        if t == 'Finish':
            fin = {'d': d, 'p': p}; break
        o, a = f(r[iO]), f(r[iA])
        g = {'n': int(r[iN]), 't': t, 'd': d, 'o': o if o is not None else 0.0, 'p': p if p is not None else 0.0,
             'a': a if a is not None else 0.0, 'c': 'r' if str(r[iC] or '').strip().upper() == 'RED' else 'b',
             'w': f(r[iW]), 'cd': f(r[iCD]), 'fl': (1 if a is None else 0) | (2 if o is None else 0)}
        gates.append(g)
    assert gates and fin, 'no gates or no finish row'
    assert [g['n'] for g in gates] == list(range(1, len(gates) + 1)), 'gate numbers not 1..N'
    P = ks_lib.recon(gates, fin, 0.0)
    for g, (x, y) in zip(gates, P):
        g['x'], g['y'] = round(x, 2), round(y, 2)
    fin['x'], fin['y'] = round(P[-1][0], 2), round(P[-1][1], 2)
    return record(info, gates, fin, True, info['file'])


def build(folder):
    files = sorted(glob.glob(os.path.join(folder, '**', '*'), recursive=True))
    runs = {}; log = []
    for path in files:
        ext = os.path.splitext(path)[1].lower()
        if ext not in ('.pdf', '.xlsx'): continue
        info = info_of(path)
        if not info: log.append(('skipped (name)', path)); continue
        if info['gen'] != 'M' or info['disc'] != 'SL': log.append(('skipped (not men SL)', path)); continue
        key = (info['date'], info['run'])
        if key in runs and (runs[key]['recon'] is False or ext == '.xlsx'):
            log.append(('duplicate', path)); continue
        try:
            c = from_pdf(path, info) if ext == '.pdf' else from_xlsx(path, info)
        except Exception as e:
            log.append(('ERROR %s' % (str(e) or type(e).__name__), path)); continue
        runs[key] = c
    C = sorted(runs.values(), key=lambda c: (c['date'], c['run']))
    return C, log


if __name__ == '__main__':
    C, log = build(sys.argv[1])
    out = os.path.join(ROOT, 'data', 'ec'); os.makedirs(out, exist_ok=True)
    json.dump(C, open(os.path.join(out, 'courses_sl.json'), 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
    for what, p in log: print(what, os.path.basename(p))
    print('EC courses: %d (%d from XLSX, plan rebuilt), seasons %s' % (len(C), sum(c['recon'] for c in C),
          ', '.join(sorted({c['season'] for c in C}))))

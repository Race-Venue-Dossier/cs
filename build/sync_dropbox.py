"""Daily Dropbox check.

Downloads the shared Dropbox folder (as zip via the shared link), compares every file with data/manifest.json
and handles what is new or changed:

- MBCD survey PDF of a men's SL/GS race (name like 2026-01-11_Adelboden_WC_Men_SL_2Run.pdf)
    -> read automatically, same rules as the original pipeline, stored in data/auto/<SL|GS>/
    -> skipped as 'duplicate' if that race run is already in the data set
- Lympik course report (PDF from the Lympik app) or GPS course-setting PDF -> read automatically (training)
- other course documents (GPS sheets / screenshots, Excel, PDFs in another layout)
    -> 'pending': listed on the page and in an issue; they need the OCR + visual check done in a session
- everything else (women's races, videos, timing files, ...) -> 'ignored'

The first run (no manifest yet, or --baseline) records what is there as known: those files are covered
by the base data set built in the workshop. Survey PDFs of a season newer than the base data are still
processed on that run (e.g. a race of the season that has just started), and so is every file changed
in Dropbox after the copy the base data were built from (BASE_SOURCES).

Usage: python build/sync_dropbox.py [--zip local.zip] [--baseline]
Writes data/manifest.json, data/status.json, data/auto/**; prints a summary and, on GitHub,
sets the step outputs `changed`, `pending` and `added`.
"""
import os, re, sys, io, json, hashlib, zipfile, datetime, unicodedata, tempfile, argparse, urllib.request, traceback

B = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(B); DATA = os.path.join(ROOT, 'data')
sys.path.insert(0, B)
import course, gps_pdf, lympik_pdf

def dl(u):
    return u if 'dl=1' in u else re.sub(r'([?&])dl=0', r'\1dl=1', u) if 'dl=0' in u else u + ('&' if '?' in u else '?') + 'dl=1'


def sources():
    """shared Dropbox folders to check: data/config.json (inside the encrypted data store)
    {"sources": [{"url": ..., "prefix": ""}, {"url": ..., "prefix": "26-27 Training/"}]}  (or DROPBOX_URL for one folder).
    prefix: put in front of the file paths of that folder, so paths stay unique across folders."""
    if os.environ.get('DROPBOX_URL'): return [{'url': dl(os.environ['DROPBOX_URL']), 'prefix': ''}]
    cfg = load(os.path.join(DATA, 'config.json'), {})
    S = cfg.get('sources') or ([{'url': cfg['dropbox_url'], 'prefix': ''}] if cfg.get('dropbox_url') else [])
    if not S: raise SystemExit('no Dropbox link: set DROPBOX_URL or "sources" in data/config.json')
    return [{'url': dl(x['url']), 'prefix': x.get('prefix', ''), 'rename': x.get('rename', [])} for x in S]


REVIEW_EXT = {'.jpg', '.jpeg', '.png', '.heic', '.xlsx', '.xls', '.xlsm', '.pdf', '.csv'}
# date of the Dropbox copy the base data set was built from; on the first run, files changed after it are handled as new
BASE_SOURCES = (2026, 10, 8)
SKIP_NAMES = {'.ds_store', 'thumbs.db', 'desktop.ini'}
# version of the PDF readers: when a reader learns a new layout, PDFs set aside as 'ignored' by an older version are
# read once more (2: Lympik course reports, Nov 2026)
READER = 2


def now():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def load(p, default):
    try:
        return json.load(open(p, encoding='utf-8'))
    except FileNotFoundError:
        return default


def save(p, obj):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1, sort_keys=True); f.write('\n')


def download(url, waits=(60, 180)):
    """download the shared folder as zip; Dropbox sometimes answers with a short server error (500/502/503/429),
    so the download is tried again after 1 and 3 minutes. The error message never contains the link."""
    import time, urllib.error
    for n in range(len(waits) + 1):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'course-setting-sync'})
            with urllib.request.urlopen(req, timeout=600) as r:
                blob = r.read()
            break
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ConnectionError) as e:
            code = getattr(e, 'code', None)
            retry = code is None or code in (429, 500, 502, 503, 504)
            if not retry or n == len(waits):
                raise SystemExit('Dropbox download failed (%s) after %d attempt(s)' % (code or type(e).__name__, n + 1))
            print('Dropbox answered %s, trying again in %d s' % (code or type(e).__name__, waits[n]), flush=True)
            time.sleep(waits[n])
    if not blob.startswith(b'PK'):
        raise SystemExit('Dropbox did not return a zip (link changed or folder no longer shared?)')
    return blob


def entries(zf, prefix='', rename=()):
    """rename: [[from, to], ...] applied to the start of each path, so files keep the paths they had when they
    came from a narrower shared folder (e.g. 'PAST SEASONS/' -> '', 'Training/' -> '26-27 Training/')"""
    for zi in zf.infolist():
        if zi.is_dir(): continue
        p = unicodedata.normalize('NFC', zi.filename).lstrip('/')
        for a, b in rename:
            if p.startswith(a):
                p = b + p[len(a):]; break
        p = prefix + p
        base = os.path.basename(p)
        if not base or base.lower() in SKIP_NAMES or base.startswith('._') or '__MACOSX' in p: continue
        yield p, zi


def existing_keys():
    K = {'SL': set(), 'GS': set()}
    for d in K:
        for c in load(os.path.join(DATA, 'base', 'courses_%s.json' % d.lower()), []):
            K[d].add(course.key(c))
        for f in os.listdir(os.path.join(DATA, 'auto', d)) if os.path.isdir(os.path.join(DATA, 'auto', d)) else []:
            K[d].add(course.key(load(os.path.join(DATA, 'auto', d, f), None)))
    return K


def sk(season):
    return int(season[:2])


def newest_season():
    S = [c['season'] for d in ('sl', 'gs') for c in load(os.path.join(DATA, 'base', 'courses_%s.json' % d), [])]
    return max(S, key=sk)


def newer_survey(path, newest):
    """survey PDF of a season the base data set does not cover yet (processed even on the first run)"""
    info = course.name_info(path) if path.lower().endswith('.pdf') else None
    return bool(info) and sk(course.season(info['date'])) > sk(newest)


def pdf_text(blob):
    import pdfplumber
    with tempfile.NamedTemporaryFile(suffix='.pdf') as t:
        t.write(blob); t.flush()
        with pdfplumber.open(t.name) as pdf:
            return '\n'.join((p.extract_text() or '') for p in pdf.pages[:2])


def classify(path, blob, keys):
    """-> (status, note, disc, course or None)"""
    ext = os.path.splitext(path)[1].lower()
    if blob[:5] == b'%PDF-': ext = '.pdf'          # some exports come without file extension
    info = course.name_info(path) if ext == '.pdf' else None
    if info:
        if info['gen'] != 'M':
            return 'ignored', "women's race (page covers men only)", None, None
        with tempfile.NamedTemporaryFile(suffix='.pdf') as t:
            t.write(blob); t.flush()
            try:
                gen, disc, c = course.from_pdf(t.name, os.path.basename(path))
            except Exception as e:
                return 'pending', 'survey PDF could not be read automatically: %s' % (str(e) or type(e).__name__)[:160], None, None
        c['file'] = os.path.basename(path)
        if course.key(c) in keys[disc]:
            return 'duplicate', 'race run already in the data set', disc, None
        return 'added', 'read automatically (%d gates, %d regular)' % (len(c['gates']), c['m']['nreg']), disc, c
    if ext == '.pdf':
        try:
            text = pdf_text(blob)
        except Exception as e:
            return 'pending', 'PDF could not be opened: %s' % (str(e) or type(e).__name__)[:120], None, None
        if lympik_pdf.is_lympik_text(text):
            with tempfile.NamedTemporaryFile(suffix='.pdf') as t:
                t.write(blob); t.flush()
                try:
                    disc, c = lympik_pdf.from_pdf(t.name, path)
                except Exception as e:
                    return 'pending', 'Lympik course report could not be read automatically: %s' % (str(e) or type(e).__name__)[:140], None, None
            if course.key(c) in keys[disc]:
                return 'duplicate', 'training course already in the data set', disc, None
            return 'added', 'Lympik course report read automatically (%d gates, %d regular)' % (len(c['gates']), c['m']['nreg']), disc, c
        if gps_pdf.is_gps_pdf_text(text):
            with tempfile.NamedTemporaryFile(suffix='.pdf') as t:
                t.write(blob); t.flush()
                try:
                    disc, c = gps_pdf.from_pdf(t.name, path)
                except Exception as e:
                    return 'pending', 'GPS course-setting PDF could not be read automatically: %s' % (str(e) or type(e).__name__)[:140], None, None
            if course.key(c) in keys[disc]:
                return 'duplicate', 'training course already in the data set', disc, None
            return 'added', 'GPS course setting read automatically (%d gates, %d regular)' % (len(c['gates']), c['m']['nreg']), disc, c
        if len(text.strip()) > 40:
            return 'ignored', 'timing list or other document (no course setting)', None, None
        return 'pending', 'PDF without text layer (scan?): needs OCR / visual check in a session', None, None
    if ext in REVIEW_EXT:
        return 'pending', 'needs OCR / visual check in a session', None, None
    return 'ignored', 'not a course document', None, None


def apply_corrections(man):
    """manual corrections confirmed by the coach (data/corrections.json, encrypted):
    {"<Dropbox path>": {"date": "2026-11-05", "why": "..."}} - applied to the course read from that file, on every
    check, so they survive a re-read of the file"""
    cor = load(os.path.join(DATA, 'corrections.json'), {})
    for path, fix in cor.items():
        v = man.get(path)
        if not v or not v.get('course') or not os.path.exists(os.path.join(ROOT, v['course'])): continue
        fn = os.path.join(ROOT, v['course']); c = load(fn, None); changed = False
        for k in ('date', 'label', 'venue', 'nat'):
            if k in fix and c.get(k) != fix[k]:
                c[k] = fix[k]; changed = True
        if 'date' in fix: c['season'] = course.season(c['date'])
        if changed:
            save(fn, c); print('correction applied to', 'a course' if os.environ.get('GITHUB_ACTIONS') else path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--zip', action='append', help='local zip instead of downloading; zip=prefix for a second folder (repeatable)')
    ap.add_argument('--baseline', action='store_true', help='record all current files as known, process nothing')
    ap.add_argument('--rename', nargs=2, action='append', default=[], metavar=('FROM', 'TO'), help='path rename for --zip (repeatable)')
    ap.add_argument('--max-new', type=int, default=int(os.environ.get('MAX_NEW', 60)),
                    help='stop without saving when more files than this are new (a changed folder layout would make every file look new)')
    a = ap.parse_args()

    if a.zip:   # --zip file.zip[=prefix], several allowed
        src = [{'zip': z.split('=')[0], 'prefix': z.split('=')[1] if '=' in z else '', 'rename': a.rename} for z in a.zip]
    else:
        src = sources()
    zips = []
    for x in src:
        blob = open(x['zip'], 'rb').read() if 'zip' in x else download(x['url'])
        zips.append((zipfile.ZipFile(io.BytesIO(blob)), x['prefix'], x.get('rename', [])))
    # single survey PDF handed over by hand (workflow input pdf_url/pdf_name, e.g. a short-lived download link of
    # a race that is not in the Dropbox yet): read like a Dropbox file under 'manual/', never counted as removed
    xu, xn = os.environ.get('EXTRA_PDF_URL', '').strip(), os.path.basename(os.environ.get('EXTRA_PDF_NAME', '').strip())
    if xu and xn:
        with urllib.request.urlopen(urllib.request.Request(xu, headers={'User-Agent': 'Mozilla/5.0'}), timeout=60) as r:
            pdf = r.read()
        if pdf[:5] != b'%PDF-': raise SystemExit('pdf_url did not return a PDF')
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as z: z.writestr(xn, pdf)
        zips.append((zipfile.ZipFile(io.BytesIO(buf.getvalue())), 'manual/', []))
        print('manual PDF: %d bytes' % len(pdf))
    man_p = os.path.join(DATA, 'manifest.json'); st_p = os.path.join(DATA, 'status.json')
    man = load(man_p, {}); status = load(st_p, {})
    baseline = a.baseline or not man
    keys = existing_keys(); newest = newest_season()
    t = now(); added = []; new_pending = []; changed = False
    seen = set()
    files = sorted(((zf, p, zi) for zf, pre, ren in zips for p, zi in entries(zf, pre, ren)), key=lambda x: x[1])
    moved = 0
    if man and not baseline:
        new = [p for _, p, _ in files if p not in man]
        # moved or renamed in Dropbox: a "new" path whose content equals a file that disappeared takes over that file's
        # entry (status, course, review), so it is neither read again nor listed as under review again. The old entry
        # stays (status 'removed'), so corrections keyed by the old path keep working.
        here = {p for _, p, _ in files}
        gone = {}
        for k, v in sorted(man.items()):
            if k not in here and v.get('status') != 'removed' and not k.startswith('manual/'):
                gone.setdefault(v['sha'], []).append(k)
        if new and gone:
            for zf, p, zi in files:
                if p not in man and not p.startswith('manual/'):
                    sha = hashlib.sha1(zf.read(zi)).hexdigest()
                    if gone.get(sha):
                        o = gone[sha].pop(0)
                        man[p] = dict(man[o], seen=t, moved_from=o)
                        man[o]['status'] = 'removed'; man[o]['moved_to'] = p
                        moved += 1; changed = True
            new = [p for p in new if p not in man]
        if moved: print('moved or renamed in Dropbox: %d file(s), status taken over' % moved)
        if len(new) > a.max_new:
            # counts only (the Actions log is public)
            print('new paths after moved files: %d · files now: %d · known: %d' % (len(new), len(files), len(man)))
            raise SystemExit('%d files look new (limit %d): has the Dropbox folder layout changed? Nothing saved. '
                             'Check the paths, or run with --max-new to accept.' % (len(new), a.max_new))
    for zf, path, zi in files:
        seen.add(path)
        data = zf.read(zi); sha = hashlib.sha1(data).hexdigest()
        old = man.get(path)
        # unchanged file: skip, except a PDF still waiting for review or set aside by an older reader version
        # (the reader may have been improved since)
        recheck = data[:5] == b'%PDF-' and (old or {}).get('status') in ('pending', 'ignored') and \
            (old.get('status') == 'pending' or old.get('rv', 1) < READER)
        if old and old['sha'] == sha and not recheck:
            continue
        changed = True
        if baseline and not newer_survey(path, newest) and zi.date_time[:3] < BASE_SOURCES:
            man[path] = {'sha': sha, 'status': 'baseline', 'seen': t}
            continue
        try:
            stt, note, disc, c = classify(path, data, keys)
        except Exception:
            stt, note, disc, c = 'pending', 'error while reading: ' + traceback.format_exc().strip().splitlines()[-1][:160], None, None
        if old and old['sha'] == sha and old.get('status') == 'ignored' and stt == 'ignored':
            old['rv'] = READER   # re-read, still nothing for the page: keep its first note and date
            continue
        if old and old['sha'] != sha: note = 'changed in Dropbox; ' + note
        man[path] = {'sha': sha, 'status': stt, 'note': note, 'seen': t, 'rv': READER}
        if stt == 'added':
            stem = re.sub(r'[^\w.-]+', '_', os.path.splitext(os.path.basename(path))[0]).strip('_')
            fn = os.path.join(DATA, 'auto', disc, '%s_%s_%s.json' % (c['date'], stem[:60], sha[:6]))
            c['dropbox'] = path
            save(fn, c); keys[disc].add(course.key(c))
            man[path]['course'] = os.path.relpath(fn, ROOT)
            added.append(path)
        elif stt == 'pending':
            new_pending.append(path)
    prefixes = {pre for _, pre, _ in zips} - {'manual/'}
    def folder(p):   # prefix of the shared folder a manifest path belongs to (longest match, '' = first folder)
        return max((q for q in prefixes | {''} if p.startswith(q)), key=len)
    # a file counts as removed only when its own folder was checked and no longer holds it
    gone = [p for p in man if p not in seen and man[p].get('status') != 'removed' and folder(p) in prefixes
            and not p.startswith('manual/')]   # handed over by hand: never in a Dropbox folder
    for p in gone:
        man[p]['status'] = 'removed'; changed = True
    pending = [{'path': p, 'note': v.get('note', ''), 'seen': v.get('seen')} for p, v in sorted(man.items()) if v['status'] == 'pending']
    status.update({'checked': t, 'files': len(seen), 'pending': pending, 'source': 'dropbox shared folder'})
    if added: status['last_added'] = {'at': t, 'files': added}
    apply_corrections(man)
    save(man_p, man); save(st_p, status)

    print('files in Dropbox: %d | baseline: %s | added: %d | new pending: %d | pending total: %d | removed: %d'
          % (len(seen), baseline, len(added), len(new_pending), len(pending), len(gone)))
    # file names only locally: the logs of GitHub Actions are public for a public repository
    if not os.environ.get('GITHUB_ACTIONS'):
        for p in added: print('  + added   ', p)
        for p in new_pending: print('  ? pending ', p, '-', man[p]['note'])
    gh = os.environ.get('GITHUB_OUTPUT')
    if gh:
        with open(gh, 'a') as f:
            f.write('changed=%s\npending=%d\nadded=%d\nnew_pending=%d\n' % (str(changed or bool(added)).lower(), len(pending), len(added), len(new_pending)))
    # issue text for the files waiting for review
    # public issue text: count only, the file names stay in the encrypted data (listed on the protected page)
    with open(os.path.join(ROOT, 'pending.md'), 'w', encoding='utf-8') as f:
        f.write('%d new file(s) in the Dropbox folder could not be added automatically and wait for the OCR + visual check.\n'
                'The list is at the bottom of the (password protected) page. Updated %s.\n' % (len(pending), t[:10]))


if __name__ == '__main__':
    main()

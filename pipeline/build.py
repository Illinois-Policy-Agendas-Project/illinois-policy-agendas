#!/usr/bin/env python3
"""Build the website's data from the coding files, check it, and write a report.

    python pipeline/build.py                   check + build into build/site, write build/report.html
    python pipeline/build.py --worksheet 104   also write a coding worksheet of uncoded bills for session 104

Exit code 0 = ready to publish, 1 = errors found (see the report), 2 = could not run.
"""
import argparse, csv, datetime as dt, hashlib, html, json, os, re, shutil, sys, tomllib
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlparse

import ftfy
import earlier
import slips
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent          # this repository: code, site template, content, build output
# The project's data (bill scrapes, coding files, speeches, reports, subtopic index) stays in Dropbox. The launcher
# sets IL_AGENDAS_DATA to the Dropbox Website folder; paths for data in config.toml are relative to it.
DATA = Path(os.environ.get('IL_AGENDAS_DATA') or ROOT).expanduser().resolve()
STATE = DATA / 'state'                                   # shared across lab computers: what was last published


def show(p):
    """A short path for messages: relative to the data folder or the repository when possible."""
    p = Path(p)
    for base in (DATA, ROOT):
        try:
            return p.relative_to(base).as_posix()
        except ValueError:
            pass
    return str(p)
NOPOL = -555


# ------------------------------------------------------------------ report
class Report:
    def __init__(self):
        self.items = []          # (level, dataset, message, examples)
        self.stats = {}
        self.changes = {}

    def add(self, level, ds, msg, examples=()):
        self.items.append((level, ds, msg, list(examples)[:12]))

    error = lambda self, ds, msg, ex=(): self.add('error', ds, msg, ex)
    warn = lambda self, ds, msg, ex=(): self.add('warning', ds, msg, ex)
    note = lambda self, ds, msg, ex=(): self.add('note', ds, msg, ex)

    @property
    def errors(self):
        return [i for i in self.items if i[0] == 'error']


# ------------------------------------------------------------------ helpers
def fix_text(s):
    """Repair mojibake (including double-encoded UTF-8 and Mac Roman), HTML entities and whitespace."""
    if s is None or (isinstance(s, float) and pd.isna(s)):
        return None
    s = str(s)
    if '&' in s and ';' in s:
        s = html.unescape(s)
    if '¬' in s:  # UTF-8 bytes read as Mac Roman, then cp1252
        try:
            s = s.encode('mac_roman').decode('utf-8').encode('latin-1').decode('cp1252')
        except (UnicodeError, ValueError):
            pass
    for _ in range(6):
        n = ftfy.fix_text(s, normalization='NFC', unescape_html=False)
        if n == s:
            break
        s = n
    return re.sub(r'\s+', ' ', s).strip()


def read_table(path):
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)
    if path.suffix.lower() in ('.xlsx', '.xls', '.xlsm'):
        return pd.read_excel(path)
    return pd.read_csv(path, low_memory=False, encoding_errors='replace')


def to_code(v):
    if v is None or (isinstance(v, float) and pd.isna(v)) or (isinstance(v, str) and not v.strip()):
        return None
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 'bad:' + str(v)


def to_date(v):
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    if isinstance(v, (int, float)):  # Excel serial
        return (pd.Timestamp('1899-12-30') + pd.Timedelta(days=int(v))).strftime('%Y-%m-%d')
    try:
        return pd.Timestamp(v).strftime('%Y-%m-%d')
    except (ValueError, TypeError):
        return None


def norm_bill(s):
    """'H B 3852' / 'hb3852' / 'HB 03852' -> ('HB', 'HB 3852')"""
    t = re.sub(r'\s+', '', str(s)).upper()
    m = re.match(r'^([A-Z]+)0*(\d+)$', t)
    return (m.group(1), f'{m.group(1)} {m.group(2)}') if m else (None, None)


def pl(n, one, many=None):
    """pl(1, 'bill') -> '1 bill'; pl(3, 'bill') -> '3 bills'"""
    return f'{n:,} {one if n == 1 else (many or one + "s")}'


def flag(v):
    try:
        return int(float(v)) == 1
    except (TypeError, ValueError):
        return False


# ------------------------------------------------------------------ codebook
def load_codebook(cfg, rep):
    """Topic labels and the list of valid codes, from the project's Illinois subtopic index.
    Column names come from [codebook] columns in config.toml; "" matches a column with a blank header."""
    cb = cfg['codebook']
    path = DATA / cb['file']
    col = cb.get('columns', {'label': 'label', 'code': 'code', 'major': 'major', 'major_label': 'major_label'})
    subs, majors, labels_seen, problems = {}, {}, defaultdict(list), []
    try:
        with open(path, newline='', encoding='utf-8-sig') as f:
            rows = list(csv.reader(f))
    except FileNotFoundError:
        rep.error('Codebook', f'Subtopic index not found: {cb["file"]}. Check [codebook] in config.toml.')
        return {'subs': {}, 'majors': {}}, {NOPOL}
    head = [h.strip() for h in rows[0]]
    try:
        idx = {k: head.index(v) for k, v in col.items()}
    except ValueError as e:
        rep.error('Codebook', f'The subtopic index is missing a column ({e}). Its header is: {", ".join(h or "(blank)" for h in head)}')
        return {'subs': {}, 'majors': {}}, {NOPOL}
    for n, row in enumerate(rows[1:], 2):
        if not any(x.strip() for x in row):
            continue
        try:
            c, m = int(float(row[idx['code']])), int(float(row[idx['major']]))
        except (ValueError, IndexError):
            problems.append(f'row {n}: {row}')
            continue
        if c == NOPOL:
            continue
        label = re.sub(r'\s+', ' ', row[idx['label']]).strip()
        if c in subs:
            problems.append(f'code {c} is listed twice')
        subs[c] = label
        majors[m] = re.sub(r'\s+', ' ', row[idx['major_label']]).strip()
        labels_seen[(m, label)].append(c)
    dup = [f'{" and ".join(map(str, cs))}: "{lab}"' for (m, lab), cs in labels_seen.items() if len(cs) > 1]
    if problems:
        rep.warn('Codebook', f'{pl(len(problems), "row")} of the subtopic index could not be read.', problems)
    if dup:
        rep.warn('Codebook', f'{pl(len(dup), "label is", "labels are")} used for more than one subtopic code, so the site shows two identical names. Edit {path.name} to tell them apart.', dup)
    valid = set(subs) | set(cb.get('extra_codes', [])) | {NOPOL}
    rep.stats['Codebook'] = {'records': len(subs)}
    return {'subs': subs, 'majors': majors}, valid


def load_governors(cfg, sots, rep):
    """Year -> governor and party, from the project's governor metadata. Checked against the speeches."""
    g = cfg.get('governors')
    if not g:
        return []
    try:
        df = read_table(DATA / g['file'])
    except Exception as e:  # noqa: BLE001
        rep.warn('Governors', f'Could not read {g["file"]}: {e}. Pages will show governors without party.')
        return []
    c = g.get('columns', {'year': 'year', 'governor': 'governor_name', 'party': 'party'})
    out = [{'year': int(r[c['year']]), 'governor': fix_text(r[c['governor']]), 'party': fix_text(r[c['party']])} for r in df.to_dict('records') if pd.notna(r[c['year']])]
    by = {x['year']: x['governor'] for x in out}
    mismatch = sorted({f'{y}: speech says {gname}, metadata says {by.get(y, "nothing")}' for _, gname, y, _, _ in sots if by.get(y) != gname})
    if mismatch:
        rep.warn('Governors', f'{pl(len(mismatch), "speech year does", "speech years do")} not match the governor metadata.', mismatch)
    return sorted(out, key=lambda x: x['year'])


def check_code(code, valid, rep, ds, where, bad):
    if code is None or code == NOPOL:
        return code
    if isinstance(code, str) or code not in valid:
        bad.append(f'{where}: {code}')
        return None
    return code


# ------------------------------------------------------------------ sponsors
SUFFIX = re.compile(r'^(Jr\.?|Sr\.?|II|III|IV)$')


class SponsorParser:
    """Turns ILGA sponsor strings into (chamber, name, role) triples.
    Roles: C chief sponsor, H chief co-sponsor, O co-sponsor, S/T sponsor/co-sponsor in the second chamber."""

    def __init__(self, all_strings):
        self.known = set()
        for s in all_strings:
            for g in self._groups(s):
                m = re.match(r'^(Rep|Sen)\.\s*(.*)$', g)
                if not m:
                    continue
                parts = [x.strip() for x in re.split(r'\s+-\s+|,\s*|\s+and\s+', self._norm(m.group(2))) if x.strip()]
                self.known |= {x for x in parts if '-' not in x}
                if len(parts) == 1:
                    self.known.add(parts[0])

    @staticmethod
    def _groups(s):
        if 'Sponsors;' in s:
            return [seg.strip().strip('()').strip() for seg in s.split(';') if re.match(r'^\(?(Rep|Sen)\.', seg.strip())]
        extra = re.findall(r'\(((?:Rep|Sen)\.[^)]*)\)', s)
        return [re.sub(r',?\s*\([^)]*\)', '', s).strip().rstrip(',')] + extra

    @staticmethod
    def _norm(txt):
        return re.sub(r'(,\s*(?:Jr\.?|Sr\.?|II|III|IV))-', r'\1 - ', txt)

    def _seg(self, segs):
        best = None

        def rec(i, acc, score):
            nonlocal best
            if i == len(segs):
                if best is None or score > best[0]:
                    best = (score, acc)
                return
            for j in range(i + 1, len(segs) + 1):
                nm = '-'.join(segs[i:j]).strip()
                # a piece that starts with a bare word and a hyphen ("Murray-Kelly M. Cassidy") is the tail of a
                # hyphenated surname glued to the next name, not a name of its own
                bare = '-' in nm and ' ' not in nm.split('-')[0]
                rec(j, acc + [nm], score + (3 if nm in self.known else 0 if ' ' in nm else -5) - (2 if bare and ' ' in nm else 0))
        rec(0, [], 0)
        return best[1]

    def _names(self, txt):
        out = []
        for chunk in re.split(r'\s+-\s+', self._norm(txt)):
            names = []
            for p in (p.strip() for p in re.split(r',\s*|\s+and\s+', chunk) if p.strip()):
                if SUFFIX.match(p) and names:
                    names[-1] += ', ' + p
                elif '-' in p:
                    names.extend(self._seg(p.split('-')))
                else:
                    names.append(p)
            out.append(names)
        return out

    def parse(self, s):
        if not s:
            return []
        res = []
        for gi, g in enumerate(self._groups(s)):
            m = re.match(r'^(Rep|Sen)\.\s*(.*)$', g)
            if not m:
                continue
            ch, chunks, first = m.group(1), self._names(m.group(2)), True
            for ci, names in enumerate(chunks):
                for ni, n in enumerate(names):
                    if re.match(r'^All ', n):
                        continue
                    if gi == 0:
                        role = 'C' if first else ('H' if ci > 0 and (ni == 0 or ci < len(chunks) - 1) else 'O')
                    else:
                        role = 'S' if first else 'T'
                    res.append((ch, n, role))
                    first = False
        return res


def name_parts(n):
    """(first, middle initials, last, suffix) of "Daniel J. Ugaste" / "Napoleon Harris, III" / "Emanuel "Chris" Welch"."""
    n = re.sub(r'"[^"]*"', ' ', n)
    suf = ''
    m = re.search(r',?\s+(Jr\.?|Sr\.?|II|III|IV)$', n)
    if m:
        suf, n = m.group(1).rstrip('.'), n[:m.start()]
    t = n.replace(',', ' ').split()
    if len(t) < 2:
        return None
    return t[0].lower(), [x[0].lower() for x in t[1:-1]], t[-1].lower(), suf


def same_person(a, b):
    """Spellings of one legislator: same last name; one first name starts the other (Dan, Daniel); middle initials and
    suffixes don't conflict."""
    pa, pb = name_parts(a), name_parts(b)
    if not pa or not pb or pa[2] != pb[2]:
        return False
    if not (pa[0].startswith(pb[0]) or pb[0].startswith(pa[0])):
        return False
    if pa[1] and pb[1] and pa[1] != pb[1]:
        return False
    return not (pa[3] and pb[3] and pa[3] != pb[3])


def canonical_names(raw_triples, preferred=()):
    """One spelling per legislator. preferred: (chamber, name) pairs from the member list, used when they match."""
    names = {(ch, n) for ch, n, _ in raw_triples}
    pref = defaultdict(list)
    for ch, n in preferred:
        pref[ch].append(n)
    by_ch = defaultdict(list)
    for ch, n in names:
        by_ch[ch].append(n)
    cache = {}

    def canon(ch, n):
        if (ch, n) in cache:
            return cache[(ch, n)]
        out = n
        n2 = re.sub(r'\b([A-Z])(?=\s)', r'\1.', n)
        if (ch, n2) in names:
            out = n2
        for suf in (', Jr.', ', Sr.', ', II', ', III'):
            if (ch, out + suf) in names:
                out = out + suf
                break
        else:
            hy = [m for m in by_ch[ch] if m.startswith(out + '-')]
            if len(hy) == 1:
                out = hy[0]
        # the member list's spelling when exactly one member matches; otherwise the longest spelling in the bills
        match = [m for m in pref[ch] if same_person(out, m)]
        if len(match) == 1:
            out = match[0]
        else:
            alts = [m for m in by_ch[ch] if same_person(out, m)]
            if alts and len({tuple(name_parts(m)[2:3]) for m in alts}) == 1 and all(same_person(x, y) for x in alts for y in alts):
                out = max(alts, key=lambda m: (len(m), m))
        cache[(ch, n)] = out
        return out
    return canon


# ------------------------------------------------------------------ bills
def build_bills(cfg, valid, rep):
    col = cfg['bills']['columns']
    ccol = cfg['bills'].get('code_columns', {'bill': 'bill', 'subtopic': 'subtopic'})
    sessions, all_sponsor_strings = [], []

    for sess in cfg['bills']['sessions']:
        ga = int(sess['ga'])
        ds = f'Bills, {ga}th GA'
        if sess.get('status') == 'upcoming':
            if not (DATA / sess['details']).exists():
                rep.note(ds, f'Placeholder for the {ga}th General Assembly ({sess.get("years", "")}): no bill file yet at {sess["details"]}. '
                             'The site lists the session as not started. It goes live by itself once the scraper saves that file.')
                sessions.append({'ga': ga, 'years': sess.get('years', ''), 'starts': sess.get('starts', ''), 'bills': {}, 'upcoming': True})
                continue
            rep.note(ds, f'The bill file for the {ga}th General Assembly is in place, so the session is now live. You can delete `status = "upcoming"` from config.toml.')
        try:
            df = read_table(DATA / sess['details'])
        except FileNotFoundError as e:
            rep.error(ds, f'Bill file not found: {e}. Check `details` in config.toml.')
            continue
        except Exception as e:  # noqa: BLE001 - report any unreadable file
            rep.error(ds, f'Could not read {sess["details"]}: {e}')
            continue
        missing = [c for k, c in col.items() if c not in df.columns and k not in ('actions', 'roll_call', 'nomination', 'appropriation', 'commemorative', 'chamber')]
        if missing:
            rep.error(ds, f'Missing columns in {Path(sess["details"]).name}: {", ".join(missing)}. Update [bills.columns] in config.toml if the scraper renamed them.')
            continue

        bills, bad_codes, unparsed, excluded_keys = {}, [], [], set()
        for i, r in enumerate(df.to_dict('records')):
            typ, num = norm_bill(r.get(col['bill']))
            if not num:
                unparsed.append(f'row {i + 2}: {r.get(col["bill"])!r}')
                continue
            link = str(r.get(col['link']) or '')
            stem = re.search(r'/HTML/([^/]+)\.html$', link)
            rec = {
                'ga': ga, 'bill': num, 'type': typ,
                # the chamber a bill started in, from its number: the bill file's chamber column can be the chamber it is in now
                'chamber': ('House' if typ.startswith('H') else 'Senate' if typ.startswith('S') else '') or (str(r.get(col.get('chamber', ''), '') or '').split(';')[0].strip()),
                'short': fix_text(r.get(col['short'])) or '',
                'sponsors_raw': fix_text(r.get(col['sponsors'])) or '',
                'intro': to_date(r.get(col['introduced'])),
                'last_date': to_date(r.get(col['last_action_date'])),
                'last_action': fix_text(r.get(col['last_action'])) or '',
                'actions_raw': fix_text(r.get(col.get('actions', ''), '')) or '',
                'synopsis': fix_text(r.get(col['synopsis'])) or '',
                'sub': check_code(to_code(r.get(col['subtopic'])), valid, rep, ds, num, bad_codes),
                'flags': ''.join(k for k, c in zip('NACLR', ['nomination', 'appropriation', 'commemorative', 'became_law', 'roll_call']) if flag(r.get(col.get(c, ''), 0))),
                'link': stem.group(1) if stem and f'/legislation/{ga}/' in link else link,
                'source': 'details',
            }
            key = f'{ga}-{num.replace(" ", "")}'
            if key in bills:  # same bill twice: keep the most recent snapshot
                old = bills[key]
                rep_dupes = rep.stats.setdefault(f'dupes_{ga}', [])
                rep_dupes.append(num)
                if (rec['last_date'] or '') < (old['last_date'] or '') or ((rec['last_date'] == old['last_date']) and len(rec['actions_raw']) < len(old['actions_raw'])):
                    continue
            bills[key] = rec

        update_from_ilga(sess, ga, bills, rep, ds)

        # keep substantive bills only (config [bills] include_types / exclude_flags)
        keep_types = set(cfg['bills'].get('include_types', []))
        drop_flags = set(cfg['bills'].get('exclude_flags', []))
        excluded = Counter()
        if keep_types or drop_flags:
            for key in list(bills):
                b = bills[key]
                why = (b['type'] if keep_types and b['type'] not in keep_types else
                       'commemorative' if 'C' in b['flags'] and 'C' in drop_flags else 'nomination' if 'N' in b['flags'] and 'N' in drop_flags else None)
                if why:
                    excluded[why] += 1
                    del bills[key]
                    excluded_keys.add(key)
            if excluded:
                rep.note(ds, f'Kept {pl(len(bills), "substantive bill")}; left out {pl(sum(excluded.values()), "other measure")} ({", ".join(f"{n:,} {k}" for k, n in excluded.most_common())}).')
        if unparsed:
            rep.warn(ds, f'{pl(len(unparsed), "row has", "rows have")} a bill number the build cannot read and {"was" if len(unparsed) == 1 else "were"} skipped.', unparsed)
        dup = rep.stats.pop(f'dupes_{ga}', [])
        if dup:
            rep.warn(ds, f'{pl(len(dup), "bill appears", "bills appear")} more than once in the bill file. The site uses the most recent row of each.', sorted(set(dup)))

        # coders' files override codes in the details file
        cdir = DATA / sess.get('codes', '') if sess.get('codes') else None
        if cdir and cdir.exists():
            seen, conflicts, unknown, bad, n_files, applied, changed, disputed = {}, [], [], [], 0, 0, 0, set()
            for f in sorted(p for p in cdir.iterdir() if p.suffix.lower() in ('.xlsx', '.xls', '.csv') and not p.name.startswith(('~$', '.'))):
                try:
                    cdf = read_table(f)
                except Exception as e:  # noqa: BLE001
                    rep.error(ds, f'Could not read coding file {f.name}: {e}')
                    continue
                if ccol['bill'] not in cdf.columns or ccol['subtopic'] not in cdf.columns:
                    rep.error(ds, f'Coding file {f.name} needs columns "{ccol["bill"]}" and "{ccol["subtopic"]}".')
                    continue
                n_files += 1
                for i, r in enumerate(cdf.to_dict('records')):
                    code = to_code(r.get(ccol['subtopic']))
                    if code is None:
                        continue  # not coded yet
                    _, num = norm_bill(r.get(ccol['bill']))
                    where = f'{f.name} row {i + 2} ({r.get(ccol["bill"])})'
                    if not num:
                        bad.append(where + ': bill number unreadable')
                        continue
                    if code != NOPOL and (isinstance(code, str) or code not in valid):
                        bad.append(f'{where}: {code}')
                        continue
                    key = f'{ga}-{num.replace(" ", "")}'
                    if key in seen and seen[key][0] != code:
                        conflicts.append(f'{num}: {seen[key][0]} in {seen[key][1]}, {code} in {f.name}')
                        disputed.add(key)
                        continue
                    seen[key] = (code, f.name)
            for key in disputed:
                seen.pop(key, None)
            for key, (code, fname) in seen.items():
                if key in excluded_keys:
                    continue  # a resolution or other measure that is not a substantive bill
                if key not in bills:
                    unknown.append(f'{key.split("-", 1)[1]} ({fname})')
                    continue
                if bills[key]['sub'] != code:
                    changed += bills[key]['sub'] is not None
                    bills[key]['sub'] = code
                bills[key]['source'] = 'codes'
                applied += 1
            for k in disputed:
                if k in bills:
                    bills[k]['sub'] = None
            rep.note(ds, f'Read {pl(n_files, "coding file")}: {pl(applied, "code")} applied, {changed:,} of them replacing a code from the bill file.')
            if bad:
                rep.error(ds, f'{pl(len(bad), "code")} in the coding files {"is" if len(bad) == 1 else "are"} not in the codebook or {"has" if len(bad) == 1 else "have"} an unreadable bill number.', bad)
            if conflicts:
                rep.error(ds, f'{pl(len(conflicts), "bill has", "bills have")} different codes in different coding files. {"It shows" if len(conflicts) == 1 else "They show"} as "Not yet coded" until the coders agree.', conflicts)
            if unknown:
                rep.warn(ds, f'{pl(len(unknown), "coded bill is", "coded bills are")} not in the bill file (a typo in the bill number, or the scraper has not picked {"it" if len(unknown) == 1 else "them"} up yet).', unknown)
        elif cdir:
            rep.note(ds, f'No coding folder at {sess["codes"]} yet; using codes from the bill file only.')

        sheet_waiting = apply_sheet(ga, bills, valid, rep, ds)
        apply_reviews(ga, bills, valid, rep, ds)

        # a bad code in the bill file only matters if no coding file or review has replaced it
        bad_codes = [b for b in bad_codes if bills.get(f'{ga}-{b.split(":")[0].replace(" ", "")}', {}).get('source') not in ('codes', 'sheet', 'qc')]
        if bad_codes:
            rep.error(ds, f'{pl(len(bad_codes), "bill")} in the bill file {"has a code" if len(bad_codes) == 1 else "have codes"} not in the codebook. {"It shows" if len(bad_codes) == 1 else "They show"} as "Not yet coded" until fixed, or until a coding file gives {"it" if len(bad_codes) == 1 else "them"} a code.', bad_codes)

        n = len(bills)
        coded = sum(1 for b in bills.values() if b['sub'] not in (None,))
        rep.stats[ds] = {'records': n, 'coded': coded, 'uncoded': n - coded}
        all_sponsor_strings += [b['sponsors_raw'] for b in bills.values() if b['sponsors_raw']]
        sessions.append({'ga': ga, 'years': sess.get('years', ''), 'bills': bills, 'dated': load_dated_actions(sess, ga, bills, rep, ds), 'slips': load_slips(ga, bills, rep, ds), 'sheet_waiting': sheet_waiting})

    # sponsors across all sessions
    sp = SponsorParser(all_sponsor_strings)
    raw = {}
    for s in sessions:
        for key, b in s['bills'].items():
            raw[key] = sp.parse(b['sponsors_raw'])
    members = []
    leg = ROOT / cfg.get('legislators', {}).get('file', '')
    if cfg.get('legislators', {}).get('file') and leg.exists():
        with leg.open(newline='', encoding='utf-8') as f:
            members = [({'House': 'Rep', 'Senate': 'Sen'}.get(r['chamber'], ''), r['name']) for r in csv.DictReader(f)]
    canon = canonical_names([t for l in raw.values() for t in l], members)
    people, links = {}, {}
    for key, lst in raw.items():
        out, seen = [], set()
        for ch, n, role in lst:
            pk = (ch, canon(ch, n))
            if pk in seen:
                continue
            seen.add(pk)
            people.setdefault(pk, len(people))
            out.append([people[pk], role])
        links[key] = out
    no_sponsor = [k for k, l in links.items() if not l]
    if no_sponsor:
        rep.note('Sponsors', f'{pl(len(no_sponsor), "measure lists", "measures list")} no sponsor (often executive orders).', no_sponsor)
    rep.stats['Sponsors'] = {'records': len(people)}
    return sessions, [list(k) for k in sorted(people, key=people.get)], links


def parse_actions(raw, last_action):
    a = [x.strip() for x in raw.split('; ') if x.strip()]
    if len(a) > 1 and a[0] == last_action:
        a = a[1:]
    out = []
    for x in a:
        if re.fullmatch(r'\d{3}-\d{3}-\d{3}', x) and out:
            out[-1] = [out[-1] if isinstance(out[-1], str) else out[-1][0], x]
        else:
            out.append(x)
    return out


STAGE_LAW = re.compile(r'^Public Act\b')
STAGE_BOTH = re.compile(r'Passed Both Houses|Adopted Both Houses')
STAGE_CHAMBER = re.compile(r'Third Reading.*Passed|^Resolution Adopted|^Appointment Confirmed')
STAGE_CMTE = re.compile(r'^(Do Pass|Recommends Be Adopted|Recommends Do Adopt|Recommends Do Consent|Reported Out Of Committee|Approved for Consideration|Be Adopted)', re.I)
CMTE_NAME = re.compile(r'^(?:Do Pass(?: as Amended)?(?: / (?:Short|Standard) Debate)?|Recommends Be Adopted(?: as Amended)?|Recommends Do (?:Adopt|Consent)|Approved for Consideration|Reported Out Of Committee to)\s*(.*)$', re.I)


def bill_stage(steps, last_action, last_date, origin=None):
    """Furthest stage a measure reached, from its ILGA action history:
    1 introduced, 2 out of committee, 3 passed one chamber, 4 passed both chambers, 5 became law (has a Public Act).
    Also returns the committee that first approved it, its Public Act number, the date it became law and whether it was vetoed."""
    texts = [s if isinstance(s, str) else s[0] for s in steps] + [last_action]
    stage, cmte, pa, law_date = 1, None, None, None
    chamber = origin  # 'House' or 'Senate'; follows the bill when it arrives in the other chamber
    for t in texts:
        m = re.match(r'^Arrived? in (?:the )?(House|Senate)', t)
        if m:
            chamber = m.group(1)
        if STAGE_CMTE.match(t):
            stage = max(stage, 2)
            if cmte is None:
                m = CMTE_NAME.match(t)
                name = (m.group(1) if m else '').strip(' -')
                if name and chamber:
                    cmte = f'{chamber} {name}'
                elif name:  # chamber unknown: House committee names end in "Committee", Senate ones don't
                    cmte = name if name.endswith('Committee') else f'Senate {name}' if not name.startswith('Senate') else name
                    if cmte.endswith('Committee') and not cmte.startswith('House'):
                        cmte = 'House ' + cmte
        elif re.match(r'^(Second Reading|Placed on Calendar (Order of )?(2nd|3rd) Reading)', t):
            stage = max(stage, 2)
        if STAGE_CHAMBER.search(t):
            stage = max(stage, 3)
        if STAGE_BOTH.search(t):
            stage = max(stage, 4)
        if STAGE_LAW.match(t):
            stage = 5
            m = re.search(r'(\d{2,3}-\d{4})', t)
            pa = pa or (m.group(1) if m else None)
    if stage == 5 and STAGE_LAW.match(last_action or ''):
        law_date = last_date
    veto = any(re.search(r'Vetoed|Total Veto|Amendatory Veto', t) for t in texts)
    return stage, cmte, pa, law_date, veto


VERSION_SPLIT = re.compile(r'(?<=\.);\s+(?=[A-Z])')   # synopsis versions: as introduced, then each adopted amendment
REWRITE = re.compile(r'^Replaces everything after the enacting clause', re.I)
REINSERT = re.compile(r'^Replaces everything after the enacting clause\.\s*Reinserts the (?:contents|provisions) of the (?:introduced |engrossed )?bill', re.I)


def rewrites(synopsis):
    """(number of amendments that rewrote the bill, what the bill does now). A rewrite replaces everything after the
    enacting clause with something other than the introduced bill again; "now" is the synopsis from the last rewrite on."""
    v = [x.strip() for x in VERSION_SPLIT.split(synopsis or '') if x.strip()]
    rw = [i for i, x in enumerate(v) if i and REWRITE.match(x) and not REINSERT.match(x)]
    return len(rw), '; '.join(v[rw[-1]:] if rw else v)


def apply_sheet(ga, bills, valid, rep, ds):
    """Codes from the Google coding sheet, which pipeline/coding_sheet.py copies to inputs/coding_sheet/<ga>.csv before
    each check. They override the bill file and coding files; "Check law codes" decisions still override them.
    Returns how many bills in the sheet are waiting for a code."""
    f = DATA / 'inputs' / 'coding_sheet' / f'{ga}.csv'
    if not f.exists():
        return None
    try:
        rows = read_table(f).fillna('').to_dict('records')
    except Exception as e:  # noqa: BLE001
        rep.error(ds, f'Could not read the copy of the coding sheet ({f.name}): {e}')
        return None
    applied, waiting, bad, unknown = 0, 0, [], []
    for r in rows:
        if str(r['subtopic']).strip() == '':
            waiting += 1
            continue
        code = to_code(r['subtopic'])
        if code is None or (code != NOPOL and code not in valid):
            bad.append(f'{r["bill"]}: {r["subtopic"]}' + (f' ({r["coder"]})' if r.get('coder') else ''))
            continue
        _, num = norm_bill(r['bill'])
        key = f'{ga}-{(num or "").replace(" ", "")}'
        if key not in bills:
            unknown.append(str(r['bill']))
            continue
        bills[key]['sub'], bills[key]['source'] = code, 'sheet'
        applied += 1
    rep.note(ds, f'Coding sheet: {pl(applied, "code")} applied; {pl(waiting, "bill")} waiting for a code.')
    if bad:
        rep.error(ds, f'{pl(len(bad), "code")} in the coding sheet {"is" if len(bad) == 1 else "are"} not in the codebook. Pick {"it" if len(bad) == 1 else "them"} from the list in the sheet.', bad)
    if unknown:
        rep.warn(ds, f'{pl(len(unknown), "bill")} in the coding sheet {"is" if len(unknown) == 1 else "are"} not in the bill file (a typo in the bill number?).', unknown)
    return waiting


def write_coding_queue(cfg, codebook, sessions, path, reports=(), speeches=()):
    """What pipeline/coding_sheet.py needs to add bills to the coding sheet after the check: every bill without a code or
    rewritten by an amendment, every law (for checking law codes), and the codebook with each code's rule."""
    out = {'codebook': [[NOPOL, 'No policy content', '']] + [[c, lab, codebook['majors'].get(c // 100) or codebook['majors'].get(c, '')] for c, lab in sorted(codebook['subs'].items())],
           'sessions': {}, 'laws': {}, 'rules': {}, 'reports': list(reports), 'speeches': list(speeches)}
    doc = path.parent / 'site' / 'data' / 'codebook_doc.json'
    if doc.exists():
        out['rules'] = {str(sb['code']): sb.get('rule', '') for m in json.loads(doc.read_text(encoding='utf-8')).get('majors', []) for sb in m.get('subs', [])}
    # codes new bills can take from earlier sessions; not from a bill an amendment rewrote, whose code is for the new content
    least = cfg.get('coding_sheet', {}).get('carry_over', 101)   # 101: never
    coded = {(int(s['ga']), b['bill']): b['sub'] for s in sessions for b in s['bills'].values() if b['sub'] is not None and not rewrites(b['synopsis'])[0]}
    for s in sessions:
        if s.get('upcoming'):
            continue
        q, laws = {}, {}
        for b in s['bills'].values():
            n, now = rewrites(b['synopsis'])
            link = b['link'] or ''
            url = link if link.startswith('http') or not link else f'https://ilga.gov/ftp/legislation/{s["ga"]}/BillStatus/HTML/{link}.html'
            if (b.get('stage') or 0) >= 5:
                laws[b['bill']] = {'code': b['sub'], 'pa': b.get('pa') or '', 'short': b['short'], 'now': now, 'url': url}
            if b['sub'] is not None and not n:
                continue
            q[b['bill']] = {'rw': n, 'code': b['sub'], 'law': (b.get('stage') or 0) >= 5, 'shell': bool(re.search(r'-TECH$', b['short'] or '', re.I)),
                            'short': b['short'], 'now': now, 'intro': b['intro'], 'sponsor': b['sponsors_raw'].split(',')[0].strip(),
                            'url': url}
            if b['sub'] is None and not n:
                q[b['bill']]['carry'] = earlier.carry(s.get('earlier', {}).get(b['bill'], []), coded, least)
        out['sessions'][str(s['ga'])] = q
        out['laws'][str(s['ga'])] = laws
    path.write_text(json.dumps(out))


def apply_reviews(ga, bills, valid, rep, ds):
    """Codes changed in "Check law codes" (inputs/qc/<ga>/review_*.csv, one file per reviewer; see qc.py). The most recent
    decision on each bill wins over every other code; reviewers who disagree are reported."""
    files = sorted((DATA / 'inputs' / 'qc' / str(ga)).glob('review_*.csv'))
    if not files:
        return
    rows = []
    for f in files:
        try:
            rows += [r for r in read_table(f).fillna('').to_dict('records')]
        except Exception as e:  # noqa: BLE001
            rep.error(ds, f'Could not read review file {f.name}: {e}')
    last, codes_by = {}, defaultdict(dict)
    for r in rows:
        b = str(r['bill'])
        if b not in last or str(r['reviewed_at']) > str(last[b]['reviewed_at']):
            last[b] = r
        codes_by[b][str(r['reviewer'])] = to_code(r['code'])
    recoded, unsure, bad, missing = 0, [], [], []
    for b, r in last.items():
        key = f'{ga}-{b.replace(" ", "")}'
        if key not in bills:
            missing.append(b)
            continue
        if r['decision'] == 'recode':
            code = to_code(r['code'])
            if code is None or (code != NOPOL and code not in valid):
                bad.append(f'{b}: {r["code"]} ({r["reviewer"]})')
                continue
            bills[key]['sub'], bills[key]['source'] = code, 'qc'
            recoded += 1
        elif r['decision'] == 'unsure':
            unsure.append(f'{b} ({r["reviewer"]}){": " + str(r["note"]) if r["note"] else ""}')
    split = [f'{b}: ' + ', '.join(f'{who} {c}' for who, c in v.items()) for b, v in codes_by.items() if len(set(v.values())) > 1]
    rep.note(ds, f'Law code review: {pl(len(last), "law")} reviewed by {pl(len({str(r["reviewer"]) for r in rows}), "reviewer")}; {pl(recoded, "code")} changed.')
    if bad:
        rep.error(ds, f'{pl(len(bad), "reviewed code is", "reviewed codes are")} not in the codebook.', bad)
    if split:
        rep.warn(ds, f'Reviewers chose different codes for {pl(len(split), "law")}. The site uses the most recent decision; settle these in Check law codes.', split)
    if unsure:
        rep.note(ds, f'{pl(len(unsure), "law is", "laws are")} flagged as unsure in Check law codes.', unsure)
    if missing:
        rep.warn(ds, f'{pl(len(missing), "reviewed bill is", "reviewed bills are")} no longer in the bill data.', missing)


def update_from_ilga(sess, ga, bills, rep, ds):
    """Bring the scraped bill file up to date from ILGA's Bill Status files, as saved by fetch_actions.py.
    Each bill's actions, sponsors, short description and synopsis are replaced by ILGA's current ones, in the same format
    the scraper writes, and bills introduced since the scrape are added. Codes and the other flags in the bill file are
    kept; coding files still apply afterwards."""
    if not sess.get('actions'):
        return
    folder = DATA / sess['actions']
    if not (folder / 'bill_status.csv').exists() or not (folder / 'bill_actions.csv').exists():
        return
    acts = defaultdict(list)
    with (folder / 'bill_actions.csv').open(newline='', encoding='utf-8') as f:
        for r in csv.DictReader(f):
            acts[r['bill']].append((int(r['seq']), r['date'], r['chamber'], r['action']))
    with (folder / 'bill_status.csv').open(newline='', encoding='utf-8') as f:
        status = list(csv.DictReader(f))
    updated, added = 0, []
    for st in status:
        typ, num = norm_bill(st['bill'])
        a = [x[1:] for x in sorted(acts.get(st['bill'], []))]
        if not num or not a:
            continue
        key = f'{ga}-{num.replace(" ", "")}'
        last_date, last = a[-1][0], a[-1][2]
        fresh = {
            'short': fix_text(st['shortdesc']) or '', 'sponsors_raw': fix_text(st['sponsors']) or '',
            'last_date': last_date, 'last_action': last,
            'actions_raw': '; '.join([last] + [x[2] for x in a]),   # the scraper's format: latest action first, then all of them
            'synopsis': fix_text(st['synopsis']) or '',
        }
        law = any(x[2].startswith('Public Act') for x in a)
        vote = any(re.search(r'\b\d{3}-\d{3}-\d{3}\b', x[2]) for x in a)
        b = bills.get(key)
        if b:
            if b['last_action'] != last or b['last_date'] != last_date:
                updated += 1
            for k, v in fresh.items():
                if v or k in ('last_action', 'actions_raw'):
                    b[k] = v
            b['intro'] = b['intro'] or a[0][0]
            b['flags'] = ''.join(f for f in b['flags'] if f not in 'LR') + ('L' if law else '') + ('R' if vote or 'R' in b['flags'] else '')
        else:
            n = int(num.split()[1])
            bills[key] = {'ga': ga, 'bill': num, 'type': typ, 'chamber': 'House' if typ.startswith('H') else 'Senate' if typ.startswith('S') else a[0][1],
                          'intro': a[0][0], **fresh, 'sub': None,
                          'flags': ('A' if fresh['short'].startswith('$') else '') + ('L' if law else '') + ('R' if vote else ''),
                          'link': f'{ga}00{typ}{n:04d}', 'source': 'ilga'}
            added.append(num)
    fetched = dt.datetime.fromtimestamp((folder / 'bill_status.csv').stat().st_mtime).strftime('%Y-%m-%d')
    rep.note(ds, f'Brought the bill file up to date from ILGA\'s Bill Status files (downloaded {fetched}): {pl(updated, "bill")} with newer actions'
                 + (f', and {pl(len(added), "bill")} introduced since the scrape added.' if added else '.'))
    if added:
        rep.warn(ds, f'{pl(len(added), "bill was", "bills were")} added from ILGA and {"has" if len(added) == 1 else "have"} no code yet. ' + ('The update from GitHub adds them to the coding sheet.' if (CFG or {}).get('coding_sheet', {}).get('id') else f'Make a coding worksheet to code {"it" if len(added) == 1 else "them"}.'), added)


def load_dated_actions(sess, ga, bills, rep, ds):
    """{bill key: [(date, chamber, action)]} from the session's bill_actions.csv (made by fetch_actions.py), or None."""
    if not sess.get('actions'):
        return None
    path = DATA / sess['actions'] / 'bill_actions.csv'
    if not path.exists():
        rep.note(ds, f'No dated actions yet ({show(path)}), so the site leaves out the day-by-day session replay. Click "Update bills from ILGA" to download them.')
        return None
    out = defaultdict(list)
    try:
        with path.open(newline='', encoding='utf-8') as f:
            for r in csv.DictReader(f):
                key = f"{ga}-{r['bill'].replace(' ', '')}"
                if key in bills and r['date']:
                    out[key].append((r['date'], r['chamber'], r['action']))
    except Exception as e:  # noqa: BLE001 - the replay is optional; never block publishing over it
        rep.warn(ds, f'Could not read {show(path)}: {e}. The session replay is left out.')
        return None
    fetched = dt.datetime.fromtimestamp(path.stat().st_mtime).strftime('%Y-%m-%d')
    rep.note(ds, f'Dated actions for {len(out):,} of {len(bills):,} bills, downloaded {fetched}.')
    if len(out) < 0.9 * len(bills):
        rep.warn(ds, f'Only {len(out):,} of {len(bills):,} bills have dated actions. Run "Update bills from ILGA" again to fill in the rest.')
    return dict(out)


def find_earlier(sessions, rep):
    """({(ga, bill): earlier versions}, {(ga, bill): later versions}) for the sessions on the site (pipeline/earlier.py)."""
    ds = 'Earlier versions of bills'
    try:
        path = DATA / 'inputs' / 'past_bills' / 'past_bills.csv.gz'
        past = earlier.load_past(path) if path.exists() else []
        live = [s for s in sessions if not s.get('upcoming') and s['bills']]
        if not past and len(live) < 2:
            rep.note(ds, f'Left out: no file of past sessions yet ({show(path)}; made by pipeline/earlier.py).')
            return {}, {}
        refs = {(int(p['ga']), p['bill']): p['refs'] for p in past}
        for s in CFG['bills']['sessions']:   # sections of law, for bills newer than that file
            f = DATA / s['actions'] / 'bill_status.csv' if s.get('actions') else None
            if f and f.exists():
                with f.open(newline='', encoding='utf-8') as fh:
                    refs.update({(int(s['ga']), r['bill']): r['refs'] for r in csv.DictReader(fh) if r.get('refs')})
        current = [{'ga': s['ga'], 'bill': b['bill'], 'short': b['short'] or '', 'sponsor': earlier.chief(b.get('sponsors_raw')), 'stage': b['stage'],
                    'pa': b['pa'] or '', 'refs': refs.get((int(s['ga']), b['bill']), ''), 'text': b['synopsis'] or ''} for s in live for b in s['bills'].values()]
        found = earlier.find(current, past)
        for s in live:
            s['earlier'] = {bill: h for (g, bill), h in found.items() if g == int(s['ga'])}
            hit = list(s['earlier'].values())
            rep.note(ds, f'{s["ga"]}th GA: {len(hit):,} of {len(s["bills"]):,} bills resemble one from an earlier session, {sum(any(x[2] for x in h) for h in hit):,} of them almost word for word.')
        return found, earlier.later(found, {int(s['ga']) for s in live})
    except Exception as e:  # noqa: BLE001 - optional; never block publishing over it
        rep.warn(ds, f'Could not compare bills with past sessions: {type(e).__name__}: {e}. The bill pages leave the section out.')
        return {}, {}


def load_slips(ga, bills, rep, ds):
    """{bill key: who supported and opposed it} from the witness slips collected for the session (pipeline/slips.py)."""
    try:
        got, none = slips.load(DATA / 'inputs' / 'witness_slips' / str(ga), {b['bill'] for b in bills.values()}, lambda t: rep.warn(ds, t))
        out = {f"{ga}-{b.replace(' ', '')}": v for b, v in slips.summarize(got, none).items()}
    except Exception as e:  # noqa: BLE001 - optional; never block publishing over it
        rep.warn(ds, f'Could not read the witness slips: {e}. They are left off the bill pages.')
        return {}
    if out:
        rep.note(ds, f'Witness slips for {len(got):,} of {len(bills):,} bills ({sum(sum(v["n"]) for v in out.values()):,} slips); {len(none):,} more were checked and had none.')
    return out


VETO = re.compile(r'Vetoed|Total Veto|Amendatory Veto')


def stage_after(text, stage):
    """The furthest stage once this action has happened; the same rules as bill_stage."""
    if STAGE_LAW.match(text):
        return 5
    if STAGE_BOTH.search(text):
        return max(stage, 4)
    if STAGE_CHAMBER.search(text):
        return max(stage, 3)
    if STAGE_CMTE.match(text) or re.match(r'^(Second Reading|Placed on Calendar (Order of )?(2nd|3rd) Reading)', text):
        return max(stage, 2)
    return stage


AMENDMENT = re.compile(r'^(House|Senate) (Committee|Floor) Amendment')
TO_FIRST = re.compile(r'^(Filed with|Prefiled|First Reading|Arrive|Placed on Calendar Order of First Reading|Referred to (Rules Committee|Assignments)'
                      r'|Re-referred to (Rules Committee|Assignments)|Rule [\w-]+\([a-z]\) / Re-referred|Pursuant to Senate Rule .*Referred to Assignments)')
TO_CMTE = re.compile(r'^(?:Assigned|Re-assigned) to (.+?)(?: Committee)?\s*$')
TO_SECOND = re.compile(r'^(Placed on Calendar (Order of )?2nd Reading|Held on Calendar Order of Second Reading|Approved for Consideration|Recalled to Second Reading)')
TO_THIRD = re.compile(r'^(Second Reading|Placed on Calendar (Order of )?3rd Reading)')
PASSED = re.compile(r'^Third Reading.*Passed')


def write_days(folder, dated):
    """Every dated action, by day, for the "What happened on …" page: day/<YYYY-MM-DD>.json holds [[bill key, chamber,
    action], ...] (ILGA's order within a bill), and days.json lists each date with its number of actions.
    Returns one hash for them all."""
    by_day = defaultdict(list)
    for key, acts in dated.items():
        for d, chamber, text in acts:
            by_day[d].append([key, chamber, text])
    hashes = [dump(folder / 'day' / f'{d}.json', acts) for d, acts in sorted(by_day.items())]
    hashes.append(dump(folder / 'days.json', {'n': {d: len(v) for d, v in sorted(by_day.items())}}))
    return hashlib.sha1(''.join(hashes).encode()).hexdigest()[:10]


def timeline(dated):
    """Where each bill was, day by day, for the session replay.
    start: the first day; n: actions taken on each day; cm: [[chamber, committee name], ...];
    ev: {key: [day, place, committee, day, place, committee, ...]} (committee is an index into cm, or -1), where place is
      1-4 in the House and 5-8 in the Senate: 1/5 first reading (in Rules / Assignments), 2/6 in a committee,
      3/7 second reading, 4/8 third reading; then 9 passed both chambers, 10 sent to the governor, 11 became law, 12 vetoed.
    A bill that passes its first chamber moves to the other chamber's first reading. Bills can move back, e.g. when a
    deadline sends them back to Rules. Several moves on one day keep only where the bill ended up."""
    start = min(a[0] for acts in dated.values() for a in acts)
    d0 = dt.date.fromisoformat(start)
    day = lambda d: (dt.date.fromisoformat(d) - d0).days
    n, ev, cms = defaultdict(int), {}, {}
    for key, acts in dated.items():
        origin = 'House' if re.match(r'^\d+-H', key) else 'Senate'
        out, place, cm, passed_origin = [], 0, -1, False
        for d, chamber, text in sorted(acts, key=lambda a: a[0]):   # stable: keeps ILGA's order within a day
            n[day(d)] += 1
            if AMENDMENT.match(text) or chamber not in ('House', 'Senate') or place == 11:
                continue
            off = 0 if chamber == 'House' else 4
            new = None
            if STAGE_LAW.match(text) or text.startswith('Governor Approved'):
                new = (11, -1)
            elif place == 12:
                continue                                       # vetoed: only an override or accepted veto (a Public Act) moves it
            elif VETO.search(text):
                new = (12, -1)
            elif text.startswith('Sent to the Governor'):
                new = (10, -1)
            elif text.startswith('Passed Both Houses'):
                new = (9, -1)
            elif place >= 9:
                continue                                       # concurrence and the like: still between the chambers and the governor
            elif PASSED.match(text):
                if chamber == origin and not passed_origin:
                    passed_origin, new = True, ((5 if origin == 'House' else 1), -1)
                else:
                    new = (9, -1)
            elif TO_FIRST.match(text):
                new = (off + 1, -1)
            elif (m := TO_CMTE.match(text)) and m.group(1).strip() in ('Rules', 'Assignments'):
                new = (off + 1, -1)
            elif m:
                c = cms.setdefault((chamber, m.group(1).strip()), len(cms))
                new = (off + 2, c)
            elif STAGE_CMTE.match(text) or TO_SECOND.match(text):
                new = (off + 3, -1)
            elif TO_THIRD.match(text):
                new = (off + 4, -1)
            if new and new != (place, cm):
                place, cm = new
                if out and out[-3] == day(d):
                    out[-2:] = [place, cm]
                else:
                    out += [day(d), place, cm]
        ev[key] = out
    last = max(n)
    return {'start': start, 'days': last + 1, 'n': [n.get(i, 0) for i in range(last + 1)],
            'cm': [list(k) for k in sorted(cms, key=cms.get)], 'ev': ev}


# ------------------------------------------------------------------ speeches and reports
def build_sots(cfg, valid, rep):
    ds, c = 'State of the State', cfg['sots']['columns']
    try:
        df = read_table(DATA / cfg['sots']['file'])
    except Exception as e:  # noqa: BLE001
        rep.error(ds, f'Could not read {cfg["sots"]["file"]}: {e}')
        return []
    missing = [v for v in c.values() if v not in df.columns]
    if missing:
        rep.error(ds, f'Missing columns: {", ".join(missing)}')
        return []
    df = df.sort_values(c['id'])
    # a sentence with no year takes its speech's year: safe when the sentences on either side agree
    missing = df[c['year']].isna()
    before, after = df[c['year']].ffill(), df[c['year']].bfill()
    gov_b, gov_a = df[c['governor']].where(~missing).ffill(), df[c['governor']].where(~missing).bfill()
    sure = missing & (before == after) & (gov_b == df[c['governor']]) & (gov_a == df[c['governor']])
    unsure = missing & ~sure
    if sure.any():
        rep.note(ds, f'{pl(int(sure.sum()), "sentence has", "sentences have")} no year in the speech file; each sits inside one speech, so it was given that speech\'s year.', [f'id {i}' for i in df.loc[sure, c['id']]])
    if unsure.any():
        rep.warn(ds, f'{pl(int(unsure.sum()), "sentence has", "sentences have")} no year and {"falls" if unsure.sum() == 1 else "fall"} between two speeches; each was given the year of the sentence before it. Add the year in the speech file.', [f'id {i}' for i in df.loc[unsure, c['id']]])
    df[c['year']] = before
    bad, rows = [], []
    for r in df.to_dict('records'):
        code = check_code(to_code(r[c['subtopic']]), valid, rep, ds, f'id {r[c["id"]]}', bad)
        rows.append([int(r[c['id']]), fix_text(r[c['governor']]), int(r[c['year']]), fix_text(r[c['text']]) or '', code])
    rows += new_speeches(cfg, valid, rep, ds, {r[2] for r in rows}, bad)
    if bad:
        rep.error(ds, f'{pl(len(bad), "sentence has a code", "sentences have codes")} not in the codebook.', bad)
    rep.stats[ds] = {'records': len(rows), 'coded': sum(1 for r in rows if r[4] is not None), 'uncoded': sum(1 for r in rows if r[4] is None)}
    return rows


def new_speeches(cfg, valid, rep, ds, have, bad):
    """Addresses collected by fetch_speech.py that the speech file doesn't have yet, with their codes from the coding
    sheet. Codes wait until the whole address has them: shares of a half-coded speech would describe its first half."""
    rep.speech_queue = []
    f = DATA / cfg['sots'].get('new_file', '')
    if not f.is_file():
        return []
    try:
        new = [r for r in read_table(f).to_dict('records') if int(r['year']) not in have]
        g = DATA / 'inputs' / 'coding_sheet' / 'speeches.csv'
        codes = {int(r['id']): r['subtopic'] for r in read_table(g).fillna('').to_dict('records')} if g.exists() else {}
    except Exception as e:  # noqa: BLE001
        rep.error(ds, f'Could not read the new speeches ({f.name}) or their codes from the coding sheet: {e}')
        return []
    out = []
    for y in sorted({int(r['year']) for r in new}):
        rows = [[int(r['id']), fix_text(r['governor']), y, fix_text(r['text']) or '', check_code(to_code(codes.get(int(r['id']))), valid, rep, ds, f'coding sheet, id {r["id"]}', bad)]
                for r in new if int(r['year']) == y]
        rows.sort(key=lambda r: r[0])
        rep.speech_queue += [{'id': r[0], 'governor': r[1], 'year': y, 'text': r[3]} for r in rows]
        done = sum(1 for r in rows if r[4] is not None)
        if done < len(rows):
            rep.note(ds, f'The {y} address is on the site as not yet coded: {done:,} of its {len(rows):,} sentences have a code in the coding sheet. '
                         'Its codes go on the site when all of them do.')
            rows = [r[:4] + [None] for r in rows]
        out += rows
    return out


def build_tt(cfg, valid, rep):
    ds, c = 'Think tank reports', cfg['thinktanks']['columns']
    try:
        df = read_table(DATA / cfg['thinktanks']['file'])
    except Exception as e:  # noqa: BLE001
        rep.error(ds, f'Could not read {cfg["thinktanks"]["file"]}: {e}')
        return []
    missing = [v for v in c.values() if v not in df.columns]
    if missing:
        rep.error(ds, f'Missing columns: {", ".join(missing)}')
        return []
    bad, rows, ids = [], [], Counter(df[c['id']])
    rename = cfg['thinktanks'].get('rename', {})
    dup = [f'id {k}' for k, n in ids.items() if n > 1]
    if dup:
        rep.error(ds, f'{pl(len(dup), "report id is", "report ids are")} used more than once. Each report needs its own id because the id is its web address.', dup)
    for r in df.to_dict('records'):
        code = check_code(to_code(r[c['subtopic']]), valid, rep, ds, f'id {r[c["id"]]}', bad)
        y = r.get(c['year'])
        rows.append([int(r[c['id']]), fix_text(r[c['org']]), to_date(r.get(c['date'])), int(y) if pd.notna(y) else None,
                     fix_text(r[c['title']]) or '', fix_text(r.get(c['abstract'])) or '', fix_text(r.get(c['url'])), fix_text(r.get(c['pdf'])), code])
    add_new_reports(cfg, valid, rep, ds, rows, bad)
    check_pdfs(cfg, rows, rep, ds)
    apply_links(cfg, rows, rep, ds)
    for r in rows:   # names corrected for the site ([thinktanks] rename in config.toml), new reports included
        r[1] = rename.get(r[1], r[1])
    if bad:
        rep.error(ds, f'{pl(len(bad), "report has a code", "reports have codes")} not in the codebook.', bad)
    undated = sum(1 for r in rows if r[3] is None)
    if undated:
        rep.note(ds, f'{pl(undated, "report has", "reports have")} no date.')
    rep.stats[ds] = {'records': len(rows), 'coded': sum(1 for r in rows if r[8] is not None), 'uncoded': sum(1 for r in rows if r[8] is None)}
    return rows


def check_pdfs(cfg, rows, rep, ds):
    """Apply the reviewed corrections to report PDF links (content/thinktanks/pdf_fixes.csv), then list for review any
    other report whose PDF is on another site than its page: usually a source cited in the report's notes, not the
    report. Hosts in [thinktanks] pdf_hosts (an organization's other domains) and reports marked keep are not listed."""
    from fetch_reports import load_pdf_fixes, fix_pdf
    fixes = load_pdf_fixes(ROOT)
    for r in rows:
        r[7] = fix_pdf(r[0], r[7], fixes)
    unwrap = lambda u: re.sub(r'^https?://web\.archive\.org/web/[^/]+/', '', u or '')
    dom = lambda u: '.'.join((urlparse(unwrap(u)).hostname or '').split('.')[-2:])
    ok = set(cfg['thinktanks'].get('pdf_hosts', []))
    odd = [f'id {r[0]} ({r[1]}): {r[7]}' for r in rows if r[7] and r[6] and dom(r[7]) != dom(r[6]) and dom(r[7]) not in ok
           and (urlparse(unwrap(r[7])).hostname or '').removeprefix('www.') not in ok and fixes.get(r[0], ('',))[0] != 'keep']
    if fixes:
        rep.note(ds, f'{pl(len(fixes), "report PDF link was", "report PDF links were")} corrected or confirmed by hand (content/thinktanks/pdf_fixes.csv).')
    if odd:
        rep.warn(ds, f'{pl(len(odd), "report links a PDF", "reports link PDFs")} on another site than the report page. That is usually a source the '
                     'report cites, not the report. Check each and add it to content/thinktanks/pdf_fixes.csv (remove, replace or keep).', odd)


def apply_links(cfg, rows, rep, ds):
    """Choose each report's links from what pipeline/check_links.py learned (inputs/thinktanks/links.json): the original
    while it works; when it is dead, the PDF found again on the report page, or else the Internet Archive copy. A link
    the site refuses to check keeps the original, with the archived copy as a second link. Adds a last column, links:
    {pa: PDF is an archived copy, ua: page is an archived copy, p2/u2: archived copy next to the original,
    o: the publication elsewhere (a journal, a book, a video) when the report has no PDF of its own} or None.
    A PDF link shared by three or more reports is an organization-wide document, not the report's, and is left off."""
    shared = {p for p, n in Counter(r[7] for r in rows if r[7]).items() if n >= 3}
    f = DATA / Path(cfg['thinktanks']['file']).parent / 'links.json'
    st = json.loads(f.read_text(encoding='utf-8')) if f.exists() else {}
    L, fix = st.get('links', {}), st.get('fix', {})
    dropped = own_found = elsewhere = archived = repaired = 0
    nocopy = []
    for r in rows:
        info = {}
        if r[7] in shared:
            own, other = fix.get(str(r[0]), {}).get('p', ''), fix.get(str(r[0]), {}).get('o', '')
            dropped += not own and not other
            own_found += bool(own)
            elsewhere += bool(other) and not own
            r[7] = own or None
            if other and not own:
                info['o'] = other
        for i, arch, second, label in ((7, 'pa', 'p2', 'PDF'), (6, 'ua', 'u2', 'page')):
            e = L.get(r[i] or '', {})
            if e.get('s') == 'dead':
                if e.get('f'):
                    r[i] = e['f']
                    repaired += 1
                elif e.get('a'):
                    r[i], info[arch] = e['a'], 1
                    archived += 1
                else:
                    nocopy.append(f'id {r[0]} {label}: {r[i]}')
            elif e.get('s') in ('blocked', 'error') and e.get('a'):
                info[second] = e['a']
        r.append(info or None)
    if shared and dropped:
        rep.warn(ds, f'{pl(dropped, "report links", "reports link")} to a PDF shared with many other reports (an organization-wide document, '
                     f'not the report), so {"it shows" if dropped == 1 else "they show"} no PDF. The weekly link check looks for each one\'s own PDF'
                     f'{f"; found so far for {own_found:,}" if own_found else ""}'
                     f'{f", and {elsewhere:,} link to the publication elsewhere" if elsewhere else ""}.', sorted(shared))
    elif shared:
        rep.note(ds, f'{pl(own_found + elsewhere, "report")} that linked to an organization-wide PDF now {"links" if own_found + elsewhere == 1 else "link"} '
                     f'to {"its" if own_found + elsewhere == 1 else "their"} own ({own_found:,} PDFs, {elsewhere:,} publications elsewhere).')
    if L:
        rep.note(ds, f'Report links (checked {str(st.get("pass") or "partly")[:10]}): {pl(repaired, "dead PDF link")} replaced by the PDF found on the report page, '
                     f'{pl(archived, "dead link")} replaced by an Internet Archive copy.')
        if nocopy:
            rep.warn(ds, f'{pl(len(nocopy), "dead report link has", "dead report links have")} no replacement and no Internet Archive copy yet.', nocopy)


def tidy_report(title, abstract):
    """A found report's title and summary without the web page's own wording (site names, share buttons, feed footers)."""
    t = re.sub(r'\s[|–—]\s(Great Cities Institute|Wirepoints( Special Report)?|John Howard Association( of Illinois)?)$', '', fix_text(title) or '')
    a = re.sub(r'^(Share this (on Twitter|on Linked ?In|via email|on Facebook)\s*)+', '', fix_text(abstract) or '')
    a = re.sub(r'^(\S+\s+){0,4}?Copy link\s+', '', a)
    a = re.sub(r'\s*The post .{1,300}? appeared first on .{1,80}$', '', a)
    a = re.sub(r'…[^…]{0,200}">\s*Read more.*$', '…', a)   # a broken link tag
    return t, re.sub(r'(…|\.\.\.|\.)\s*(Read|Learn) more.{0,120}$', r'\1', a).strip()


def sheet_reports(rep, ds):
    """What coders entered in the coding sheet's reports tab: {report id: (subtopic or '', is it marked not a report)}."""
    f = DATA / 'inputs' / 'coding_sheet' / 'thinktanks.csv'
    if not f.exists():
        return {}
    try:
        return {int(r['id']): (r['subtopic'], bool(r['skip'].strip())) for r in read_table(f).fillna('').astype(str).to_dict('records')}
    except Exception as e:  # noqa: BLE001
        rep.error(ds, f'Could not read the copy of the coding sheet ({f.name}): {e}')
        return {}


def add_new_reports(cfg, valid, rep, ds, rows, bad):
    """Reports found by "Update think tank reports" (fetch_reports.py) and coded in the coding sheet or the new-reports
    file (the sheet wins). A row goes on the site once it has a subtopic, unless the sheet marks it as not a report; one whose id is already in the main reports file is left out (it was moved there)."""
    path = DATA / cfg['thinktanks'].get('new', '')
    if not cfg['thinktanks'].get('new') or not path.is_file():
        return
    try:
        df = read_table(path)
    except Exception as e:  # noqa: BLE001
        rep.error(ds, f'Could not read {show(path)}: {e}')
        return
    have = {r[0] for r in rows}
    added, waiting, moved, skipped, queue, sheet = 0, [], 0, 0, [], sheet_reports(rep, ds)
    for r in df.to_dict('records'):
        if pd.isna(r.get('id')):
            continue
        rid = int(r['id'])
        if rid in have:
            moved += 1
            continue
        pick, skip = sheet.get(rid, ('', False))
        if skip:
            skipped += 1
            continue
        code = check_code(to_code(pick or r.get('subtopic')), valid, rep, ds, f'new report id {rid}', bad)
        title, abstract = tidy_report(r.get('title'), r.get('abstract'))
        if code is None:
            waiting.append(f'{r.get("think_tank")}: {title}')
            queue.append({'id': rid, 'org': fix_text(r.get('think_tank')), 'date': to_date(r.get('date')) or '', 'title': title, 'abstract': abstract,
                          'url': fix_text(r.get('url')) or '', 'pdf': fix_text(r.get('pdf_url')) or ''})
            continue
        y = r.get('year')
        rows.append([rid, fix_text(r.get('think_tank')), to_date(r.get('date')), int(y) if pd.notna(y) else None,
                     title, abstract, fix_text(r.get('url')), fix_text(r.get('pdf_url')), code])
        have.add(rid)
        added += 1
    rep.note(ds, f'New reports file: {pl(added, "coded report")} added to the site' + (f'; {moved} already in the main file' if moved else '') + (f'; {skipped:,} marked not a report' if skipped else '') + '.')
    rep.reports_waiting, rep.report_queue = len(waiting), queue
    if waiting:
        rep.warn(ds, f'{pl(len(waiting), "new report is", "new reports are")} waiting for a subtopic in {path.name} and {"is" if len(waiting) == 1 else "are"} not on the site yet.', waiting)


# ------------------------------------------------------------------ think tank profiles
LOGO_TYPES = {'.svg', '.png', '.jpg', '.jpeg', '.webp'}


def org_slug(name):
    """Same rule the website uses for #org-<slug> addresses."""
    import unicodedata
    s = unicodedata.normalize('NFD', name.lower())
    s = ''.join(c for c in s if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9]+', '-', s).strip('-')


def build_profiles(cfg, tt, rep):
    """Bios and logos for each think tank, from content/thinktanks/profiles.toml and its logos folder."""
    ds = 'Think tank profiles'
    path = cfg['thinktanks'].get('profiles')
    if not path:
        return {}, []
    path = ROOT / path
    if not path.exists():
        rep.note(ds, f'No profiles file at {show(path)}; organization pages will show no biography.')
        return {}, []
    try:
        entries = tomllib.loads(path.read_text(encoding='utf-8')).get('org', [])
    except Exception as e:  # noqa: BLE001
        rep.error(ds, f'Could not read {path.name}: {e}')
        return {}, []
    in_data = {r[1] for r in tt}
    logo_dir = path.parent / 'logos'
    profiles, copies, unknown, no_logo, bad_logo, unreviewed = {}, [], [], [], [], []
    for e in entries:
        name = (e.get('name') or '').strip()
        if name not in in_data:
            unknown.append(name or '(blank name)')
            continue
        p = {k: e[k] for k in ('official_name', 'founded', 'based', 'website', 'bio', 'sources') if e.get(k)}
        logo = e.get('logo')
        if logo:
            f = logo_dir / logo
            if not f.exists():
                no_logo.append(f'{name}: save it as {f.relative_to(ROOT)}')
            elif f.suffix.lower() not in LOGO_TYPES:
                bad_logo.append(f'{name}: {f.name} is not .svg, .png, .jpg or .webp')
            else:
                if f.stat().st_size > 400_000:
                    bad_logo.append(f'{name}: {f.name} is {f.stat().st_size // 1000} KB; under 200 KB loads faster')
                dest = f'logos/{org_slug(name)}{f.suffix.lower()}'
                copies.append((f, dest))
                p['logo'] = dest
        if not e.get('reviewed'):
            unreviewed.append(name)
        profiles[name] = p
    missing = sorted(in_data - set(profiles))
    if unknown:
        rep.warn(ds, f'{pl(len(unknown), "profile does", "profiles do")} not match an organization in the reports file (names must match exactly).', unknown)
    if missing:
        rep.note(ds, f'{pl(len(missing), "organization has", "organizations have")} no profile yet.', missing)
    if no_logo:
        rep.note(ds, f'{pl(len(no_logo), "logo is", "logos are")} not in the logos folder yet; those pages show a monogram.', no_logo)
    if bad_logo:
        rep.warn(ds, f'{pl(len(bad_logo), "logo file needs", "logo files need")} attention.', bad_logo)
    if unreviewed:
        rep.warn(ds, f'{pl(len(unreviewed), "biography has", "biographies have")} not been marked reviewed. Check the text, then set reviewed = true in {path.name}.', unreviewed)
    return profiles, copies


# ------------------------------------------------------------------ home page
def contact_form(c, rep, ds):
    """Find the Google Form's field ids so the Contact page can send messages to it. The questions are matched by title:
    message, name, email, what it is about, and the page. Without a working form the page falls back to email."""
    url = (c.get('form') or '').strip()
    if not url:
        rep.note(ds, 'The Contact page form opens the visitor\'s email app; add a Google Form link under [contact] form in home.toml to collect messages in a sheet.')
        return c
    m = re.match(r'(https://docs\.google\.com/forms/(?:u/\d+/)?d/e/[\w-]+)/', url + '/')
    if not m:
        rep.warn(ds, f'The contact form link is not a Google Forms link ({url}). Use the link from Send → the link icon; it starts with https://docs.google.com/forms/d/e/.')
        return c
    import urllib.request
    try:
        req = urllib.request.Request(m.group(1) + '/viewform', headers={'User-Agent': 'Mozilla/5.0 (IPAP site build)'})
        page = urllib.request.urlopen(req, timeout=30).read().decode('utf-8', 'replace')
        data = json.loads(re.search(r'FB_PUBLIC_LOAD_DATA_ = (.*?);</script>', page, re.S).group(1))
        items = data[1][1]
    except Exception as e:  # noqa: BLE001
        rep.warn(ds, f'Could not read the contact form ({e}); the Contact page uses email until it can. Check that the form accepts responses and does not require sign-in.')
        return c
    # a paragraph question is the message box whatever its title; the others are matched by title.
    # Google rejects a response missing a required answer, so the site makes those fields required too.
    want = [('email', ('email', 'e-mail')), ('name', ('name',)), ('kind', ('about', 'type', 'kind', 'topic')), ('page', ('page', 'link', 'url')),
            ('message', ('message', 'feedback', 'comment'))]
    fields, required = {}, []
    for it in items:
        if not (isinstance(it, list) and len(it) > 4 and it[4]):
            continue
        title, kind, entry = (it[1] or '').lower(), it[3], it[4][0]
        key = 'message' if kind == 1 and 'message' not in fields else next((k for k, words in want if k not in fields and any(w in title for w in words)), None)
        if not key:
            if len(entry) > 2 and entry[2]:
                rep.warn(ds, f'The contact form has a required question the site cannot fill ("{it[1]}"); messages would be rejected, so the Contact page uses email. Make it optional or remove it.')
                return c
            continue
        fields[key] = f'entry.{entry[0]}'
        if len(entry) > 2 and entry[2]:
            required.append(key)
    if 'message' not in fields:
        rep.warn(ds, 'The contact form has no paragraph question for the message; the Contact page uses email until it does.')
        return c
    c['action'], c['fields'], c['required'] = m.group(1) + '/formResponse', fields, required
    rep.note(ds, f'Contact form connected: {", ".join(sorted(fields))} ({", ".join(required) or "none"} required).')
    return c


def build_governor_photos(sots, rep):
    """Portraits of the governors who gave the addresses, from content/governors/governors.toml and photos/."""
    ds = 'Governors'
    path = ROOT / 'content' / 'governors' / 'governors.toml'
    if not path.exists():
        return {}, []
    key = lambda n: re.sub(r'[^a-z]', '', (n or '').lower())
    names = {key(g): g for _, g, _, _, _ in sots}
    out, copies, problems = {}, [], []
    for g in tomllib.loads(path.read_text(encoding='utf-8')).get('governor', []):
        name, photo = (g.get('name') or '').strip(), (g.get('photo') or '').strip()
        f = path.parent / 'photos' / photo
        if key(name) not in names:
            problems.append(f'{name}: no State of the State address under this name')
            continue
        if not photo or not f.exists() or f.suffix.lower() not in LOGO_TYPES:
            problems.append(f'{name}: photo {photo or "(none)"} is missing or not .jpg, .png or .webp')
            continue
        copies.append((f, f'governors/{photo}'))
        out[names[key(name)]] = {'photo': f'governors/{photo}', **{k: str(g[k]).strip() for k in ('credit', 'license', 'license_url', 'source') if g.get(k)}}
    if problems:
        rep.warn(ds, f'{pl(len(problems), "governor portrait was", "governor portraits were")} skipped. Edit {show(path)}.', problems)
    missing = sorted(set(names.values()) - set(out))
    if missing:
        rep.note(ds, f'No portrait for {", ".join(missing)}; the Speeches page shows initials.')
    return out, copies


def build_home(cfg, rep):
    """Home page text, sponsors and people from content/home/home.toml (see the comments in that file)."""
    ds, path = 'Home page', cfg.get('site', {}).get('home')
    if not path:
        return None, []
    path = ROOT / path
    if not path.exists():
        rep.warn(ds, f'No home page file at {show(path)}; the site opens on the Bills tab.')
        return None, []
    try:
        h = tomllib.loads(path.read_text(encoding='utf-8'))
    except Exception as e:  # noqa: BLE001
        rep.error(ds, f'Could not read {path.name}: {e}')
        return None, []
    copies, missing = [], []

    def media(folder, name, dest):
        if not name:
            return None
        f = path.parent / folder / name
        if not f.exists():
            missing.append(str(f.relative_to(ROOT)))
            return None
        if f.suffix.lower() not in LOGO_TYPES:
            rep.warn(ds, f'{f.name} is not .svg, .png, .jpg or .webp and was skipped.')
            return None
        copies.append((f, f'site/{dest}{f.suffix.lower()}'))
        return f'site/{dest}{f.suffix.lower()}'
    for s_ in h.get('sponsors', []):
        s_['logo'] = media('logos', s_.get('logo'), 'logo-' + org_slug(s_.get('name', 'sponsor')))
    for p in h.get('people', []):
        p['photo'] = media('photos', p.get('photo'), 'photo-' + org_slug(p.get('name', 'person')))
    if missing:
        rep.note(ds, f'{pl(len(missing), "image is", "images are")} not in place yet; the page shows text or initials instead.', missing)
    cb = (h.get('codebook') or '').strip()
    if cb.startswith(('http://', 'https://')):
        h['codebook_url'] = cb
    elif cb:
        f = path.parent / cb
        if not f.exists():
            rep.warn(ds, f'The codebook file {f.relative_to(ROOT)} named in {path.name} is missing; the home page shows "coming soon".')
        elif f.suffix.lower() not in ('.pdf', '.docx', '.xlsx', '.csv', '.html'):
            rep.warn(ds, f'{f.name}: the codebook should be a PDF, Word, Excel or CSV file.')
        else:
            copies.append((f, f'site/codebook{f.suffix.lower()}'))
            h['codebook_url'] = f'data/site/codebook{f.suffix.lower()}'
            if f.suffix.lower() == '.docx':  # a Word codebook also becomes the site's Codebook page
                try:
                    import codebook_doc
                    h['codebook_doc'] = codebook_doc.parse(f)
                    n = sum(len(m['subs']) for m in h['codebook_doc']['majors'])
                    rep.note(ds, f'Codebook page built from {f.name}: {len(h["codebook_doc"]["majors"])} major topics, {n} subtopics.')
                except Exception as e:  # noqa: BLE001
                    rep.warn(ds, f'Could not read {f.name} for the Codebook page ({e}); the home page links to the file instead.')
    else:
        rep.note(ds, 'No codebook yet; the home page shows "Codebook (coming soon)". Add it under `codebook` in home.toml.')
    h.pop('visualization', None)
    if h.get('contact'):
        h['contact'] = contact_form(h['contact'], rep, ds)
    blank = [p.get('name', '?') for p in h.get('people', []) if not (p.get('bio') or '').strip()]
    if blank:
        rep.note(ds, f'{pl(len(blank), "person has", "people have")} no bio yet in {path.name}.', blank)
    if not h.get('reviewed'):
        rep.warn(ds, f'The home page text has not been marked reviewed. Check it, then set reviewed = true in {path.name}.')
    return h, copies


# ------------------------------------------------------------------ output
def dump(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(obj, separators=(',', ':'), ensure_ascii=False)
    path.write_text(data, encoding='utf-8')
    return hashlib.sha1(data.encode()).hexdigest()[:10]


def zip_districts(rep):
    """ZIP code -> House and Senate districts, for the "Find your legislators" page (made by pipeline/zip_districts.py)."""
    path = ROOT / 'content' / 'legislators' / 'zip-districts.json'
    if not path.exists():
        rep.note('Legislators', 'No ZIP code table (content/legislators/zip-districts.json); the legislator finder takes street addresses only.')
        return None
    return json.loads(path.read_text(encoding='utf-8'))


def district_map(rep):
    """District outlines for the map on the "Find your legislators" page (made by pipeline/district_map.py)."""
    path = ROOT / 'content' / 'legislators' / 'district-map.json'
    if not path.exists():
        rep.note('Legislators', 'No district map (content/legislators/district-map.json); the legislator finder shows no map.')
        return None
    return json.loads(path.read_text(encoding='utf-8'))


def build_legislators(cfg, rep):
    """Party, district and photo for each legislator, from content/legislators/members.csv (made by fetch_legislators.py)."""
    ds = 'Legislators'
    path = ROOT / cfg.get('legislators', {}).get('file', 'content/legislators/members.csv')
    if not path.exists():
        rep.note(ds, f'No member list at {show(path)} yet; sponsor pages show no party or photo. Run "Fetch legislators" to collect them.')
        return [], []
    rows, copies, no_photo = [], [], 0
    with open(path, newline='', encoding='utf-8') as f:
        for r in csv.DictReader(f):
            name, chamber = (r.get('name') or '').strip(), (r.get('chamber') or '').strip()
            if not name or chamber not in ('House', 'Senate'):
                continue
            photo = (r.get('photo') or '').strip()
            src = path.parent / 'photos' / photo if photo else None
            if src and src.exists():
                copies.append((src, f'legislators/{photo}'))
            else:
                no_photo += 1
                photo = ''
            rows.append({'ch': 'Rep' if chamber == 'House' else 'Sen', 'name': name, 'party': (r.get('party') or '').strip(),
                         'district': (r.get('district') or '').strip(), 'url': (r.get('url') or '').strip(), 'photo': f'legislators/{photo}' if photo else '',
                         'current': (r.get('source') or '').strip() != 'manual'})   # manual rows are mostly members who left; seats use current ones
    rep.note(ds, f'{len(rows)} legislators in {path.name}; {no_photo} without a photo, {sum(1 for r in rows if not r["party"])} without a party.')
    return rows, copies


SLICE = 100   # bill numbers per slice; the manifest tells the website


def bill_slice(b):
    """Which slice file a bill's synopsis and history are in: its type and number in blocks of SLICE, e.g. HB15 for HB 1500-1599.
    The website computes the same name (billSlice in site/index.html)."""
    return f"{b['type']}{int(b['bill'].split()[1]) // SLICE}"


def write_slices(d, ga, bills, syn, acts):
    """Synopses (d/) and histories (a/) in slices, so a bill page loads only its own. Returns their version."""
    slices = defaultdict(list)
    for k, b in bills.items():
        slices[bill_slice(b)].append(k)
    hashes = []
    for name, keys in sorted(slices.items()):
        hashes.append(dump(d / 'bills' / str(ga) / 'd' / f'{name}.json', {k: syn[k] for k in keys}))
        hashes.append(dump(d / 'bills' / str(ga) / 'a' / f'{name}.json', {k: acts[k] for k in keys}))
    return hashlib.sha1(''.join(hashes).encode()).hexdigest()[:10]


SOTS_COLS = ['id', 'governor', 'year', 'text', 'sub']
TT_COLS = ['id', 'org', 'date', 'year', 'title', 'abstract', 'url', 'pdf', 'sub', 'links']


def write_light(d, sots, tt):
    """Speeches and reports for the website's first load: everything but the sentences and abstracts, which are most of the
    size and which most pages never show (words.json has them, by id). sots.json and thinktanks.json stay complete."""
    def light(cols, rows, drop):
        keep = [i for i, c in enumerate(cols) if c != drop]
        return {'cols': [cols[i] for i in keep], 'rows': [[r[i] for i in keep] for r in rows]}
    return {'sots_light': dump(d / 'sots_light.json', light(SOTS_COLS, sots, 'text')),
            'tt_light': dump(d / 'tt_light.json', light(TT_COLS, tt, 'abstract')),
            'words': dump(d / 'words.json', {'sots': {r[0]: r[3] for r in sots}, 'tt': {r[0]: r[5] for r in tt if r[5]}})}


# the history lines the committee pages read: arrivals in the other chamber, committee assignments and approvals
CM_LINE = re.compile(r'^(Arrived? in |(?:Re-)?[Aa]ssigned to |Do Pass|Recommends Be Adopted|Recommends Do (?:Adopt|Consent))')


SITE_URL = 'https://www.illinoisagendas.org'


def page_slug(name):
    """The site's slug for a name (slug in site/index.html), with periods dropped first: J.B. Pritzker -> jb-pritzker."""
    return re.sub(r'^-|-$', '', re.sub(r'[^a-z0-9]+', '-', name.replace('.', '').lower()))[:40]


def write_entry_pages(out, sots, cfg=None):
    """Pages that live after a # are one page to a search engine. For pages worth finding on their own (each governor's),
    write an entry file next to index.html, e.g. governor-jb-pritzker.html, served at /governor-jb-pritzker: the same app
    with the page's own title, description and canonical address, opening that page. List them in the sitemap."""
    index = (out / 'index.html').read_text(encoding='utf-8')
    years = defaultdict(set)
    for _, gname, y, _, _ in sots:
        years[gname].add(int(y))
    pages = []
    for name, ys in sorted(years.items(), key=lambda kv: -max(kv[1])):
        slug, span = f'governor-{page_slug(name)}', (f'{min(ys)}–{max(ys)}' if len(ys) > 1 else str(min(ys)))
        title = f'{name} · State of the State speeches · Illinois Policy Agendas Project'
        desc = (f'Governor {name}\'s {len(ys)} State of the State address{"es" if len(ys) > 1 else ""} ({span}), coded sentence by sentence by '
                f'policy topic: what the addresses paid attention to, compared with other Illinois governors.')
        url = f'{SITE_URL}/{slug}'
        h = index
        h = re.sub(r'<title>[^<]*</title>', f'<title>{html.escape(title)}</title>', h, count=1)
        h = re.sub(r'(<meta name="description" content=")[^"]*(")', lambda m: m.group(1) + html.escape(desc) + m.group(2), h, count=1)
        h = re.sub(r'(<meta property="og:title" content=")[^"]*(")', lambda m: m.group(1) + html.escape(f'{name}: State of the State speeches') + m.group(2), h, count=1)
        h = re.sub(r'(<meta property="og:description" content=")[^"]*(")', lambda m: m.group(1) + html.escape(desc) + m.group(2), h, count=1)
        h = re.sub(r'(<meta property="og:url" content=")[^"]*(")', lambda m: m.group(1) + url + m.group(2), h, count=1)
        h = h.replace('<title>', f'<link rel="canonical" href="{url}">\n<title>', 1)
        (out / f'{slug}.html').write_text(h, encoding='utf-8')
        pages.append(url)
    sm = out / 'sitemap.xml'   # tell search engines when the data last changed, and where the entry pages are
    if sm.exists():
        today = dt.date.today().isoformat()
        x = sm.read_text(encoding='utf-8').replace('<changefreq>', f'<lastmod>{today}</lastmod><changefreq>', 1)
        extra = ''.join(f'  <url><loc>{u}</loc><lastmod>{today}</lastmod><changefreq>yearly</changefreq></url>\n' for u in pages)
        sm.write_text(x.replace('</urlset>', extra + '</urlset>'), encoding='utf-8')
    return pages


def write_site(cfg, codebook, sessions, people, links, sots, tt, rep, profiles=None, logo_copies=(), governors=(), home=None, legislators=None, govphotos=None):
    out = ROOT / cfg['build']['output'] / 'site'
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(ROOT / cfg['build']['site_template'], out)
    write_entry_pages(out, sots, cfg)
    d = out / 'data'
    files = {}
    files['codebook'] = dump(d / 'codebook.json', {'majors': codebook['majors'], 'subs': codebook['subs']})
    cols = ['key', 'ga', 'bill', 'type', 'chamber', 'short', 'intro', 'last_date', 'last_action', 'sub', 'flags', 'link', 'stage', 'cmte', 'pa', 'law_date', 'veto']
    for s in sessions:
        for b in s['bills'].values():
            b['stage'], b['cmte'], b['pa'], b['law_date'], b['veto'] = bill_stage(parse_actions(b['actions_raw'], b['last_action']), b['last_action'], b['last_date'], {'HB': 'House', 'SB': 'Senate'}.get(b['type']))
            b['veto'] = 1 if b['veto'] else 0
    rows = [[k] + [b[c] for c in cols[1:]] for s in sessions for k, b in sorted(s['bills'].items(), key=lambda kv: (kv[1]['intro'] or '', kv[0]))]
    files['bills'] = dump(d / 'bills' / 'summary.json', {'cols': cols, 'rows': rows})
    found, after = find_earlier(sessions, rep)
    early_slices = {}
    slip_slices = {}   # which slices have witness slips, so a bill page asks only for a file that exists
    for s in sessions:
        ga = s['ga']
        if s.get('upcoming'):
            continue  # nothing to publish until the session has bills
        # synopses: one file for full-text search, and slices of 100 bill numbers so a bill page loads only its own;
        # histories: slices for bill pages, plus just the committee lines for the committee pages
        syn = {k: b['synopsis'] for k, b in s['bills'].items()}
        acts = {k: parse_actions(b['actions_raw'], b['last_action']) for k, b in s['bills'].items()}
        files[f'details-{ga}'] = dump(d / 'bills' / str(ga) / 'details.json', syn)
        files[f'slices-{ga}'] = write_slices(d, ga, s['bills'], syn, acts)
        files[f'cmacts-{ga}'] = dump(d / 'bills' / str(ga) / 'cmacts.json', {k: [x for x in v if CM_LINE.match(x if isinstance(x, str) else x[0])] for k, v in acts.items()})
        files[f'sponsors-{ga}'] = dump(d / 'bills' / str(ga) / 'sponsors.json', {k: links.get(k, []) for k in s['bills']})
        if s.get('dated'):
            files[f'timeline-{ga}'] = dump(d / 'bills' / str(ga) / 'timeline.json', timeline(s['dated']))
            files[f'days-{ga}'] = write_days(d / 'bills' / str(ga), s['dated'])
        elif (ROOT / 'docs' / 'data' / 'bills' / str(ga) / 'timeline.json').exists():
            # no dated actions on this computer yet: keep the replay that is already published rather than dropping it
            old = (ROOT / 'docs' / 'data' / 'bills' / str(ga) / 'timeline.json').read_text(encoding='utf-8')
            files[f'timeline-{ga}'] = dump(d / 'bills' / str(ga) / 'timeline.json', json.loads(old))
            rep.note(f'Bills, {ga}th GA', 'Kept the published day-by-day replay as it was. Click "Update bills from ILGA" to bring it up to date.')
            old_days = ROOT / 'docs' / 'data' / 'bills' / str(ga)
            if (old_days / 'days.json').exists():   # the same for the "What happened on …" days
                shutil.copytree(old_days / 'day', d / 'bills' / str(ga) / 'day', dirs_exist_ok=True)
                shutil.copyfile(old_days / 'days.json', d / 'bills' / str(ga) / 'days.json')
                files[f'days-{ga}'] = hashlib.sha1((old_days / 'days.json').read_bytes()).hexdigest()[:10]
        parts = defaultdict(dict)
        for k, b in s['bills'].items():
            e, l = found.get((int(ga), b['bill'])), after.get((int(ga), b['bill']))
            if e or l:
                parts[bill_slice(b)][k] = {**({'e': e} if e else {}), **({'l': l} if l else {})}
        if parts:
            files[f'earlier-{ga}'] = hashlib.sha1(''.join(dump(d / 'bills' / str(ga) / 'e' / f'{n}.json', p) for n, p in sorted(parts.items())).encode()).hexdigest()[:10]
            early_slices[str(ga)] = sorted(parts)
        if s.get('slips'):
            parts = defaultdict(dict)
            for k, v in s['slips'].items():
                parts[bill_slice(s['bills'][k])][k] = v
            files[f'slips-{ga}'] = hashlib.sha1(''.join(dump(d / 'bills' / str(ga) / 'w' / f'{n}.json', p) for n, p in sorted(parts.items())).encode()).hexdigest()[:10]
            slip_slices[str(ga)] = sorted(parts)
    files['people'] = dump(d / 'people.json', {'people': people})
    files['sots'] = dump(d / 'sots.json', {'cols': SOTS_COLS, 'rows': sots})
    for src, dest in logo_copies:
        (d / dest).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, d / dest)
    files['orgs'] = dump(d / 'orgs.json', profiles or {})
    if legislators:
        files['legislators'] = dump(d / 'legislators.json', legislators)
    zd = zip_districts(rep)
    if zd:
        files['zipdist'] = dump(d / 'zipdist.json', zd)
    dm = district_map(rep)
    if dm:
        files['districtmap'] = dump(d / 'districtmap.json', dm)
    files['governors'] = dump(d / 'governors.json', list(governors))
    if govphotos:
        files['govphotos'] = dump(d / 'govphotos.json', govphotos)
    if home:
        doc = home.pop('codebook_doc', None)
        if doc:
            files['codebook_doc'] = dump(d / 'codebook_doc.json', doc)
        files['home'] = dump(d / 'home.json', home)
    files['tt'] = dump(d / 'thinktanks.json', {'cols': TT_COLS, 'rows': tt})
    files.update(write_light(d, sots, tt))
    manifest = {
        'title': cfg.get('title', ''), 'updated': dt.datetime.now().strftime('%Y-%m-%d %H:%M'),
        'sessions': [{'ga': s['ga'], 'years': s['years'], 'bills': len(s['bills']), 'coded': sum(1 for b in s['bills'].values() if b['sub'] is not None),
                      **({'upcoming': True, 'starts': s.get('starts', '')} if s.get('upcoming') else {})} for s in sessions],
        'counts': {'sots': len(sots), 'tt': len(tt), 'people': len(people)},
        'changes': rep.changes, 'v': files, 'slice': SLICE, 'slips': slip_slices, 'earlier': early_slices,
        **({'goatcounter': cfg['analytics']['goatcounter'].strip()} if cfg.get('analytics', {}).get('goatcounter', '').strip() else {}),
    }
    dump(d / 'manifest.json', manifest)
    return out, manifest


def compare_with_last(cfg, sessions, sots, tt, rep):
    """What changed since the last published version. Each build saves a snapshot of every record's code
    in build/state/current.json; publishing copies it to published.json, the baseline for the next build."""
    state = STATE / 'current.json'
    last_path = state.with_name('published.json')
    now = {'bills': {k: b['sub'] for s in sessions for k, b in s['bills'].items()},
           'sots': {str(r[0]): r[4] for r in sots}, 'tt': {str(r[0]): r[8] for r in tt}}
    if last_path.exists():
        last = json.loads(last_path.read_text())
        for ds, label in (('bills', 'Bills'), ('sots', 'Speech sentences'), ('tt', 'Reports')):
            a, b = last.get(ds, {}), now[ds]
            new = [k for k in b if k not in a]
            gone = [k for k in a if k not in b]
            coded = [k for k in b if k in a and a[k] is None and b[k] is not None]
            recoded = [f'{k}: {a[k]} → {b[k]}' for k in b if k in a and a[k] is not None and b[k] is not None and a[k] != b[k]]
            uncoded = [k for k in b if k in a and a[k] is not None and b[k] is None]
            rep.changes[ds] = {'new': len(new), 'removed': len(gone), 'newly_coded': len(coded), 'recoded': len(recoded)}
            if new or coded or recoded:
                rep.note(label, f'Since the last published version: {len(new):,} new, {len(coded):,} newly coded, {len(recoded):,} recoded.', recoded[:12])
            if gone:
                (rep.warn if len(gone) > max(20, 0.02 * len(a)) else rep.note)(label, f'{len(gone):,} records on the published site are no longer in the files.', gone)
            if uncoded:
                rep.warn(label, f'{len(uncoded):,} records have lost the code they have on the published site.', uncoded)
    else:
        rep.note('Build', 'Nothing has been published yet, so there is nothing to compare with.')
    return state, now


def write_worksheet(ga, sessions, rep):
    s = next((s for s in sessions if s['ga'] == ga), None)
    if not s:
        rep.error('Worksheet', f'No session {ga} in config.toml.')
        return None
    if s.get('upcoming'):
        rep.note('Worksheet', f'The {ga}th General Assembly has no bills yet, so there is nothing to code. Make a worksheet once the scraper has run.')
        return None
    rows = [{'bill': b['bill'], 'introduced': b['intro'], 'short_description': b['short'], 'synopsis': b['synopsis'], 'sponsor': b['sponsors_raw'].split(',')[0],
             'subtopic': '', 'coder': '', 'notes': ''} for b in sorted(s['bills'].values(), key=lambda b: (b['intro'] or '', b['bill'])) if b['sub'] is None]
    path = DATA / 'inputs' / 'worksheets' / f'uncoded_{ga}_{dt.date.today():%Y-%m-%d}.xlsx'
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_excel(path, index=False)
    rep.note('Worksheet', f'Wrote {len(rows):,} uncoded bills to {show(path)}. Fill in `subtopic`, then save it into {Path(next(x for x in CFG["bills"]["sessions"] if int(x["ga"]) == ga)["codes"])}/.')
    return path


def write_report(cfg, rep, manifest, path):
    esc = html.escape
    lv = {'error': ('Errors', 'Fix these before publishing.'), 'warning': ('Warnings', 'Worth a look; publishing is still allowed.'), 'note': ('Notes', '')}
    parts = []
    for level in ('error', 'warning', 'note'):
        items = [i for i in rep.items if i[0] == level]
        items.sort(key=lambda i: not i[2].startswith('Since the last published'))
        if not items:
            continue
        parts.append(f'<h2 class="{level}">{lv[level][0]} <span>{len(items)}</span></h2><p class="sub">{lv[level][1]}</p>')
        for _, ds, msg, ex in items:
            exs = ''.join(f'<li>{esc(str(e))}</li>' for e in ex)
            parts.append(f'<div class="item {level}"><b>{esc(ds)}</b> {esc(msg)}{f"<ul>{exs}</ul>" if exs else ""}</div>')
    stats = ''.join(f'<tr><td>{esc(k)}</td><td>{v.get("records", 0):,}</td><td>{v.get("coded", "") if v.get("coded") is None else format(v["coded"], ",")}</td><td>{"" if v.get("uncoded") is None else format(v["uncoded"], ",")}</td></tr>' for k, v in rep.stats.items())
    status = ('blocked', 'Not ready to publish', f'{len(rep.errors)} error{"s" if len(rep.errors) != 1 else ""} to fix.') if rep.errors else ('ok', 'Ready to publish', 'All checks passed.')
    path.write_text(f'''<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Build report</title>
<style>body{{font:15px/1.5 system-ui,sans-serif;max-width:900px;margin:0 auto;padding:24px 16px;color:#1b2330;background:#fff}}
.status{{padding:16px 18px;border-radius:8px;margin-bottom:20px}} .status.ok{{background:#e2f5ec}} .status.blocked{{background:#fde8e6}}
.status b{{font-size:20px;display:block}} h2{{font-size:17px;margin:24px 0 2px}} h2 span{{font-weight:400;color:#7b8494}}
.sub{{margin:0 0 8px;color:#4b5566;font-size:13.5px}} .item{{border-left:4px solid #cfd7e2;padding:6px 12px;margin:6px 0;background:#f7f9fb}}
.item.error{{border-color:#d03b3b}} .item.warning{{border-color:#eda100}} ul{{margin:4px 0 0;padding-left:18px;font:12.5px ui-monospace,Menlo,monospace;color:#4b5566}}
table{{border-collapse:collapse;width:100%;font-size:14px}} td,th{{padding:6px 8px;border-bottom:1px solid #e4e9f0;text-align:right}} td:first-child,th:first-child{{text-align:left}}</style>
<div class="status {status[0]}"><b>{status[1]}</b>{status[2]} Built {esc(manifest["updated"] if manifest else dt.datetime.now().strftime("%Y-%m-%d %H:%M"))}.</div>
<h2>Records</h2><table><tr><th>Dataset</th><th>Records</th><th>Coded</th><th>Not yet coded</th></tr>{stats}</table>
{"".join(parts)}''', encoding='utf-8')


CFG = None


def main(argv=None):
    global CFG
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--config', default=str(ROOT / 'config.toml'))
    ap.add_argument('--worksheet', type=int, help='also write a coding worksheet of uncoded bills for this session (e.g. 104)')
    a = ap.parse_args(argv)
    try:
        CFG = cfg = tomllib.loads(Path(a.config).read_text(encoding='utf-8'))
    except Exception as e:  # noqa: BLE001
        print(f'Could not read {a.config}: {e}', file=sys.stderr)
        return 2
    rep = Report()
    print('Reading codebook…', flush=True)
    codebook, valid = load_codebook(cfg, rep)
    print('Reading bills…', flush=True)
    sessions, people, links = build_bills(cfg, valid, rep)
    print('Reading State of the State speeches…', flush=True)
    sots = build_sots(cfg, valid, rep)
    print('Reading think tank reports…', flush=True)
    tt = build_tt(cfg, valid, rep)
    governors = load_governors(cfg, sots, rep)
    govphotos, gov_photos = build_governor_photos(sots, rep)
    home, home_media = build_home(cfg, rep)
    legislators, leg_photos = build_legislators(cfg, rep)
    profiles, logo_copies = build_profiles(cfg, tt, rep)
    if a.worksheet:
        write_worksheet(a.worksheet, sessions, rep)
    state, snapshot = compare_with_last(cfg, sessions, sots, tt, rep)
    print('Writing the site…', flush=True)
    out, manifest = write_site(cfg, codebook, sessions, people, links, sots, tt, rep, profiles, list(logo_copies) + home_media + leg_photos + gov_photos, governors, home, legislators, govphotos)
    report = ROOT / cfg['build']['output'] / 'report.html'
    write_coding_queue(cfg, codebook, sessions, ROOT / cfg['build']['output'] / 'coding_queue.json', getattr(rep, 'report_queue', []), getattr(rep, 'speech_queue', []))
    # what still needs coders' attention, for the control panel: uncoded bills, new reports without a code, and each
    # session's laws (the panel compares them with the law-code reviews)
    todo = {'uncoded': {s['ga']: sum(1 for b in s['bills'].values() if b['sub'] is None) for s in sessions if not s.get('upcoming')},
            'reports_waiting': getattr(rep, 'reports_waiting', 0),
            'sheet': {s['ga']: s['sheet_waiting'] for s in sessions if s.get('sheet_waiting') is not None},
            'laws': {s['ga']: sorted(b['bill'] for b in s['bills'].values() if (b.get('stage') or 0) >= 5) for s in sessions if not s.get('upcoming')}}
    (ROOT / cfg['build']['output'] / 'status.json').write_text(json.dumps({'ok': not rep.errors, 'errors': len(rep.errors), 'warnings': sum(1 for i in rep.items if i[0] == 'warning'),
                                                                            'built': manifest['updated'], 'todo': todo,
                                                                            'items': [[lv, ds, msg] for lv, ds, msg, _ in rep.items if lv != 'note']}))
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps(snapshot))
    write_report(cfg, rep, manifest, report)
    for level, ds, msg, _ in rep.items:
        print(f'  [{level}] {ds}: {msg}')
    print(f'\n{"READY TO PUBLISH" if not rep.errors else "NOT READY: fix the errors above"}. Report: {report}')
    return 1 if rep.errors else 0


if __name__ == '__main__':
    sys.exit(main())

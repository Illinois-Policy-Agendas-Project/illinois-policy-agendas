"""Witness slips for the website: who supported or opposed each bill, by organization (used by build.py).

Reads, per session, from Website/inputs/witness_slips/<ga>/:
    slips.csv       one row per slip (made by fetch_slips.py; columns ga, bill, version_id, version, name, firm,
                    representing, position, committee, hearing)
    exports/*.txt   ILGA's own exports, saved by hand from a bill's Witness Slips page or sent by ILGA:
                    Legislation|Name|Firm|Representation|Position|Committee|ScheduledDateTime. For a bill that is in both,
                    the exports are used.
    state.json      which bills were checked, so a bill with no slips can say so

Slips name private people. Nothing personal leaves this module: a person who filed for themselves is only counted, and a
name is published only when it reads as an organization or when at least two people filed on its behalf.
"""
import csv, json, re
from collections import Counter, defaultdict

SELF = re.compile(r'\W*(my ?self|self|same|me|n\W*a|not applicable|none|no|individual(ly)?|private citizen|(concerned )?(citizen|resident|voter|tax ?payer|parent|teacher|constituent)|'
                  r'retired|unemployed|homemaker|student|yes|personal|on behalf of (my)?self|self[ -]employed)?\W*', re.I)
ORG = re.compile(r"\b(assoc(iation|iates|\.)?|assn|coalition|council|union|local|foundation|institute|center|centre|cent(er|re)s|society|league|chamber|board|department|dept|district|school|schools|"
                 r"university|college|hospital|health|city|village|town|township|county|state|illinois|chicago|america|american|national|federation|alliance|network|committee|commission|"
                 r"authority|agency|office|club|church|inc|llc|llp|ltd|corp|corporation|company|co|group|partners|partnership|project|fund|organization|services?|action|bank|insurance|"
                 r"energy|power|farm|bureau|workers|teachers|nurses|police|fire|firefighters|afscme|afl|cio|seiu|aclu|for|of|the|and|against|consulting|strategies|law|legal|advoca\w+)\b|&", re.I)
POS = {'proponent': 0, 'opponent': 1}   # anything else took no position on the merits
norm = lambda s: re.sub(r'[^a-z0-9]+', ' ', re.sub(r"['’.]", '', s.lower().replace('&', ' and '))).strip()
clean = lambda s: re.sub(r'\s+', ' ', s or '').strip(' ,;-')


def org_of(r):
    """Who a slip speaks for: the organization represented, or the filer's own when that was left blank; '' for a private person."""
    rep, firm = clean(r['representing']), clean(r['firm'])
    name = rep or firm
    return '' if SELF.fullmatch(name) or norm(name) == norm(r['name']) or set(norm(name).split()) == set(norm(r['name']).split()) else name


def org_key(s):
    k = re.sub(r'^the ', '', norm(s))
    return re.sub(r' (inc|llc|ltd|nfp|corp|corporation|incorporated)$', '', k)


def read_export(text):
    """Rows from one of ILGA's text exports. A stray | inside a name keeps the last four fields in place."""
    out = []
    for line in text.splitlines():
        p = [x.strip() for x in line.split('|')]
        m = re.match(r'(HB|SB)\s*0*(\d+)\b\s*[-–:,]?\s*(.*)$', p[0], re.I)
        if len(p) < 5 or not m:
            continue   # the heading, a blank line, or a resolution
        if len(p) > 7:
            p = p[:1] + ['|'.join(p[1:len(p) - 5])] + p[len(p) - 5:]
        p += [''] * (7 - len(p))
        out.append(dict(zip(('name', 'firm', 'representing', 'position', 'committee', 'hearing'), p[1:]),
                        bill=f'{m[1].upper()} {int(m[2])}', version=m[3].strip() or f'{m[1].upper()}{int(m[2])}'))
    return out


def load(folder, bills, warn):
    """({bill: [slip]}, {bills checked and found to have none}); bills is the set of bill numbers the site has."""
    rows, exports, none = defaultdict(list), defaultdict(list), set()
    f = folder / 'slips.csv'
    if f.exists():
        with f.open(encoding='utf-8-sig', newline='') as fh:
            for r in csv.DictReader(fh):
                rows[r['bill']].append(r)
    for p in sorted((folder / 'exports').glob('*.txt')):
        got = read_export(p.read_bytes().decode('utf-8-sig', 'replace'))
        if not got:
            warn(f'{p.name} in witness_slips/{folder.name}/exports has no witness slips that could be read. '
                 'It should be the text export from a bill\'s Witness Slips page.')
        for r in got:
            exports[r['bill']].append(r)
    rows.update(exports)
    if (folder / 'state.json').exists():
        for b, e in json.loads((folder / 'state.json').read_text(encoding='utf-8')).get('bills', {}).items():
            if e.get('slips') == 0 and not e.get('note') and b not in rows:
                none.add(b)
    return {b: r for b, r in rows.items() if b in bills}, none & set(bills)


def summarize(rows_by_bill, none=()):
    """{bill: {n: [support, oppose, no position], ind: [support, oppose] filed by people for themselves,
               s: [[organization, slips]], o: the same for opponents, v: [[version, support, oppose, no position]]}}"""
    filers, spellings, uniq = defaultdict(set), defaultdict(Counter), {}
    for b, rows in rows_by_bill.items():
        seen, uniq[b] = set(), []
        for r in rows:
            k = tuple(norm(r[c] or '') for c in ('version', 'name', 'firm', 'representing', 'position', 'committee', 'hearing'))
            if k in seen:   # the same slip twice
                continue
            seen.add(k)
            o = org_of(r)
            uniq[b].append((r, org_key(o) if o else ''))
            if o:
                filers[org_key(o)].add(norm(r['name']))
                spellings[org_key(o)][o] += 1
    label = {k: max(c, key=lambda s: (c[s], not s.isupper(), s)) for k, c in spellings.items()}
    acronym = lambda s: re.fullmatch(r'[A-Z][A-Z0-9-]{2,7}', s)
    public = {k for k, s in label.items() if ORG.search(s) or acronym(s) or len(filers[k]) > 1}
    out = {b: {'n': [0, 0, 0]} for b in none}
    for b, rows in uniq.items():
        n, ind, by, vers = [0, 0, 0], [0, 0], (Counter(), Counter()), {}
        for r, k in rows:
            i = POS.get((r['position'] or '').strip().lower(), 2)
            n[i] += 1
            vers.setdefault(clean(r['version']), [0, 0, 0])[i] += 1
            if i < 2:
                if k in public:
                    by[i][k] += 1
                else:
                    ind[i] += 1
        ranked = lambda c: [[label[k], v] for k, v in sorted(c.items(), key=lambda kv: (-kv[1], label[kv[0]].lower()))]
        out[b] = {'n': n, 'ind': ind, 's': ranked(by[0]), 'o': ranked(by[1])}
        if len(vers) > 1:
            out[b]['v'] = [[k, *v] for k, v in vers.items()]
    return out

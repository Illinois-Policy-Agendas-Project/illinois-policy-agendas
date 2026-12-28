"""Earlier versions of each bill: bills of past General Assemblies whose ILGA summary says nearly the same thing.

    python pipeline/earlier.py prepare <all bills.csv>     make inputs/past_bills/past_bills.csv.gz (rarely needed)

build.py uses find() for the "Earlier versions" section of the bill pages. Past sessions come from
Website/inputs/past_bills/past_bills.csv.gz, made once by `prepare` from the project's file of every bill since the 93rd
General Assembly (IAP/Bills/Live data/all_ilga_bills_march2026.csv); sessions on the site are compared with it and with each other.

How two bills are compared: each summary as introduced becomes a list of its words and word pairs, with dates, years and
stock phrases ("Provides that", "Effective immediately") left out, weighted so that rare words count more (TF-IDF); the
score is their cosine similarity, from 0 to 1. The cutoffs were set by reading samples of 104th General Assembly bills:
    0.85 and up      nearly the same summary (if at least 75% of the wording is shared too; see shared())
    0.65 to 0.85     similar: usually the same proposal, reworded or reworked
    0.55 to 0.65     similar only if both bills touch the same section of law; without that, mostly other bills on the topic
The percentage on the page is a separate, plainer measure (shared()): how much of the two summaries' wording is the same.
Left out on both sides: placeholder ("shell") bills that make a technical change or hold only a short title, and
appropriations and "revisory" clean-ups, which come back every year.
"""
import csv, gzip, re, sys
from collections import Counter, defaultdict
from difflib import SequenceMatcher

NEAR, ALIKE, SAME_LAW = .85, .65, .55
NEAR_PCT = 75   # and at least this much shared wording, so the label never contradicts the percentage
COLS = ['ga', 'bill', 'short', 'sponsor', 'stage', 'pa', 'refs', 'text']
STOP = set('''the a an of to in and or for that by on with any be is are as at from this such not its it if which who other than under
shall may must provides provide provided provision provisions amends amend act illinois code section sections concerning makes make changes
change effective immediately includes including certain requires require also person persons state new'''.split())
MONTH = 'january|february|march|april|may|june|july|august|september|october|november|december'
WHEN = re.compile(rf'\b(?:{MONTH}) \d{{1,2}}, \d{{4}}|\b(?:fy)?\s?(?:19|20)\d\d\b|\bfy\s?\d\d\b')
SHELL = re.compile(r'technical change|short title (provision|only)|only a short title', re.I)
REVISORY = re.compile(r'\bRevisory\b', re.I)   # yearly clean-ups that merge versions of a section
MONEY = re.compile(r'^\s*(appropriates|(makes|provides for)\b.{0,60}\bappropriations?|supplements? .{0,40}appropriation)', re.I)
introduced = lambda text: re.split(r'\.;\s', text or '')[0]   # the site's synopses add each amendment after "; "


def words(text):
    c = []
    for w in re.findall(r"[a-z]+(?:'[a-z]+)?|\d[\d,.]*\d|\d", WHEN.sub(' ', introduced(text).lower())):
        w = re.sub(r"'s$|s$", '', w) if len(w) > 4 else w
        if w not in STOP:
            c.append(w)
    return c + [f'{a} {b}' for a, b in zip(c, c[1:])]


def wording(text):
    """A summary's words in order, without its dates, years and effective date, which change with every reintroduction."""
    t = re.sub(r'\beffective (immediately|upon becoming law|on becoming law|(?:%s) \d{1,2}, \d{4})\.?' % MONTH, ' ', introduced(text).lower())
    return re.findall(r"[a-z]+(?:'[a-z]+)?|\d[\d,.]*\d|\d", WHEN.sub(' ', t))


def shared(a, b):
    """Percent of the wording two word lists share: twice the words in matching runs, over the words in both. Rounded down,
    so that 100 means the same words in the same order."""
    m = sum(x.size for x in SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks())
    return 200 * m // ((len(a) + len(b)) or 1)


def usable(text, short=''):
    t = introduced(text)
    return not (short.startswith('$') or MONEY.match(t) or REVISORY.search(short + ' ' + t[:300]) or (SHELL.search(t) and len(t) < 450))


def chief(sponsors):
    """The first sponsor, as "Rep. Jane Doe"; the lists join chief co-sponsors with "-", which also joins surnames."""
    m = re.match(r'\(?\s*((?:Rep|Sen)\.\s\S+\s.*?)(?:-[A-Z][\w.\'’]*\s(?!and\b)|,(?!\s*(?:Jr|Sr|I{2,3}|IV)\b)|\sand\s|;|$)', sponsors or '')
    return m.group(1).strip() if m else ''


def refs_of(s):
    """Sections of law a bill touches: "305 ILCS 5/4-22; 305 ILCS 5/9-1 new" -> {"305 ILCS 5/4-22", "305 ILCS 5/9-1"}"""
    return {re.sub(r'\s+(new|rep\.?)$', '', x.strip()) for x in (s or '').split(';') if x.strip()}


def load_past(path):
    csv.field_size_limit(10 ** 9)
    with gzip.open(path, 'rt', encoding='utf-8', newline='') as f:
        return list(csv.DictReader(f))


def find(current, past, each=4):
    """{(ga, bill): [[ga, bill, near (1 or 0), short, sponsor, stage, pa, percent], ...] newest first} for the bills in `current`,
    compared with `past` and with older sessions in `current`. Both are lists of dicts with COLS; stage is 1 introduced,
    2 out of committee, 3 passed one chamber, 4 passed both, 5 law.
    At most `each` bills per past session, the closest ones, so that the first session an idea appeared in is never cut off."""
    import numpy as np
    from scipy.sparse import csr_matrix
    mine = {int(b['ga']) for b in current}
    docs = [b for b in current + [p for p in past if int(p['ga']) not in mine] if b['text'] and usable(b['text'], b['short'])]
    toks = [Counter(words(b['text'])) for b in docs]
    keep = [i for i, t in enumerate(toks) if sum(t.values()) >= 12]   # too little to compare
    docs, toks = [docs[i] for i in keep], [toks[i] for i in keep]
    n, df = len(docs), Counter()
    for t in toks:
        df.update(t.keys())
    vocab = {w: i for i, w in enumerate(w for w, c in df.items() if 2 <= c <= .2 * n)}
    ptr, idx, val = [0], [], []
    for t in toks:
        row = [(vocab[w], (1 + np.log(c)) * np.log(n / df[w])) for w, c in t.items() if w in vocab]
        size = sum(v * v for _, v in row) ** .5 or 1
        idx += [i for i, _ in row]
        val += [v / size for _, v in row]
        ptr.append(len(idx))
    X = csr_matrix((np.array(val, dtype=np.float32), idx, ptr), shape=(n, len(vocab)))
    ga, refs = np.array([int(b['ga']) for b in docs]), [refs_of(b['refs']) for b in docs]
    out = {}
    for g in sorted(mine):
        A, B = np.where(ga == g)[0], np.where(ga < g)[0]
        if not len(A) or not len(B):
            continue
        BT = X[B].T.tocsr()
        for k in range(0, len(A), 500):
            P = (X[A[k:k + 500]] @ BT).tocsr()
            for j in range(P.shape[0]):
                a, lo, hi = A[k + j], P.indptr[j], P.indptr[j + 1]
                hits = [(float(s), B[i]) for i, s in zip(P.indices[lo:hi], P.data[lo:hi])
                        if s >= ALIKE or (s >= SAME_LAW and refs[a] & refs[B[i]])]
                by = defaultdict(list)
                for h in sorted(hits, key=lambda h: -h[0]):
                    if len(by[ga[h[1]]]) < each:
                        by[ga[h[1]]].append(h)
                hits = [h for g0 in sorted(by, reverse=True) for h in by[g0]]
                if hits:
                    mywords = wording(docs[a]['text'])
                    pct = {i: shared(mywords, wording(docs[i]['text'])) for _, i in hits}
                    rows = [[int(ga[i]), docs[i]['bill'], int(s >= NEAR and pct[i] >= NEAR_PCT), docs[i]['short'], docs[i]['sponsor'],
                             int(docs[i]['stage']), docs[i]['pa'], pct[i]] for s, i in hits]
                    out[(g, docs[a]['bill'])] = sorted(rows, key=lambda r: (-r[0], -r[7], -r[2]))
    return out


def carry(hits, coded, least):
    """The code a new bill takes from an earlier version: that of the version sharing the most wording, if at least
    `least` percent; between equals, the newest session's. hits: rows of find(); coded: {(ga, bill): code}.
    Returns {'code', 'from', 'pct', 'others': [versions over the cutoff with another code]}, or None, also when equally
    close versions of one session have different codes."""
    c = sorted(((h[7], h[0], h[1], coded[(h[0], h[1])]) for h in hits if h[7] >= least and coded.get((h[0], h[1])) is not None), reverse=True)
    if not c or len({x[3] for x in c if x[:2] == c[0][:2]}) > 1:
        return None
    pct, ga, bill, code = c[0]
    return {'code': code, 'from': f'{ga}th {bill}', 'pct': pct, 'others': [[f'{x[1]}th {x[2]}', x[0], x[3]] for x in c if x[3] != code][:3]}


def later(found, sessions):
    """The same links the other way round, for bills of `sessions`: rows as in find(), with the title,
    sponsor and outcome left blank since the site has those bills; oldest first."""
    out = defaultdict(list)
    for (g, bill), hits in found.items():
        for h in hits:
            if h[0] in sessions:
                out[(h[0], h[1])].append([g, bill, h[2], '', '', 0, '', h[7]])
    return {k: sorted(v, key=lambda x: (x[0], -x[7], -x[2]))[:12] for k, v in out.items()}


def prepare(src, dest):
    """One row per House and Senate bill. Placeholder bills are left out; the newest session keeps only its sections of law,
    since the site has its bills."""
    csv.field_size_limit(10 ** 9)
    rows, seen = [], set()
    with open(src, encoding='utf-8', errors='replace', newline='') as f:
        for r in csv.DictReader(f):
            k = (r['session'], r['bill_id'])
            if not re.fullmatch(r'\d{2,3}', r['session'] or '') or not re.fullmatch(r'(HB|SB) \d+', r['bill_id'] or '') or k in seen:
                continue   # a few rows are torn pieces of a long action list
            seen.add(k)
            a = r['all_actions'] or ''
            law = r['enacted'] == 'TRUE' or 'Became Law' in (r['last_action'] or '')
            stage = 5 if law else 4 if 'Passed Both Houses' in a else 3 if re.search(r'Third Reading[^|]*Passed', a) else 2 if r['passed_committee'] == 'TRUE' else 1
            rows.append([r['session'], r['bill_id'], r['shortdesc'].strip(), chief(r['sponsors']), stage, (r['public_act_number'] or '').strip(),
                         r['statutory_reference'].strip('; '), re.sub(r'\s+', ' ', introduced(r['text'])).strip()])
    newest = max(int(r[0]) for r in rows)
    rows = [r if int(r[0]) < newest else r[:2] + ['', '', '', '', r[6], ''] for r in rows]
    rows = [r for r in rows if r[6] and not r[7] or r[7] and usable(r[7], r[2])]
    dest.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(dest, 'wt', encoding='utf-8', newline='') as f:
        w = csv.writer(f)
        w.writerow(COLS)
        w.writerows(rows)
    print(f'{len(rows):,} bills, {rows[0][0]}th to {newest}th General Assembly, saved to {dest} ({dest.stat().st_size / 1e6:.1f} MB)')


if __name__ == '__main__':
    import os
    from pathlib import Path
    if len(sys.argv) != 3 or sys.argv[1] != 'prepare':
        sys.exit(__doc__)
    root = Path(os.environ.get('IL_AGENDAS_DATA') or Path(__file__).resolve().parent.parent).expanduser()
    prepare(sys.argv[2], root / 'inputs' / 'past_bills' / 'past_bills.csv.gz')

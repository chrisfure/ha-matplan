"""Leser skriv med en lokal AI (Ollama). Koden finner datoene og sjekker svarene; AI-en finner sakene.

En liten modell glemmer og blander mer enn en stor. Derfor får den lite tekst om gangen, datoene er ferdig regnet
ut, og alt den svarer sjekkes mot teksten. Dager med noe viktig som ikke ble til et punkt, blir «Sjekk selv»."""
import json, re, subprocess, tempfile, urllib.request
from datetime import date, timedelta

DAGER = ["mandag", "tirsdag", "onsdag", "torsdag", "fredag", "lørdag", "søndag"]
MND = ["januar", "februar", "mars", "april", "mai", "juni", "juli", "august", "september",
       "oktober", "november", "desember"]
VIKTIG = re.compile(r"\b(ta|ha|trenger|husk)\s+(\w+\s+){0,2}med\b|matpakke|drikkeflaske|vannflaske|sitteunderlag|"
                    r"\bsekk|tursekk|påmeld|meld fra|gi beskjed|svarfrist|\bfrist|stengt|planleggingsdag|kle seg|"
                    r"kostyme|utkledd|\bhusk\b|inviter|foreldremøte|foreldresamtale|dugnad|oppmøte|på plass|påkledd|senest", re.I)
# En dag eller linje med ett av disse ordene må enten bli et punkt eller flagges
SIGNAL = re.compile(VIKTIG.pattern + r"|(?<!/)\btur(dag)?\b|utflukt|vandring|lucia|nissefest|karneval|\bfest\b|foreldre|"
                    r"hele familien|fotograf|se eget skriv", re.I)
TID = re.compile(r"(?<!\d)(?<!\d[.:])([01]?\d|2[0-3])[.:]([0-5]\d)(?![.:]?\d)")
PLASS = re.compile(r"(?:på plass|oppmøte|ferdig\s*p[yå]\w+|må (?:alle )?(?:være|komme))[^\n]{0,45}?"
                   r"([01]?\d)[.:]([0-5]\d)", re.I)
ANSATTE = re.compile(r"plantid|avdelingsmøte|møtedag|pedagog|ped\.?\s?leder|personalmøte|fyller \d", re.I)
SKIP_PDF = re.compile(r"tilbakeblikk|sanger", re.I)

SCHEMA = {"type": "object", "required": ["punkter"], "properties": {"punkter": {"type": "array", "items": {
    "type": "object", "required": ["dato", "type", "tittel", "ha_med", "start", "kilde"], "properties": {
        "dato": {"type": "string"},
        "type": {"type": "string", "enum": ["ha_med", "spesiell_dag", "stengt", "foreldre", "frist", "info"]},
        "tittel": {"type": "string"}, "ha_med": {"type": "array", "items": {"type": "string"}},
        "til_dato": {"type": ["string", "null"]}, "start": {"type": ["string", "null"]}, "kilde": {"type": "string"}}}}}}


def flat(s):
    return re.sub(r"[^a-zæøå0-9]+", " ", (s or "").lower()).strip()


def mkdate(d, m, near, y=None):
    """Dato uten år: den som ligger nærmest dagen skrivet kom."""
    out = []
    for yy in ([y] if y else [near.year - 1, near.year, near.year + 1]):
        try:
            out.append(date(yy, m, d))
        except ValueError:
            pass
    return min(out, key=lambda x: abs((x - near).days)) if out else None


DATO = re.compile(r"\b(\d{1,2})\.\s?(?:(\d{1,2})(?:\.(\d{4}|\d{2}))?(?![\d:])|(" + "|".join(MND) + r")(?:\s+(\d{4}))?)"
                  r"|\b(\d{1,2})\s+(" + "|".join(MND) + r")(?:\s+(\d{4}))?", re.I)


def mark_dates(text, received):
    """Skriver [ÅÅÅÅ-MM-DD] bak datoene, så AI-en slipper å regne. Returnerer (tekst, datoer)."""
    found = set()

    def sub(m):
        before = text[max(0, m.start() - 5):m.start()].lower()
        if re.search(r"kl\.?\s*$", before):
            return m.group(0)
        if m.group(6):
            d, mo, y = int(m.group(6)), MND.index(m.group(7).lower()) + 1, m.group(8)
        elif m.group(4):
            d, mo, y = int(m.group(1)), MND.index(m.group(4).lower()) + 1, m.group(5)
        else:
            d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3)
        y = (int(y) + (2000 if len(y) == 2 else 0)) if y else None
        if not (1 <= mo <= 12):
            return m.group(0)
        dt = mkdate(d, mo, received, y)
        if not dt or abs((dt - received).days) > 200:
            return m.group(0)
        found.add(dt)
        return f"{m.group(0)} [{dt.isoformat()}]"
    out = DATO.sub(sub, text)

    def rel(m):
        dt = received + timedelta(days=1 if "morgen" in m.group(0).lower() else 0)
        found.add(dt)
        return f"{m.group(0)} [{dt.isoformat()}]"
    out = re.sub(r"\bi (?:morgen|dag)\b(?!\s*[\[(]|\w)", rel, out, flags=re.I)
    return out, found


def mark_weekdays(text, received, found):
    """«Fredag må alle …» uten dato → neste fredag. Bare i selve e-posten."""
    def sub(m):
        dt = received + timedelta(days=(DAGER.index(m.group(1).lower()) - received.weekday()) % 7)
        found.add(dt)
        return f"{m.group(0)} [{dt.isoformat()}]"
    return re.sub(r"\b(" + "|".join(DAGER) + r")\b(?!,?\s*(?:den\s*)?\d|\s*\[)", sub, text, flags=re.I)


def row_table(text):
    """Plan med én dag per rad (f.eks. adventsplan) → bare dagene med noe spesielt. None hvis det ikke er en slik."""
    rows = [l for l in text.splitlines() if l.strip()]
    start = re.compile(r"^\s*(" + "|".join(DAGER) + r")\b.*?\[(\d{4}-\d\d-\d\d)\]", re.I)
    if sum(1 for l in rows if start.match(l)) < 6:
        return None
    cells = [[c.strip() for c in re.split(r"\s{2,}", l.strip()) if c.strip()] for l in rows]
    n = {}
    for c in (x for l in cells for x in l):
        n[flat(c)] = n.get(flat(c), 0) + 1
    blocks, rest, cur = [], [], None
    for l, cs in zip(rows, cells):
        m = start.match(l)
        keep = [c for c in cs if n[flat(c)] < 5]
        if m:
            cur = [m.group(2), []]
            blocks.append(cur)
            keep = [re.sub(r"^\w+ [\d. ]+\[[\d-]+\]\s*", "", c) for c in keep]
        elif re.match(r"\s*(uke \d+\s*$|vi (holder|ønsker))", l, re.I):
            cur = None
        (cur[1] if cur else rest).append(" ".join(c for c in keep if c))
    out = [f"{DAGER[date.fromisoformat(d).weekday()].upper()} [{d}]:\n" + "\n".join(x for x in ls if x)
           for d, ls in blocks if SIGNAL.search(" ".join(ls))]
    if SIGNAL.search(" ".join(rest)):
        out.append("\n".join(x for x in rest if x))
    return "\n\n".join(out)


def week_table(path, received):
    """Ukeplan med dagene i kolonner → én tekstblokk per dag. None hvis det ikke er en slik tabell."""
    x = subprocess.run(["pdftotext", "-bbox", path, "-"], capture_output=True, timeout=60).stdout.decode("utf-8", "replace")
    out = []
    for page in re.split(r"<page ", x)[1:]:
        words = [(float(a), float(b), float(c), float(d), re.sub(r"&amp;", "&", w)) for a, b, c, d, w in re.findall(
            r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>', page)]
        heads = []
        for i, w in enumerate(words):
            if flat(w[4]) in DAGER[:5] and i + 1 < len(words):
                m = re.match(r"(\d{1,2})\.(\d{1,2})", words[i + 1][4])
                if m and abs(words[i + 1][1] - w[1]) < 4:
                    dt = mkdate(int(m.group(1)), int(m.group(2)), received)
                    if dt and dt.weekday() == DAGER.index(flat(w[4])):
                        heads.append((w[1], w[0], words[i + 1][2], dt))
        rows = [[h for h in heads if abs(h[0] - y) < 4] for y in sorted({h[0] for h in heads})]
        row = next((sorted(r, key=lambda h: h[1]) for r in rows if len(r) >= 4), None)
        if not row:
            continue
        top = row[0][0]
        # tabellen slutter der måltidene begynner
        ends = [w[1] for w in words if w[1] > top + 20 and re.match(r"m[åa]ltider|måltid$|forrige|meny", w[4], re.I)]
        bottom = min(ends) if ends else 1e9
        cent = [(h[1] + h[2]) / 2 for h in row]
        cols = {h[3]: [] for h in row}
        for w in words:
            if top + 5 < w[1] < bottom - 2:
                c = (w[0] + w[2]) / 2
                k = min(range(len(cent)), key=lambda j: abs(cent[j] - c))
                cols[row[k][3]].append(w)
        for dt, ws in cols.items():
            ws.sort(key=lambda w: (round(w[1] / 4), w[0]))
            lines, y = [], None
            for w in ws:
                if y is None or abs(w[1] - y) > 4:
                    lines.append([])
                    y = w[1]
                lines[-1].append(w[4])
            out.append((dt, "\n".join(" ".join(l) for l in lines)))
    return out or None


def prompt(title, text, received):
    return f"""Du leser et skriv fra barnehagen og finner det FORELDRENE må huske.
Skrivet kom {DAGER[received.weekday()]} {received.isoformat()}. Dokument: {title}

Lag ett punkt for hver ting av disse typene:
- ha_med: barnet skal ha med noe (sekk, matpakke, drikkeflaske, klær, kostyme)
- spesiell_dag: tur, fest, nissefest, Lucia, utkledning, fremmøte før et bestemt klokkeslett
- stengt: barnehagen er stengt eller har planleggingsdag
- foreldre: noe foreldrene inviteres til eller skal være med på
- frist: noe må svares på, meldes på eller betales innen en dato
- info: annen beskjed foreldrene må gjøre noe med

IKKE ta med: det som allerede har skjedd, takk og hilsener, mat barnehagen serverer, vanlige aktiviteter
(samling, adventssamling, utelek, yoga, klubb, gruppedag, frokost, verksted) og møter eller plantid for de ansatte.

Regler:
- «dato» skal være en dato i hakeparentes fra teksten, skrevet ÅÅÅÅ-MM-DD.
- «til_dato» bare når noe varer flere dager (f.eks. stengt i jula), ellers null.
- Samme hendelse samme dag er ETT punkt. Legg alt som skal med i «ha_med». Ikke finn på ting.
- «tittel»: kort, maks 45 tegn. Har teksten et klokkeslett barna må være der, ta det med i tittelen.
- Hver dag med tur, vandring, fest, Lucia eller stengt skal ha et punkt.
- Klokkeslett må stå i teksten for akkurat den dagen. Ikke bland med klokkeslett fra en annen dag.
- «start» bare når foreldrene skal møte opp selv, ellers null.
- «kilde»: noen ord skrevet av ordrett fra teksten.
- Finnes ingenting: {{"punkter": []}}

Eksempel på svar:
{{"punkter": [{{"dato": "2026-05-08", "type": "ha_med", "til_dato": null, "tittel": "Turdag – går kl. 09.30", "ha_med": ["matpakke", "drikkeflaske"], "start": null, "kilde": "Vi går på tur kl. 09.30"}}]}}

Teksten:
\"\"\"
{text[:9000]}
\"\"\"

Svar bare med JSON."""


def ask(url, model, text, timeout=3600):
    body = {"model": model, "stream": False, "think": False, "format": SCHEMA, "keep_alive": "5m",
            "options": {"temperature": 0, "num_ctx": 4096 if len(text) < 6000 else 8192, "num_predict": 1500},
            "messages": [{"role": "user", "content": text}]}
    req = urllib.request.Request(url.rstrip("/") + "/api/chat", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = json.loads(r.read())["message"]["content"]
    raw = re.sub(r"(?s)<think>.*?</think>", "", raw)
    return json.loads(raw[raw.find("{"):raw.rfind("}") + 1]).get("punkter") or []


def pieces(subject, body, pdfs, received):
    """[(navn, tekst, datoer)] – hver bit leses for seg, så modellen har lite å holde styr på."""
    out, skipped = [], []
    body = re.sub(r"\[cid:[^\]]*\]", "", body or "").strip()
    body = re.split(r"\n\s*(?:Fra|From|Van):.*\n\s*(?:Sendt|Sent):", body)[0]
    if SIGNAL.search(body) or re.search(r"påmeld|frist", subject, re.I):
        t, d = mark_dates(f"Emne: {subject}\n\n{body}", received)
        out.append(("e-posten", mark_weekdays(t, received, d), d))
    for name, path in pdfs:
        txt = subprocess.run(["pdftotext", "-layout", path, "-"], capture_output=True, timeout=60).stdout.decode("utf-8", "replace")
        if not txt.strip():
            skipped.append(f"{name}: ingen tekst (skannet?)")
            continue
        if SKIP_PDF.search(name) and not VIKTIG.search(txt):
            skipped.append(f"{name}: tilbakeblikk/sanger")
            continue
        table = week_table(path, received)
        if table:
            # bare dager der noe ligner en beskjed, resten er rutine
            days = [(dt, t) for dt, t in table if SIGNAL.search(t)]
            if days:
                out.append((name, "\n\n".join(f"{DAGER[dt.weekday()].upper()} [{dt.isoformat()}]:\n{t}" for dt, t in days),
                            {dt for dt, _ in days}))
            else:
                skipped.append(f"{name}: ingen beskjeder i ukeplanen")
        else:
            t, d = mark_dates(re.sub(r"[ \t]{3,}", "  ", re.sub(r"\n\s*\n+", "\n", txt)), received)
            rows = row_table(t)
            if rows is not None:
                # høyst fem dager om gangen, ellers hopper modellen over noen
                bl = rows.split("\n\n") if rows else []
                for i in range(0, len(bl), 5):
                    out.append((f"{name} del {i // 5 + 1}", "\n\n".join(bl[i:i + 5]), d))
            else:
                out.append((name, t, d))
    return out, skipped


def segments(text):
    """Dagsblokker i planer, ellers avsnitt."""
    return [x for x in (re.split(r"\n\s*\n", text) if re.search(r"\]:\n", text) else text.split("\n")) if x.strip()]


def times(t):
    return {f"{int(h):02d}:{m}" for h, m in TID.findall(re.sub(r"\[[\d-]+\]|\b\d{1,2}\.\d{1,2}\.\d{2,4}\b", " ", t))}


def stem(group):
    """«Bjørneklubben» → «bjørne». Tom for avdelinger og klasser."""
    m = re.match(r"(\w{3,}?)(?:klubb|gruppe)", flat(group))
    return m.group(1) if m else ""


def club(p, subject, text, kids):
    """Hvilken klubb punktet gjelder (stammen av navnet), eller None."""
    own = sorted({stem(g) for k in kids for g in k.get("groups") or []} - {""})
    rx = r"\b(" + "|".join([re.escape(o) + r"(?=klubb|gruppe|barn)" for o in own] + [r"\w{3,}?(?=klubb)"]) + r")(?:klubb|gruppe|barn)\w*"
    m = re.search(rx, flat(f"{p.get('tittel')} {p.get('kilde')}"))
    if m:
        return m.group(1)
    if re.search(r"klubb", subject, re.I) and not re.search(r"uke|plan|avdeling", subject, re.I):
        m = re.search(rx, flat(subject))
        return m.group(1) if m else None
    seg = next((flat(x) for x in segments(text) if f"[{p['dato']}]" in x and "]:\n" in x), "")
    if not seg:
        return None
    # i en ukeplan: klubben som står rett foran, uten at en ny aktivitet er begynt
    keys = [flat(p.get("kilde"))] + [w for w in flat(p.get("tittel")).split() if len(w) >= 6]
    i = next((seg.find(k) for k in keys if k and seg.find(k) > 0), -1)
    before = seg[max(0, i - 70):i] if i > 0 else ""
    ms = list(re.finditer(rx, before))
    if not ms or re.search(r"\b(alle|frokost|lunsj|utelek|samling\w*|ettermiddag\w*|måltid)\b", before[ms[-1].end():]):
        return None
    return ms[-1].group(1)


def check(points, subject, name, text, dates, received, kids):
    """Sjekker AI-svaret mot teksten. Dato, sitat, klokkeslett og ting som skal med må stå der."""
    ok, bad, ft = [], [], flat(text)
    words, segs = set(ft.split()), segments(text)
    for p in points:
        why = None
        try:
            d = date.fromisoformat(str(p.get("dato"))[:10])
        except ValueError:
            d = None
        src = flat(p.get("kilde"))
        hit = [w for w in src.split() if w in words]
        title = str(p.get("tittel") or "").strip()
        p["ha_med"] = [re.sub(r"^(sekke?n? med|og|ev\.?|evt\.?) ", "", str(b).strip(), flags=re.I) for b in p.get("ha_med") or []
                       if any(any(x.startswith(w[:5]) for x in words) for w in flat(b).split() if len(w) >= 4)]
        if not d:
            why = "mangler dato"
        elif d < received or (d == received and re.search("tilbakeblikk", name, re.I)):
            why = "har vært"
        elif d not in dates:
            why = "datoen står ikke i skrivet"
        elif not src or len(hit) < 0.7 * len(src.split()):
            why = "kilden står ikke i skrivet"
        elif not p["ha_med"] and ANSATTE.search(f"{title} {p.get('kilde')}") and not re.search("stengt|planleggingsdag", title, re.I):
            why = "gjelder de ansatte"
        elif not p["ha_med"] and p.get("type") in ("ha_med", "spesiell_dag", "info") and not SIGNAL.search(f"{title} {p.get('kilde')}"):
            why = "vanlig aktivitet"
        if why:
            p["hvorfor"] = why
            bad.append((why, p))
            continue
        p["dato"] = d.isoformat()
        if p.get("type") == "ha_med" and not p["ha_med"]:
            p["type"] = "spesiell_dag"
        # klokkeslett som bare hører til en annen dag, strykes fra tittelen
        mine, others = set(), set()
        for x in segs:
            ds = set(re.findall(r"\[(\d{4}-\d\d-\d\d)\]", x))
            (others if ds and p["dato"] not in ds else mine).update(times(x))
        for t in times(title) - mine:
            h, m = t.split(":")
            title = re.sub(rf"\s*[–-]?\s*(?:oppmøte |går )?(?:kl\.?:?\s*)?0?{int(h)}[.:]{m}", "", title).strip(" –-")
        st = TID.search(re.sub(r"^\d{4}-\d\d-\d\dT", "", str(p.get("start") or "")))
        st = f"{int(st.group(1)):02d}:{st.group(2)}" if st else None
        p["start"] = st if st in mine and p.get("type") == "foreldre" else None
        # frammøtetid for barna, hentet av koden
        only = len({x for x in re.findall(r"\[(\d{4}-\d\d-\d\d)\]", text)}) == 1
        m = next((PLASS.search(x) for x in segs if (only or f"[{p['dato']}]" in x) and PLASS.search(x)), None)
        if m and p["type"] != "frist" and f"{int(m.group(1)):02d}:{m.group(2)}" not in times(title):
            title += f" (på plass kl. {int(m.group(1)):02d}.{m.group(2)})"
        p["tittel"] = title[:75]
        p["til_dato"] = None
        if p["type"] == "stengt":
            for x in re.split(r"(?<=[.!?])\s|\n\s*\n", text):
                ds = sorted(set(re.findall(r"\[(\d{4}-\d\d-\d\d)\]", x)))
                if "stengt" in x.lower() and len(ds) > 1 and ds[0] == p["dato"]:
                    p["til_dato"] = ds[-1]
        c = club(p, subject, text, kids)
        who = [k["name"] for k in kids if c and any(stem(g) == c for g in k.get("groups") or [])]
        if c and not who:
            bad.append(("gjelder en annen klubb", p))
            continue
        p["gjelder"] = who or [k["name"] for k in kids]
        ok.append(p)
    return merge(ok), bad


def merge(ps):
    """Samme dag og samme hendelse i ett skriv blir ett punkt."""
    out = []
    key = lambda p: set(re.findall(r"tur|lucia|fest|vandring|stengt|bak", flat(p["tittel"])))
    for p in sorted(ps, key=lambda p: (p["dato"], p["type"] == "info", not p["ha_med"])):
        same = next((q for q in out if q["dato"] == p["dato"] and
                     set(p["gjelder"]) & set(q["gjelder"]) and (key(p) & key(q) or p["type"] == "info")), None)
        if same:
            same["ha_med"] += [b for b in p["ha_med"] if b not in same["ha_med"]]
        else:
            out.append(p)
    return out


def missed(text, points, bad, received):
    """Dager med noe viktig som ikke ble til et punkt: [(dato, siste dato, tekst)]."""
    have = {str(p.get("dato")) for why, p in bad if why == "gjelder en annen klubb"}
    for p in points:
        have |= {p["dato"], p.get("til_dato") or p["dato"]}
    out = []
    for x in segments(text):
        parts = [x] if "]:\n" in x else re.split(r"(?<=[.!?:])\s+(?=[A-ZÆØÅ])", x)
        for y in parts:
            ds = sorted(d for d in set(re.findall(r"\[(\d{4}-\d\d-\d\d)\]", y)) if d not in have and d >= received.isoformat())
            if not ds or not SIGNAL.search(y):
                continue
            t = re.sub(r"\s+", " ", re.sub(r"\s*\[[\d-]+\]:?", "", y)).strip()
            closed = "stengt" in t.lower() and len(ds) > 1
            out.append((ds[0], ds[-1] if closed else None, t[:160]))
            have |= set(ds)
    # noe AI-en fant, men daterte feil, skal også sees på
    for why, p in bad:
        if why == "datoen står ikke i skrivet" and SIGNAL.search(str(p.get("tittel"))):
            try:
                d = date.fromisoformat(str(p.get("dato"))[:10])
            except ValueError:
                continue
            if d > received and d.isoformat() not in have:
                out.append((d.isoformat(), None, f"{p['tittel']} (usikker dato)"))
                have.add(d.isoformat())
    return out


def short(t):
    """Kort tittel av en linje fra skrivet."""
    if "stengt" in t.lower():
        return "stengt?"
    t = re.sub(r"^(" + "|".join(DAGER) + r")\s+", "", t, flags=re.I)
    return t if len(t) <= 50 else t[:50].rsplit(" ", 1)[0] + " …"


def read(subject, received, body, pdfs, s, url, model):
    """pdfs: [(navn, bytes)]. Returnerer (punkter på samme form som fra Claude, navn på PDF-er uten tekst)."""
    kids, out, blank = s.get("children") or [], [], []
    with tempfile.TemporaryDirectory() as d:
        files = []
        for i, (name, data) in enumerate(pdfs):
            path = f"{d}/{i}.pdf"
            with open(path, "wb") as f:
                f.write(data)
            files.append((name, path))
        bits, skipped = pieces(subject, body, files, received)
    blank = [x.split(": ingen tekst")[0] for x in skipped if ": ingen tekst" in x]
    for name, text, dates in bits:
        points, bad = check(ask(url, model, prompt(name, text, received)), subject, name, text, dates, received, kids)
        for p in points:
            out.append({**p, "slutt": None, "detaljer": "", "kilde": re.sub(r"\s*\[[\d-]+\]:?", "", str(p.get("kilde")))})
        for d0, d1, t in missed(text, points, bad, received):
            out.append({"type": "stengt" if "stengt" in t.lower() else "info", "dato": d0, "til_dato": d1,
                        "start": None, "slutt": None, "tittel": "Sjekk selv: " + short(t), "ha_med": [],
                        "detaljer": "AI-en var usikker på dette.", "gjelder": [k["name"] for k in kids], "kilde": t,
                        "usikker": True})
    return across(out), blank


def across(points):
    """Samme hendelse i e-posten og i vedlegget → ett punkt. «Sjekk selv» faller bort når dagen er dekket."""
    sure = merge([p for p in points if not p.get("usikker")])
    days = {p["dato"] for p in sure} | {p["til_dato"] for p in sure if p.get("til_dato")}
    unsure = {}
    for p in points:
        if p.get("usikker") and p["dato"] not in days:
            unsure.setdefault(p["dato"], p)
    return sure + list(unsure.values())

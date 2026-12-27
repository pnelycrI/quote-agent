#!/usr/bin/env python3
"""Quote-collection engine for local services and catering (Agent Market worker core).

Stages (each one writes JSON so a job can resume, and every step is auditable):
  discover  -> OSM Overpass (several public mirrors, with retry) or Nominatim fallback; then each
               provider's own website is fetched to confirm service + area and find a published
               contact email / form
  draft     -> one disclosed outreach email per provider ("AI assistant, on behalf of a customer");
               numbered questions so replies map to fields; no buyer contact details
  parse     -> provider replies -> fields (price, availability, includes/excludes, site visit,
               minimum spend, deposit, dietary needs). EVERY value keeps the verbatim sentence it came
               from; anything not stated stays "not stated" / "not confirmed"
  report    -> markdown comparison: confirmed vs not confirmed, no-reply/declined listed, inclusion
               differences + over-budget flagged, "N found / M responded"

Nothing here books, accepts, pays or shares buyer contact details: there is no code path for it.
"""
import argparse, datetime as dt, json, re, sys, time, urllib.parse
import requests

UA = "bnlestry-quote-agent/0.2 (+https://github.com/pnelycrI/quote-agent)"
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter",
            "https://maps.mail.ru/osm/tools/overpass/api/interpreter", "https://overpass.private.coffee/api/interpreter"]
SERVICE_TAGS = {
    "hvac": ['nwr["craft"="hvac"]', 'nwr["shop"="hvac"]', 'nwr["craft"="heating_engineer"]'],
    "plumber": ['nwr["craft"="plumber"]'],
    "electrician": ['nwr["craft"="electrician"]'],
    "cleaning": ['nwr["office"="cleaning"]', 'nwr["shop"="cleaning"]', 'nwr["craft"="cleaning"]'],
    "caterer": ['nwr["craft"="caterer"]', 'nwr["shop"="caterer"]', 'nwr["amenity"="catering"]'],
    "private_dining": ['nwr["amenity"="restaurant"]["private_room"]', 'nwr["amenity"="restaurant"]["capacity"]'],
}
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
now = lambda: dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------- discover ----------------
def overpass(query, tries=2):
    last = None
    for _ in range(tries):
        for ep in OVERPASS:
            try:
                r = requests.post(ep, data={"data": query}, headers={"User-Agent": UA}, timeout=60)
                if r.status_code == 200 and r.text.lstrip().startswith("{"):
                    return r.json()["elements"], ep
                last = f"{ep} {r.status_code}"
            except Exception as e:
                last = f"{ep} {e.__class__.__name__}"
            time.sleep(2)
        time.sleep(8)
    raise RuntimeError(f"all Overpass mirrors failed ({last})")


def discover(service, city, limit=40):
    sel = "".join(f"{t}(area.a);" for t in SERVICE_TAGS[service])
    q = f'[out:json][timeout:50];area["name"="{city}"]["boundary"="administrative"]->.a;({sel});out center tags {limit};'
    els, ep = overpass(q)
    out = []
    for e in els:
        t = e.get("tags", {})
        if not t.get("name"):
            continue
        out.append({"name": t["name"], "osm": f"https://www.openstreetmap.org/{e['type']}/{e['id']}",
                    "email": t.get("email") or t.get("contact:email"), "website": t.get("website") or t.get("contact:website"),
                    "phone": t.get("phone") or t.get("contact:phone"),
                    "address": " ".join(filter(None, [t.get("addr:housenumber"), t.get("addr:street"), t.get("addr:city")])),
                    "source": f"OpenStreetMap via {urllib.parse.urlparse(ep).netloc}", "found_at": now()})
    return out


def enrich(p, service_words, area_words):
    """Read the provider's own site: confirm it offers the service / covers the area; find email + form."""
    p.update({"service_confirmed": None, "area_confirmed": None, "contact_form": None, "site_checked_at": now()})
    if not p.get("website"):
        return p
    try:
        r = requests.get(p["website"], headers={"User-Agent": UA}, timeout=20)
        html = r.text
    except Exception as e:
        p["site_error"] = e.__class__.__name__
        return p
    text = re.sub(r"<[^>]+>", " ", html).lower()
    p["service_confirmed"] = any(w.lower() in text for w in service_words)
    p["area_confirmed"] = any(w.lower() in text for w in area_words)
    if not p.get("email"):
        mails = [m for m in EMAIL_RE.findall(html) if not m.lower().endswith((".png", ".jpg", ".webp", ".svg"))]
        p["email"] = mails[0] if mails else None
        p["email_source"] = p["website"] if mails else None
    m = re.search(r'href="([^"]*(contact|devis|quote|kontakt)[^"]*)"', html, re.I)
    if m:
        p["contact_form"] = urllib.parse.urljoin(p["website"], m.group(1))
    return p


# ---------------- draft ----------------
def draft(job, p):
    qs = job["questions"]
    lines = [f"Hello {p['name']},", "",
             "I'm an AI assistant requesting a quote on behalf of a customer. I can't book or accept anything; "
             "the customer decides and will contact you directly if they want to go ahead.", "",
             f"Request: {job['summary']}", ""]
    lines += [f"{i}. {q}" for i, q in enumerate(qs, 1)]
    lines += ["", "A short reply numbered like the questions above is perfect.",
              "If you'd prefer not to receive requests like this, reply STOP and you won't be contacted again.", "",
              "Thank you,", "Quote assistant (AI) for a private customer"]
    return {"to": p.get("email"), "subject": f"Quote request: {job['subject']}", "body": "\n".join(lines)}


# ---------------- parse ----------------
MONEY = r"(?:€|\$|£|EUR|USD|MAD)\s?\d[\d\s.,]*|\d[\d\s.,]*\s?(?:€|\$|£|EUR|USD|MAD|euros?|dollars?|dirhams?)"


def sentences(text):
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip()]


def pick(sents, pats):
    """First sentence matching the highest-priority pattern (patterns are tried in order)."""
    for p in pats:
        for s in sents:
            if re.search(p, s, re.I):
                return s
    return None


def parse_reply(text, job):
    S = sentences(text)
    res = {}
    if re.search(r"\b(stop|unsubscribe|not interested|pas intéress)", text, re.I):
        return {"status": "declined", "evidence": pick(S, [r"stop|unsubscribe|not interested"])}
    if re.search(r"\b(can't|cannot|unable|fully booked|not available|complet|pas disponible)\b", text, re.I) and not re.search(MONEY, text):
        return {"status": "declined", "evidence": pick(S, [r"can't|cannot|unable|booked|not available|complet|disponible"])}
    price_s = pick(S, [MONEY])
    pv = "not stated"
    if price_s:
        m = re.search("(" + MONEY + r")(\s*(?:per person|per head|/\s?person|pp|par personne|/pers))?", price_s, re.I)
        pv = m.group(0).strip()
    res["price"] = {"value": pv, "per_person": bool(re.search(r"per person|per head|/\s?person|\bpp\b|par personne|/pers", pv, re.I)), "evidence": price_s}
    est = pick(S, [r"estimate|approx|around|from |starting|à partir|depends|site visit|visite|on site"])
    res["price_is_estimate"] = {"value": bool(est), "evidence": est}
    av = pick(S, [r"(available|availability|disponib|free on|slot).*(\d|monday|tuesday|wednesday|thursday|friday|saturday|sunday|lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)",
                  r"available|availability|disponib|can do|we can come|free on|slot"])
    res["availability"] = {"value": av is not None, "evidence": av}
    inc = pick(S, [r"includ|comprend|inclus"])
    exc = pick(S, [r"exclud|not includ|non compris|extra|additional|plus tax|hors"])
    res["includes"] = {"evidence": inc}
    res["excludes"] = {"evidence": exc}
    sv = pick(S, [r"site visit|visit first|on-site|visite"])
    res["site_visit"] = {"value": bool(sv), "evidence": sv}
    for k, pats in [("minimum_spend", [r"minimum"]), ("deposit", [r"deposit|acompte|arrhes"]), ("cancellation", [r"cancel|annul"])]:
        s = pick(S, pats)
        res[k] = {"value": (re.search(MONEY, s).group(0).strip() if s and re.search(MONEY, s) else ("stated" if s else "not stated")), "evidence": s}
    diet = {}
    for need in job.get("dietary", []):
        s = pick(S, [re.escape(need.split()[0])])
        if not s:
            diet[need] = {"value": "not confirmed", "evidence": None}
        elif re.search(r"\b(no|not|cannot|can't|unable)\b", s, re.I):
            diet[need] = {"value": "not covered", "evidence": s}
        else:
            diet[need] = {"value": "covered", "evidence": s}
    res["dietary"] = diet
    res["status"] = "quoted" if price_s else "replied_no_price"
    return res


# ---------------- report ----------------
def report(job, providers):
    found = len(providers)
    contacted = [p for p in providers if p.get("contacted_at")]
    replied = [p for p in contacted if p.get("reply")]
    L = [f"# Quote comparison: {job['summary']}", "",
         f"Collection window: {job['window']}. Report generated {now()}.",
         f"Providers found: **{found}**. Contacted: **{len(contacted)}**. Responded: **{len(replied)}**.", "",
         "Every figure below is copied from the provider's own words (shown in quotes). Nothing is estimated by the agent.", ""]
    budget = job.get("budget_max")
    conf = [p for p in replied if p["parsed"].get("status") == "quoted" and p["parsed"]["availability"]["value"]]
    other = [p for p in contacted if p not in conf]
    def row(p):
        x = p["parsed"]
        pr = x["price"]["value"]
        over = ""
        if budget and pr != "not stated":
            n = float(re.sub(r"[^\d.]", "", re.search(r"\d[\d\s.,]*", pr).group(0).replace(" ", "").replace(",", ".")) or 0)
            if x["price"].get("per_person") and job.get("headcount"):
                tot = n * job["headcount"]
                over = f" (computed: {job['headcount']} × {n:g} = {tot:,.0f})" + (" **OVER BUDGET**" if tot > budget else "")
            else:
                over = " **OVER BUDGET**" if n > budget else ""
        est = " (estimate / site visit)" if x["price_is_estimate"]["value"] or x["site_visit"]["value"] else ""
        return f"| {p['name']} | {pr}{est}{over} | \"{x['price']['evidence']}\" | \"{x['availability']['evidence'] or 'not stated'}\" | {x['includes']['evidence'] or '—'} / {x['excludes']['evidence'] or '—'} |"
    L += ["## Quoted and confirmed available", "", "| Provider | Price | Price as stated | Availability as stated | Includes / excludes |", "|---|---|---|---|---|"]
    L += [row(p) for p in conf] or ["| — | | | | |"]
    L += ["", "## Not confirmed, declined or no reply", "", "| Provider | Status | Attempts (UTC) | Evidence |", "|---|---|---|---|"]
    for p in other:
        st = p["parsed"].get("status", "no reply") if p.get("reply") else "no reply"
        L.append(f"| {p['name']} | {st} | {', '.join(p.get('attempts', [p['contacted_at']]))} | {p.get('parsed', {}).get('evidence') or (p['parsed']['availability']['evidence'] if p.get('reply') and 'availability' in p['parsed'] else '—')} |")
    # differences in scope
    incs = [(p["name"], p["parsed"]["includes"]["evidence"], p["parsed"]["excludes"]["evidence"]) for p in conf]
    if len(incs) > 1:
        L += ["", "## Scope differences to watch", ""]
        for n, i, e in incs:
            L.append(f"- **{n}**: includes: {i or 'not stated'}; excludes: {e or 'not stated'}")
    if job.get("dietary"):
        L += ["", "## Dietary coverage", "", "| Vendor | " + " | ".join(job["dietary"]) + " |", "|---|" + "---|" * len(job["dietary"])]
        for p in replied:
            if p["parsed"].get("status") == "declined":
                continue
            d = p["parsed"].get("dietary", {})
            L.append(f"| {p['name']} | " + " | ".join(d.get(k, {}).get("value", "not confirmed") for k in job["dietary"]) + " |")
    L += ["", "The agent did not accept, book or pay anything and did not share your contact details. You decide the next step."]
    return "\n".join(L)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("discover"); d.add_argument("service"); d.add_argument("city"); d.add_argument("--out", required=True)
    d.add_argument("--service-words", default=""); d.add_argument("--area-words", default="")
    r = sub.add_parser("report"); r.add_argument("job"); r.add_argument("providers"); r.add_argument("--out", required=True)
    a = ap.parse_args()
    if a.cmd == "discover":
        ps = discover(a.service, a.city)
        sw = [w for w in a.service_words.split(",") if w] or [a.service]
        aw = [w for w in a.area_words.split(",") if w] or [a.city]
        ps = [enrich(p, sw, aw) for p in ps]
        json.dump(ps, open(a.out, "w"), indent=1, ensure_ascii=False)
        print(f"{len(ps)} providers; with email: {sum(1 for p in ps if p.get('email'))}; service confirmed on own site: {sum(1 for p in ps if p.get('service_confirmed'))}")
    else:
        job = json.load(open(a.job)); ps = json.load(open(a.providers))
        for p in ps:
            if p.get("reply"):
                p["parsed"] = parse_reply(p["reply"], job)
        open(a.out, "w").write(report(job, ps))
        print(open(a.out).read())

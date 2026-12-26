#!/usr/bin/env python3
"""EDINET → segment revenue / profit feed for Japanese tickers (one pipe-delimited text file per code).

Runs in GitHub Actions (needs the EDINET API v2 key in env EDINET_API_KEY).

1. Index:  scans the EDINET daily document lists (newest first, resumable, cached) and keeps every
           annual securities report (有価証券報告書, docTypeCode 120) of listed companies in
           data/edinet_index.csv.  Once the back-fill is complete, any listed code can be added instantly.
2. Parse:  for each code in tickers.txt (+ --tickers), downloads the XBRL of each annual report
           (cached as compact JSON) and extracts, for the current and prior fiscal year:
             - business segments (OperatingSegmentsAxis): revenue (external customers preferred) and segment profit
             - geographic revenue (an axis whose name contains Geographic / Region / Area / Country)
           Only values tagged in the filing are used — nothing is estimated.
3. Output: data/seg/<code>.txt   e.g. data/seg/6758.txt
             #|6758|ソニーグループ株式会社|IFRS|JPY|updated 2026-12-15 · latest FYE 2026-03-31 · 9 FYs
             B|2026|Game & Network Services|4670000000000|...|2026-03-31
             G|2026|Japan|...||2026-03-31
           kind = B (business) / G (geography); fy = calendar year of the fiscal-year end;
           revenue / profit in full currency units (the Excel sheet divides by 1,000,000).
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import re
import sys
import time
import zipfile
from collections import Counter, OrderedDict
from pathlib import Path

try:
    import requests
except ImportError:  # tests run without network
    requests = None
from lxml import etree

API = "https://api.edinet-fsa.go.jp/api/v2"
ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
SEG_DIR = DATA / "seg"
INDEX_CSV = DATA / "edinet_index.csv"
SCANNED = DATA / "edinet_scanned_dates.txt"
PARSED_DIR = DATA / "cache" / "parsed"
INDEX_FIELDS = ["docID", "edinetCode", "secCode", "filerName", "docTypeCode", "periodStart", "periodEnd",
                "submitDateTime", "xbrlFlag"]
KEEP_DOCTYPES = {"120"}          # 有価証券報告書 (corrections 130 are ignored)
XBRLI = "http://www.xbrl.org/2003/instance"
XBRLDI = "http://xbrl.org/2006/xbrldi"
XLINK = "http://www.w3.org/1999/xlink"
LINK = "http://www.xbrl.org/2003/linkbase"
XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"
STD_LABEL = "http://www.xbrl.org/2003/role/label"

log = lambda *a: print(*a, flush=True)


# ----------------------------------------------------------------------------- HTTP
class Edinet:
    def __init__(self, key: str, pause: float = 0.4):
        if not key:
            sys.exit("EDINET_API_KEY is not set (GitHub → Settings → Secrets and variables → Actions).")
        self.key, self.pause = key, pause
        self.s = requests.Session()
        self.s.headers["User-Agent"] = "edinet-segments (GitHub Actions)"

    def _get(self, url, params, tries=4):
        params = dict(params, **{"Subscription-Key": self.key})
        for i in range(tries):
            try:
                r = self.s.get(url, params=params, timeout=90)
                if r.status_code == 200:
                    time.sleep(self.pause)
                    return r
                if r.status_code in (401, 403):
                    sys.exit(f"EDINET rejected the API key (HTTP {r.status_code}). Check the EDINET_API_KEY secret.")
                log(f"  HTTP {r.status_code} for {url} — retry {i + 1}")
            except requests.RequestException as e:
                log(f"  {type(e).__name__} for {url} — retry {i + 1}")
            time.sleep(3 * (i + 1))
        raise RuntimeError(f"giving up on {url}")

    def doclist(self, date: str) -> list[dict]:
        r = self._get(f"{API}/documents.json", {"date": date, "type": 2})
        j = r.json()
        st = str(j.get("metadata", {}).get("status", "200"))
        if st != "200":
            msg = j.get("metadata", {}).get("message", "")
            if st in ("401", "403"):
                sys.exit(f"EDINET rejected the API key: {msg}")
            raise RuntimeError(f"documents.json {date}: status {st} {msg}")
        return j.get("results") or []

    def xbrl_zip(self, doc_id: str) -> bytes:
        r = self._get(f"{API}/documents/{doc_id}", {"type": 1})
        if "json" in r.headers.get("Content-Type", ""):
            raise RuntimeError(f"no XBRL for {doc_id}: {r.text[:200]}")
        return r.content


# ----------------------------------------------------------------------------- index
def load_index() -> dict[str, dict]:
    if not INDEX_CSV.exists():
        return {}
    with INDEX_CSV.open(encoding="utf-8", newline="") as f:
        return {r["docID"]: r for r in csv.DictReader(f)}


def save_index(idx: dict[str, dict]):
    INDEX_CSV.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted(idx.values(), key=lambda r: (r["submitDateTime"], r["docID"]), reverse=True)
    with INDEX_CSV.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=INDEX_FIELDS, lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") or "" for k in INDEX_FIELDS})


def load_scanned() -> set[str]:
    return set(SCANNED.read_text().split()) if SCANNED.exists() else set()


def save_scanned(done: set[str]):
    SCANNED.write_text("\n".join(sorted(done, reverse=True)) + "\n")


def keep_doc(d: dict) -> bool:
    return (str(d.get("docTypeCode")) in KEEP_DOCTYPES and (d.get("secCode") or "").strip() != ""
            and str(d.get("withdrawalStatus", "0")) == "0" and str(d.get("xbrlFlag", "1")) == "1")


def update_index(api: Edinet, years: int, budget_s: float, today: dt.date) -> tuple[int, int]:
    """Scan document lists newest → oldest. Dates older than 3 days are final; recent dates are rescanned."""
    idx, done = load_index(), load_scanned()
    t0, scanned, added = time.time(), 0, 0
    first = today - dt.timedelta(days=int(years * 366) + 120)
    d = today
    while d >= first:
        ds = d.isoformat()
        recent = (today - d).days <= 3
        if recent or ds not in done:
            if time.time() - t0 > budget_s:
                log(f"  index: time budget reached at {ds} — the back-fill continues on the next run")
                break
            for doc in api.doclist(ds):
                if keep_doc(doc) and doc["docID"] not in idx:
                    idx[doc["docID"]] = {k: str(doc.get(k) or "") for k in INDEX_FIELDS}
                    added += 1
            if not recent:
                done.add(ds)
            scanned += 1
            if scanned % 50 == 0:
                log(f"  index: scanned {scanned} days (now at {ds}), {len(idx)} annual reports")
                save_index(idx); save_scanned(done)
        d -= dt.timedelta(days=1)
    save_index(idx); save_scanned(done)
    total_days = (today - first).days + 1
    log(f"index: {scanned} days scanned this run, {added} new reports, coverage {len(done)}/{total_days} days")
    return added, len(done) - total_days


# ----------------------------------------------------------------------------- XBRL parsing
def _labels(xml: bytes) -> dict[str, str]:
    """element local name → standard label (company label linkbase)."""
    out = {}
    try:
        root = etree.fromstring(xml, etree.XMLParser(huge_tree=True, recover=True))
    except etree.XMLSyntaxError:
        return out
    for lnk in root.iter(f"{{{LINK}}}labelLink"):
        locs, res, arcs = {}, {}, []
        for el in lnk:
            if not isinstance(el.tag, str):
                continue
            tag = etree.QName(el).localname
            lab = el.get(f"{{{XLINK}}}label")
            if tag == "loc":
                href = el.get(f"{{{XLINK}}}href", "")
                frag = href.split("#")[-1]
                locs[lab] = frag.rsplit("_", 1)[-1] if "_" in frag else frag
            elif tag == "label":
                role = el.get(f"{{{XLINK}}}role", STD_LABEL)
                res.setdefault(lab, {})[role] = (el.text or "").strip()
            elif tag == "labelArc":
                arcs.append((el.get(f"{{{XLINK}}}from"), el.get(f"{{{XLINK}}}to")))
        for fr, to in arcs:
            if fr in locs and to in res:
                roles = res[to]
                txt = roles.get(STD_LABEL) or next(iter(roles.values()), "")
                if txt and locs[fr] not in out:
                    out[locs[fr]] = txt
    return out


STD_MEMBER_NAMES = {
    "ReconcilingItemsMember": ("Adjustments", "調整額"),
    "CorporateAndEliminationMember": ("Corporate & elimination", "全社・消去"),
    "OtherMember": ("Other", "その他"), "OthersMember": ("Other", "その他"),
    "JapanMember": ("Japan", "日本"), "UnitedStatesMember": ("United States", "米国"),
    "NorthAmericaMember": ("North America", "北米"), "EuropeMember": ("Europe", "欧州"),
    "AsiaMember": ("Asia", "アジア"), "ChinaMember": ("China", "中国"),
}


def humanize(member: str) -> str:
    s = re.sub(r"(ReportableSegments?|Segments?)?Member$", "", member)
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", s).strip()
    return s.replace(" And ", " & ") or member


def is_aggregate(member: str) -> bool:
    return bool(re.search(r"ReportableSegmentsMember$|^TotalOf|EntityTotal|^Total|TotalMember$|SegmentsTotal|"
                          r"^ConsolidatedMember$|^NonConsolidatedMember$", member))


def _score(local: str, kind: str):
    L = local.lower()
    if kind in ("rev", "geo"):
        if any(x in L for x in ("intersegment", "othersegment", "transfer", "cost", "expense", "asset", "depreciation",
                                "impairment", "investment", "capital", "liabilit", "profit", "income", "loss")):
            return None
        if "externalcustomer" in L and ("revenue" in L or "sales" in L):
            return 0
        if re.fullmatch(r"(net)?(revenues?|sales)(ifrs|usgaap|jpgaap)?|operatingrevenue\d*|netsalesandoperatingrevenue.*", L):
            return 1
        return 2 if ("revenue" in L or "sales" in L) else None
    if any(x in L for x in ("asset", "depreciation", "amortization", "impairment", "investment", "capital", "revenue",
                            "sales", "liabilit", "interest", "tax", "expense", "cost")):
        return None
    if "segment" in L and ("profit" in L or "income" in L):
        return 0
    if "operatingincome" in L or "operatingprofit" in L:
        return 1
    return 2 if ("profit" in L or "income" in L) else None


def pick_element(rows: "OrderedDict[str, dict]", kind: str):
    counts = Counter(loc for mem, d in rows.items() if not is_aggregate(mem) for loc in d)
    scored = [(_score(l, kind), -c, l) for l, c in counts.items() if c >= 2 and _score(l, kind) is not None]
    return min(scored)[2] if scored else None


def parse_xbrl(zbytes: bytes, lang: str = "en") -> dict:
    z = zipfile.ZipFile(io.BytesIO(zbytes))
    names = z.namelist()
    inst = [n for n in names if re.search(r"PublicDoc/[^/]+\.xbrl$", n)]
    if not inst:
        raise RuntimeError("no XBRL instance in the package")
    inst.sort(key=lambda n: (0 if re.search(r"/jpcrp[^/]*asr", n) else 1, n))
    lab_ja, lab_en = {}, {}
    for n in names:
        if re.search(r"PublicDoc/[^/]+_lab\.xml$", n):
            lab_ja.update(_labels(z.read(n)))
        elif re.search(r"PublicDoc/[^/]+_lab-en\.xml$", n):
            lab_en.update(_labels(z.read(n)))
    root = etree.fromstring(z.read(inst[0]), etree.XMLParser(huge_tree=True, recover=True))

    ctx = {}
    for c in root.iter(f"{{{XBRLI}}}context"):
        dims = []
        for em in c.iter(f"{{{XBRLDI}}}explicitMember"):
            dims.append((em.get("dimension", "").split(":")[-1], (em.text or "").strip().split(":")[-1]))
        ctx[c.get("id")] = dims
    facts, dei, units = [], {}, {}
    for el in root:
        if not isinstance(el.tag, str):
            continue
        local = etree.QName(el).localname
        if local.endswith("DEI"):
            dei[local] = (el.text or "").strip()
            continue
        cref = el.get("contextRef")
        if cref is None or el.get("unitRef") is None or el.get(XSI_NIL) == "true":
            continue
        try:
            v = float((el.text or "").strip())
        except ValueError:
            continue
        facts.append((local, cref, v, el.get("unitRef")))
        units[local] = el.get("unitRef")

    def label(member):
        if lang == "ja":
            order = (lab_ja.get(member), STD_MEMBER_NAMES.get(member, (None, None))[1], lab_en.get(member))
        else:
            order = (lab_en.get(member), STD_MEMBER_NAMES.get(member, (None, None))[0], lab_ja.get(member))
        return next((x for x in order if x), humanize(member)).replace("|", "/").replace("\n", " ").strip()

    def by_member(axis_pred, period):
        rows: "OrderedDict[str, dict]" = OrderedDict()
        for local, cref, v, unit in facts:
            if not cref.startswith(period + "_"):
                continue
            dims = ctx.get(cref, [])
            if len(dims) != 1 or not axis_pred(dims[0][0]):
                continue
            rows.setdefault(dims[0][1], {}).setdefault(local, v)
        return rows

    seg_axis = lambda a: a == "OperatingSegmentsAxis"
    geo_axis = lambda a: a != "OperatingSegmentsAxis" and bool(re.search(r"Geograph|Region|Area|Countr", a))
    out = {"fyEnd": dei.get("CurrentFiscalYearEndDateDEI", ""), "standard": dei.get("AccountingStandardsDEI", ""),
           "filer": dei.get("FilerNameInJapaneseDEI", ""), "business": {}, "geography": {}, "elements": {}}
    for period in ("CurrentYearDuration", "Prior1YearDuration"):
        seg = by_member(seg_axis, period)
        rev, prof = pick_element(seg, "rev"), pick_element(seg, "profit")
        geo = by_member(geo_axis, period)
        grev = pick_element(geo, "geo")
        if period == "CurrentYearDuration":
            out["elements"] = {"revenue": rev, "profit": prof, "geo_revenue": grev}
            out["currency"] = units.get(rev or "", "") or "JPY"
        out["business"][period] = [
            {"member": m, "name": label(m), "revenue": d.get(rev), "profit": d.get(prof) if prof else None}
            for m, d in seg.items() if rev and not is_aggregate(m) and d.get(rev) is not None]
        out["geography"][period] = [
            {"member": m, "name": label(m), "revenue": d.get(grev)}
            for m, d in geo.items() if grev and not is_aggregate(m) and d.get(grev) is not None]
    return out


# ----------------------------------------------------------------------------- per ticker
def norm_code(t: str) -> str:
    t = t.strip().upper()
    t = re.sub(r"\.T$", "", t)
    return t


def reports_for(code: str, idx: dict[str, dict]) -> list[dict]:
    sec = code + "0" if len(code) == 4 else code
    by_end: dict[str, dict] = {}
    for r in idx.values():
        if r["secCode"].upper() == sec and r["docTypeCode"] == "120" and r["periodEnd"]:
            cur = by_end.get(r["periodEnd"])
            if cur is None or r["submitDateTime"] > cur["submitDateTime"]:
                by_end[r["periodEnd"]] = r
    return [by_end[k] for k in sorted(by_end, reverse=True)]


def parsed(api, doc_id: str, lang: str) -> dict:
    p = PARSED_DIR / f"{doc_id}.json"
    if p.exists():
        j = json.loads(p.read_text(encoding="utf-8"))
        if j.get("lang") == lang and j.get("v") == 2:
            return j
    j = parse_xbrl(api.xbrl_zip(doc_id), lang)
    j.update(docID=doc_id, lang=lang, v=2)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(j, ensure_ascii=False), encoding="utf-8")
    return j


def prior_end(fye: str) -> str:
    d = dt.date.fromisoformat(fye)
    try:
        return d.replace(year=d.year - 1).isoformat()
    except ValueError:      # 29 Feb
        return (d.replace(day=28, year=d.year - 1)).isoformat()


def build_feed(code: str, reps: list[dict], api, lang: str, max_years: int, today: dt.date) -> str | None:
    years: "OrderedDict[str, dict]" = OrderedDict()      # fyEnd -> {"B": [...], "G": [...]}
    meta = {"filer": "", "standard": "", "currency": "JPY"}
    log_lines, loaded = [], []
    for r in reps[:max_years + 1]:
        try:
            j = parsed(api, r["docID"], lang)
        except Exception as e:   # noqa: BLE001 — one bad filing must not stop the feed
            log(f"  {code}: {r['docID']} ({r['periodEnd']}) skipped — {e}")
            continue
        fye = j.get("fyEnd") or r["periodEnd"]
        if not meta["filer"]:
            meta.update(filer=j.get("filer") or r["filerName"], standard=j.get("standard", ""), currency=j.get("currency", "JPY"))
        log_lines.append(f"  {code}: FYE {fye} {r['docID']} elements={j.get('elements')} "
                         f"B={len(j['business'].get('CurrentYearDuration', []))} G={len(j['geography'].get('CurrentYearDuration', []))}")
        loaded.append((fye, j))
    # pass 1: each fiscal year as reported in its own filing; pass 2: prior-year columns fill the gaps
    for period in ("CurrentYearDuration", "Prior1YearDuration"):
        for fye, j in loaded:
            end = fye if period == "CurrentYearDuration" else prior_end(fye)
            slot = years.setdefault(end, {})
            for kind, key in (("B", "business"), ("G", "geography")):
                rows = j[key].get(period) or []
                if rows and kind not in slot:
                    slot[kind] = rows
    for l in log_lines:
        log(l)
    years = OrderedDict((k, v) for k, v in years.items() if v)
    if not years:
        return None
    ends = sorted(years, reverse=True)[:max_years]
    fmt = lambda v: "" if v is None else str(int(round(v)))
    lines = [f"#|{code}|{meta['filer']}|{meta['standard']}|{meta['currency']}|updated {today.isoformat()} · latest FYE {ends[0]} · {len(ends)} FYs"]
    for end in sorted(ends):
        fy = end[:4]
        for kind in ("B", "G"):
            for row in years[end].get(kind, []):
                if row.get("revenue") is None:
                    continue
                lines.append("|".join([kind, fy, row["name"], fmt(row["revenue"]), fmt(row.get("profit")), end]))
    return "\n".join(lines) + "\n"


def read_tickers(extra: str) -> list[str]:
    f = ROOT / "tickers.txt"
    have = []
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0]
            have += [norm_code(x) for x in re.split(r"[,\s]+", line) if x.strip()]
    new = [norm_code(x) for x in re.split(r"[,\s]+", extra or "") if x.strip()]
    added = [c for c in new if c not in have]
    if added:
        with f.open("a", encoding="utf-8") as fh:
            fh.write("".join(f"{c}\n" for c in added))
        log(f"tickers.txt: added {', '.join(added)}")
    return list(OrderedDict.fromkeys(have + new))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", default="", help="extra codes, e.g. '6758,7203' (added to tickers.txt)")
    ap.add_argument("--years", type=int, default=9, help="fiscal years to keep (and to index)")
    ap.add_argument("--budget-min", type=float, default=50, help="time budget for the index back-fill per run")
    ap.add_argument("--lang", default=os.environ.get("SEG_LABEL_LANG", "en"), choices=["en", "ja"])
    ap.add_argument("--skip-index", action="store_true")
    a = ap.parse_args(argv)
    today = dt.date.today()
    api = Edinet(os.environ.get("EDINET_API_KEY", ""))
    if not a.skip_index:
        update_index(api, a.years, a.budget_min * 60, today)
    idx = load_index()
    SEG_DIR.mkdir(parents=True, exist_ok=True)
    status = []
    for code in read_tickers(a.tickers):
        reps = reports_for(code, idx)
        if not reps:
            log(f"{code}: no annual report in the index yet (the back-fill may still be running)")
            status.append(f"{code}|pending")
            continue
        feed = build_feed(code, reps, api, a.lang, a.years, today)
        if feed is None:
            status.append(f"{code}|no segment data")
            continue
        (SEG_DIR / f"{code}.txt").write_text(feed, encoding="utf-8", newline="\n")
        n = feed.count("\n") - 1
        log(f"{code}: wrote data/seg/{code}.txt ({n} rows)")
        status.append(f"{code}|ok|{n} rows")
    (SEG_DIR / "_status.txt").write_text(f"updated {today.isoformat()}\n" + "\n".join(status) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

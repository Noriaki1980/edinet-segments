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
import gzip
import io
import json
import os
import re
import subprocess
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


FEED_FMT = 3   # bump to rebuild every feed from the cache (no download) when the output format changes


def clean_name(name: str) -> str:
    """'Automotive, Reportable segment [member]' → 'Automotive'; '自動車事業 [メンバー]' → '自動車事業'"""
    n = re.sub(r"\s*\[(member|メンバー)\]\s*$", "", name, flags=re.I)
    n = re.sub(r",?\s*(reportable|operating)\s+segments?$", "", n, flags=re.I)
    n = re.sub(r"(報告セグメント|セグメント)$", "", n) if len(n) > 6 else n
    return n.strip(" ,") or name


def humanize(member: str) -> str:
    s = re.sub(r"(Business)?(ReportableSegments?|Segments?)?Member$", "", member)
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", s).strip()
    return s.replace(" And ", " & ") or member


def is_aggregate(member: str) -> bool:
    # standard totals only — company members may themselves end in "...ReportableSegmentsMember" (e.g. ToyBusinessReportableSegmentsMember)
    return bool(re.search(r"^ReportableSegmentsMember$|^TotalOf|EntityTotal|^Total|TotalMember$|SegmentsTotal|"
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

    def by_member(axis_pred, period, extra=None):
        """single-dimension facts on an axis; with extra=(pred) also 2-dim facts whose other member matches pred"""
        rows: "OrderedDict[str, dict]" = OrderedDict()
        for local, cref, v, unit in facts:
            if not cref.startswith(period + "_"):
                continue
            dims = ctx.get(cref, [])
            if extra is None:
                if len(dims) != 1 or not axis_pred(dims[0][0]):
                    continue
                mem = dims[0][1]
            else:
                if len(dims) != 2:
                    continue
                main = [d for d in dims if axis_pred(d[0])]
                other = [d for d in dims if not axis_pred(d[0])]
                if len(main) != 1 or len(other) != 1 or not extra(other[0][1]):
                    continue
                mem = main[0][1]
            rows.setdefault(mem, {}).setdefault(local, v)
        return rows

    REGION = re.compile(r"Japan|UnitedStates|America|Europe|Asia|China|Overseas|Oceania|Africa|MiddleEast|"
                        r"OtherAreas|OtherRegions|OtherCountries|Domestic|Foreign", re.I)
    axes_members: dict[str, list] = {}
    for dims in ctx.values():
        for ax, mem in dims:
            lst = axes_members.setdefault(ax, [])
            if mem not in lst:
                lst.append(mem)
    seg_axis = lambda a: a == "OperatingSegmentsAxis"
    geo_named = [a for a in axes_members if a != "OperatingSegmentsAxis" and re.search(r"Geograph|Region|Area|Countr|Location|Destination", a)]
    geo_by_members = [a for a, ms in axes_members.items() if a != "OperatingSegmentsAxis" and a not in geo_named
                      and sum(bool(REGION.search(m)) for m in ms) >= 2]
    external = lambda m: "External" in m and "Intersegment" not in m and "OtherSegment" not in m
    out = {"fyEnd": dei.get("CurrentFiscalYearEndDateDEI", ""), "standard": dei.get("AccountingStandardsDEI", ""),
           "filer": dei.get("FilerNameInJapaneseDEI", ""), "business": {}, "geography": {}, "elements": {}, "basis": {}}
    for period in ("CurrentYearDuration", "Prior1YearDuration"):
        seg = by_member(seg_axis, period)
        rev, prof = pick_element(seg, "rev"), pick_element(seg, "profit")
        basis = "external" if rev and _score(rev, "rev") == 0 else ("total" if rev else None)
        rev_src, rev_label = seg, rev
        if basis != "external":                       # external sales tagged with a second axis?
            seg2 = by_member(seg_axis, period, extra=external)
            rev2 = pick_element(seg2, "rev")
            if rev2:
                mem2 = next(o[1] for c in ctx.values() if len(c) == 2 for o in c if external(o[1]))
                rev_src, rev, rev_label, basis = seg2, rev2, f"{rev2}[{mem2}]", "external"
        grev, geo = None, OrderedDict()
        for axes in (geo_named, geo_by_members):
            for ax in axes:
                g = by_member(lambda a, ax=ax: a == ax, period)
                e = pick_element(g, "geo")
                if e:
                    grev, geo = e, g
                    break
            if grev:
                break
        if period == "CurrentYearDuration":
            out["elements"] = {"revenue": rev_label, "profit": prof, "geo_revenue": grev, "basis": basis}
            out["currency"] = units.get(rev or "", "") or "JPY"
        out["basis"][period] = basis
        out["business"][period] = [
            {"member": m, "name": label(m), "revenue": rev_src.get(m, {}).get(rev),
             "profit": seg.get(m, {}).get(prof) if prof else None}
            for m in (rev_src if rev else {}) if not is_aggregate(m) and rev_src[m].get(rev) is not None]
        out["geography"][period] = [
            {"member": m, "name": label(m), "revenue": d.get(grev)}
            for m, d in geo.items() if grev and not is_aggregate(m) and d.get(grev) is not None]
    # diagnostics: which axes / elements exist (current year) — written to data/diag/<code>.txt
    combos: dict[tuple, Counter] = {}
    for local, cref, v, unit in facts:
        if not cref.startswith("CurrentYearDuration_"):
            continue
        axes = tuple(sorted(a for a, _ in ctx.get(cref, [])))
        if axes:
            combos.setdefault(axes, Counter())[local] += 1
    diag = []
    for axes, cnt in sorted(combos.items(), key=lambda kv: (not any("Segment" in a for a in kv[0]), -sum(kv[1].values()))):
        if len(diag) >= 40:
            break
        diag.append(" × ".join(axes) + "  →  " + ", ".join(f"{k}({n})" for k, n in cnt.most_common(12)))
    diag.append("AXES: " + " | ".join(f"{a}: {', '.join(ms[:8])}" for a, ms in axes_members.items()
                                      if a not in ("ConsolidatedOrNonConsolidatedAxis",))[:6000])
    out["diag"] = diag
    out["totals"] = consolidated_totals(facts, ctx)
    return out


def consolidated_totals(facts, ctx) -> dict:
    """company-wide revenue / operating profit (no segment axis) — used when the report has no segment breakdown.
    Consolidated figures first (plain CurrentYearDuration context), non-consolidated only for companies without subsidiaries."""
    out = {}
    for period in ("CurrentYearDuration", "Prior1YearDuration"):
        cons, ncons = {}, {}
        for local, cref, v, unit in facts:
            if cref == period and not ctx.get(cref):
                cons.setdefault(local, v)
            elif cref == period + "_NonConsolidatedMember":
                ncons.setdefault(local, v)
        for basis, src in (("consolidated", cons), ("non-consolidated", ncons)):
            revs = sorted((sc, len(l), l) for l in src if (sc := _score(l, "rev")) is not None)
            if not revs:
                continue
            rev = revs[0][2]
            profs = sorted((sc, len(l), l) for l in src if (sc := _score(l, "profit")) is not None and sc <= 1
                           and "segment" not in l.lower() and "ordinary" not in l.lower())
            out[period] = {"revenue": src[rev], "profit": src[profs[0][2]] if profs else None,
                           "basis": basis, "rev_el": rev, "profit_el": profs[0][2] if profs else None}
            break
    return out


# ----------------------------------------------------------------------------- per ticker
def norm_code(t: str) -> str:
    t = t.strip().upper()
    t = re.sub(r"\.T$", "", t)
    return t


def sec_to_code(sec: str) -> str:
    sec = sec.strip().upper()
    return sec[:-1] if len(sec) == 5 and sec.endswith("0") else sec


def group_reports(idx: dict[str, dict]) -> dict[str, list[dict]]:
    """code → annual reports (latest submission per fiscal-year end), newest first"""
    by: dict[str, dict[str, dict]] = {}
    for r in idx.values():
        if r["docTypeCode"] != "120" or not r["periodEnd"] or not r["secCode"]:
            continue
        d = by.setdefault(sec_to_code(r["secCode"]), {})
        cur = d.get(r["periodEnd"])
        if cur is None or r["submitDateTime"] > cur["submitDateTime"]:
            d[r["periodEnd"]] = r
    return {c: [d[k] for k in sorted(d, reverse=True)] for c, d in by.items()}


def reports_for(code: str, idx: dict[str, dict]) -> list[dict]:
    return group_reports(idx).get(code, [])


def parsed(api, doc_id: str, lang: str, need_totals: bool = False) -> dict:
    """XBRL → segment rows. Cached compactly (gzip, no diagnostics) in data/cache/parsed/<docID>.json.gz."""
    pz, pj = PARSED_DIR / f"{doc_id}.json.gz", PARSED_DIR / f"{doc_id}.json"
    for path, opener in ((pz, gzip.open), (pj, open)):
        if path.exists():
            with opener(path, "rt", encoding="utf-8") as f:
                j = json.load(f)
            if j.get("lang") == lang and j.get("v", 0) >= 4 and (not need_totals or "totals" in j):
                if path == pj:                      # migrate the old uncompressed cache
                    _save_cache(pz, j); pj.unlink()
                return j
    j = parse_xbrl(api.xbrl_zip(doc_id), lang)
    j.update(docID=doc_id, lang=lang, v=6)
    _save_cache(pz, j)
    return j


def _save_cache(path: Path, j: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    slim = {k: v for k, v in j.items() if k != "diag"}
    with gzip.open(path, "wt", encoding="utf-8") as f:
        json.dump(slim, f, ensure_ascii=False, separators=(",", ":"))


def prior_end(fye: str) -> str:
    d = dt.date.fromisoformat(fye)
    try:
        return d.replace(year=d.year - 1).isoformat()
    except ValueError:      # 29 Feb
        return (d.replace(day=28, year=d.year - 1)).isoformat()


def build_feed(code: str, reps: list[dict], api, lang: str, max_years: int, today: dt.date, write_diag: bool = True) -> str | None:
    years: "OrderedDict[str, dict]" = OrderedDict()      # fyEnd -> {"B": [...], "G": [...]}
    meta = {"filer": "", "standard": "", "currency": "JPY"}
    log_lines, loaded, diag_lines = [], [], []
    for r in reps[:max_years + 1]:
        try:
            j = parsed(api, r["docID"], lang)
        except Exception as e:   # noqa: BLE001 — one bad filing must not stop the feed
            log(f"  {code}: {r['docID']} ({r['periodEnd']}) skipped — {e}")
            continue
        fye = j.get("fyEnd") or r["periodEnd"]
        if not meta["filer"]:
            meta.update(filer=j.get("filer") or r["filerName"], standard=j.get("standard", ""), currency=j.get("currency", "JPY"))
        diag_lines.append(f"## FYE {fye} {r['docID']} elements={j.get('elements')}" + "".join("\n" + d for d in j.get("diag", [])))
        log_lines.append(f"  {code}: FYE {fye} {r['docID']} elements={j.get('elements')} "
                         f"B={len(j['business'].get('CurrentYearDuration', []))} G={len(j['geography'].get('CurrentYearDuration', []))}")
        loaded.append((fye, j))
    # per fiscal year pick: external-customer basis first, then the year's own filing, then newer filings
    cand: dict[tuple, list] = {}
    for order, (fye, j) in enumerate(loaded):
        for period in ("CurrentYearDuration", "Prior1YearDuration"):
            end = fye if period == "CurrentYearDuration" else prior_end(fye)
            for kind, key in (("B", "business"), ("G", "geography")):
                rows = j[key].get(period) or []
                if not rows:
                    continue
                ext = 0 if (kind == "G" or (j.get("basis") or {}).get(period) == "external") else 1
                cand.setdefault((end, kind), []).append(((ext, 0 if period == "CurrentYearDuration" else 1, order), rows, j["docID"], period))
    for (end, kind), lst in cand.items():
        rank, rows, doc, period = min(lst, key=lambda x: x[0])
        years.setdefault(end, {})[kind] = rows
        if kind == "B":
            log_lines.append(f"  {code}: FY {end} business ← {doc} {period} ({'external' if rank[0] == 0 else 'total incl. intersegment'})")
    for l in log_lines:
        log(l)
    if write_diag and any("\n" in d for d in diag_lines):          # only when freshly parsed (cache has no diagnostics)
        (DATA / "diag").mkdir(parents=True, exist_ok=True)
        (DATA / "diag" / f"{code}.txt").write_text("\n\n".join(diag_lines) + "\n", encoding="utf-8")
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
                lines.append("|".join([kind, fy, clean_name(row["name"]), fmt(row["revenue"]), fmt(row.get("profit")), end]))
    return "\n".join(lines) + "\n"


def build_total_feed(code: str, reps: list[dict], api, lang: str, max_years: int, today: dt.date) -> str | None:
    """single-segment company: one row per year with company-wide revenue / operating profit, so Excel still shows the totals"""
    years, meta = {}, {"filer": "", "standard": "", "currency": "JPY"}
    for order, r in enumerate(reps[:max_years + 1]):
        try:
            j = parsed(api, r["docID"], lang, need_totals=True)
        except Exception as e:   # noqa: BLE001
            log(f"  {code}: {r['docID']} ({r['periodEnd']}) skipped — {e}")
            continue
        fye = j.get("fyEnd") or r["periodEnd"]
        if not meta["filer"]:
            meta.update(filer=j.get("filer") or r["filerName"], standard=j.get("standard", ""), currency=j.get("currency", "JPY"))
        for period, k in (("CurrentYearDuration", 0), ("Prior1YearDuration", 1)):
            t = (j.get("totals") or {}).get(period)
            if not t or t.get("revenue") is None:
                continue
            end = fye if k == 0 else prior_end(fye)
            rank = (k, order)                       # the year's own filing first, then newer filings' prior-year column
            if end not in years or rank < years[end][0]:
                years[end] = (rank, t)
    if not years:
        return None
    ends = sorted(years, reverse=True)[:max_years]
    basis = years[ends[0]][1]["basis"]
    name = {("en", "consolidated"): "Total (single segment)", ("en", "non-consolidated"): "Total, non-consolidated (single segment)",
            ("ja", "consolidated"): "連結合計（単一セグメント）", ("ja", "non-consolidated"): "単体合計（単一セグメント）"}[(lang, basis)]
    fmt = lambda v: "" if v is None else str(int(round(v)))
    lines = [f"#|{code}|{meta['filer']}|{meta['standard']}|{meta['currency']}|single segment — {basis} totals · updated {today.isoformat()} · latest FYE {ends[0]} · {len(ends)} FYs"]
    for end in sorted(ends):
        t = years[end][1]
        lines.append("|".join(["B", end[:4], name, fmt(t["revenue"]), fmt(t.get("profit")), end]))
    log(f"  {code}: single segment → {basis} totals for {len(ends)} FYs ({years[ends[0]][1].get('rev_el')} / {years[ends[0]][1].get('profit_el')})")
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


STATE = DATA / "seg" / "_state.json"


def load_state() -> dict:
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}


def save_state(st: dict):
    STATE.write_text(json.dumps(st, ensure_ascii=False, separators=(",", ":"), sort_keys=True), encoding="utf-8")


def checkpoint(msg: str) -> bool:
    """commit + push the data built so far, so a later failure never loses it (GitHub Actions only)"""
    def git(*args):
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)
    git("add", "data", "tickers.txt")
    if git("diff", "--cached", "--quiet").returncode == 0:
        return True
    git("commit", "-q", "-m", msg)
    for _ in range(3):
        git("pull", "-q", "--rebase", "-X", "theirs", "--autostash")
        if git("push", "-q").returncode == 0:
            log(f"checkpoint pushed: {msg}")
            return True
        time.sleep(5)
    log("checkpoint push failed — will retry at the next checkpoint / final commit")
    return False


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", default="", help="extra codes, e.g. '6758,7203' (added to tickers.txt)")
    ap.add_argument("--all", action="store_true", help="build feeds for every listed company in the index (resumable)")
    ap.add_argument("--years", type=int, default=9, help="fiscal years to keep (and to index)")
    ap.add_argument("--budget-min", type=float, default=50, help="time budget for the index back-fill per run")
    ap.add_argument("--parse-budget-min", type=float, default=90, help="time budget for building feeds per run")
    ap.add_argument("--lang", default=os.environ.get("SEG_LABEL_LANG", "en"), choices=["en", "ja"])
    ap.add_argument("--skip-index", action="store_true")
    ap.add_argument("--checkpoint-min", type=float, default=0, help="commit + push progress every N minutes (0 = off)")
    a = ap.parse_args(argv)
    today = dt.date.today()
    api = Edinet(os.environ.get("EDINET_API_KEY", ""))
    if not a.skip_index:
        update_index(api, a.years, a.budget_min * 60, today)
    groups = group_reports(load_index())
    SEG_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()
    watch = read_tickers(a.tickers)
    rest = sorted(c for c in groups if c not in watch) if a.all else []
    # order: never built → companies still filing (latest annual report within ~15 months) → delisted ones last;
    # already-built companies are only rebuilt when a new filing appears
    cutoff = (today - dt.timedelta(days=460)).isoformat()
    active = lambda c: groups[c][0]["periodEnd"] >= cutoff
    rest.sort(key=lambda c: (c in state, not active(c), c))
    t0, built, skipped, deferred = time.time(), 0, 0, 0
    last_cp = t0
    for i, code in enumerate(watch + rest):
        reps = groups.get(code, [])
        if not reps:
            if code in watch:
                log(f"{code}: no annual report in the index yet (the back-fill may still be running)")
            continue
        docs = [r["docID"] for r in reps[:a.years + 1]]
        st = state.get(code, {})
        if st.get("docs") == docs and st.get("fmt", 1) >= FEED_FMT and (SEG_DIR / f"{code}.txt").exists():
            skipped += 1
            continue
        if code not in watch and time.time() - t0 > a.parse_budget_min * 60:
            deferred += 1
            continue
        try:
            feed = build_feed(code, reps, api, a.lang, a.years, today, write_diag=code in watch)
        except Exception as e:  # noqa: BLE001 — never let one company stop the run
            log(f"{code}: failed — {e}")
            continue
        status = "ok"
        if feed is None:      # single-segment company: company-wide totals as one row per year
            try:
                feed = build_total_feed(code, reps, api, a.lang, a.years, today)
            except Exception as e:  # noqa: BLE001
                log(f"{code}: totals failed — {e}")
                feed = None
            status = "single"
        if feed is None:      # nothing usable at all: header only, so Excel can say so
            name = reps[0].get("filerName", "")
            feed = f"#|{code}|{name}||JPY|no segment breakdown in the annual report (single segment) · checked {today.isoformat()}\n"
            status = "none"
        (SEG_DIR / f"{code}.txt").write_text(feed, encoding="utf-8", newline="\n")
        state[code] = {"docs": docs, "status": status, "rows": feed.count("\n") - 1, "updated": today.isoformat(), "fmt": FEED_FMT}
        built += 1
        if built % 25 == 0:
            save_state(state)
            log(f"progress: {built} built, {skipped} up to date, {round((time.time() - t0) / 60)} min")
        if a.checkpoint_min and time.time() - last_cp > a.checkpoint_min * 60:
            save_state(state)
            checkpoint(f"EDINET segments checkpoint {dt.datetime.utcnow():%F %H:%M} ({built} built)")
            last_cp = time.time()
    save_state(state)
    universe = len(groups) if a.all else len(watch)
    done = sum(1 for c in (groups if a.all else watch) if c in state)
    ok = sum(1 for v in state.values() if v.get("status") == "ok")
    single = sum(1 for v in state.values() if v.get("status") == "single")
    none = sum(1 for v in state.values() if v.get("status") == "none")
    n_active = sum(1 for c in groups if active(c)) if a.all else universe
    done_active = sum(1 for c in groups if active(c) and c in state) if a.all else done
    summary = (f"updated {today.isoformat()}\ncompanies built: {done}/{universe} (ok {ok}, single segment {single}, no data {none}); "
               f"currently listed: {done_active}/{n_active}; "
               f"this run: {built} built, {skipped} up to date, {deferred} deferred to the next run\n")
    lines = [f"{c}|{state.get(c, {}).get('status', 'pending')}|{state.get(c, {}).get('rows', 0)} rows" for c in watch]
    (SEG_DIR / "_status.txt").write_text(summary + "\n".join(lines) + "\n", encoding="utf-8")
    log(summary.strip())


if __name__ == "__main__":
    main()

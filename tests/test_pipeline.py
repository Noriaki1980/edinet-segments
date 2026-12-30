"""Offline test of the pipeline with a synthetic EDINET-style XBRL package (no network, no API key).
Run:  python tests/test_pipeline.py"""
import datetime as dt
import io
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import edinet_segments as es  # noqa: E402

PFX = "jpcrp030000-asr_E01777-000"


def instance(fye: str, prior: str, seg: dict, geo: dict, rev_el="RevenuesFromExternalCustomers", twodim=False,
             geo_axis="GeographicalInformationAxis") -> str:
    """seg/geo: {member: (cur, prior[, profit_cur, profit_prior])}"""
    def ctx(cid, start, end, axis=None, member=None, extra=None):
        dims = ""
        if axis:
            dims += f'<xbrldi:explicitMember dimension="{axis}">{member}</xbrldi:explicitMember>'
        if extra:
            dims += f'<xbrldi:explicitMember dimension="jpcrp_cor:ConsolidatedOrNonConsolidatedAxis">{extra}</xbrldi:explicitMember>'
        seg_ = f"<xbrli:segment>{dims}</xbrli:segment>" if dims else ""
        return (f'<xbrli:context id="{cid}"><xbrli:entity><xbrli:identifier scheme="http://disclosure.edinet-fsa.go.jp">E01777-000</xbrli:identifier>{seg_}</xbrli:entity>'
                f'<xbrli:period><xbrli:startDate>{start}</xbrli:startDate><xbrli:endDate>{end}</xbrli:endDate></xbrli:period></xbrli:context>')
    y0 = lambda e: f"{int(e[:4]) - 1}-04-01"
    parts = [ctx("CurrentYearDuration", y0(fye), fye), ctx("Prior1YearDuration", y0(prior), prior)]
    facts = []
    for axis, data, pre in (("jpcrp_cor:OperatingSegmentsAxis", seg, PFX), (f"{PFX}:{geo_axis}", geo, "jpcrp_cor")):
        for mem, vals in data.items():
            q = f"{pre if not mem.startswith('jpcrp_cor:') else ''}{'' if mem.startswith('jpcrp_cor:') else ':'}{mem}".lstrip(":")
            local = q.split(":")[-1]
            for per, end, k in (("CurrentYearDuration", fye, 0), ("Prior1YearDuration", prior, 1)):
                cid = f"{per}_{q.replace(':', '')}"
                parts.append(ctx(cid, y0(end), end, axis, q))
                is_seg = axis.endswith("OperatingSegmentsAxis")
                el = rev_el if is_seg else "RevenuesFromExternalCustomers"
                val = vals[k] + (0 if (not is_seg or el == "RevenuesFromExternalCustomers") else 7000000000)   # total = external + intersegment
                facts.append(f'<jpigp_cor:{el} contextRef="{cid}" unitRef="JPY" decimals="-6">{val}</jpigp_cor:{el}>')
                if is_seg and twodim:     # external sales tagged with a second axis
                    cid3 = cid + "_ExternalCustomersMember"
                    parts.append(ctx(cid3, y0(end), end, axis, q).replace("</xbrli:segment>",
                                 f'<xbrldi:explicitMember dimension="{PFX}:CustomerTypeAxis">{PFX}:ExternalCustomersMember</xbrldi:explicitMember></xbrli:segment>'))
                    facts.append(f'<jpigp_cor:{el} contextRef="{cid3}" unitRef="JPY" decimals="-6">{vals[k]}</jpigp_cor:{el}>')
                if is_seg:
                    facts.append(f'<jpcrp_cor:TransactionsWithOtherSegments contextRef="{cid}" unitRef="JPY" decimals="-6">1000000</jpcrp_cor:TransactionsWithOtherSegments>')
                    facts.append(f'<jpcrp_cor:SegmentAssets contextRef="{cid}" unitRef="JPY" decimals="-6">999000000</jpcrp_cor:SegmentAssets>')
                    if len(vals) > 2:
                        facts.append(f'<jpigp_cor:OperatingProfitLossIFRS contextRef="{cid}" unitRef="JPY" decimals="-6">{vals[2 + k]}</jpigp_cor:OperatingProfitLossIFRS>')
                    # a non-consolidated duplicate that must be ignored
                    cid2 = cid + "_NonConsolidatedMember"
                    parts.append(ctx(cid2, y0(end), end, axis, q, "jpcrp_cor:NonConsolidatedMember"))
                    facts.append(f'<jpcrp_cor:RevenuesFromExternalCustomers contextRef="{cid2}" unitRef="JPY" decimals="-6">1</jpcrp_cor:RevenuesFromExternalCustomers>')
    facts.append(f'<jpigp_cor:RevenueIFRS contextRef="CurrentYearDuration" unitRef="JPY" decimals="-6">12957100000000</jpigp_cor:RevenueIFRS>')
    # company-wide totals (no segment axis) — used for single-segment companies
    facts.append(f'<jpigp_cor:RevenueIFRS contextRef="Prior1YearDuration" unitRef="JPY" decimals="-6">12000000000000</jpigp_cor:RevenueIFRS>')
    facts.append(f'<jpigp_cor:OperatingProfitLossIFRS contextRef="CurrentYearDuration" unitRef="JPY" decimals="-6">1400000000000</jpigp_cor:OperatingProfitLossIFRS>')
    facts.append(f'<jpigp_cor:OperatingProfitLossIFRS contextRef="Prior1YearDuration" unitRef="JPY" decimals="-6">1200000000000</jpigp_cor:OperatingProfitLossIFRS>')
    facts.append(f'<jpcrp_cor:NetSalesSummaryOfBusinessResults contextRef="CurrentYearDuration" unitRef="JPY" decimals="-6">1</jpcrp_cor:NetSalesSummaryOfBusinessResults>')
    facts.append(f'<jpcrp_cor:OrdinaryIncome contextRef="CurrentYearDuration" unitRef="JPY" decimals="-6">2</jpcrp_cor:OrdinaryIncome>')
    dei = (f'<jpdei_cor:CurrentFiscalYearEndDateDEI contextRef="FilingDateInstant">{fye}</jpdei_cor:CurrentFiscalYearEndDateDEI>'
           '<jpdei_cor:AccountingStandardsDEI contextRef="FilingDateInstant">IFRS</jpdei_cor:AccountingStandardsDEI>'
           '<jpdei_cor:FilerNameInJapaneseDEI contextRef="FilingDateInstant">ソニーグループ株式会社</jpdei_cor:FilerNameInJapaneseDEI>')
    return ('<?xml version="1.0" encoding="UTF-8"?><xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" '
            'xmlns:xbrldi="http://xbrl.org/2006/xbrldi" xmlns:jpcrp_cor="http://x/jpcrp_cor" xmlns:jpigp_cor="http://x/jpigp_cor" '
            f'xmlns:jpdei_cor="http://x/jpdei_cor" xmlns:{PFX}="http://x/sony" xmlns:iso4217="http://www.xbrl.org/2003/iso4217">'
            '<xbrli:unit id="JPY"><xbrli:measure>iso4217:JPY</xbrli:measure></xbrli:unit>'
            + dei + "".join(parts) + "".join(facts) + "</xbrli:xbrl>")


def labels(lang, mapping):
    locs = "".join(f'<link:loc xlink:type="locator" xlink:href="x.xsd#{PFX}_{m}" xlink:label="loc_{m}"/>'
                   f'<link:label xlink:type="resource" xlink:label="lab_{m}" xlink:role="http://www.xbrl.org/2003/role/label" xml:lang="{lang}">{t.replace("&", "&amp;")}</link:label>'
                   f'<link:labelArc xlink:type="arc" xlink:from="loc_{m}" xlink:to="lab_{m}"/>' for m, t in mapping.items())
    return ('<?xml version="1.0" encoding="UTF-8"?><link:linkbase xmlns:link="http://www.xbrl.org/2003/linkbase" '
            'xmlns:xlink="http://www.w3.org/1999/xlink"><link:labelLink xlink:type="extended" xlink:role="http://www.xbrl.org/2003/role/link">'
            + locs + "</link:labelLink></link:linkbase>")


def package(fye, prior, seg, geo, **kw):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        base = f"XBRL/PublicDoc/jpcrp030000-asr-001_E01777-000_{fye}_01_2026-06-20"
        z.writestr(base + ".xbrl", instance(fye, prior, seg, geo, **kw))
        z.writestr(base + "_lab.xml", labels("ja", {"GameAndNetworkServicesReportableSegmentMember": "ゲーム＆ネットワークサービス",
                                                     "MusicReportableSegmentMember": "音楽"}))
        z.writestr(base + "_lab-en.xml", labels("en", {"GameAndNetworkServicesReportableSegmentMember": "Game & Network Services",
                                                        "MusicReportableSegmentMember": "Music"}))
        z.writestr("XBRL/PublicDoc/0101010_honbun.htm", "<html/>")
    return b.getvalue()


SEG26 = {"GameAndNetworkServicesReportableSegmentMember": (4600000000000, 4400000000000, 500000000000, 410000000000),
         "MusicReportableSegmentMember": (1800000000000, 1700000000000, 380000000000, 340000000000),
         "PicturesBusinessReportableSegmentsMember": (1500000000000, 1450000000000, 120000000000, 110000000000),   # plural form (Japan GAAP filers)
         "ReportableSegmentsMember": (7900000000000, 7550000000000, 1000000000000, 860000000000),   # aggregate → excluded
         "jpcrp_cor:ReconcilingItemsMember": (-5000000000, -3000000000, -90000000000, -80000000000)}
GEO26 = {"jpcrp_cor:JapanMember": (2700000000000, 2600000000000), "jpcrp_cor:UnitedStatesMember": (3300000000000, 3100000000000),
         "EuropeAndOtherAreasMember": (2000000000000, 1900000000000), "jpcrp_cor:TotalMember": (8000000000000, 7600000000000)}
SEG25 = {k: (v[1] + 1000000000, int(v[1] * 0.95), v[3], int(v[3] * 0.9)) for k, v in SEG26.items()}   # as reported ≠ restated
GEO25 = {k: (v[1], int(v[1] * 0.95)) for k, v in GEO26.items()}


class FakeApi:
    def __init__(self):
        self.calls = 0
        self.downloads = 0
        self.docs = {"S100A26": package("2026-03-31", "2025-03-31", SEG26, GEO26),
                     "S100A25": package("2025-03-31", "2024-03-31", SEG25, GEO25, rev_el="SalesAndFinancialServicesRevenueIFRS",
                                        geo_axis="SalesByCustomerLocationsAxis"),
                     "S100B26": package("2026-03-31", "2025-03-31", {}, {})}      # single-segment company

    def doclist(self, date):
        self.calls += 1
        base = dict(edinetCode="E01777", secCode="67580", filerName="ソニーグループ株式会社", docTypeCode="120",
                    withdrawalStatus="0", xbrlFlag="1", periodStart="", submitDateTime=f"{date} 15:00")
        if date == "2026-06-20":
            return [dict(base, docID="S100A26", periodEnd="2026-03-31"),
                    dict(base, docID="S100X", docTypeCode="140", periodEnd="2026-03-31")]   # not an annual report
        if date == "2026-06-24":
            return [dict(base, docID="S100B26", edinetCode="E00001", secCode="18140", filerName="大末建設株式会社", periodEnd="2026-03-31")]
        if date == "2025-06-21":
            return [dict(base, docID="S100A25", periodEnd="2025-03-31"),
                    dict(base, docID="S100W", withdrawalStatus="1", periodEnd="2025-03-31")]  # withdrawn
        return []

    def xbrl_zip(self, doc_id):
        self.downloads += 1
        return self.docs[doc_id]


def main():
    tmp = Path(tempfile.mkdtemp())
    try:
        es.ROOT, es.DATA = tmp, tmp / "data"
        es.SEG_DIR, es.INDEX_CSV = es.DATA / "seg", es.DATA / "edinet_index.csv"
        es.SCANNED, es.PARSED_DIR = es.DATA / "edinet_scanned_dates.txt", es.DATA / "cache" / "parsed"
        (tmp / "tickers.txt").write_text("# codes\n")
        api, today = FakeApi(), dt.date(2026, 12, 15)

        # --- parser alone
        p = es.parse_xbrl(api.docs["S100A26"], "en")
        assert p["elements"] == {"revenue": "RevenuesFromExternalCustomers", "profit": "OperatingProfitLossIFRS",
                                 "geo_revenue": "RevenuesFromExternalCustomers", "basis": "external"}, p["elements"]
        p25 = es.parse_xbrl(api.docs["S100A25"], "en")
        assert p25["elements"]["basis"] == "total" and p25["elements"]["revenue"] == "SalesAndFinancialServicesRevenueIFRS", p25["elements"]
        assert p25["elements"]["geo_revenue"] == "RevenuesFromExternalCustomers", "geo axis found by its members"
        # external sales on a second axis → picked up as external
        p2d = es.parse_xbrl(package("2025-03-31", "2024-03-31", SEG25, GEO25, rev_el="SalesAndFinancialServicesRevenueIFRS", twodim=True), "en")
        assert p2d["elements"]["basis"] == "external" and "ExternalCustomersMember" in p2d["elements"]["revenue"], p2d["elements"]
        assert p2d["business"]["CurrentYearDuration"][0]["revenue"] == SEG25["GameAndNetworkServicesReportableSegmentMember"][0]
        assert any("OperatingSegmentsAxis" in l for l in p["diag"])
        names = [r["name"] for r in p["business"]["CurrentYearDuration"]]
        assert names == ["Game & Network Services", "Music", "Pictures", "Adjustments"], names
        assert p["business"]["CurrentYearDuration"][0]["revenue"] == 4600000000000
        assert p["business"]["CurrentYearDuration"][0]["profit"] == 500000000000
        g = [(r["name"], r["revenue"]) for r in p["geography"]["CurrentYearDuration"]]
        assert g == [("Japan", 2700000000000), ("United States", 3300000000000), ("Europe & Other Areas", 2000000000000)], g
        assert p["fyEnd"] == "2026-03-31" and p["standard"] == "IFRS" and p["currency"] == "JPY"
        pj = es.parse_xbrl(api.docs["S100A26"], "ja")
        assert [r["name"] for r in pj["business"]["CurrentYearDuration"]][:2] == ["ゲーム＆ネットワークサービス", "音楽"]

        # --- index: the back-fill scans newest → oldest and keeps only annual reports
        es.update_index(api, years=2, budget_s=600, today=today)
        idx = es.load_index()
        assert set(idx) == {"S100A26", "S100A25", "S100B26"}, set(idx)
        calls = api.calls
        es.update_index(api, years=2, budget_s=600, today=today)      # second run: only the last 4 days rescanned
        assert api.calls - calls == 4, api.calls - calls

        # --- feed for 6758.T
        reps = es.reports_for(es.norm_code("6758.T"), idx)
        assert [r["docID"] for r in reps] == ["S100A26", "S100A25"]
        feed = es.build_feed("6758", reps, api, "en", 9, today)
        lines = feed.strip().split("\n")
        print("\n".join(lines))
        assert lines[0].startswith("#|6758|ソニーグループ株式会社|IFRS|JPY|updated 2026-12-15 · latest FYE 2026-03-31 · 3 FYs")
        assert all(len(l.split("|")) == 6 for l in lines), "every row must have 6 fields"
        # FY2024 (=FYE 2024-03) only exists as the prior year of the 2025 filing → used as fallback
        fys = sorted({l.split("|")[1] for l in lines[1:]})
        assert fys == ["2024", "2025", "2026"], fys
        # FY2025 comes from its own filing (current year), not from the 2026 filing's prior-year column
        row = next(l for l in lines if l.startswith("B|2025|Game"))
        assert row.split("|")[3] == "4400000000000" and row.split("|")[5] == "2025-03-31", row   # external, from the 2026 filing
        row24 = next(l for l in lines if l.startswith("B|2024|Game"))
        assert row24.split("|")[3] == str(int(4400000000000 * 0.95) + 7000000000), row24          # only a total exists for FY2024

        # --- what the Excel formula does: TEXTSPLIT(|, LF) → FILTER(kind, fy) → name / value pairs
        d = [l.split("|") for l in feed.split("\n") if l]
        sel = [(r[2], float(r[3])) for r in d if r[0] == "B" and r[1] == "2026"]
        assert sel[0] == ("Game & Network Services", 4600000000000.0) and len(sel) == 4
        assert len(feed) < 32767, "WEBSERVICE limit"

        # --- full main() with the fake API
        es.Edinet = lambda key: api
        es.main(["--tickers", "6758.T", "--years", "2"])
        assert (tmp / "data/seg/6758.txt").exists() and "6758" in (tmp / "tickers.txt").read_text()
        # --- --all: every listed company in the index; single-segment → header-only feed; 2nd run downloads nothing
        es.main(["--all", "--years", "2", "--skip-index"])
        one = (tmp / "data/seg/1814.txt").read_text(encoding="utf-8")
        assert one.startswith("#|1814|ソニーグループ株式会社|IFRS|JPY|single segment — consolidated totals"), one
        rows1 = [l.split("|") for l in one.splitlines()[1:]]
        assert rows1 == [["B", "2025", "Total (single segment)", "12000000000000", "1200000000000", "2025-03-31"],
                         ["B", "2026", "Total (single segment)", "12957100000000", "1400000000000", "2026-03-31"]], rows1
        st = es.load_state()
        assert st["1814"]["status"] == "single" and st["6758"]["status"] == "ok", st
        # totals picker unit check: plain context only, summary / ordinary-income elements ignored
        t = es.consolidated_totals([("NetSales", "CurrentYearDuration", 5.0, "JPY"), ("NetSalesSummaryOfBusinessResults", "CurrentYearDuration", 9.0, "JPY"),
                                    ("OrdinaryIncome", "CurrentYearDuration", 3.0, "JPY"), ("OperatingIncome", "CurrentYearDuration", 2.0, "JPY"),
                                    ("NetSales", "CurrentYearDuration_NonConsolidatedMember", 4.0, "JPY")],
                                   {"CurrentYearDuration": [], "CurrentYearDuration_NonConsolidatedMember": [("ConsolidatedOrNonConsolidatedAxis", "NonConsolidatedMember")]})
        assert t["CurrentYearDuration"] == {"revenue": 5.0, "profit": 2.0, "basis": "consolidated", "rev_el": "NetSales", "profit_el": "OperatingIncome"}, t
        t = es.consolidated_totals([("NetSales", "CurrentYearDuration_NonConsolidatedMember", 4.0, "JPY")],
                                   {"CurrentYearDuration_NonConsolidatedMember": [("ConsolidatedOrNonConsolidatedAxis", "NonConsolidatedMember")]})
        assert t["CurrentYearDuration"]["basis"] == "non-consolidated" and t["CurrentYearDuration"]["profit"] is None, t
        n = api.downloads
        es.main(["--all", "--years", "2", "--skip-index"])
        assert api.downloads == n, "up-to-date companies must not be downloaded again"
        assert "companies built: 2/2" in (tmp / "data/seg/_status.txt").read_text(encoding="utf-8")
        assert list((tmp / "data/cache/parsed").glob("*.json.gz")), "compact cache"
        print("\nALL TESTS PASSED")
    finally:
        shutil.rmtree(tmp)


if __name__ == "__main__":
    main()

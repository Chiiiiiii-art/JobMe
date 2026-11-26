"""
Targeted Company Carpet Search unit tests (pure assert-based, offline).
"""
import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
if sys.stdout:
    sys.stdout.reconfigure(encoding="utf-8")

from jobme.bot import ControlPanelView, PipelineState, ScanProgressView, build_scan_report_embed
from jobme.company_scan import (
    CompanyTarget,
    ScanReport,
    build_carpet_rubric,
    build_single_company_target,
    build_tier1_targets,
    company_matches_target,
    get_known_cake_slugs,
    is_internship_job,
    make_carpet_skip_fn,
)
from jobme.db import (
    get_companies_by_tier,
    get_company_qualified_jobs,
    get_connection,
    get_job_status,
    init_db,
    save_evaluation,
    save_job,
    save_profile_fit,
)
from jobme.models import DimensionScore, Job, ScoredJob
from jobme.rubric import parse_rubric_file
from jobme.scrapers.browser_scrapers import AREA_MAP_104, BrowserScraperManager


def test_tier1_target_dedup():
    print("Testing Tier 1 target deduplication...")
    if os.path.exists("jobs.db"):
        targets = build_tier1_targets("jobs.db")
        assert 40 <= len(targets) <= 65, f"Expected ~40-65 deduped Tier 1 targets, got {len(targets)}"
        displays = [t.display_name for t in targets]
        # No g0v mismatched bank should leak into queries/aliases
        for t in targets:
            assert "慶豐" not in t.display_name, f"g0v mismatch leaked into display_name: {t}"
            assert all("慶豐" not in a for a in t.match_aliases), f"g0v mismatch leaked into aliases: {t}"
            assert all("法商" != a for a in t.match_aliases), f"Generic prefix leaked into aliases: {t}"
        # TSMC + tsmc merged into one
        tsmc_hits = [t for t in targets if "tsmc" in [a.lower() for a in t.match_aliases]]
        assert len(tsmc_hits) == 1, f"TSMC should be merged once, got {tsmc_hits}"
        # Google + Google 美商科高 merged into one
        google_hits = [t for t in targets if "google" in [a.lower() for a in t.match_aliases]]
        assert len(google_hits) == 1, f"Google should be merged once, got {google_hits}"
        # Distinct subsidiaries under same holding preserved
        assert any("永豐商業銀行" in d for d in displays), f"Missing 永豐商業銀行 in {displays}"
        assert any("永豐金證券" in d for d in displays), f"Missing 永豐金證券 in {displays}"
        assert any("台灣人壽" in d for d in displays), f"Missing 台灣人壽 in {displays}"
        assert not any(d == "台灣" for d in displays), "Bare '台灣' must never appear as a target"
        print(f"  -> Real jobs.db Tier 1 dedup passed ({len(targets)} targets)!")
    else:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "t.db")
            init_db(db_path)
            with get_connection(db_path) as conn:
                conn.execute("CREATE TABLE company_profiles (name TEXT PRIMARY KEY, official_name TEXT, tier TEXT, is_listed INTEGER, capital_twd REAL, basis TEXT)")
                for n, off in [
                    ("TSMC", "TSMC"),
                    ("tsmc", "tsmc"),
                    ("永豐商業銀行股份有限公司", "永豐商業銀行股份有限公司"),
                    ("永豐金證券股份有限公司", "永豐金證券股份有限公司"),
                    ("星展(台灣)商業銀行股份有限公司", "慶豐商業銀行股份有限公司"),
                ]:
                    conn.execute("INSERT INTO company_profiles VALUES (?, ?, 'Tier 1', 1, 1000, 'test')", (n, off))
                conn.commit()
            targets = build_tier1_targets(db_path)
            assert len(targets) == 4, f"Expected 4 targets, got {len(targets)}"
            assert all("慶豐" not in str(t) for t in targets)
            print("  -> Fallback temp DB Tier 1 dedup passed!")


def test_single_company_target_and_matching():
    print("Testing single-company target & matching boundaries...")
    t_nv = build_single_company_target("NVIDIA")
    assert "NVIDIA" in t_nv.search_queries
    assert any("輝達" in a for a in t_nv.match_aliases), f"Expected 輝達 alias: {t_nv.match_aliases}"

    t_multi = build_single_company_target("Google, 科高")
    assert company_matches_target("Google 美商科高國際有限公司", t_multi)
    assert company_matches_target("Google Taiwan", t_multi)
    assert not company_matches_target("Googolplex Tech", t_multi)

    t_umc = CompanyTarget("聯電 (UMC)", ["聯電", "UMC"], ["聯電", "聯華電子", "umc"])
    assert company_matches_target("UMC 聯華電子股份有限公司", t_umc)
    assert company_matches_target("UMC", t_umc)
    assert not company_matches_target("Document Processing Co.", t_umc), "ASCII word-boundary must reject 'document'"
    assert not company_matches_target("SUMCO Taiwan", t_umc), "ASCII word-boundary must reject 'sumco'"

    t_bosch = CompanyTarget("BOSCH", ["BOSCH"], ["bosch", "博世"])
    assert company_matches_target("BOSCH_台灣羅伯特博世股份有限公司", t_bosch)
    print("  -> Target building & matching passed!")


def test_internship_filter_and_carpet_rubric():
    print("Testing internship detection & carpet rubric stripping...")
    j_intern_zh = Job("104", "1", "資料工程實習生", "聯發科", "新竹市", "時薪 250", "https://example.com/1")
    j_intern_en = Job("cake", "2", "Summer Data Science Intern", "Google", "台北市", "面議", "https://example.com/2")
    j_coop = Job("cake", "3", "Software Co-op Student", "NVIDIA", "台北市", "面議", "https://example.com/3")
    j_internal = Job("104", "4", "Internal Audit Specialist", "星展銀行", "台北市", "面議", "https://example.com/4")
    j_intl = Job("104", "5", "International Business Manager", "華碩", "台北市", "面議", "https://example.com/5")
    j_inet = Job("104", "6", "Internet Network Engineer", "中華電信", "台北市", "面議", "https://example.com/6")

    assert is_internship_job(j_intern_zh, False)
    assert is_internship_job(j_intern_en, False)
    assert is_internship_job(j_coop, False)
    assert not is_internship_job(j_internal, False), "Must reject Internal Audit"
    assert not is_internship_job(j_intl, False), "Must reject International"
    assert not is_internship_job(j_inet, False), "Must reject Internet"
    assert is_internship_job(j_internal, True), "Native intern filter always passes"

    base_cfg = parse_rubric_file("config/rubric.md" if os.path.exists("config/rubric.md") else "rubric.example.md")
    carpet_cfg = build_carpet_rubric(base_cfg)
    assert carpet_cfg.keywords == []
    assert carpet_cfg.job_categories == []
    assert carpet_cfg.districts == []
    assert "jobcat" not in carpet_cfg.platforms.get("104", {}).get("params", {})
    assert "area" not in carpet_cfg.platforms.get("104", {}).get("params", {})
    assert "d0" not in carpet_cfg.platforms.get("1111", {}).get("params", {})
    assert carpet_cfg.regions == base_cfg.regions
    assert carpet_cfg.exclude_keywords == base_cfg.exclude_keywords

    # Verify Hsinchu 104 area codes
    assert AREA_MAP_104["新竹市"] == "6001006000"
    assert AREA_MAP_104["新竹縣"] == "6001006000"
    batches = BrowserScraperManager()._get_104_area_batches(carpet_cfg, None)
    flat_codes = [c for b in batches for c in b.split(",") if c]
    if "新竹市" in [r.replace("臺", "台") for r in carpet_cfg.regions]:
        assert "6001006000" in flat_codes, f"Expected Hsinchu 6001006000 in {flat_codes}"
        assert len(flat_codes) == len(set(flat_codes)), f"Duplicate area codes found: {flat_codes}"
    print("  -> Internship detection & carpet rubric passed!")


def test_db_skip_policy_and_existing_qualified():
    print("Testing DB skip policy & existing qualified query...")
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "scan_test.db")
        init_db(db_path)

        j_eval = Job("104", "j1", "AI 實習生", "聯發科技股份有限公司", "新竹市", "時薪 260", "https://104.com.tw/job/j1")
        j_s1rej = Job("104", "j2", "行政工讀實習生", "聯發科技股份有限公司", "新竹市", "時薪 200", "https://104.com.tw/job/j2")
        j_hard = Job("104", "j3", "硬體實習生", "聯發科技股份有限公司", "新竹市", "時薪 250", "https://104.com.tw/job/j3")
        j_pend2 = Job("yourator", "j4", "後端實習生", "MediaTek 聯發科技", "台北市", "面議", "https://yourator.co/jobs/j4")

        save_job(j_eval, status="pending_stage1", db_path=db_path)
        save_evaluation(
            ScoredJob(
                job=j_eval,
                total_score=88.0,
                is_qualified=True,
                dimension_scores=[DimensionScore("企業權威性", 45, 45, 1.0, {0: 1.0}, [0, 15, 30, 45])],
            ),
            db_path=db_path,
        )
        save_job(j_s1rej, status="pending_stage1", db_path=db_path)
        save_profile_fit(j_s1rej, "unrelated", 0.95, db_path=db_path)
        save_job(j_hard, status="hard_rejected", db_path=db_path)
        save_job(j_pend2, status="pending_stage2", db_path=db_path)

        assert get_job_status("104", "j1", db_path) == "evaluated"
        assert get_job_status("104", "j2", db_path) == "stage1_rejected"
        assert get_job_status("104", "j3", db_path) == "hard_rejected"
        assert get_job_status("yourator", "j4", db_path) == "pending_stage2"
        assert get_job_status("104", "unknown", db_path) is None

        skip_normal = make_carpet_skip_fn(db_path, force=False)
        assert skip_normal("104", "j1") is True
        assert skip_normal("104", "j2") is True
        assert skip_normal("104", "j3") is False
        assert skip_normal("yourator", "j4") is False
        assert skip_normal("104", "new_id") is False

        skip_force = make_carpet_skip_fn(db_path, force=True)
        assert skip_force("104", "j1") is False
        assert skip_force("104", "j2") is False

        t_mtk = build_single_company_target("聯發科", db_path=db_path)
        existing = get_company_qualified_jobs(
            lambda c: company_matches_target(c, t_mtk),
            notify_threshold=75.0,
            db_path=db_path,
        )
        assert len(existing) == 1 and existing[0]["job_id"] == "j1"
        assert get_companies_by_tier("Tier 1", db_path=db_path) == []
    print("  -> DB skip policy & existing qualified passed!")


def test_discord_embeds_and_views():
    print("Testing Discord embed truncation & UI views...")
    dim = [DimensionScore("企業權威性", 45, 45, 1.0, {0: 1.0}, [0, 45])]
    many_qualified = [
        ScoredJob(
            job=Job("104", f"id_{i}", f"資料科學與AI演算法實習生職缺編號_{i:02d}", "台積電股份有限公司", "新竹市", "面議", f"https://www.104.com.tw/job/{i}"),
            total_score=85.0,
            is_qualified=True,
            dimension_scores=dim,
        )
        for i in range(55)
    ]
    below = [
        ScoredJob(
            job=Job("cake", "b1", "QA Intern", "Google", "台北市", "面議", "https://www.cake.me/jobs/b1"),
            total_score=65.0,
            is_qualified=False,
            dimension_scores=dim,
        )
    ]
    report_single = ScanReport(
        mode="single",
        targets_total=1,
        targets_completed=1,
        cancelled=False,
        elapsed_seconds=12.4,
        counts_by_platform={"104": 5, "yourator": 1, "cake": 2, "1111": 0, "yes123": 0},
        failed_platforms=[],
        total_scraped=8,
        total_skipped_seen=3,
        total_hard_passed=6,
        stage1_passed=4,
        stage1_rejected=2,
        newly_qualified=many_qualified[:2],
        below_threshold_scored=below,
        existing_qualified=[{"platform": "104", "job_id": "old1", "title": "ML Intern", "url": "https://104.com.tw/job/old1", "total_score": 90.0}],
        target_display="Google",
        search_aliases=["Google", "美商科高"],
    )
    emb1 = build_scan_report_embed(report_single)
    assert any("未達通知門檻" in f.name for f in emb1.fields)
    assert any("既有達標紀錄" in f.name for f in emb1.fields)
    assert all(len(f.value) <= 1024 for f in emb1.fields)

    report_batch = ScanReport(
        mode="tier1",
        targets_total=50,
        targets_completed=50,
        cancelled=False,
        elapsed_seconds=320.0,
        counts_by_platform={"104": 80, "yourator": 10, "cake": 15, "1111": 5, "yes123": 2},
        failed_platforms=["1111"],
        total_scraped=112,
        total_skipped_seen=40,
        total_hard_passed=70,
        stage1_passed=58,
        stage1_rejected=12,
        newly_qualified=many_qualified,
        below_threshold_scored=[],
        existing_qualified=[],
        target_display="Tier 1 企業 (50 家)",
        search_aliases=[],
    )
    emb2 = build_scan_report_embed(report_batch)
    assert all(len(f.value) <= 1024 for f in emb2.fields), "All embed fields must stay <= 1024 chars"
    assert not any("未達通知門檻" in f.name for f in emb2.fields)

    st = PipelineState()
    ok, _ = st.request_cancel()
    assert not ok
    st.is_busy = True
    ok, _ = st.request_cancel()
    assert ok and st.cancel_event.is_set()

    async def _check_views():
        cp = ControlPanelView()
        cids = [getattr(c, "custom_id", None) for c in cp.children if getattr(c, "custom_id", None)]
        assert "jobme_btn_scan_company" in cids
        assert "jobme_btn_scan_tier1" in cids
        assert len(cids) == len(set(cids)), f"Duplicate custom_id found: {cids}"
        sp = ScanProgressView()
        assert any(getattr(c, "custom_id", None) == "jobme_btn_stop_scan" for c in sp.children)

    asyncio.run(_check_views())
    print("  -> Discord embeds & views passed!")


def test_cake_company_ssr_and_yes123_queries():
    print("Testing Cake companyJobSearch SSR parsing, slug resolution & Yes123 clean queries...")
    import json
    from bs4 import BeautifulSoup
    from unittest.mock import MagicMock, patch
    from jobme.scrapers.yes123 import scrape_yes123_for_company

    # 1. Cake companyJobSearch SSR + pageProps.company fallback
    nd = {
        "props": {
            "pageProps": {
                "company": {"name": "Google"},
                "initialState": {
                    "companyJobSearch": {
                        "entityByPathId": {
                            "g-intern-1": {
                                "path": "g-intern-1",
                                "title": "Software Engineering Intern",
                                "job_types": "internship",
                                "locations": ["台北市, 台灣"],
                            }
                        }
                    }
                },
            }
        }
    }
    html = (
        f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(nd)}</script>'
        f'<div><a href="/companies/Google/jobs/g-intern-1">Software Engineering Intern</a></div></html>'
    )
    parsed = BrowserScraperManager._parse_cake_soup(BeautifulSoup(html, "html.parser"))
    assert len(parsed) == 1
    assert parsed[0].company == "Google"
    assert "internship" in parsed[0].tags
    assert is_internship_job(parsed[0], from_native_intern_filter=False)

    # 2. Cake slug resolution from CAKE_SLUG_MAP and DB
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "slugs.db")
        init_db(db_path)
        save_job(
            Job("cake", "j1", "SWE Intern", "Google 美商科高", "台北市", "面議", "https://www.cake.me/companies/Google/jobs/j1"),
            db_path=db_path,
        )
        t_google = build_single_company_target("Google", db_path=db_path)
        t_tsmc = build_single_company_target("台積電", db_path=db_path)
        resolved = get_known_cake_slugs([t_google, t_tsmc], db_path=db_path)
        slugs = [s for _t, s in resolved]
        assert "Google" in slugs and "tsmc" in slugs, f"Expected Google and tsmc slugs, got {slugs}"

    # 3. Yes123 queries must NOT append space + "實習" (Yes123 treats space as OR)
    captured_params = []
    mock_resp = MagicMock(status_code=200, text="<html></html>")
    with patch("jobme.scrapers.yes123.requests.Session.get", side_effect=lambda _u, params=None, **_kw: captured_params.append(params) or mock_resp):
        scrape_yes123_for_company(CompanyTarget("星展", ["星展", "DBS"], ["星展", "dbs"]), build_carpet_rubric(parse_rubric_file("rubric.example.md")))
    assert captured_params, "Expected Yes123 requests to be issued"
    for p in captured_params:
        assert " " not in p["find_key1"], f"Yes123 query must not contain space OR-polluter: {p['find_key1']}"
        assert not any(k.startswith("find_work_mode") for k in p), f"Yes123 must not set find_work_mode: {p}"
    print("  -> Cake SSR/slug & Yes123 clean queries passed!")


if __name__ == "__main__":
    test_tier1_target_dedup()
    test_single_company_target_and_matching()
    test_internship_filter_and_carpet_rubric()
    test_db_skip_policy_and_existing_qualified()
    test_discord_embeds_and_views()
    test_cake_company_ssr_and_yes123_queries()
    print("\n🎉 ALL COMPANY SCAN TESTS PASSED!")


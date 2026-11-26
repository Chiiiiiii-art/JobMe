from __future__ import annotations

import copy
from dataclasses import dataclass, field
import logging
import os
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .company_enricher import CompanyEnricher, FINANCIAL_HOLDINGS, TAIWAN_50
from .db import (
    DEFAULT_DB_PATH,
    get_companies_by_tier,
    get_company_qualified_jobs,
    get_job_status,
    init_db,
    mark_notified,
    save_evaluation,
    save_job,
    save_profile_fit,
)
from .detail_fetcher import JobDetailFetcher
from .exporter import append_profile_fit_to_csv, append_scored_jobs_to_csv
from .jev import JevClient, JevFatalError
from .models import Job, ScoredJob
from .notifier import DiscordNotifier
from .rubric import RubricConfig, filter_job_hard
from .translator import JobTranslator, TranslationFatalError

logger = logging.getLogger("jobme.company_scan")

DEFAULT_PLATFORMS = ["104", "yourator", "cake", "1111", "yes123"]

# Slug -> (canonical key, display_name, search_queries, match_aliases)
CAKE_SLUG_MAP: Dict[str, tuple[str, str, List[str], List[str]]] = {
    "tsmc": ("tsmc", "台積電 (TSMC)", ["台積電", "TSMC"], ["台積電", "台灣積體電路", "tsmc"]),
    "mediatek": ("mediatek", "聯發科技 (MediaTek)", ["聯發科", "MediaTek"], ["聯發科", "聯發科技", "mediatek"]),
    "micron-technology": ("micron", "美光 (Micron)", ["Micron", "美光"], ["美光", "micron", "micron technology"]),
    "umc": ("umc", "聯電 (UMC)", ["聯電", "UMC"], ["聯電", "聯華電子", "umc"]),
    "bank-sinopac": ("永豐商業銀行", "永豐商業銀行", ["永豐商業銀行", "永豐銀行"], ["永豐商業銀行", "永豐銀行", "bank-sinopac"]),
    "cathay-united-bank": ("國泰世華商業銀行", "國泰世華商業銀行", ["國泰世華"], ["國泰世華", "cathay-united-bank", "cathay united bank"]),
    "yuanta-tw": ("yuanta_fh", "元大金控", ["元大金控", "元大"], ["元大金控", "元大金融控股", "元大", "yuanta", "yuanta-tw"]),
}

# Bilingual brand groups so single-company and batch queries cover English & Chinese postings.
BILINGUAL_GROUPS: List[tuple[str, List[str], List[str]]] = [
    ("tsmc", ["台積電", "TSMC"], ["台積電", "台灣積體電路", "台灣積體電路製造", "tsmc"]),
    ("mediatek", ["聯發科", "MediaTek"], ["聯發科", "聯發科技", "mediatek"]),
    ("micron", ["Micron", "美光"], ["美光", "micron", "micron technology"]),
    ("umc", ["聯電", "UMC"], ["聯電", "聯華電子", "umc"]),
    ("google", ["Google", "美商科高"], ["google", "科高", "美商科高"]),
    ("nvidia", ["NVIDIA", "輝達"], ["nvidia", "輝達"]),
    ("intel", ["Intel", "英特爾"], ["intel", "英特爾"]),
    ("bosch", ["BOSCH", "羅伯特博世"], ["bosch", "博世", "羅伯特博世"]),
    ("siemens", ["西門子", "SIEMENS"], ["西門子", "siemens"]),
    ("deloitte", ["勤業眾信", "Deloitte"], ["勤業眾信", "deloitte"]),
    ("advantech", ["研華", "Advantech"], ["研華", "advantech"]),
    ("inventec", ["英業達", "Inventec"], ["英業達", "inventec"]),
    ("liteon", ["光寶科技", "LITEON"], ["光寶", "光寶科技", "liteon"]),
    ("starlux", ["星宇航空", "STARLUX"], ["星宇航空", "starlux"]),
    ("delta", ["台達電", "Delta"], ["台達電", "台達電子", "delta"]),
    ("hsbc", ["滙豐", "HSBC"], ["滙豐", "匯豐", "hsbc"]),
    ("dbs", ["星展", "DBS"], ["星展", "dbs"]),
    ("scb", ["渣打", "Standard Chartered"], ["渣打", "standard chartered"]),
    ("schneider", ["施耐德電機", "Schneider"], ["施耐德", "施耐德電機", "schneider"]),
    ("infineon", ["英飛凌", "Infineon"], ["英飛凌", "infineon"]),
    ("lam", ["科林研發", "Lam Research"], ["科林研發", "lam research"]),
    ("dassault", ["達梭系統", "Dassault"], ["達梭系統", "dassault"]),
    ("ti", ["德州儀器", "Texas Instruments"], ["德州儀器", "texas instruments"]),
    ("foxconn", ["鴻海", "鴻海精密"], ["鴻海", "鴻海精密", "foxconn"]),
    ("wistron", ["緯創", "Wistron"], ["緯創", "緯創資通", "wistron"]),
    ("compal", ["仁寶", "Compal"], ["仁寶", "仁寶電腦", "compal"]),
    ("itri", ["工研院", "工業技術研究院"], ["工研院", "工業技術研究院", "itri"]),
    ("mercedes", ["台灣賓士", "Mercedes-Benz"], ["台灣賓士", "賓士", "mercedes-benz"]),
    ("7eleven", ["統一超商", "7-ELEVEN"], ["統一超商", "7-eleven"]),
    ("cathay_fh", ["國泰金控"], ["國泰金控", "國泰金融控股", "cathay financial"]),
    ("yuanta_fh", ["元大金控", "元大"], ["元大金控", "元大金融控股", "yuanta", "yuanta-tw"]),
    ("fubon_fh", ["富邦金控"], ["富邦金控", "富邦金融控股", "富邦"]),
    ("microsoft", ["微軟", "Microsoft"], ["微軟", "台灣微軟", "microsoft"]),
    ("asml", ["ASML", "艾司摩爾"], ["asml", "艾司摩爾"]),
    ("amazon", ["Amazon", "AWS"], ["amazon", "aws", "亞馬遜"]),
]

LEGAL_SUFFIXES = [
    "股份有限公司台灣分公司",
    "有限公司台灣分公司",
    "管理顧問股份有限公司",
    "實業股份有限公司",
    "企業股份有限公司",
    "股份有限公司",
    "有限公司",
    "台灣分公司",
    "辦事處",
]

GENERIC_NON_BRAND_PREFIXES = {"法商", "美商", "日商", "德商", "英商", "港商", "新加坡商", "台灣", "臺灣"}

INTERN_TITLE_RE = re.compile(
    r"實習|(?<![a-z])intern(?:s|ship)?(?![a-z])|(?<![a-z])co-?op(?![a-z])",
    re.IGNORECASE,
)


@dataclass
class CompanyTarget:
    display_name: str
    search_queries: List[str]
    match_aliases: List[str]
    source_names: List[str] = field(default_factory=list)


@dataclass
class ScanReport:
    mode: str  # "single" | "tier1"
    targets_total: int
    targets_completed: int
    cancelled: bool
    elapsed_seconds: float
    counts_by_platform: Dict[str, int]
    failed_platforms: List[str]
    total_scraped: int
    total_skipped_seen: int
    total_hard_passed: int
    stage1_passed: int
    stage1_rejected: int
    newly_qualified: List[ScoredJob]
    below_threshold_scored: List[ScoredJob]
    existing_qualified: List[dict]
    target_display: str
    search_aliases: List[str]
    degradations: List[str] = field(default_factory=list)


def normalize_company_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("臺", "台").strip().lower())


def _has_cjk(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text))


def _dedupe_str_list(items: List[str]) -> List[str]:
    out: List[str] = []
    seen = set()
    for item in items:
        clean = (item or "").strip()
        if not clean:
            continue
        key = normalize_company_text(clean)
        if key not in seen:
            seen.add(key)
            out.append(clean)
    return out


def _strip_legal_suffix(name: str) -> str:
    cur = name.strip()
    for sfx in LEGAL_SUFFIXES:
        if cur.endswith(sfx) and len(cur) > len(sfx):
            cur = cur[: -len(sfx)].strip()
            break
    return cur


def _extract_clean_brand_from_db_name(raw_name: str) -> tuple[str, List[str], List[str]]:
    """
    Clean noisy platform company string from company_profiles.name (never using official_name).
    Returns (canonical_key, queries, aliases).
    """
    raw = (raw_name or "").strip()
    raw_lower = raw.lower()
    if raw_lower in CAKE_SLUG_MAP:
        ckey, _disp, queries, aliases = CAKE_SLUG_MAP[raw_lower]
        return ckey, list(queries), list(aliases)

    # Strip trailing platform descriptions after full-width/half-width pipe (e.g. "｜銀行", "｜水泥製品相關製造")
    # Preserve multi-subsidiary holding lists only as aliases.
    pipe_parts = [p.strip() for p in re.split(r"\s*[|｜]\s*", raw) if p.strip()]
    base = pipe_parts[0] if pipe_parts else raw
    extra_aliases: List[str] = []
    for pp in pipe_parts[1:]:
        if len(pp) >= 3 and not any(k in pp for k in ("相關製造", "銀行", "保險")) or "凱基" in pp or "資本" in pp:
            extra_aliases.append(pp)

    # Handle underscore prefix like "中信金控_台灣人壽保險股份有限公司" or "Advantech_研華股份有限公司"
    if "_" in base:
        left, right = [p.strip() for p in base.split("_", 1)]
        # Keep right legal entity (subsidiary) as primary; left English/group as alias if non-holding or English
        if right.lower().startswith("hsbc"):
            core = left
            extra_aliases.append(right)
        elif left and right:
            core = right
            if left not in GENERIC_NON_BRAND_PREFIXES and not left.endswith("金控") and not left.endswith("集團"):
                extra_aliases.append(left)
        else:
            core = right or left
    else:
        core = base

    # Strip parenthetical notes like "(鴻海)", "(中國信託)", "(永豐銀行/永豐金證券/永豐金租賃)"
    paren_items = re.findall(r"[\(（]([^\)）]+)[\)）]", core)
    core_no_paren = re.sub(r"[\(（][^\)）]+[\)）]", "", core).strip()
    for pi in paren_items:
        pi_clean = pi.strip()
        if (
            pi_clean
            and pi_clean not in GENERIC_NON_BRAND_PREFIXES
            and "/" not in pi_clean
            and len(pi_clean) >= 2
        ):
            extra_aliases.append(pi_clean)

    # Handle inline English suffix like "台達電子工業股份有限公司 _DELTA ELECTRONICS INC." or "國泰金控 Cathay Financial Holdings"
    core_no_paren = re.sub(r"\s+_.*$", "", core_no_paren).strip()
    short_brand = _strip_legal_suffix(core_no_paren)
    short_brand = re.sub(r"\s+(?:INC\.?|CORP\.?|LTD\.?)$", "", short_brand, flags=re.IGNORECASE).strip()

    # Check bilingual group match against all tokens
    probe_tokens = _dedupe_str_list([raw, core_no_paren, short_brand] + extra_aliases)
    for gkey, g_queries, g_aliases in BILINGUAL_GROUPS:
        for tok in probe_tokens:
            tok_n = normalize_company_text(tok)
            for ga in g_aliases:
                ga_n = normalize_company_text(ga)
                if tok_n == ga_n or (len(ga_n) >= 2 and _has_cjk(ga_n) and ga_n in tok_n) or (
                    not _has_cjk(ga_n) and re.search(rf"(?<![a-z0-9]){re.escape(ga_n)}(?![a-z0-9])", tok_n)
                ):
                    return gkey, list(g_queries), _dedupe_str_list(g_aliases + [short_brand] + extra_aliases)

    # Generic fallback normalization
    display = short_brand or core_no_paren or raw
    # Remove trailing "Taiwan" / English subtitle after CJK name if space-separated
    cjk_m = re.match(r"^([\u4e00-\u9fff]+)\s+[A-Za-z].*$", display)
    base_name = cjk_m.group(1) if cjk_m else display
    queries = [base_name, display] if cjk_m else [display]
    # Add short consumer-friendly alias for banks/holdings (e.g. "永豐商業銀行" -> also match "永豐銀行", "台灣人壽保險" -> "台灣人壽")
    if base_name.endswith("商業銀行") and len(base_name) > 4:
        extra_aliases.append(base_name[:-4] + "銀行")
    elif base_name.endswith("人壽保險") and len(base_name) > 4:
        extra_aliases.append(base_name[:-2])
    elif base_name.endswith("金融控股") and len(base_name) > 4:
        extra_aliases.append(base_name[:-4] + "金控")

    aliases = _dedupe_str_list([display, core_no_paren] + ([base_name] if cjk_m else []) + extra_aliases)
    canonical_key = normalize_company_text(base_name)
    return canonical_key, _dedupe_str_list(queries)[:2], aliases


def build_tier1_targets(db_path: str = DEFAULT_DB_PATH) -> List[CompanyTarget]:
    """
    Build deduplicated CompanyTarget list from Tier 1 entries in company_profiles.
    Uses only company_profiles.name to avoid g0v official_name mismatches.
    """
    rows = get_companies_by_tier("Tier 1", db_path=db_path)
    grouped: Dict[str, CompanyTarget] = {}

    for row in rows:
        raw_name = (row.get("name") or "").strip()
        if not raw_name:
            continue
        ckey, queries, aliases = _extract_clean_brand_from_db_name(raw_name)
        if ckey in grouped:
            existing = grouped[ckey]
            existing.search_queries = _dedupe_str_list(existing.search_queries + queries)[:2]
            existing.match_aliases = _dedupe_str_list(existing.match_aliases + aliases)
            if raw_name not in existing.source_names:
                existing.source_names.append(raw_name)
        else:
            # Prefer clean short display name (keep Google / BOSCH primary if queries[0] is English brand)
            disp = queries[0] if queries else raw_name
            if len(queries) >= 2 and _has_cjk(queries[0]) and not _has_cjk(queries[1]):
                disp = f"{queries[0]} ({queries[1]})"
            elif len(queries) >= 2 and not _has_cjk(queries[0]) and _has_cjk(queries[1]):
                if queries[0].lower() in ("google", "bosch"):
                    disp = f"{queries[0]} ({queries[1]})"
                else:
                    disp = f"{queries[1]} ({queries[0]})"
            grouped[ckey] = CompanyTarget(
                display_name=disp,
                search_queries=_dedupe_str_list(queries)[:2],
                match_aliases=_dedupe_str_list(aliases),
                source_names=[raw_name],
            )

    return sorted(grouped.values(), key=lambda t: t.display_name)


def build_single_company_target(raw_input: str, db_path: str = DEFAULT_DB_PATH) -> CompanyTarget:
    """
    Parse user-supplied company name (comma/slash separated aliases supported)
    and expand known bilingual aliases from built-in table and company_profiles.
    """
    parts = [p.strip() for p in re.split(r"[,，/|｜]+", raw_input or "") if p.strip()]
    if not parts:
        raise ValueError("企業名稱不可為空")

    queries: List[str] = list(parts)
    aliases: List[str] = list(parts)

    # Strip legal suffixes for cleaner search queries if user pasted full legal name
    for p in list(parts):
        stripped = _strip_legal_suffix(p)
        if stripped and stripped != p:
            queries.append(stripped)
            aliases.append(stripped)

    # Match against bilingual brand table
    for p in list(aliases):
        p_norm = normalize_company_text(p)
        for _gkey, g_queries, g_aliases in BILINGUAL_GROUPS:
            if any(
                p_norm == normalize_company_text(ga)
                or (len(p_norm) >= 2 and _has_cjk(p_norm) and p_norm in normalize_company_text(ga))
                or (not _has_cjk(p_norm) and re.search(rf"(?<![a-z0-9]){re.escape(p_norm)}(?![a-z0-9])", normalize_company_text(ga)))
                for ga in g_aliases
            ):
                queries.extend(g_queries)
                aliases.extend(g_aliases)

    # Also match against DB company_profiles.name (never official_name)
    try:
        init_db(db_path)
        from .db import get_connection
        with get_connection(db_path) as conn:
            tbl = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='company_profiles'").fetchone()
            if tbl:
                for p in parts:
                    cur = conn.execute("SELECT name FROM company_profiles WHERE lower(name) LIKE ?", (f"%{p.lower()}%",))
                    for r in cur.fetchall():
                        _, db_q, db_a = _extract_clean_brand_from_db_name(r["name"])
                        aliases.extend(db_a)
                        if len(queries) < 2:
                            queries.extend(db_q)
    except Exception:
        pass

    # Also check TAIWAN_50 / FINANCIAL_HOLDINGS for short/long variants
    for kw in list(aliases):
        for ref_set in (TAIWAN_50, FINANCIAL_HOLDINGS):
            for entry in ref_set:
                if kw in entry or entry in kw:
                    aliases.append(entry)

    clean_queries = _dedupe_str_list(queries)[:2]
    clean_aliases = _dedupe_str_list(aliases)
    return CompanyTarget(
        display_name=parts[0],
        search_queries=clean_queries,
        match_aliases=clean_aliases,
        source_names=parts,
    )


def company_matches_target(job_company: str, target: CompanyTarget) -> bool:
    """Verify job.company belongs to target aliases using CJK substring or ASCII word-boundary match."""
    comp_norm = normalize_company_text(job_company)
    if not comp_norm or comp_norm in ("未知公司", "未知企業"):
        return False

    for alias in target.match_aliases:
        al_norm = normalize_company_text(alias)
        if len(al_norm) < 2:
            continue
        if _has_cjk(al_norm):
            if al_norm in comp_norm:
                return True
        else:
            if re.search(rf"(?<![a-z0-9]){re.escape(al_norm)}(?![a-z0-9])", comp_norm):
                return True
    return False


def is_internship_job(job: Job, from_native_intern_filter: bool = False) -> bool:
    """Pass jobs from native intern filters, or verify title/tags indicate an internship."""
    if from_native_intern_filter:
        return True
    if INTERN_TITLE_RE.search(job.title or ""):
        return True
    for tag in (job.tags or []):
        if INTERN_TITLE_RE.search(str(tag)):
            return True
    return False


def build_carpet_rubric(config: RubricConfig) -> RubricConfig:
    """
    Clone RubricConfig for carpet search:
    - Strip job-category filters (104 jobcat/area/url, 1111 d0, job_categories) and keywords/districts.
    - Keep regions, exclude_keywords, max_age_days, scoring thresholds, and dimensions intact.
    """
    cfg = copy.deepcopy(config)
    cfg.keywords = []
    cfg.job_categories = []
    cfg.districts = []

    if isinstance(cfg.platforms, dict):
        p104 = cfg.platforms.get("104")
        if isinstance(p104, dict):
            p104.pop("url", None)
            params = p104.get("params")
            if isinstance(params, dict):
                for k in ("jobcat", "category", "area"):
                    params.pop(k, None)

        p1111 = cfg.platforms.get("1111")
        if isinstance(p1111, dict):
            params1111 = p1111.get("params")
            if isinstance(params1111, dict):
                params1111.pop("d0", None)

    return cfg


def get_known_cake_slugs(targets: List[CompanyTarget], db_path: str = DEFAULT_DB_PATH) -> List[tuple[CompanyTarget, str]]:
    """Resolve known Cake company URL slugs for targets from CAKE_SLUG_MAP and jobs.db."""
    # Reverse map canonical slug per alias from CAKE_SLUG_MAP
    slug_entries: List[tuple[str, str]] = []
    for slug, (_ckey, _disp, _q, aliases) in CAKE_SLUG_MAP.items():
        for a in aliases:
            slug_entries.append((a, slug))

    # Also read distinct (company, slug) pairs already observed in jobs.db
    try:
        init_db(db_path)
        from .db import get_connection
        with get_connection(db_path) as conn:
            rows = conn.execute("SELECT DISTINCT company, url FROM jobs WHERE platform = 'cake'").fetchall()
            for r in rows:
                m = re.search(r"/companies/([^/]+)/jobs/", r["url"] or "")
                if m:
                    slug = m.group(1)
                    if r["company"]:
                        slug_entries.append((r["company"], slug))
                    slug_entries.append((slug, slug))
    except Exception:
        pass

    resolved: List[tuple[CompanyTarget, str]] = []
    seen_pairs = set()
    for target in targets:
        for comp_hint, slug in slug_entries:
            if company_matches_target(comp_hint, target):
                pair_key = (target.display_name, slug.lower())
                if pair_key not in seen_pairs:
                    seen_pairs.add(pair_key)
                    resolved.append((target, slug))
    return resolved


def make_carpet_skip_fn(db_path: str = DEFAULT_DB_PATH, force: bool = False) -> Callable[[str, str], bool]:
    """
    Skip only jobs already evaluated or rejected at Stage 1, unless force=True.
    Allows new jobs, pending jobs, and previously hard_rejected jobs to be re-checked.
    """
    if force:
        return lambda _platform, _job_id: False

    def _should_skip(platform: str, job_id: str) -> bool:
        status = get_job_status(platform, str(job_id), db_path=db_path)
        return status in ("evaluated", "stage1_rejected")

    return _should_skip


def run_company_scan(
    mode: str,
    targets: List[CompanyTarget],
    config: RubricConfig,
    rubric_file: str,
    db_path: str = DEFAULT_DB_PATH,
    profile_path: Optional[str] = None,
    active_platforms: Optional[List[str]] = None,
    force: bool = False,
    dry_run: bool = False,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
    notifier: Optional[DiscordNotifier] = None,
) -> ScanReport:
    """
    Execute full 5-platform targeted company carpet search and run Stage 1 + Stage 2 evaluation.
    """
    start_ts = time.time()
    init_db(db_path)
    notifier = notifier or DiscordNotifier()
    carpet_config = build_carpet_rubric(config)
    raw_skip_fn = make_carpet_skip_fn(db_path=db_path, force=force)
    skipped_seen_keys = set()

    def should_skip_fn(platform: str, job_id: str) -> bool:
        if raw_skip_fn(platform, job_id):
            skipped_seen_keys.add((platform, str(job_id)))
            return True
        return False
    single_mode = mode == "single"

    platforms_list = [p.strip().lower() for p in (active_platforms or DEFAULT_PLATFORMS) if p.strip()]
    if "all" in platforms_list:
        platforms_list = list(DEFAULT_PLATFORMS)

    counts_by_platform: Dict[str, int] = {p: 0 for p in platforms_list}
    failed_platforms: List[str] = []

    def _emit(msg: str) -> None:
        if progress_cb:
            try:
                progress_cb(msg)
            except Exception:
                pass

    def _is_cancelled() -> bool:
        return bool(cancel_event and cancel_event.is_set())

    # Load & translate candidate profile once
    profile_candidates = [profile_path] if profile_path else [
        "config/profile.md", "profile.md", "config/profile.example.md", "profile.example.md"
    ]
    resolved_profile = next((f for f in profile_candidates if f and os.path.exists(f)), None)
    profile_text = ""
    if resolved_profile:
        with open(resolved_profile, "r", encoding="utf-8") as f:
            profile_text = f.read()

    translator = JobTranslator(notifier=notifier)
    profile_en = translator.translate_text(profile_text) if profile_text else ""

    scraped_jobs: List[Job] = []
    seen_batch_keys = set()
    targets_completed = 0

    def _collect(jobs_batch: List[Job]) -> None:
        for j in jobs_batch:
            k = (j.platform, str(j.job_id))
            if k not in seen_batch_keys:
                seen_batch_keys.add(k)
                scraped_jobs.append(j)
                counts_by_platform[j.platform] = counts_by_platform.get(j.platform, 0) + 1

    # 1. HTTP API platforms: Yourator & Yes123
    from .scrapers.yourator import scrape_yourator_for_company
    from .scrapers.yes123 import scrape_yes123_for_company
    from .scrapers.browser_scrapers import BrowserScraperManager

    max_http_pages = 3 if single_mode else 2
    for idx, target in enumerate(targets, 1):
        if _is_cancelled():
            break
        _emit(f"🔍 [HTTP 站 {idx}/{len(targets)}] 掃描 `{target.display_name}` (Yourator / Yes123)...")

        if "yourator" in platforms_list and config.platforms.get("yourator", {}).get("enabled", True):
            try:
                _collect(scrape_yourator_for_company(target, carpet_config, should_skip_fn, max_pages=max_http_pages))
            except Exception as e:
                logger.warning(f"[CarpetScan][Yourator] {target.display_name} 失敗: {e}")
                if "Yourator" not in failed_platforms:
                    failed_platforms.append("Yourator")

        if _is_cancelled():
            break

        if "yes123" in platforms_list and config.platforms.get("yes123", {}).get("enabled", True):
            try:
                _collect(scrape_yes123_for_company(target, carpet_config, should_skip_fn, max_pages=max_http_pages))
            except Exception as e:
                logger.warning(f"[CarpetScan][Yes123] {target.display_name} 失敗: {e}")
                if "Yes123" not in failed_platforms:
                    failed_platforms.append("Yes123")

        targets_completed = idx

    # 2. Browser platforms: 104 / Cake / 1111 in a single shared Playwright context
    browser_plats = [p for p in ("104", "cake", "1111") if p in platforms_list and config.platforms.get(p, {}).get("enabled", True)]
    if browser_plats and not _is_cancelled():
        try:
            browser_mgr = BrowserScraperManager(headless=True, notifier=notifier)
            b_jobs, b_counts, b_failed, b_completed = browser_mgr.scrape_companies(
                targets=targets,
                config=carpet_config,
                should_skip_fn=should_skip_fn,
                active_platforms=browser_plats,
                single_mode=single_mode,
                cancel_event=cancel_event,
                progress_cb=progress_cb,
                db_path=db_path,
            )
            _collect(b_jobs)
            for fp in b_failed:
                if fp not in failed_platforms:
                    failed_platforms.append(fp)
            if b_completed:
                targets_completed = max(targets_completed, b_completed) if single_mode else b_completed
        except Exception as e:
            logger.warning(f"[CarpetScan][Browser] 瀏覽器掃描異常: {e}", exc_info=True)
            for bp in browser_plats:
                label = bp.upper() if bp != "cake" else "Cake"
                if label not in failed_platforms:
                    failed_platforms.append(label)

    # 3. Local hard filter (region + exclude_keywords + max_age; no jobcat/work_mode)
    hard_passed_jobs: List[Job] = []
    stage1_candidates: List[Job] = []
    profile_passed_jobs: List[tuple[Job, str]] = []

    for job in scraped_jobs:
        passed, _reason = filter_job_hard(job, carpet_config)
        if not passed:
            if not dry_run:
                save_job(job, status="hard_rejected", db_path=db_path)
            continue
        hard_passed_jobs.append(job)
        cur_status = None if force else get_job_status(job.platform, str(job.job_id), db_path=db_path)
        if cur_status == "pending_stage2":
            profile_passed_jobs.append((job, "high"))
        else:
            if not dry_run:
                save_job(job, status="pending_stage1", db_path=db_path)
            stage1_candidates.append(job)

    # 4. Stage 1: Profile Fit Gatekeeper
    jev_client = JevClient(notifier=notifier)
    enricher = CompanyEnricher(rubric_path=rubric_file, notifier=notifier)
    detail_fetcher = JobDetailFetcher(db_path=db_path)

    stage1_passed_count = len(profile_passed_jobs)
    stage1_rejected_count = 0

    if profile_en and stage1_candidates and not _is_cancelled():
        for idx, job in enumerate(stage1_candidates, 1):
            if _is_cancelled():
                break
            _emit(f"🧪 [Stage 1 {idx}/{len(stage1_candidates)}] 適配度把關：`{job.title}` @ {job.company}")
            detail_fetcher.fetch_job_detail(job)
            try:
                fit_level, fit_conf, fit_probs = jev_client.evaluate_profile_fit(job, profile_en, dry_run=dry_run)
            except JevFatalError:
                raise
            except Exception as e:
                raise JevFatalError(f"Profile Gatekeeper 評估異常 ({job.title} @ {job.company}): {e}") from e

            if not dry_run:
                save_profile_fit(job, fit_level, fit_conf, fit_probs, db_path=db_path)
                append_profile_fit_to_csv(job, fit_level, fit_conf, fit_probs)

            if fit_level in ("unrelated", "low"):
                stage1_rejected_count += 1
                continue
            stage1_passed_count += 1
            profile_passed_jobs.append((job, fit_level))
    elif not profile_en:
        for job in stage1_candidates:
            profile_passed_jobs.append((job, "unspecified"))
        stage1_passed_count = len(profile_passed_jobs)

    # 5. Stage 2: Enrichment + Translation + Jev Scoring
    newly_qualified: List[ScoredJob] = []
    below_threshold_scored: List[ScoredJob] = []
    all_scored_jobs: List[ScoredJob] = []

    if profile_passed_jobs and not _is_cancelled():
        jobs_for_warmup = [j for j, _ in profile_passed_jobs]
        if not dry_run:
            translator.warmup_translations(jobs_for_warmup, max_workers=2)
            enricher.warmup_companies(jobs_for_warmup, rubric_config=config, max_workers=8)

        try:
            for idx, (job, fit_level) in enumerate(profile_passed_jobs, 1):
                if _is_cancelled():
                    break
                _emit(f"⚖️ [Stage 2 {idx}/{len(profile_passed_jobs)}] 綜合評分：`{job.title}` @ {job.company}")
                detail_fetcher.fetch_job_detail(job)
                company_prof = enricher.enrich_company(job, rubric_config=config)
                english_state = translator.build_english_fact_sheet(
                    job=job,
                    company_profile=company_prof,
                    profile_text=profile_en,
                )
                try:
                    scored = jev_client.evaluate_job(
                        job,
                        config,
                        state=english_state,
                        dry_run=dry_run,
                        company_profile=company_prof,
                        profile_fit=fit_level if fit_level != "unspecified" else None,
                    )
                except JevFatalError:
                    raise
                except Exception as e:
                    raise JevFatalError(f"Jev 評分流程異常 ({job.title} @ {job.company}): {e}") from e

                should_archive = (scored.total_score >= config.base_threshold) or config.save_all_evaluated
                if should_archive:
                    all_scored_jobs.append(scored)
                    if not dry_run:
                        save_evaluation(scored, db_path=db_path)

                if scored.is_qualified:
                    newly_qualified.append(scored)
                    if not dry_run:
                        if notifier.notify_job(scored):
                            mark_notified(job.platform, job.job_id, db_path=db_path)
                else:
                    below_threshold_scored.append(scored)
        except TranslationFatalError:
            raise
        finally:
            if not dry_run and config.export_csv and all_scored_jobs:
                append_scored_jobs_to_csv(all_scored_jobs, "records.csv")

    # 6. Query existing qualified jobs in DB for summary
    def _any_target_matches(comp_name: str) -> bool:
        return any(company_matches_target(comp_name, t) for t in targets)

    new_keys = {(s.job.platform, str(s.job.job_id)) for s in newly_qualified}
    existing_all = get_company_qualified_jobs(
        match_fn=_any_target_matches,
        notify_threshold=config.notify_threshold,
        db_path=db_path,
        limit=25,
    )
    existing_qualified = [
        item for item in existing_all
        if (item["platform"], str(item["job_id"])) not in new_keys
    ]

    degradations: List[str] = []
    if getattr(jev_client, "has_degraded", False):
        degradations.append("Jev 主決策鏈降級 (已切換備援)")
    if getattr(enricher, "has_degraded", False):
        degradations.append("DeepSeek 企業分級降級為資本額推估")
    if getattr(translator, "used_deepseek", False):
        degradations.append("Google 轉譯受限，已降級至 DeepSeek")
    if getattr(translator, "has_degraded", False):
        degradations.append("轉譯異常，降級為原文直通")

    target_display = targets[0].display_name if single_mode and targets else f"Tier 1 企業 ({len(targets)} 家)"
    aliases_preview = targets[0].match_aliases if single_mode and targets else []

    return ScanReport(
        mode=mode,
        targets_total=len(targets),
        targets_completed=targets_completed,
        cancelled=_is_cancelled(),
        elapsed_seconds=round(time.time() - start_ts, 1),
        counts_by_platform=counts_by_platform,
        failed_platforms=failed_platforms,
        total_scraped=len(scraped_jobs),
        total_skipped_seen=len(skipped_seen_keys),
        total_hard_passed=len(hard_passed_jobs),
        stage1_passed=stage1_passed_count,
        stage1_rejected=stage1_rejected_count,
        newly_qualified=newly_qualified,
        below_threshold_scored=below_threshold_scored,
        existing_qualified=existing_qualified,
        target_display=target_display,
        search_aliases=aliases_preview,
        degradations=degradations,
    )

from __future__ import annotations
from datetime import datetime
import json
import logging
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, urlencode
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from ..models import Job
from ..rubric import RubricConfig

logger = logging.getLogger("jobme.scraper.browser")

AREA_MAP_104 = {
    # 台北市
    "台北市": "6001001000",
    "中正區": "6001001001", "大同區": "6001001002", "中山區": "6001001003", "松山區": "6001001004",
    "大安區": "6001001005", "萬華區": "6001001006", "信義區": "6001001007", "士林區": "6001001008",
    "北投區": "6001001009", "內湖區": "6001001010", "南港區": "6001001011", "文山區": "6001001012",
    # 新北市
    "新北市": "6001002000",
    "萬里區": "6001002001", "金山區": "6001002002", "板橋區": "6001002003", "汐止區": "6001002004",
    "深坑區": "6001002005", "石碇區": "6001002006", "瑞芳區": "6001002007", "平溪區": "6001002008",
    "雙溪區": "6001002009", "貢寮區": "6001002010", "新店區": "6001002011", "坪林區": "6001002012",
    "烏來區": "6001002013", "永和區": "6001002014", "中和區": "6001002015", "土城區": "6001002016",
    "三峽區": "6001002017", "樹林區": "6001002018", "鶯歌區": "6001002019", "三重區": "6001002020",
    "新莊區": "6001002021", "泰山區": "6001002022", "林口區": "6001002023", "蘆洲區": "6001002024",
    "五股區": "6001002025", "八里區": "6001002026", "淡水區": "6001002027", "三芝區": "6001002028",
    "石門區": "6001002029",
    # 桃園市
    "桃園市": "6001005000",
    "中壢區": "6001005001", "平鎮區": "6001005002", "龍潭區": "6001005003", "楊梅區": "6001005004",
    "新屋區": "6001005005", "觀音區": "6001005006", "桃園區": "6001005007", "龜山區": "6001005008",
    "八德區": "6001005009", "大溪區": "6001005010", "復興區": "6001005011", "大園區": "6001005012",
    "蘆竹區": "6001005013",
    # 其他縣市 (供地毯搜尋統一 regions 對應)
    "宜蘭縣": "6001003000",
    "基隆市": "6001004000",
    "新竹市": "6001006000",
    "新竹縣": "6001006000",
    "新竹縣市": "6001006000",
    "苗栗縣": "6001007000",
    "台中市": "6001008000",
    "彰化縣": "6001010000",
    "南投縣": "6001011000",
    "雲林縣": "6001012000",
    "嘉義市": "6001013000",
    "嘉義縣": "6001013000",
    "嘉義縣市": "6001013000",
    "台南市": "6001014000",
    "高雄市": "6001016000",
    "屏東縣": "6001018000",
    "台東縣": "6001019000",
    "花蓮縣": "6001020000",
    "澎湖縣": "6001021000",
    "金門縣": "6001022000",
    "連江縣": "6001023000",
}


class BrowserScraperManager:
    def __init__(self, user_data_dir: str = "./browser_profile", headless: bool = True, notifier: Optional[Any] = None):
        self.user_data_dir = user_data_dir
        self.headless = headless
        self.notifier = notifier
        self.failed_platforms: List[str] = []

    def _get_context(self, p):
        # ponytail: off-screen headful Chrome bypasses Cloudflare challenge cleanly without disturbing user
        return p.chromium.launch_persistent_context(
            user_data_dir=self.user_data_dir,
            headless=False,
            channel="chrome",  # fallback automatically if not present
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--window-position=-2400,-2400",
                "--window-size=1280,800",
            ],
            ignore_default_args=["--enable-automation"],
            viewport={"width": 1280, "height": 800},
        )

    def scrape_all(
        self,
        config: RubricConfig,
        is_seen_fn: Optional[Callable[[str, str], bool]] = None,
        active_platforms: Optional[List[str]] = None,
        scrape_limit: int = 0,
    ) -> List[Job]:
        all_jobs: List[Job] = []
        platforms_to_run = active_platforms or ["all"]

        try:
            with sync_playwright() as p:
                try:
                    context = self._get_context(p)
                except Exception:
                    # Fallback to standard bundled chromium if Google Chrome not installed
                    context = p.chromium.launch_persistent_context(
                        user_data_dir=self.user_data_dir,
                        headless=False,
                        args=[
                            "--disable-blink-features=AutomationControlled",
                            "--no-sandbox",
                            "--window-position=-2400,-2400",
                            "--window-size=1280,800",
                        ],
                        ignore_default_args=["--enable-automation"],
                        viewport={"width": 1280, "height": 800},
                    )

                page = context.new_page()

                # 1. Scrape 104 if enabled
                if ("all" in platforms_to_run or "104" in platforms_to_run) and config.platforms.get("104", {}).get("enabled", True):
                    try:
                        jobs_104 = self._scrape_104(page, config, is_seen_fn, scrape_limit=scrape_limit)
                        self._validate_scraped_batch("104", jobs_104, config)
                        all_jobs.extend(jobs_104)
                    except Exception as e:
                        logger.warning(f"[104] 擷取異常: {e}")
                        self.failed_platforms.append("104")
                        if self.notifier:
                            self.notifier.notify_error("104 擷取異常", str(e), platform="104")

                # 2. Scrape Cake if enabled
                if ("all" in platforms_to_run or "cake" in platforms_to_run) and config.platforms.get("cake", {}).get("enabled", True):
                    try:
                        jobs_cake = self._scrape_cake(page, config, is_seen_fn, scrape_limit=scrape_limit)
                        self._validate_scraped_batch("Cake", jobs_cake, config)
                        all_jobs.extend(jobs_cake)
                    except Exception as e:
                        logger.warning(f"[Cake] 擷取異常: {e}")
                        self.failed_platforms.append("Cake")
                        if self.notifier:
                            self.notifier.notify_error("Cake 擷取異常", str(e), platform="cake")

                # 3. Scrape 1111 if enabled
                if ("all" in platforms_to_run or "1111" in platforms_to_run) and config.platforms.get("1111", {}).get("enabled", True):
                    try:
                        jobs_1111 = self._scrape_1111(page, config, is_seen_fn, scrape_limit=scrape_limit)
                        self._validate_scraped_batch("1111", jobs_1111, config)
                        all_jobs.extend(jobs_1111)
                    except Exception as e:
                        logger.warning(f"[1111] 擷取異常: {e}")
                        self.failed_platforms.append("1111")
                        if self.notifier:
                            self.notifier.notify_error("1111 擷取異常", str(e), platform="1111")

                context.close()

        except Exception as e:
            logger.error(f"Browser automation encountered error: {e}")
            raise e

        return all_jobs

    def _validate_scraped_batch(self, platform_name: str, jobs: List[Job], config: RubricConfig) -> None:
        if not jobs:
            return
        if config.regions:
            target_regions = [r.replace("臺", "台") for r in config.regions]
            invalid_locs = [j for j in jobs if j.location and not any(r in j.location.replace("臺", "台") for r in target_regions)]
            if len(invalid_locs) == len(jobs) and len(jobs) >= 5:
                err_msg = (
                    f"[{platform_name}] 回傳職缺地點嚴重偏離設定！\n"
                    f"共 {len(invalid_locs)}/{len(jobs)} 筆職缺不在指定地區 {config.regions}。\n"
                    f"範例異常職缺: {invalid_locs[0].title} @ {invalid_locs[0].company} (地點: {invalid_locs[0].location})"
                )
                logger.error(err_msg)
                if self.notifier:
                    self.notifier.notify_error(f"{platform_name} 爬取地區嚴重異常", err_msg, platform=platform_name)
                raise RuntimeError(err_msg)

    def _is_older_than_days(self, date_str: str, max_days: Optional[int]) -> bool:
        if not date_str or not max_days or max_days <= 0:
            return False
        try:
            # ponytail: 104 appearDate is 'YYYYMMDD' (e.g. 20261015) or 'YYYY/MM/DD'
            clean = str(date_str).strip().replace("/", "").replace("-", "")
            if len(clean) == 8 and clean.isdigit():
                d = datetime.strptime(clean, "%Y%m%d")
                return (datetime.now() - d).days > max_days
            return False
        except Exception:
            return False

    def _get_104_area_batches(self, config: RubricConfig, custom_params: Optional[dict]) -> List[str]:
        raw_areas = []
        if custom_params and custom_params.get("area"):
            raw_areas = [a.strip() for a in str(custom_params["area"]).split(",") if a.strip()]
        elif config.districts:
            for d in config.districts:
                code = AREA_MAP_104.get(d.replace("臺", "台"))
                if code and code not in raw_areas:
                    raw_areas.append(code)
        elif config.regions:
            for r in config.regions:
                code = AREA_MAP_104.get(r.replace("臺", "台"))
                if code and code not in raw_areas:
                    raw_areas.append(code)

        if not raw_areas:
            return [""]

        # 104 restricts: "The area may not have more than 10 items."
        # Split into batches of at most 8 items to be safe and avoid 400 error.
        chunk_size = 8
        return [",".join(raw_areas[i:i + chunk_size]) for i in range(0, len(raw_areas), chunk_size)]

    def _scrape_104(self, page, config: RubricConfig, is_seen_fn, scrape_limit: int = 0) -> List[Job]:
        jobs = []
        seen_job_ids = set()
        p104 = config.platforms.get("104", {})
        custom_url = p104.get("url")
        custom_params = p104.get("params")

        area_batches = self._get_104_area_batches(config, custom_params)
        max_pages = 1 if scrape_limit else int(p104.get("max_pages", 50))

        # Base query dict template
        base_query = {}
        if custom_params:
            base_query = {str(k): str(v) for k, v in custom_params.items()}
            if config.keywords and "keyword" not in base_query:
                base_query["keyword"] = config.keywords[0]
            if "order" not in base_query:
                base_query["order"] = "16"
        else:
            if config.keywords:
                base_query["keyword"] = config.keywords[0]
            base_query["order"] = "16"

        from ..category_mapper import get_configured_104_jobcats
        universal_jobcats = get_configured_104_jobcats(config)
        if universal_jobcats and "jobcat" not in base_query:
            base_query["jobcat"] = ",".join(universal_jobcats)

        if config.job_type == "internship" and "rostatus" not in base_query:
            base_query["rostatus"] = "1024"

        if base_query.get("rostatus") and base_query.get("ro") == "3":
            base_query.pop("ro", None)

        import requests
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
            ),
            "Referer": "https://www.104.com.tw/jobs/search/",
            "Accept": "application/json, text/plain, */*",
        }

        for b_idx, area_str in enumerate(area_batches):
            batch_query = dict(base_query)
            if area_str:
                batch_query["area"] = area_str

            if len(area_batches) > 1:
                logger.info(f"[104] 正在執行第 {b_idx + 1}/{len(area_batches)} 批區域檢索 (共 {len(area_str.split(','))} 個行政區代碼)...")

            fast_path_ok = False
            try:
                page_num = 1
                stop_pagination = False
                total_pages = max_pages

                while page_num <= total_pages and not stop_pagination:
                    page_query = dict(batch_query)
                    page_query["page"] = str(page_num)
                    api_resp = requests.get(
                        "https://www.104.com.tw/jobs/search/api/jobs",
                        params=page_query,
                        headers=headers,
                        timeout=10,
                    )
                    if api_resp.status_code != 200:
                        err_msg = f"[104] API 請求失敗 (狀態碼: {api_resp.status_code})，切換至 Playwright 瀏覽器引擎。"
                        logger.warning(err_msg)
                        if self.notifier and api_resp.status_code in (400, 401, 403, 500):
                            self.notifier.notify_error("104 API 請求異常", f"{err_msg}\n回應: {api_resp.text[:300]}", platform="104")
                        break

                    res_json = api_resp.json()
                    meta_pg = res_json.get("metadata", {}).get("pagination", {})
                    last_page = meta_pg.get("lastPage")
                    if last_page:
                        total_pages = min(max_pages, int(last_page))

                    items = res_json.get("data", [])
                    if not items:
                        break

                    page_items_count = len(items)
                    new_in_page = 0

                    for item in items:
                        if not isinstance(item, dict):
                            continue

                        appear_date = str(item.get("appearDate", ""))
                        if self._is_older_than_days(appear_date, config.max_age_days):
                            logger.info(f"[104] 檢測到更新超過 {config.max_age_days} 天之職缺 (更新日: {appear_date})，提早停止翻頁。")
                            stop_pagination = True
                            break

                        jid = str(item.get("jobNo") or item.get("jobId") or "")
                        if not jid or jid in seen_job_ids:
                            continue
                        if is_seen_fn and is_seen_fn("104", jid):
                            continue

                        seen_job_ids.add(jid)
                        new_in_page += 1
                        title = item.get("jobName", "")
                        cust = item.get("custName", "")
                        loc = item.get("jobAddrNoDesc", "")
                        salary = item.get("salaryDesc", "面議")
                        link = item.get("link", {}).get("job", "") if isinstance(item.get("link"), dict) else ""
                        if link.startswith("//"):
                            link = f"https:{link}"

                        raw_tags = item.get("tags", [])
                        norm_tags: List[str] = []
                        if isinstance(raw_tags, dict):
                            for v in raw_tags.values():
                                if isinstance(v, dict):
                                    desc = str(v.get("desc", "")).strip()
                                    if desc:
                                        norm_tags.append(desc)
                                elif isinstance(v, str) and v.strip():
                                    norm_tags.append(v.strip())
                        elif isinstance(raw_tags, list):
                            for t in raw_tags:
                                if isinstance(t, str) and t.strip():
                                    norm_tags.append(t.strip())
                                elif isinstance(t, dict):
                                    desc = str(t.get("desc", "") or t.get("name", "")).strip()
                                    if desc:
                                        norm_tags.append(desc)

                        jobs.append(
                            Job(
                                platform="104",
                                job_id=jid,
                                title=title,
                                company=cust,
                                location=loc,
                                salary=salary,
                                url=link,
                                description="",
                                tags=norm_tags,
                                published_at=appear_date,
                            )
                        )
                        if scrape_limit and len(jobs) >= scrape_limit:
                            stop_pagination = True
                            break

                    if stop_pagination:
                        break

                    if page_items_count > 0 and new_in_page == 0:
                        logger.info(f"[104] 第 {page_num} 頁之職缺皆已入庫記錄，提早停止翻頁。")
                        break

                    page_num += 1

                fast_path_ok = True
            except Exception as e:
                logger.info(f"[104] 快速檢索第 {b_idx + 1} 批異常 ({e})，切換至 Playwright 瀏覽器引擎。")

            if not fast_path_ok:
                # --- Fallback Path: Playwright Browser Automation for this batch ---
                try:
                    captured_api_data = []

                    def handle_resp(r):
                        if "/jobs/search/api/jobs" in r.url and r.status == 200:
                            # 忽略未包含檢索條件之首頁推薦/全站推薦 API (ro=1)
                            if "ro=1" in r.url and "jobcat" not in r.url and "area" not in r.url and "keyword" not in r.url:
                                logger.info("[104] 忽略非檢索目標之預設推薦 API 回應 (ro=1)")
                                return
                            try:
                                captured_api_data.append(r.json())
                            except Exception:
                                pass

                    page.on("response", handle_resp)
                    page_num = 1
                    stop_pagination = False

                    while page_num <= max_pages and not stop_pagination:
                        captured_api_data.clear()

                        if custom_url and page_num == 1 and len(area_batches) == 1:
                            target_url = custom_url
                        else:
                            from urllib.parse import urlencode
                            page_query = dict(batch_query)
                            page_query["page"] = str(page_num)
                            target_url = f"https://www.104.com.tw/jobs/search/?{urlencode(page_query, safe=',')}"

                        logger.info(f"[104] 正在載入第 {page_num} 頁 (瀏覽器模式，批次 {b_idx + 1})...")
                        try:
                            page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
                            page.wait_for_timeout(2500)
                        except Exception as e:
                            logger.warning(f"[104] 頁面載入異常 (第 {page_num} 頁): {e}")
                            break

                        if "Just a moment" in page.title():
                            logger.warning("[104] 遇到 Cloudflare 驗證阻擋，已保留目前所抓取資料並安全結束。")
                            break

                        body_text = page.locator("body").inner_text()
                        if any(k in body_text for k in ["暫停網站服務", "進行網站作業", "網站作業中"]):
                            msg = "104 人力銀行全站例行維護中 (暫停網站服務)"
                            logger.warning(f"[104] {msg}")
                            raise RuntimeError(msg)

                        if not captured_api_data:
                            logger.info(f"[104] 第 {page_num} 頁未擷取到 API 資料，結束翻頁。")
                            break

                        new_in_page = 0
                        page_items_count = 0
                        total_pages = max_pages

                        for api_data in captured_api_data:
                            if isinstance(api_data, dict):
                                meta_pg = api_data.get("metadata", {}).get("pagination", {})
                                if "lastPage" in meta_pg:
                                    total_pages = min(total_pages, int(meta_pg["lastPage"]))

                            item_list = []
                            if isinstance(api_data, dict):
                                raw_data = api_data.get("data", {})
                                if isinstance(raw_data, list):
                                    item_list = raw_data
                                elif isinstance(raw_data, dict):
                                    item_list = raw_data.get("list", [])
                            elif isinstance(api_data, list):
                                item_list = api_data

                            page_items_count += len(item_list)

                            for item in item_list:
                                if not isinstance(item, dict):
                                    continue

                                appear_date = str(item.get("appearDate", ""))
                                if self._is_older_than_days(appear_date, config.max_age_days):
                                    stop_pagination = True
                                    break

                                jid = str(item.get("jobNo") or item.get("jobId") or "")
                                if not jid or jid in seen_job_ids:
                                    continue
                                if is_seen_fn and is_seen_fn("104", jid):
                                    continue

                                seen_job_ids.add(jid)
                                new_in_page += 1
                                title = item.get("jobName", "")
                                cust = item.get("custName", "")
                                loc = item.get("jobAddrNoDesc", "")
                                salary = item.get("salaryDesc", "面議")
                                link = item.get("link", {}).get("job", "") if isinstance(item.get("link"), dict) else ""
                                if link.startswith("//"):
                                    link = f"https:{link}"

                                raw_tags = item.get("tags", [])
                                norm_tags: List[str] = []
                                if isinstance(raw_tags, dict):
                                    for v in raw_tags.values():
                                        if isinstance(v, dict):
                                            desc = str(v.get("desc", "")).strip()
                                            if desc:
                                                norm_tags.append(desc)
                                        elif isinstance(v, str) and v.strip():
                                            norm_tags.append(v.strip())
                                elif isinstance(raw_tags, list):
                                    for t in raw_tags:
                                        if isinstance(t, str) and t.strip():
                                            norm_tags.append(t.strip())
                                        elif isinstance(t, dict):
                                            desc = str(t.get("desc", "") or t.get("name", "")).strip()
                                            if desc:
                                                norm_tags.append(desc)

                                jobs.append(
                                    Job(
                                        platform="104",
                                        job_id=jid,
                                        title=title,
                                        company=cust,
                                        location=loc,
                                        salary=salary,
                                        url=link,
                                        description="",
                                        tags=norm_tags,
                                        published_at=appear_date,
                                    )
                                )

                            if stop_pagination:
                                break

                        if page_items_count > 0 and new_in_page == 0:
                            logger.info(f"[104] 第 {page_num} 頁之職缺皆已入庫記錄，提早停止翻頁。")
                            break

                        if page_items_count == 0 or page_num >= total_pages:
                            break

                        page_num += 1

                except Exception as e:
                    logger.warning(f"Error scraping 104 with browser: {e}")
                    raise e

        logger.info(f"[104] 檢索完成，共取得 {len(jobs)} 筆新職缺。")
        return jobs

    def _scrape_cake(self, page, config: RubricConfig, is_seen_fn, scrape_limit: int = 0) -> List[Job]:
        from ..category_mapper import get_scraper_keywords
        jobs = []
        is_intern = config.job_type == "internship"
        base_cake_url = "https://www.cake.me/jobs?job_types=internship" if is_intern else "https://www.cake.me/jobs"
        keywords = get_scraper_keywords(config, default_keyword="")
        seen_slugs = set()
        kw_list = keywords if keywords else [""]

        for kw in kw_list:
            if scrape_limit and len(jobs) >= scrape_limit:
                break
            try:
                target_url = f"{base_cake_url}&q={kw}" if ("?" in base_cake_url and kw) else (f"{base_cake_url}?q={kw}" if kw else base_cake_url)
                logger.info(f"[Cake] 正在載入頁面: {target_url}")
                page.goto(target_url, wait_until="load", timeout=25000)
                page.wait_for_timeout(2000)

                for page_idx in range(1, 6):
                    if page_idx > 1:
                        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        page.wait_for_timeout(1000)
                        btn = page.locator("button, a").filter(has_text=re.compile(rf"^{page_idx}$")).first
                        if btn.count() > 0:
                            btn.click()
                            page.wait_for_timeout(3000)
                        else:
                            break

                    html = page.content()
                    page_title = page.title() or ""
                    content_sample = html[:2000] if html else ""
                    has_cf_frame = any("challenges.cloudflare.com" in f.url for f in page.frames)

                    if "Just a moment" in page_title or "請稍候" in page_title or has_cf_frame or "正在執行安全驗證" in content_sample:
                        err_msg = "遇到 Cloudflare 驗證阻擋 (Turnstile WAF)。請在桌機執行 `python jobme.py --setup-browser` 解鎖。"
                        logger.warning(f"[Cake] {err_msg}")
                        raise RuntimeError(err_msg)

                    soup = BeautifulSoup(html, "html.parser")
                    # Extract structured job entities from Next.js SSR payload when available (page 1 / full reload)
                    entity_by_slug: Dict[str, dict] = {}
                    next_script = soup.find("script", id="__NEXT_DATA__")
                    if next_script and next_script.string:
                        try:
                            nd = json.loads(next_script.string)
                            raw_ents = (
                                nd.get("props", {})
                                .get("pageProps", {})
                                .get("initialState", {})
                                .get("jobSearch", {})
                                .get("entityByPathId", {})
                            )
                            for ent in raw_ents.values():
                                if isinstance(ent, dict) and ent.get("path"):
                                    entity_by_slug[str(ent["path"])] = ent
                        except Exception:
                            pass

                    links = soup.find_all("a", href=re.compile(r"/(?:companies/[^/]+/)?jobs/([^/?]+)$"))
                    if not links:
                        break

                    for a in links:
                        href = a.get("href", "")
                        m = re.search(r"/(?:companies/([^/]+)/)?jobs/([^/?]+)", href)
                        if not m:
                            continue
                        comp_slug, jid = m.group(1) or "", m.group(2)
                        if not jid or jid in seen_slugs:
                            continue
                        seen_slugs.add(jid)

                        if is_seen_fn and is_seen_fn("cake", jid):
                            continue

                        title = a.get_text(strip=True)
                        if not title or len(title) < 2:
                            continue

                        parent = (
                            a.find_parent("div", class_=re.compile(r"contentRow|JobSearchItem|Card|Item|item|wrapper"))
                            or a.parent
                        )
                        comp_texts = [
                            el.get_text(strip=True)
                            for el in parent.find_all("a", href=re.compile(r"/companies/[^/]+$"))
                            if el.get_text(strip=True)
                        ] if parent else []
                        ent = entity_by_slug.get(jid, {})
                        ent_comp = ent.get("page", {}).get("name") if isinstance(ent.get("page"), dict) else ""
                        raw_c = (comp_texts[0] if comp_texts else "") or ent_comp or comp_slug or "未知公司"
                        # Clean company name from promotional/event subtitle (e.g. "公司名稱｜活動名稱")
                        company = re.split(r"\s*[|｜]\s*", raw_c)[0].strip() or raw_c

                        card_text = parent.get_text(separator=" \n ", strip=True) if parent else ""
                        # Never default to "台北市": extract structured Cake location chips or SSR locations
                        loc_links = [
                            el.get_text(strip=True)
                            for el in parent.find_all("a", href=re.compile(r"/jobs/in-"))
                            if el.get_text(strip=True)
                        ] if parent else []
                        if loc_links:
                            loc = " / ".join(dict.fromkeys(loc_links))
                        elif isinstance(ent.get("locations"), list) and ent["locations"]:
                            loc = " / ".join(str(x).strip() for x in ent["locations"] if str(x).strip()) or "未提供"
                        else:
                            loc = "未提供"
                            for line in card_text.split("\n"):
                                ls = line.strip()
                                if any(c in ls for c in ["台北", "新北", "桃園", "新竹", "台中", "台南", "高雄", "Taipei", "Taoyuan", "Hsinchu", "Singapore", "Indonesia", "Vietnam", "Japan", "India"]):
                                    loc = ls
                                    break

                        salary = "面議"
                        for line in card_text.split("\n"):
                            ls = line.strip()
                            if any(s in ls for s in ["TWD", "USD", "IDR", "SGD", "VND", "時薪", "月薪", "面議", "NT$", "/ 小時", "/ 月"]):
                                salary = ls
                                break

                        link = f"https://www.cake.me{href}" if href.startswith("/") else href

                        card_tags = []
                        if parent:
                            for tag_el in parent.find_all(class_=re.compile(r"tag|Tag|Badge|badge|Label|label")):
                                tag_txt = tag_el.get_text(strip=True)
                                if tag_txt and tag_txt not in card_tags and len(tag_txt) < 30:
                                    card_tags.append(tag_txt)

                        jobs.append(
                            Job(
                                platform="cake",
                                job_id=jid,
                                title=title,
                                company=company,
                                location=loc,
                                salary=salary,
                                url=link,
                                description="",
                                tags=card_tags,
                            )
                        )
                        if scrape_limit and len(jobs) >= scrape_limit:
                            break

                    if scrape_limit and len(jobs) >= scrape_limit:
                        break

            except Exception as e:
                logger.warning(f"Error scraping Cake for '{kw}': {e}")
                if self.notifier:
                    self.notifier.notify_error("Cake 擷取異常", str(e), platform="cake")
                raise e

        logger.info(f"[Cake] 成功抓取 {len(jobs)} 筆職缺。")
        return jobs

    def _scrape_1111(self, page, config: RubricConfig, is_seen_fn, scrape_limit: int = 0) -> List[Job]:
        from ..category_mapper import get_1111_categories, get_1111_regions, get_scraper_keywords
        jobs = []
        is_intern = config.job_type == "internship" or any("實習" in kw for kw in (config.keywords or []))
        route = "search/intern" if is_intern else "search/job"

        # 1. Native job position support (d0) and region support (c0)
        p1111 = config.platforms.get("1111", {}) if hasattr(config, "platforms") else {}
        custom_params = p1111.get("params", {})
        d0_list = get_1111_categories(config)
        if custom_params.get("d0"):
            d0_list = [str(c).strip() for c in str(custom_params["d0"]).split(",") if str(c).strip()]
        d0_str = ",".join(d0_list) if d0_list else ""

        c0_list = get_1111_regions(config)
        if custom_params.get("c0"):
            c0_list = [str(c).strip() for c in str(custom_params["c0"]).split(",") if str(c).strip()]
        c0_str = ",".join(c0_list) if c0_list else ""

        # 2. Universal keywords
        keywords = get_scraper_keywords(config, default_keyword="")
        seen_jids = set()
        kw_list = keywords if keywords else [""]

        for kw in kw_list:
            if scrape_limit and len(jobs) >= scrape_limit:
                break
            for page_idx in range(1, 6):
                query_parts = [f"page={page_idx}", "col=ab", "sort=desc"]
                if kw:
                    query_parts.append(f"ks={kw}")
                if d0_str:
                    query_parts.append(f"d0={d0_str}")
                if c0_str:
                    query_parts.append(f"c0={c0_str}")
                url = f"https://www.1111.com.tw/{route}?" + "&".join(query_parts)


                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=25000)

                    # Check if stuck on Cloudflare Turnstile challenge and attempt auto-bypass
                    for _ in range(5):
                        cf_frames = [f for f in page.frames if "challenges.cloudflare.com" in f.url or "turnstile" in f.url]
                        is_loading = "Loading..." in page.title()
                        if cf_frames or is_loading:
                            if cf_frames:
                                try:
                                    elem = cf_frames[0].frame_element()
                                    box = elem.bounding_box()
                                    if box:
                                        target_x = box["x"] + 28
                                        target_y = box["y"] + box["height"] / 2
                                        logger.info(f"[1111] 偵測到 Turnstile 驗證框，模擬游標軌跡點擊 ({target_x}, {target_y})...")
                                        page.mouse.move(target_x - 40, target_y - 20)
                                        page.mouse.move(target_x, target_y, steps=15)
                                        page.wait_for_timeout(300)
                                        page.mouse.down()
                                        page.wait_for_timeout(150)
                                        page.mouse.up()
                                        for _ in range(8):
                                            page.wait_for_timeout(1000)
                                            if "Loading" not in page.title() and len(page.title()) > 10:
                                                break
                                except Exception as ex:
                                    logger.debug(f"[1111] Turnstile bypass exception: {ex}")
                            else:
                                page.wait_for_timeout(1000)
                        else:
                            break

                    try:
                        page.wait_for_selector(".job-card, a[href*='/job/']", timeout=8000)
                    except Exception:
                        page.wait_for_timeout(2000)

                    # 嚴格校驗：若關鍵字在載入後被丟棄或被重新導向到非指定頁面，立即報警
                    if kw and "ks=" not in page.url and kw in url:
                        err_msg = f"[1111] 網址搜尋關鍵字遭伺服器重定向丟失 (目標: {url}, 實際跳轉: {page.url})"
                        logger.error(err_msg)
                        if self.notifier:
                            self.notifier.notify_error("1111 搜尋重定向異常", err_msg, platform="1111")
                        raise RuntimeError(err_msg)

                    html = page.content()
                    soup = BeautifulSoup(html, "html.parser")
                    items = soup.find_all("div", class_=re.compile(r"job-card|job_item|job-item"))

                    if not items:
                        job_links = soup.find_all("a", href=re.compile(r"/job/\d+"))
                        if not job_links and ("Loading..." in page.title() or any("challenges.cloudflare.com" in f.url for f in page.frames)):
                            err_msg = "遇到驗證碼防護 (Cloudflare Turnstile)。請在桌機執行 `python jobme.py --setup-browser` 解鎖。"
                            logger.warning(f"[1111] {err_msg}")
                            raise RuntimeError(err_msg)
                        break

                    new_in_page = 0
                    for it in items:
                        a = it.find("a", href=re.compile(r"/job/\d+"))
                        if not a:
                            continue
                        href = a.get("href", "")
                        jid_m = re.search(r"/job/(\d+)", href)
                        jid = jid_m.group(1) if jid_m else href
                        if not jid or jid in seen_jids:
                            continue
                        seen_jids.add(jid)

                        if is_seen_fn and is_seen_fn("1111", jid):
                            continue

                        title = a.get_text(strip=True)
                        c_elem = it.find("a", href=re.compile(r"/corp/")) or it.find("a", class_=re.compile(r"organ|company"))
                        raw_c = c_elem.get_text(strip=True) if c_elem else "未知公司"
                        if any(m in title or m in raw_c for m in ["測試專用", "請勿應徵", "測試職缺"]):
                            continue
                        # Clean company name by stripping appended industry categories and recruitment notes
                        company = re.split(r"\s*[|｜]\s*", raw_c)[0].strip()
                        company = re.sub(r"[\(（]\s*(?:內部徵才|內部招募|總部徵才)\s*[\)）]", "", company).strip()
                        link = f"https://www.1111.com.tw{href}" if href.startswith("/") else href

                        card_text = it.get_text(separator=" \n ", strip=True)
                        if any(k in card_text for k in ["已下架", "已結束", "已額滿", "結束徵才"]) or "⏳" in title:
                            continue

                        loc = ""
                        salary = "面議"
                        for line in card_text.split("\n"):
                            ls = line.strip()
                            if not loc and any(c in ls for c in ["台北", "新北", "桃園", "新竹", "台中", "台南", "高雄", "基隆", "苗栗", "彰化", "南投", "雲林", "嘉義", "屏東", "宜蘭", "花蓮", "台東"]):
                                loc = ls
                            if salary == "面議" and any(s_kw in ls for s_kw in ["時薪", "月薪", "年薪"]):
                                salary = ls

                        if not loc:
                            loc = "未提供"

                        # Extract rich job duties from card paragraph
                        desc_elem = it.find("p")
                        card_desc = desc_elem.get_text("\n", strip=True) if desc_elem else ""
                        full_desc = f"【工作內容與職責】\n{card_desc}" if card_desc else ""

                        jobs.append(
                            Job(
                                platform="1111",
                                job_id=jid,
                                title=title,
                                company=company or raw_c,
                                location=loc,
                                salary=salary,
                                url=link,
                                description=full_desc,
                                tags=["實習"] if (is_intern or "實習" in title) else [],
                            )
                        )
                        new_in_page += 1
                        if scrape_limit and len(jobs) >= scrape_limit:
                            break

                    if scrape_limit and len(jobs) >= scrape_limit:
                        break
                except Exception as e:
                    logger.warning(f"Error scraping 1111 for '{kw}' (page {page_idx}): {e}")
                    if self.notifier:
                        self.notifier.notify_error("1111 擷取異常", str(e), platform="1111")
                    raise e

        logger.info(f"[1111] 成功抓取 {len(jobs)} 筆職缺。")
        return jobs

    def setup_interactive_browser(self):
        """
        Launches an interactive (headful) browser window so the user
        can solve Cloudflare/Captchas for 104, Cake, and 1111 once.
        Cookies will be saved into browser_profile for future automated runs.
        """
        print("\n" + "=" * 60)
        print("🌐 正在開啟互動式瀏覽器視窗 (Headful Mode)...")
        print("請在跳出的瀏覽器視窗中依序確認或通過 104 / Cake / 1111 驗證。")
        print("通過後關閉瀏覽器視窗或按 Enter 結束儲存 Cookie。")
        print("=" * 60 + "\n")

        with sync_playwright() as p:
            try:
                context = p.chromium.launch_persistent_context(
                    user_data_dir=self.user_data_dir,
                    headless=False,
                    channel="chrome",
                    args=["--disable-blink-features=AutomationControlled"],
                    ignore_default_args=["--enable-automation"],
                    viewport={"width": 1280, "height": 850},
                )
            except Exception:
                context = p.chromium.launch_persistent_context(
                    user_data_dir=self.user_data_dir,
                    headless=False,
                    args=["--disable-blink-features=AutomationControlled"],
                    ignore_default_args=["--enable-automation"],
                    viewport={"width": 1280, "height": 850},
                )
            page1 = context.new_page()
            page1.goto("https://www.104.com.tw/jobs/search/?keyword=實習")

            page2 = context.new_page()
            page2.goto("https://www.cake.me/jobs/in-台北市?job_types=internship")

            page3 = context.new_page()
            page3.goto("https://www.1111.com.tw/search/job?ks=實習")

            input("👉 通過各頁面驗證後，請在此處按 [Enter] 鍵繼續儲存並關閉瀏覽器...")
            context.close()
            print("✅ 瀏覽器 Cookie 已成功保存至:", self.user_data_dir)

    @staticmethod
    def _parse_104_item(item: dict) -> Optional[Job]:
        if not isinstance(item, dict):
            return None
        jid = str(item.get("jobNo") or item.get("jobId") or "")
        if not jid:
            return None
        link = item.get("link", {}).get("job", "") if isinstance(item.get("link"), dict) else ""
        if link.startswith("//"):
            link = f"https:{link}"
        raw_tags = item.get("tags", [])
        norm_tags: List[str] = []
        if isinstance(raw_tags, dict):
            for v in raw_tags.values():
                if isinstance(v, dict):
                    desc = str(v.get("desc", "")).strip()
                    if desc:
                        norm_tags.append(desc)
                elif isinstance(v, str) and v.strip():
                    norm_tags.append(v.strip())
        elif isinstance(raw_tags, list):
            for t in raw_tags:
                if isinstance(t, str) and t.strip():
                    norm_tags.append(t.strip())
                elif isinstance(t, dict):
                    desc = str(t.get("desc", "") or t.get("name", "")).strip()
                    if desc:
                        norm_tags.append(desc)
        return Job(
            platform="104",
            job_id=jid,
            title=item.get("jobName", ""),
            company=item.get("custName", ""),
            location=item.get("jobAddrNoDesc", ""),
            salary=item.get("salaryDesc", "面議"),
            url=link,
            description="",
            tags=norm_tags,
            published_at=str(item.get("appearDate", "")),
        )

    @staticmethod
    def _parse_cake_soup(soup: BeautifulSoup) -> List[Job]:
        entity_by_slug: Dict[str, dict] = {}
        page_company_name = ""
        next_script = soup.find("script", id="__NEXT_DATA__")
        if next_script and next_script.string:
            try:
                nd = json.loads(next_script.string)
                page_props = nd.get("props", {}).get("pageProps", {})
                if isinstance(page_props.get("company"), dict):
                    page_company_name = str(page_props["company"].get("name") or "").strip()
                init_state = page_props.get("initialState", {})
                for key in ("jobSearch", "companyJobSearch"):
                    raw_ents = init_state.get(key, {}).get("entityByPathId", {})
                    if isinstance(raw_ents, dict):
                        for ent in raw_ents.values():
                            if isinstance(ent, dict) and ent.get("path"):
                                entity_by_slug[str(ent["path"])] = ent
            except Exception:
                pass

        parsed: List[Job] = []
        seen = set()
        for a in soup.find_all("a", href=re.compile(r"/(?:companies/[^/]+/)?jobs/([^/?]+)$")):
            href = a.get("href", "")
            m = re.search(r"/(?:companies/([^/]+)/)?jobs/([^/?]+)", href)
            if not m:
                continue
            comp_slug, jid = m.group(1) or "", m.group(2)
            if not jid or jid in seen:
                continue
            seen.add(jid)
            title = a.get_text(strip=True)
            if not title or len(title) < 2:
                continue

            parent = (
                a.find_parent("div", class_=re.compile(r"contentRow|JobSearchItem|Card|Item|item|wrapper"))
                or a.parent
            )
            comp_texts = [
                el.get_text(strip=True)
                for el in parent.find_all("a", href=re.compile(r"/companies/[^/]+$"))
                if el.get_text(strip=True)
            ] if parent else []
            ent = entity_by_slug.get(jid, {})
            ent_comp = ent.get("page", {}).get("name") if isinstance(ent.get("page"), dict) else ""
            raw_c = (comp_texts[0] if comp_texts else "") or ent_comp or page_company_name or comp_slug or "未知公司"
            company = re.split(r"\s*[|｜]\s*", raw_c)[0].strip() or raw_c

            card_text = parent.get_text(separator=" \n ", strip=True) if parent else ""
            loc_links = [
                el.get_text(strip=True)
                for el in parent.find_all("a", href=re.compile(r"/jobs/in-"))
                if el.get_text(strip=True)
            ] if parent else []
            if loc_links:
                loc = " / ".join(dict.fromkeys(loc_links))
            elif isinstance(ent.get("locations"), list) and ent["locations"]:
                loc = " / ".join(str(x).strip() for x in ent["locations"] if str(x).strip()) or "未提供"
            else:
                loc = "未提供"
                for line in card_text.split("\n"):
                    ls = line.strip()
                    if any(c in ls for c in ["台北", "新北", "桃園", "新竹", "台中", "台南", "高雄", "Taipei", "Taoyuan", "Hsinchu", "Singapore", "Indonesia", "Vietnam", "Japan", "India"]):
                        loc = ls
                        break

            salary = "面議"
            for line in card_text.split("\n"):
                ls = line.strip()
                if any(s in ls for s in ["TWD", "USD", "IDR", "SGD", "VND", "時薪", "月薪", "面議", "NT$", "/ 小時", "/ 月"]):
                    salary = ls
                    break

            link = f"https://www.cake.me{href}" if href.startswith("/") else href
            card_tags = []
            if parent:
                for tag_el in parent.find_all(class_=re.compile(r"tag|Tag|Badge|badge|Label|label")):
                    tag_txt = tag_el.get_text(strip=True)
                    if tag_txt and tag_txt not in card_tags and len(tag_txt) < 30:
                        card_tags.append(tag_txt)
            # Also propagate structured Cake job_types (e.g. "internship") into tags for reliable matching
            raw_jt = ent.get("job_types") or ent.get("job_type") or ent.get("employment_types")
            if isinstance(raw_jt, str) and raw_jt.lower() == "internship" and "internship" not in card_tags:
                card_tags.append("internship")
            elif isinstance(raw_jt, list) and any(str(x).lower() == "internship" for x in raw_jt) and "internship" not in card_tags:
                card_tags.append("internship")

            parsed.append(
                Job(
                    platform="cake",
                    job_id=jid,
                    title=title,
                    company=company,
                    location=loc,
                    salary=salary,
                    url=link,
                    description="",
                    tags=card_tags,
                )
            )
        return parsed

    @staticmethod
    def _parse_1111_soup(soup: BeautifulSoup, is_intern: bool) -> List[Job]:
        items = soup.find_all("div", class_=re.compile(r"job-card|job_item|job-item"))
        parsed: List[Job] = []
        seen = set()
        for it in items:
            a = it.find("a", href=re.compile(r"/job/\d+"))
            if not a:
                continue
            href = a.get("href", "")
            jid_m = re.search(r"/job/(\d+)", href)
            jid = jid_m.group(1) if jid_m else href
            if not jid or jid in seen:
                continue
            seen.add(jid)

            title = a.get_text(strip=True)
            c_elem = it.find("a", href=re.compile(r"/corp/")) or it.find("a", class_=re.compile(r"organ|company"))
            raw_c = c_elem.get_text(strip=True) if c_elem else "未知公司"
            if any(m in title or m in raw_c for m in ["測試專用", "請勿應徵", "測試職缺"]):
                continue
            company = re.split(r"\s*[|｜]\s*", raw_c)[0].strip()
            company = re.sub(r"[\(（]\s*(?:內部徵才|內部招募|總部徵才)\s*[\)）]", "", company).strip()
            link = f"https://www.1111.com.tw{href}" if href.startswith("/") else href

            card_text = it.get_text(separator=" \n ", strip=True)
            if any(k in card_text for k in ["已下架", "已結束", "已額滿", "結束徵才"]) or "⏳" in title:
                continue

            loc = ""
            salary = "面議"
            for line in card_text.split("\n"):
                ls = line.strip()
                if not loc and any(c in ls for c in ["台北", "新北", "桃園", "新竹", "台中", "台南", "高雄", "基隆", "苗栗", "彰化", "南投", "雲林", "嘉義", "屏東", "宜蘭", "花蓮", "台東"]):
                    loc = ls
                if salary == "面議" and any(s_kw in ls for s_kw in ["時薪", "月薪", "年薪"]):
                    salary = ls
            if not loc:
                loc = "未提供"

            desc_elem = it.find("p")
            card_desc = desc_elem.get_text("\n", strip=True) if desc_elem else ""
            full_desc = f"【工作內容與職責】\n{card_desc}" if card_desc else ""

            parsed.append(
                Job(
                    platform="1111",
                    job_id=jid,
                    title=title,
                    company=company or raw_c,
                    location=loc,
                    salary=salary,
                    url=link,
                    description=full_desc,
                    tags=["實習"] if (is_intern or "實習" in title) else [],
                )
            )
        return parsed

    def scrape_companies(
        self,
        targets: List[Any],
        config: RubricConfig,
        should_skip_fn: Optional[Callable[[str, str], bool]] = None,
        active_platforms: Optional[List[str]] = None,
        single_mode: bool = True,
        cancel_event: Optional[Any] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        db_path: str = "jobs.db",
    ) -> Tuple[List[Job], Dict[str, int], List[str], int]:
        """
        Carpet-search 104 / Cake / 1111 across targets using ONE shared Playwright persistent context.
        Runs platform-by-platform so 104 keeps same-origin fetch() without page reloads and Cake scans
        its non-WAF internship index + known company pages once across all targets.
        """
        from ..company_scan import company_matches_target, get_known_cake_slugs, is_internship_job
        from ..category_mapper import get_1111_regions

        plats = [p.strip().lower() for p in (active_platforms or ["104", "cake", "1111"])]
        counts: Dict[str, int] = {p: 0 for p in plats if p in ("104", "cake", "1111")}
        blocked_platforms: set[str] = set()
        failed_platforms: List[str] = []
        all_jobs: List[Job] = []
        seen_keys: set[tuple[str, str]] = set()
        targets_completed = 0

        def _is_cancelled() -> bool:
            return bool(cancel_event and cancel_event.is_set())

        def _emit(msg: str) -> None:
            if progress_cb:
                try:
                    progress_cb(msg)
                except Exception:
                    pass

        def _mark_blocked(plat_key: str, display_name: str, reason: str) -> None:
            if plat_key not in blocked_platforms:
                blocked_platforms.add(plat_key)
                if display_name not in failed_platforms:
                    failed_platforms.append(display_name)
                logger.warning(f"[{display_name}] 地毯搜尋遇到防爬阻擋，本輪跳過剩餘目標: {reason}")
                if self.notifier:
                    self.notifier.notify_error(
                        f"{display_name} 地毯搜尋受阻 (Cloudflare)",
                        f"{reason}\n建議執行 `python jobme.py --setup-browser` 重新驗證 Cookie。",
                        platform=plat_key,
                        domain=f"cf_{plat_key}",
                    )

        area_batches = self._get_104_area_batches(config, None)
        c0_str = ",".join(get_1111_regions(config))
        max_104_pages = 5 if single_mode else 3
        max_1111_pages = 3 if single_mode else 2
        cake_index_pages = 8 if single_mode else 10

        with sync_playwright() as p:
            try:
                context = self._get_context(p)
            except Exception:
                context = p.chromium.launch_persistent_context(
                    user_data_dir=self.user_data_dir,
                    headless=False,
                    args=[
                        "--disable-blink-features=AutomationControlled",
                        "--no-sandbox",
                        "--window-position=-2400,-2400",
                        "--window-size=1280,800",
                    ],
                    ignore_default_args=["--enable-automation"],
                    viewport={"width": 1280, "height": 800},
                )

            try:
                page = context.new_page()

                # 1. 104 Phase (navigate once to 104 search origin, then fast in-page fetch())
                if "104" in plats and not _is_cancelled():
                    _emit("🌐 [104] 初始化搜尋工作階段...")
                    try:
                        page.goto("https://www.104.com.tw/jobs/search/", wait_until="domcontentloaded", timeout=20000)
                        page.wait_for_timeout(2000)
                        if "Just a moment" in (page.title() or ""):
                            _mark_blocked("104", "104", "104 首頁遇到 Cloudflare 驗證頁面")
                    except Exception as e:
                        logger.warning(f"[104] 初始化搜尋頁異常: {e}")

                    if "104" not in blocked_platforms:
                        for idx, target in enumerate(targets, 1):
                            if _is_cancelled() or "104" in blocked_platforms:
                                break
                            _emit(f"🌐 [104 {idx}/{len(targets)}] 掃描 `{target.display_name}`...")
                            self._carpet_scrape_104(
                                page=page,
                                target=target,
                                config=config,
                                area_batches=area_batches,
                                max_pages=max_104_pages,
                                should_skip_fn=should_skip_fn,
                                all_jobs=all_jobs,
                                seen_keys=seen_keys,
                                counts=counts,
                                mark_blocked_fn=lambda msg: _mark_blocked("104", "104", msg),
                                company_matches_fn=company_matches_target,
                                is_intern_fn=is_internship_job,
                                cancel_event=cancel_event,
                            )
                            targets_completed = max(targets_completed, idx)

                # 2. Cake Phase (Solution A: non-WAF /jobs?job_types=internship index + known /companies/<slug>/jobs)
                if "cake" in plats and not _is_cancelled():
                    _emit(f"🍰 [Cake] 掃描公開實習總表（最多 {cake_index_pages} 頁）...")
                    known_slugs = get_known_cake_slugs(targets, db_path=db_path)
                    self._carpet_scrape_cake_solution_a(
                        page=page,
                        targets=targets,
                        known_slugs=known_slugs,
                        max_index_pages=cake_index_pages,
                        should_skip_fn=should_skip_fn,
                        all_jobs=all_jobs,
                        seen_keys=seen_keys,
                        counts=counts,
                        mark_blocked_fn=lambda msg: _mark_blocked("cake", "Cake", msg),
                        company_matches_fn=company_matches_target,
                        is_intern_fn=is_internship_job,
                        cancel_event=cancel_event,
                        progress_cb=_emit,
                    )

                # 3. 1111 Phase
                if "1111" in plats and not _is_cancelled():
                    for idx, target in enumerate(targets, 1):
                        if _is_cancelled() or "1111" in blocked_platforms:
                            break
                        _emit(f"🌐 [1111 {idx}/{len(targets)}] 掃描 `{target.display_name}`...")
                        self._carpet_scrape_1111(
                            page=page,
                            target=target,
                            c0_str=c0_str,
                            max_pages=max_1111_pages,
                            should_skip_fn=should_skip_fn,
                            all_jobs=all_jobs,
                            seen_keys=seen_keys,
                            counts=counts,
                            mark_blocked_fn=lambda msg: _mark_blocked("1111", "1111", msg),
                            company_matches_fn=company_matches_target,
                            is_intern_fn=is_internship_job,
                            cancel_event=cancel_event,
                        )
                        targets_completed = max(targets_completed, idx)

                if not _is_cancelled():
                    targets_completed = len(targets)
            finally:
                try:
                    context.close()
                except Exception:
                    pass

        return all_jobs, counts, failed_platforms, targets_completed

    def _carpet_scrape_104(
        self,
        page,
        target,
        config: RubricConfig,
        area_batches: List[str],
        max_pages: int,
        should_skip_fn,
        all_jobs: List[Job],
        seen_keys: set,
        counts: Dict[str, int],
        mark_blocked_fn: Callable[[str], None],
        company_matches_fn,
        is_intern_fn,
        cancel_event=None,
    ) -> None:
        queries: List[Tuple[str, bool]] = []
        for q in target.search_queries:
            queries.append((q, True))
            queries.append((f"{q} 實習", False))
            if q.isascii():
                queries.append((f"{q} intern", False))

        seen_q = set()
        unique_queries: List[Tuple[str, bool]] = []
        for q_str, is_nat in queries:
            if (q_str, is_nat) not in seen_q:
                seen_q.add((q_str, is_nat))
                unique_queries.append((q_str, is_nat))

        for q_str, is_native in unique_queries:
            for area_str in area_batches:
                if cancel_event and cancel_event.is_set():
                    return
                base_q: Dict[str, str] = {
                    "keyword": q_str,
                    "order": "16",
                    "asc": "0",
                    "mode": "s",
                }
                if is_native:
                    base_q["kwop"] = "11"
                    base_q["rostatus"] = "1024"
                if area_str:
                    base_q["area"] = area_str

                total_pages = max_pages
                for page_num in range(1, max_pages + 1):
                    if page_num > total_pages or (cancel_event and cancel_event.is_set()):
                        break
                    page_q = dict(base_q)
                    page_q["page"] = str(page_num)
                    api_url = f"https://www.104.com.tw/jobs/search/api/jobs?{urlencode(page_q, safe=',')}"

                    res_json = None
                    try:
                        # ponytail: in-page fetch() uses Chrome's native TLS fingerprint & session cookies cleanly.
                        fetch_res = page.evaluate(
                            """async (url) => {
                                const r = await fetch(url, {headers: {'Accept': 'application/json, text/plain, */*'}});
                                const text = await r.text();
                                return {status: r.status, text};
                            }""",
                            api_url,
                        )
                        status_code = fetch_res.get("status", 0)
                        if status_code == 200:
                            res_json = json.loads(fetch_res.get("text") or "{}")
                        elif status_code == 403:
                            # Fallback once via full page navigation + response wait
                            captured: List[dict] = []

                            def _on_resp(r):
                                if "/jobs/search/api/jobs" in r.url and r.status == 200:
                                    try:
                                        captured.append(r.json())
                                    except Exception:
                                        pass

                            page.on("response", _on_resp)
                            try:
                                search_url = f"https://www.104.com.tw/jobs/search/?{urlencode(page_q, safe=',')}"
                                page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                                for _ in range(12):
                                    if captured or "Just a moment" in (page.title() or ""):
                                        break
                                    page.wait_for_timeout(500)
                            finally:
                                try:
                                    page.remove_listener("response", _on_resp)
                                except Exception:
                                    pass

                            if "Just a moment" in (page.title() or ""):
                                mark_blocked_fn("104 遇到 Cloudflare 驗證頁面")
                                return
                            if captured:
                                res_json = captured[0]
                            else:
                                logger.warning(f"[104] 403 重試仍未取得 API 資料 ({q_str})，跳過此查詢。")
                                break
                        else:
                            logger.warning(f"[104] 地毯搜尋 HTTP {status_code} ({q_str})")
                            break
                    except Exception as e:
                        logger.warning(f"[104] 地毯搜尋請求異常 ({q_str}): {e}")
                        break

                    if not isinstance(res_json, dict):
                        break
                    meta_pg = res_json.get("metadata", {}).get("pagination", {})
                    if meta_pg.get("lastPage"):
                        total_pages = min(max_pages, int(meta_pg["lastPage"]))

                    raw_data = res_json.get("data", [])
                    items = raw_data if isinstance(raw_data, list) else (raw_data.get("list", []) if isinstance(raw_data, dict) else [])
                    if not items:
                        break

                    stop_older = False
                    for item in items:
                        if self._is_older_than_days(str(item.get("appearDate", "")), config.max_age_days):
                            stop_older = True
                            break
                        job = self._parse_104_item(item)
                        if not job:
                            continue
                        if not company_matches_fn(job.company, target):
                            continue
                        if not is_intern_fn(job, from_native_intern_filter=is_native):
                            continue
                        key = ("104", str(job.job_id))
                        if key in seen_keys:
                            continue
                        seen_keys.add(key)
                        if should_skip_fn and should_skip_fn("104", str(job.job_id)):
                            continue
                        all_jobs.append(job)
                        counts["104"] = counts.get("104", 0) + 1

                    if stop_older:
                        break
                    time.sleep(0.35)

    def _carpet_scrape_cake_solution_a(
        self,
        page,
        targets: List[Any],
        known_slugs: List[tuple[Any, str]],
        max_index_pages: int,
        should_skip_fn,
        all_jobs: List[Job],
        seen_keys: set,
        counts: Dict[str, int],
        mark_blocked_fn: Callable[[str], None],
        company_matches_fn,
        is_intern_fn,
        cancel_event=None,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        """
        Solution A for Cake: avoid Cloudflare-gated ?q= routes; scan non-WAF /jobs?job_types=internship
        pages once across all targets, plus direct /companies/<slug>/jobs pages for known slugs.
        """
        def _has_turnstile_block(html_text: str, page_title: str) -> bool:
            has_cf = any("challenges.cloudflare.com" in f.url for f in page.frames)
            return (
                "Just a moment" in page_title
                or "請稍候" in page_title
                or has_cf
                or "正在執行安全驗證" in (html_text[:2000] if html_text else "")
            )

        # Part 1: Global non-WAF internship index
        hit_rate_limit = False
        for page_idx in range(1, max_index_pages + 1):
            if cancel_event and cancel_event.is_set():
                return
            url = f"https://www.cake.me/jobs?job_types=internship&page={page_idx}"
            try:
                resp = page.goto(url, wait_until="load", timeout=25000)
                page.wait_for_timeout(1200)
            except Exception as e:
                logger.warning(f"[Cake] 實習總表第 {page_idx} 頁載入異常: {e}")
                break

            status = resp.status if resp else 200
            if status == 429:
                logger.warning("[Cake] 觸發 429 限流，暫停 6 秒後中止總表翻頁。")
                time.sleep(6.0)
                hit_rate_limit = True
                break

            html = page.content()
            if _has_turnstile_block(html, page.title() or ""):
                mark_blocked_fn("Cake 實習總表遇到 Cloudflare Turnstile WAF")
                return

            parsed = self._parse_cake_soup(BeautifulSoup(html, "html.parser"))
            if not parsed:
                break

            for job in parsed:
                if not any(company_matches_fn(job.company, t) for t in targets):
                    continue
                if not is_intern_fn(job, from_native_intern_filter=True):
                    continue
                key = ("cake", str(job.job_id))
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                if should_skip_fn and should_skip_fn("cake", str(job.job_id)):
                    continue
                all_jobs.append(job)
                counts["cake"] = counts.get("cake", 0) + 1

            time.sleep(2.2)

        if hit_rate_limit:
            return

        # Part 2: Direct company pages for known Cake slugs
        visited_slugs = set()
        for idx, (target, slug) in enumerate(known_slugs, 1):
            if cancel_event and cancel_event.is_set():
                return
            if slug.lower() in visited_slugs:
                continue
            visited_slugs.add(slug.lower())
            if progress_cb:
                progress_cb(f"🍰 [Cake 公司直達 {idx}/{len(known_slugs)}] `{target.display_name}` (`/companies/{slug}`)...")

            for page_idx in range(1, 3):
                if cancel_event and cancel_event.is_set():
                    return
                comp_url = f"https://www.cake.me/companies/{quote(slug)}/jobs?page={page_idx}"
                try:
                    resp = page.goto(comp_url, wait_until="load", timeout=25000)
                    page.wait_for_timeout(1200)
                except Exception as e:
                    logger.warning(f"[Cake] 公司頁載入異常 ({slug}): {e}")
                    break

                status = resp.status if resp else 200
                if status == 404:
                    break
                if status == 429:
                    logger.warning(f"[Cake] 公司頁 ({slug}) 觸發 429 限流，停止後續 Cake 請求。")
                    return

                html = page.content()
                if _has_turnstile_block(html, page.title() or ""):
                    mark_blocked_fn(f"Cake 公司頁 ({slug}) 遇到 Cloudflare Turnstile WAF")
                    return

                parsed = self._parse_cake_soup(BeautifulSoup(html, "html.parser"))
                if not parsed:
                    break

                for job in parsed:
                    if not company_matches_fn(job.company, target):
                        continue
                    if not is_intern_fn(job, from_native_intern_filter=False):
                        continue
                    key = ("cake", str(job.job_id))
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    if should_skip_fn and should_skip_fn("cake", str(job.job_id)):
                        continue
                    all_jobs.append(job)
                    counts["cake"] = counts.get("cake", 0) + 1

                time.sleep(2.2)

    def _carpet_scrape_1111(
        self,
        page,
        target,
        c0_str: str,
        max_pages: int,
        should_skip_fn,
        all_jobs: List[Job],
        seen_keys: set,
        counts: Dict[str, int],
        mark_blocked_fn: Callable[[str], None],
        company_matches_fn,
        is_intern_fn,
        cancel_event=None,
    ) -> None:
        # ponytail: pass pure company query to 1111 ks= (space acts as OR and causes noisy results).
        queries: List[Tuple[str, bool]] = []
        for q in target.search_queries:
            queries.append((q, True))
            queries.append((q, False))

        seen_q = set()
        for q_str, is_native in queries:
            if (q_str, is_native) in seen_q:
                continue
            seen_q.add((q_str, is_native))
            route = "search/intern" if is_native else "search/job"

            for page_idx in range(1, max_pages + 1):
                if cancel_event and cancel_event.is_set():
                    return
                parts = [f"page={page_idx}", "col=ab", "sort=desc", f"ks={quote(q_str)}"]
                if c0_str:
                    parts.append(f"c0={c0_str}")
                url = f"https://www.1111.com.tw/{route}?" + "&".join(parts)

                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=25000)
                    for _ in range(12):
                        t = page.title() or ""
                        if "1111" in t or "Just a moment" in t:
                            break
                        page.wait_for_timeout(500)
                    try:
                        page.wait_for_selector(".job-card, .job_item, .job-item, a[href*='/job/']", timeout=2000)
                    except Exception:
                        pass
                except Exception as e:
                    logger.warning(f"[1111] 載入異常 ({q_str}): {e}")
                    break

                soup = BeautifulSoup(page.content(), "html.parser")
                parsed = self._parse_1111_soup(soup, is_intern=is_native)
                title_now = page.title() or ""
                has_cf = any("challenges.cloudflare.com" in f.url or "turnstile" in f.url for f in page.frames)
                if not parsed and (has_cf or "Just a moment" in title_now or "Loading" in title_now):
                    mark_blocked_fn("1111 遇到 Cloudflare Turnstile 驗證")
                    return
                if not parsed:
                    break

                for job in parsed:
                    if not company_matches_fn(job.company, target):
                        continue
                    if not is_intern_fn(job, from_native_intern_filter=is_native):
                        continue
                    key = ("1111", str(job.job_id))
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    if should_skip_fn and should_skip_fn("1111", str(job.job_id)):
                        continue
                    all_jobs.append(job)
                    counts["1111"] = counts.get("1111", 0) + 1

                time.sleep(0.5)

import argparse
import asyncio
import json
import os
import re
from datetime import datetime, timezone, timedelta
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

HKT = timezone(timedelta(hours=8))

RACECARD_URL = "https://racing.hkjc.com/racing/information/Chinese/Racing/RaceCard.aspx"


def get_hkt_now_str() -> str:
    return datetime.now(HKT).strftime("%Y-%m-%d %H:%M:%S")


async def fetch_racecard_html(page, race_no: int = 1, race_date: str = "", racecourse: str = "") -> str:
    url = RACECARD_URL
    params = []
    if race_date:
        params.append(f"RaceDate={race_date}")
    if racecourse:
        params.append(f"Racecourse={racecourse}")
    if race_no:
        params.append(f"RaceNo={race_no}")
    if params:
        url = f"{url}?{'&'.join(params)}"

    for attempt in range(3):
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_selector("table", timeout=15000)
            await page.wait_for_timeout(1500)
            return await page.content()
        except Exception as e:
            print(f"[重試 {attempt+1}/3] 第 {race_no} 場載入較慢: {e}")
            await page.wait_for_timeout(2000)

    return await page.content()


def parse_meeting_info(soup: BeautifulSoup) -> dict:
    """解析賽馬日日期、場地及總場數"""
    text = soup.get_text(" ", strip=True)
    date_match = re.search(r"(\d{4}年\d{1,2}月\d{1,2}日|\d{2}/\d{2}/\d{4})", text)
    venue = "ST" if "沙田" in text else ("HV" if "跑馬地" in text else "ST")
    venue_zh = "沙田" if venue == "ST" else "跑馬地"

    race_links = soup.select("a[href*='RaceNo=']")
    race_nos = set()
    for a in race_links:
        m = re.search(r"RaceNo=(\d+)", a.get("href", ""))
        if m:
            race_nos.add(int(m.group(1)))

    total_races = max(race_nos) if race_nos else 10
    return {
        "dateText": date_match.group(1) if date_match else datetime.now(HKT).strftime("%d/%m/%Y"),
        "venue": venue,
        "venueZh": venue_zh,
        "totalRaces": total_races,
    }


def parse_single_race(soup: BeautifulSoup, race_no: int) -> dict:
    """解析單場排位表所有出賽馬匹"""
    header_div = soup.find("div", class_="f_fs13") or soup.find("span", class_="f_fl")
    race_title = header_div.get_text(" ", strip=True) if header_div else f"第 {race_no} 場"

    dist_match = re.search(r"(\d{4})米", race_title)
    distance = int(dist_match.group(1)) if dist_match else 1200

    class_match = re.search(r"(第[一二三四五]班|新馬賽|一級賽|二級賽|三級賽|四歲)", race_title)
    race_class = class_match.group(1) if class_match else "第四班"

    track_type = "全天候跑道" if "全天候" in race_title else "草地"

    horses = []
    tables = soup.find_all("table")
    target_table = None
    for tbl in tables:
        hdr = tbl.get_text(" ", strip=True)
        if "馬匹編號" in hdr and "馬名" in hdr and "騎師" in hdr:
            target_table = tbl
            break

    if target_table:
        rows = target_table.find_all("tr")
        for tr in rows[1:]:
            cols = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
            if len(cols) < 7 or not cols[0].isdigit():
                continue

            horse_no = int(cols[0])
            recent_form = cols[1] if len(cols) > 1 else ""
            horse_name = ""
            brand_no = ""
            weight = 120
            jockey = ""
            draw = 0
            trainer = ""
            rating = 0
            gear = ""

            for idx, val in enumerate(cols):
                if idx in (2, 3) and re.search(r"[\u4e00-\u9fff]{2,}", val) and not horse_name:
                    horse_name = val.split()[0]
                m_brand = re.match(r"^[A-Z]\d{3}$", val)
                if m_brand:
                    brand_no = val

            clean_cols = [c for c in cols if c != ""]
            if len(clean_cols) >= 9:
                for i in range(2, min(len(clean_cols), 8)):
                    if clean_cols[i].isdigit() and 103 <= int(clean_cols[i]) <= 136:
                        weight = int(clean_cols[i])
                        if i + 1 < len(clean_cols):
                            jockey = clean_cols[i + 1]
                        if i + 2 < len(clean_cols) and clean_cols[i + 2].isdigit():
                            draw = int(clean_cols[i + 2])
                        if i + 3 < len(clean_cols):
                            trainer = clean_cols[i + 3]
                        if i + 4 < len(clean_cols) and clean_cols[i + 4].isdigit():
                            rating = int(clean_cols[i + 4])
                        break
                gear = clean_cols[-1] if len(clean_cols[-1]) <= 12 and not clean_cols[-1].isdigit() else ""

            horses.append({
                "no": horse_no,
                "name": horse_name or f"{horse_no}號馬",
                "brandNo": brand_no,
                "recentForm": recent_form,
                "weight": weight,
                "jockey": jockey,
                "draw": draw,
                "trainer": trainer,
                "rating": rating,
                "gear": gear,
                "sameDistRuns": [],
                "trackwork21d": [],
                "jockeyTrainerGallops": 0
            })

    return {
        "raceNo": race_no,
        "title": race_title,
        "distance": distance,
        "raceClass": race_class,
        "trackType": track_type,
        "horses": horses,
    }


async def scrape_all() -> dict:
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
            locale="zh-HK",
        )
        page = await context.new_page()

        # 阻擋圖片與字型載入，大幅加快抓取速度並避免逾時
        await page.route("**/*.{png,jpg,jpeg,gif,webp,svg,woff,woff2,ttf}", lambda route: route.abort())

        html_r1 = await fetch_racecard_html(page, race_no=1)
        soup_r1 = BeautifulSoup(html_r1, "lxml")
        meeting = parse_meeting_info(soup_r1)

        races = [parse_single_race(soup_r1, 1)]

        for r in range(2, meeting["totalRaces"] + 1):
            try:
                html_r = await fetch_racecard_html(page, race_no=r)
                soup_r = BeautifulSoup(html_r, "lxml")
                races.append(parse_single_race(soup_r, r))
            except Exception as exc:
                print(f"[警告] 第 {r} 場抓取失敗: {exc}")

        await browser.close()

    return {
        "updatedAt": get_hkt_now_str(),
        "source": "HKJC Official RaceCard",
        "meeting": meeting,
        "races": races,
    }


def inject_data_into_html(html_path: str, payload: dict):
    """將最新 JSON 數據與更新時間注入 index.html"""
    if not os.path.exists(html_path):
        print(f"[略過] 找不到 {html_path}")
        return

    with open(html_path, "r", encoding="utf-8") as f:
        content = f.read()

    time_only = payload["updatedAt"].split(" ")[1]
    content = re.sub(
        r'(<span id="lastSyncTime"[^>]*>)(.*?)(</span>)',
        rf"\g<1>{time_only}\g<3>",
        content,
        count=1,
    )

    json_str = json.dumps(payload, ensure_ascii=False)
    data_script = (
        f'<!-- HKJC_AUTO_DATA_START -->\n'
        f'<script id="hkjc-auto-data">\n'
        f'  window.HKJC_LATEST_DATA = {json_str};\n'
        f'</script>\n'
        f'<!-- HKJC_AUTO_DATA_END -->'
    )

    if "<!-- HKJC_AUTO_DATA_START -->" in content:
        content = re.sub(
            r"<!-- HKJC_AUTO_DATA_START -->.*?<!-- HKJC_AUTO_DATA_END -->",
            data_script,
            content,
            flags=re.DOTALL,
        )
    else:
        content = content.replace("</head>", f"  {data_script}\n</head>", 1)

    with open(html_path, "w", encoding="utf-8") as f:
        f.write(content)
    print(f"[成功] 已更新 {html_path} (時間: {payload['updatedAt']})")


async def main():
    parser = argparse.ArgumentParser(description="HKJC 賽馬排位與晨操自動抓取腳本")
    parser.add_argument("--out", default="data/race_days.json", help="輸出 JSON 檔案路徑")
    parser.add_argument("--update-html", default="index.html", help="要同步更新的 HTML 檔案路徑")
    args = parser.parse_args()

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    payload = await scrape_all()

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"[成功] 已寫入 {args.out}，共 {len(payload['races'])} 場賽事")

    if args.update_html:
        inject_data_into_html(args.update_html, payload)


if __name__ == "__main__":
    asyncio.run(main())

#!/usr/bin/env python3
"""
CFA (cfa.com.cy) schedule scraper -> monthly HTML for referees.

Flow:
  1. Read the site menu and collect every /Gr/competitions/{id} link (all leagues & cups).
  2. Open each competition page and collect its /Gr/fixtures/{stageId} links (phases).
  3. Parse each fixtures page: matchday headings, date headings, game rows
     (home, time-or-score, away, venue).
  4. Write schedule.json + schedule.html (self-contained, monthly tabs, filters).

Usage:
  pip install requests beautifulsoup4
  python cfa_schedule.py                       # all competitions
  python cfa_schedule.py --only "Κ-19|Futsal"  # regex filter on competition name
  python cfa_schedule.py --refresh             # ignore cache
  python cfa_schedule.py --debug               # keep raw row text in JSON
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, Comment, Tag

BASE = "https://www.cfa.com.cy"
LANG = "Gr"
UA = "Mozilla/5.0 (compatible; referee-schedule/1.0)"

RE_COMP = re.compile(r"/(?:Gr|En)/competitions/(\d+)")
RE_FIX = re.compile(r"/(?:Gr|En)/fixtures/\s*(\d+)")
RE_GAME = re.compile(r"/game_details/(\d+)/(\d+)")
RE_DATE_TXT = re.compile(r"\b(\d{1,2})[-/ ]([^\W\d_]{3,})[-/ ](\d{4})\b")
RE_DATE_NUM = re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})\b")

MONTHS = {
    "ιανουαριου": 1, "φεβρουαριου": 2, "μαρτιου": 3, "απριλιου": 4, "μαιου": 5,
    "ιουνιου": 6, "ιουλιου": 7, "αυγουστου": 8, "σεπτεμβριου": 9,
    "οκτωβριου": 10, "νοεμβριου": 11, "δεκεμβριου": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7,
    "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def norm(s: str) -> str:
    """Lowercase + strip Greek accents/diaeresis."""
    s = unicodedata.normalize("NFD", s)
    return "".join(c for c in s if unicodedata.category(c) != "Mn").lower().strip()


def parse_date(text: str) -> str | None:
    m = RE_DATE_TXT.search(text)
    if m:
        d, mon, y = m.groups()
        key = norm(mon)
        month = MONTHS.get(key) or MONTHS.get(key[:3])
        if month:
            return f"{int(y):04d}-{month:02d}-{int(d):02d}"
    m = RE_DATE_NUM.search(text)
    if m:
        d, mo, y = map(int, m.groups())
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    return None


def category(name: str) -> str:
    n = norm(name)
    if "futsal" in n:
        return "Futsal"
    if "γυναικ" in n or "κορασ" in n or "κοριτσ" in n:
        return "Γυναίκες"
    if "παιδ" in n:
        return "Παίδες"
    if "νεων" in n or "κ-19" in n:
        return "Νέοι"
    return "Άνδρες"


# --------------------------------------------------------------------------- fetch
class Fetcher:
    def __init__(self, cache_dir: Path, delay: float, max_age_h: float, refresh: bool):
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.delay, self.max_age, self.refresh = delay, max_age_h * 3600, refresh
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "el,en;q=0.8"})
        self._last = 0.0

    def get(self, path: str) -> str | None:
        url = urljoin(BASE, path.replace(" ", ""))
        f = self.cache_dir / (hashlib.sha1(url.encode()).hexdigest() + ".html")
        if f.exists() and not self.refresh and time.time() - f.stat().st_mtime < self.max_age:
            return f.read_text("utf-8")
        wait = self.delay - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        for attempt in range(3):
            try:
                r = self.s.get(url, timeout=30)
                self._last = time.time()
                if r.status_code == 404:
                    return None
                r.raise_for_status()
                r.encoding = r.encoding or "utf-8"
                f.write_text(r.text, "utf-8")
                return r.text
            except requests.RequestException as e:
                print(f"  ! {url}: {e} (attempt {attempt + 1})", file=sys.stderr)
                time.sleep(2 * (attempt + 1))
        return None


# --------------------------------------------------------------------------- discovery
def discover_competitions(html: str) -> list[tuple[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    out, seen = [], set()
    for a in soup.find_all("a", href=RE_COMP):
        cid = RE_COMP.search(a["href"]).group(1)
        name = a.get_text(" ", strip=True)
        if cid not in seen and name:
            seen.add(cid)
            out.append((cid, name))
    return out


def stages_for(html: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    ids: list[str] = []
    for a in soup.find_all("a", href=True):
        m = RE_FIX.search(a["href"]) or RE_GAME.search(a["href"])
        if m and m.group(1) not in ids:
            ids.append(m.group(1))
    return ids


def stage_name(soup: BeautifulSoup, fallback: str) -> str:
    """Phase name from the page header, e.g. "Cyprus League ... - Α' Φάση"."""
    h = soup.select_one(".fixtures-comp-header")
    t = h.get_text(" ", strip=True) if h else ""
    return re.sub(r"\s+", " ", t) or fallback


# --------------------------------------------------------------------------- parsing
# Each fixtures page holds the schedule twice: a mobile block (div.mob-fixtures, where
# date and venue are hidden in HTML comments) and a desktop <table>. We read only the
# table: h4.compstage-header = matchday, h5.fixures-game-date = date, and
# tr.fixures-game-table rows with 8 cells:
#   [home, crest, score|time|empty, crest, away, venue, icon, link]
RE_MATCH_ID = re.compile(r"/game_details/(\d+)/(\d+)")
RE_SCORE_IN = re.compile(r"(\d{1,2})\s*[-–]\s*(\d{1,2})")
RE_TIME_IN = re.compile(r"\b(\d{1,2}):(\d{2})\b")


def _cell(td: Tag) -> str:
    return re.sub(r"\s+", " ", td.get_text(" ", strip=True)).strip()


def _match_id(row: Tag) -> str:
    a = row.find("a", href=RE_MATCH_ID)
    if a:
        return RE_MATCH_ID.search(a["href"]).group(2)
    for c in row.find_all(string=lambda s: isinstance(s, Comment)):   # unplayed games: link only in a comment
        m = RE_MATCH_ID.search(c)
        if m:
            return m.group(2)
    return ""


def parse_fixtures(html: str, comp_name: str, stage_id: str, debug=False) -> tuple[str, list[dict]]:
    soup = BeautifulSoup(html, "html.parser")
    sname = stage_name(soup, comp_name)
    tables = [t for t in soup.find_all("table") if t.select_one("tr.fixures-game-table td")]
    games: list[dict] = []
    for table in tables:
        md, day = None, None
        for el in table.find_all(["h4", "h5", "tr"]):
            classes = el.get("class") or []
            if el.name == "h4" and "compstage-header" in classes:
                m = re.search(r"\d+", el.get_text(" ", strip=True))
                md, day = (int(m.group()) if m else None), None
            elif el.name == "h5" and "fixures-game-date" in classes:
                d = parse_date(el.get_text(" ", strip=True))
                day = d if d and not d.startswith("1970") else None    # 01-01-1970 = no date yet
            elif el.name == "tr" and "fixures-game-table" in classes:
                tds = el.find_all("td", recursive=False)
                if len(tds) < 6:
                    continue
                home, mid, away, venue = _cell(tds[0]), _cell(tds[2]), _cell(tds[4]), _cell(tds[5])
                if not home or not away:
                    continue
                g = {"home": home, "away": away, "venue": venue, "time": "", "score": "",
                     "status": "scheduled", "note": ""}
                if (m := RE_SCORE_IN.search(mid)):
                    g["score"], g["status"] = f"{m.group(1)}-{m.group(2)}", "played"
                elif (m := RE_TIME_IN.search(mid)):
                    g["time"] = f"{int(m.group(1)):02d}:{m.group(2)}"
                elif mid:
                    g["note"] = mid                      # e.g. postponed / awarded
                mid_id = _match_id(el)
                if mid_id:
                    g["match_id"] = mid_id
                    g["url"] = f"{BASE}/{LANG}/game_details/{stage_id}/{mid_id}"
                g.update({"comp": comp_name, "stage": sname, "stage_id": stage_id,
                          "cat": category(comp_name), "md": md, "date": day})
                if not day and not g["score"]:
                    g["status"] = "tbc"
                if debug:
                    g["raw"] = " | ".join(_cell(td) for td in tds)
                games.append(g)
    return sname, games


def dedupe(games: list[dict]) -> list[dict]:
    """The same game can be listed by more than one competition page; key on match id."""
    best: dict[tuple, dict] = {}
    for g in games:
        k = ("id", g["match_id"]) if g.get("match_id") else \
            ("n", g["stage_id"], g["md"], norm(g["home"]), norm(g["away"]))
        best.setdefault(k, g)
    return sorted(best.values(), key=lambda g: (g["date"] or "9999", g["time"] or "99:99", g["comp"]))


# --------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="schedule.html")
    ap.add_argument("--json", default="schedule.json")
    ap.add_argument("--only", help="regex filter on competition name")
    ap.add_argument("--delay", type=float, default=1.0, help="seconds between requests")
    ap.add_argument("--cache", default=".cfa_cache")
    ap.add_argument("--max-age", type=float, default=6, help="cache hours")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--from-json", help="skip scraping, only render HTML from this JSON")
    ap.add_argument("--min-games", type=int, default=50,
                    help="fail (and keep the old page) if fewer games are scraped")
    args = ap.parse_args()

    if args.from_json:
        games = json.loads(Path(args.from_json).read_text("utf-8"))["games"]
        render(games, Path(args.out))
        print(f"HTML -> {args.out}")
        return

    f = Fetcher(Path(args.cache), args.delay, args.max_age, args.refresh)
    home = f.get(f"/{LANG}/home")
    if not home:
        sys.exit("Could not load the CFA home page.")
    comps = discover_competitions(home)
    if args.only:
        rx = re.compile(args.only, re.I)
        comps = [c for c in comps if rx.search(c[1])]
    print(f"{len(comps)} competitions")

    all_games: list[dict] = []
    stats: list[tuple[str, str, int, int, str]] = []   # comp, stage, games, undated, status
    for cid, cname in comps:
        chtml = f.get(f"/{LANG}/competitions/{cid}")
        stages = stages_for(chtml) if chtml else []
        if not stages:
            stages = [cid]
        for sid in stages:
            fhtml = f.get(f"/{LANG}/fixtures/{sid}")
            if not fhtml:
                stats.append((cname, sid, 0, 0, "fetch failed"))
                continue
            sname, games = parse_fixtures(fhtml, cname, sid, args.debug)
            undated = sum(1 for g in games if not g["date"])
            print(f"  {cname[:55]:55} [{sid}] {len(games):4} games ({undated} undated)")
            if not games:
                Path(args.cache, f"EMPTY_{sid}.html").write_text(fhtml, "utf-8")
            stats.append((cname, sid, len(games), undated, "ok" if games else "EMPTY"))
            all_games.extend(games)

    games = dedupe(all_games)
    problems = health_check(games, stats, args.min_games)
    write_summary(games, stats, problems)
    if problems:
        print("\nHEALTH CHECK FAILED:\n  - " + "\n  - ".join(problems), file=sys.stderr)
        sys.exit(1)   # nothing written -> the old published page stays online

    Path(args.json).write_text(json.dumps(
        {"generated": now_cy().isoformat(timespec="minutes"), "games": games},
        ensure_ascii=False, indent=1), "utf-8")
    render(games, Path(args.out))
    print(f"\n{len(games)} games -> {args.out} / {args.json}")


def now_cy() -> datetime:
    """Current time in Cyprus (GitHub runners use UTC)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Nicosia"))
    except Exception:
        return datetime.now()


def health_check(games: list[dict], stats: list, min_games: int) -> list[str]:
    problems = []
    if not stats:
        problems.append("No competitions found in the site menu (layout changed?)")
    if len(games) < min_games:
        problems.append(f"Only {len(games)} games scraped (minimum {min_games})")
    bad = [s for s in stats if s[4] != "ok"]
    if stats and len(bad) > len(stats) / 2:
        problems.append(f"{len(bad)} of {len(stats)} fixture pages are empty or failed")
    no_md = sum(1 for g in games if g["md"] is None)
    if games and no_md > len(games) * 0.2:
        problems.append(f"{no_md} of {len(games)} games have no matchday (page layout changed?)")
    no_venue = sum(1 for g in games if g["status"] == "scheduled" and not g["venue"])
    sched = sum(1 for g in games if g["status"] == "scheduled")
    if sched and no_venue > sched * 0.5:
        problems.append(f"{no_venue} of {sched} scheduled games have no venue (page layout changed?)")
    today = now_cy().date().isoformat()
    if games and not any(g["date"] and g["date"] >= today for g in games):
        problems.append("No upcoming games found (date parsing broken?)")
    return problems


def write_summary(games: list[dict], stats: list, problems: list[str]):
    """Markdown summary shown on the GitHub Actions run page."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [f"## CFA schedule — {now_cy():%d/%m/%Y %H:%M}",
             f"**{len(games)} games**, {len(stats)} fixture pages", ""]
    if problems:
        lines += ["### ❌ Health check failed", *[f"- {p}" for p in problems], ""]
    lines += ["| Competition | Stage id | Games | Undated | Status |", "|---|---|---:|---:|---|"]
    lines += [f"| {c} | {s} | {n} | {u} | {'✅' if st == 'ok' else '⚠️ ' + st} |" for c, s, n, u, st in stats]
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def render(games: list[dict], out: Path):
    tpl = (Path(__file__).with_name("template.html")).read_text("utf-8")
    data = json.dumps(games, ensure_ascii=False).replace("</", "<\\/")
    html = (tpl.replace("__DATA__", data)
               .replace("__GENERATED__", now_cy().strftime("%d/%m/%Y %H:%M")))
    out.write_text(html, "utf-8")


if __name__ == "__main__":
    main()

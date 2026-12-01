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
from bs4 import BeautifulSoup, NavigableString, Tag

BASE = "https://www.cfa.com.cy"
LANG = "Gr"
UA = "Mozilla/5.0 (compatible; referee-schedule/1.0)"

RE_COMP = re.compile(r"/(?:Gr|En)/competitions/(\d+)")
RE_FIX = re.compile(r"/(?:Gr|En)/fixtures/\s*(\d+)")
RE_GAME = re.compile(r"/game_details/(\d+)/(\d+)")
RE_MD = re.compile(r"(\d+)\s*(?:η|st|nd|rd|th)?\s*(?:Αγωνιστική|Matchday)", re.I)
RE_DATE_TXT = re.compile(r"\b(\d{1,2})[-/ ]([^\W\d_]{3,})[-/ ](\d{4})\b")
RE_DATE_NUM = re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})\b")
RE_TIME = re.compile(r"^\d{1,2}:\d{2}$")
RE_SCORE = re.compile(r"^\d{1,2}\s*[-–]\s*\d{1,2}$")
IGNORE = {"Περισσότερα", "More", "vs", "VS", "-", "–"}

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
    """Phase name from the selected competition <option> (e.g. '... - Α' Φάση')."""
    for o in soup.select("option[selected]"):
        t = o.get_text(" ", strip=True)
        if t and not re.fullmatch(r"\d{4}\s*-\s*\d{4}", t):
            return t
    return fallback


# --------------------------------------------------------------------------- parsing
def _is_token(s: str) -> bool:
    return bool(RE_TIME.match(s) or RE_SCORE.match(s))


def _has_heading(el: Tag) -> bool:
    for s in el.stripped_strings:
        if RE_MD.search(s) or parse_date(s):
            return True
    return False


def _token_count(el: Tag) -> int:
    return sum(1 for s in el.stripped_strings if _is_token(s))


def find_rows(root: Tag) -> list[Tag]:
    """A row = the largest element that holds exactly one time/score token and no
    matchday/date heading. Starting from crests (preferred) or from the token itself."""
    starts: list[Tag] = []
    crests = [img for img in root.find_all("img") if "ClubLogos" in (img.get("src") or "")]
    if crests:
        for img in crests:
            p = img.parent
            while p is not None and p is not root:
                if sum(1 for i in p.find_all("img") if "ClubLogos" in (i.get("src") or "")) >= 2:
                    break
                p = p.parent
            if p is not None and p is not root:
                starts.append(p)
    else:
        for s in root.find_all(string=True):
            if _is_token(s.strip()):
                starts.append(s.parent)

    rows, seen = [], set()
    for el in starts:
        if _token_count(el) > 1 or _has_heading(el):
            continue
        while el.parent is not None and el.parent is not root:
            p = el.parent
            if _token_count(p) > 1 or _has_heading(p):
                break
            if sum(1 for i in p.find_all("img") if "ClubLogos" in (i.get("src") or "")) > 2:
                break
            el = p
        if id(el) not in seen:
            seen.add(id(el))
            rows.append(el)
    return rows


def parse_row(row: Tag) -> dict | None:
    strings = [s for s in row.stripped_strings if s not in IGNORE]
    idx = next((i for i, s in enumerate(strings) if _is_token(s)), None)
    g = {"home": "", "away": "", "venue": "", "time": "", "score": "", "status": "scheduled"}
    if idx is None:
        # e.g. postponed / no time yet: assume [home, away, venue...]
        if len(strings) < 2:
            return None
        g["home"], g["away"] = strings[0], strings[1]
        g["venue"] = " / ".join(strings[2:])
        g["status"] = "tbc"
    else:
        tok = strings[idx]
        if RE_TIME.match(tok):
            g["time"] = tok.zfill(5)
        else:
            g["score"] = re.sub(r"\s+", "", tok).replace("–", "-")
            g["status"] = "played"
        g["home"] = " ".join(strings[:idx])
        after = strings[idx + 1:]
        g["away"] = after[0] if after else ""
        g["venue"] = " / ".join(after[1:])
    if not g["home"] or not g["away"]:
        return None
    link = row.find("a", href=RE_GAME) or row.find_parent("a", href=RE_GAME)
    if link:
        g["url"] = urljoin(BASE, link["href"])
    return g


def parse_fixtures(html: str, comp_name: str, stage_id: str, debug=False) -> tuple[str, list[dict]]:
    soup = BeautifulSoup(html, "html.parser")
    sname = stage_name(soup, comp_name)
    root = soup.find("main") or soup.body or soup
    for t in root.find_all(["nav", "header", "footer", "script", "style", "select", "form"]):
        t.decompose()

    rows = find_rows(root)
    row_ids = {id(r): r for r in rows}
    games, md, day = [], None, None

    # walk in document order; strings update state, row tags emit games
    stack = [root]
    order: list = []
    def walk(node):
        for ch in node.children:
            if isinstance(ch, Tag):
                if id(ch) in row_ids:
                    order.append(("row", ch))
                else:
                    walk(ch)
            elif isinstance(ch, NavigableString):
                s = str(ch).strip()
                if s:
                    order.append(("text", s))
    walk(root)

    for kind, val in order:
        if kind == "text":
            m = RE_MD.search(val)
            if m:
                md, day = int(m.group(1)), None   # new matchday block resets date
                continue
            d = parse_date(val)
            if d:
                day = d
            continue
        g = parse_row(val)
        if not g:
            continue
        g.update({"comp": comp_name, "stage": sname, "stage_id": stage_id,
                  "cat": category(comp_name), "md": md, "date": day})
        if debug:
            g["raw"] = " | ".join(val.stripped_strings)
        games.append(g)
    return sname, games


def dedupe(games: list[dict]) -> list[dict]:
    best: dict[tuple, dict] = {}
    for g in games:
        k = (g["stage_id"], g["md"], norm(g["home"]), norm(g["away"]))
        cur = best.get(k)
        score = (bool(g["date"]), bool(g["venue"]), bool(g["time"] or g["score"]))
        if cur is None or score > (bool(cur["date"]), bool(cur["venue"]), bool(cur["time"] or cur["score"])):
            best[k] = g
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

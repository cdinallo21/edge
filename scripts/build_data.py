"""Pull NFL odds (The Odds API) and player stats (nflverse) into data/*.json for the Edge app.

Env:
  ODDS_API_KEY   required (GitHub secret)
  BOOKS          bookmaker keys, default: fanduel,draftkings,betmgm,espnbet,fanatics,novig,bet365
  PROP_MARKETS   default: player_pass_yds,player_rush_yds,player_reception_yds,player_receptions
  SEASON         default: current NFL season
  DAYS_AHEAD     only pull props for games starting within this many days (default 7)
"""
import csv, datetime as dt, io, json, os, sys, urllib.error, urllib.parse, urllib.request
from collections import defaultdict

KEY = os.environ.get("ODDS_API_KEY", "").strip()
BOOKS = os.environ.get("BOOKS", "fanduel,draftkings,betmgm,espnbet,fanatics,novig,bet365")  # ESPN BET now returns as "theScore Bet"
PROPS = os.environ.get("PROP_MARKETS", "player_pass_yds,player_rush_yds,player_reception_yds,player_receptions")
NOW = dt.datetime.now(dt.timezone.utc)
SEASON = int(os.environ.get("SEASON") or (NOW.year if NOW.month >= 8 else NOW.year - 1))
DAYS = float(os.environ.get("DAYS_AHEAD", "7"))
BASE = "https://api.the-odds-api.com/v4/sports/americanfootball_nfl/"
os.makedirs("data", exist_ok=True)
remaining = None


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "edge-data/1.0"})
    with urllib.request.urlopen(req, timeout=90) as r:
        return r.read(), r.headers


def odds(path, **q):
    global remaining
    q["apiKey"] = KEY
    q["oddsFormat"] = "american"
    for attempt in ({"bookmakers": BOOKS}, {"regions": "us,us_ex"}):
        url = BASE + path + "?" + urllib.parse.urlencode({**q, **attempt})
        try:
            body, h = get(url)
            remaining = h.get("x-requests-remaining", remaining)
            return json.loads(body)
        except urllib.error.HTTPError as e:
            if e.code in (401, 429):
                raise
            print(f"  {path} with {attempt} -> HTTP {e.code}, trying fallback", file=sys.stderr)
    return []


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def pull_odds():
    if not KEY:
        print("No ODDS_API_KEY; skipping odds", file=sys.stderr)
        return
    events = odds("odds", markets="h2h,spreads,totals")
    cutoff = NOW + dt.timedelta(days=DAYS)
    for ev in events:
        start = dt.datetime.fromisoformat(ev["commence_time"].replace("Z", "+00:00"))
        if start > cutoff:
            continue
        d = odds(f"events/{ev['id']}/odds", markets=PROPS)
        for b in (d or {}).get("bookmakers", []):
            tgt = next((x for x in ev["bookmakers"] if x["key"] == b["key"]), None)
            if tgt:
                tgt["markets"] += b["markets"]
            else:
                ev["bookmakers"].append(b)
    out = {"updated": NOW.isoformat(), "remaining": remaining, "events": events}
    json.dump(out, open("data/odds.json", "w"), separators=(",", ":"))
    print(f"odds: {len(events)} events, credits left {remaining}")


def read_csv(urls):
    for u in urls:
        try:
            body, _ = get(u)
            return list(csv.DictReader(io.StringIO(body.decode("utf-8"))))
        except Exception as e:
            print(f"  {u}: {e}", file=sys.stderr)
    return []


def norm(s):
    import re
    s = re.sub(r"[.'’]", "", s.lower())
    s = re.sub(r"\b(jr|sr|ii|iii|iv)\b", "", s)
    return " ".join(s.split())


FIX = {"LA": "LAR", "JAC": "JAX", "WSH": "WAS", "OAK": "LV", "SD": "LAC", "STL": "LAR"}


def pull_stats():
    rel = "https://github.com/nflverse/nflverse-data/releases/download/"
    rows = read_csv([rel + f"stats_player/stats_player_week_{SEASON}.csv", rel + f"player_stats/player_stats_{SEASON}.csv"])
    if not rows:
        print("no nflverse stats found", file=sys.stderr)
        return
    rows = [r for r in rows if r.get("season_type", "REG") in ("REG", "POST")]
    rows.sort(key=lambda r: int(num(r.get("week"))), reverse=True)
    cols = {"pass": "passing_yards", "patt": "attempts", "pcmp": "completions", "rush": "rushing_yards",
            "ratt": "carries", "rec": "receiving_yards", "recs": "receptions"}
    players = {}
    allowed = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
    last_week = 0
    for r in rows:
        name = r.get("player_display_name") or r.get("player_name") or ""
        team = FIX.get(r.get("team") or r.get("recent_team") or "", r.get("team") or r.get("recent_team") or "")
        opp = FIX.get(r.get("opponent_team", ""), r.get("opponent_team", ""))
        pos = r.get("position", "")
        wk = int(num(r.get("week")))
        last_week = max(last_week, wk)
        key = norm(name)
        p = players.setdefault(key, {"n": name, "team": team, "pos": pos, "logs": {k: [] for k in cols}})
        for k, c in cols.items():
            v = num(r.get(c))
            if pos == "QB" and k in ("pass", "patt", "pcmp") and num(r.get("attempts")) < 5:
                continue
            if k in ("rush", "ratt") and pos not in ("RB", "QB", "FB", "WR"):
                continue
            if k in ("rec", "recs") and pos not in ("WR", "TE", "RB"):
                continue
            if k in ("pass", "patt", "pcmp") and pos != "QB":
                continue
            p["logs"][k].append(round(v, 1))
        if opp:
            g = allowed[opp][wk]
            if pos == "QB":
                g["pass"] += num(r.get("passing_yards"))
            if pos == "RB":
                g["rush"] += num(r.get("rushing_yards"))
            if pos in ("WR", "TE"):
                g["rec"] += num(r.get("receiving_yards"))
    dvp = {}
    for mk in ("pass", "rush", "rec"):
        avg = {t: sum(w[mk] for w in wks.values()) / max(len(wks), 1) for t, wks in allowed.items()}
        for i, (t, _) in enumerate(sorted(avg.items(), key=lambda x: x[1])):
            dvp.setdefault(t, {})[mk] = i + 1  # 1 = stingiest, 32 = softest
    inj = read_csv([rel + f"injuries/injuries_{SEASON}.csv"])
    if inj:
        wk = max(int(num(r.get("week"))) for r in inj)
        for r in inj:
            if int(num(r.get("week"))) == wk and r.get("report_status"):
                p = players.get(norm(r.get("full_name", "")))
                if p:
                    p["inj"] = r["report_status"]
    out = {"updated": NOW.isoformat(), "season": SEASON, "last_week": last_week, "players": players, "dvp": dvp}
    json.dump(out, open("data/stats.json", "w"), separators=(",", ":"))
    print(f"stats: {len(players)} players through week {last_week}")


TEAMS = {"Arizona Cardinals": "ARI", "Atlanta Falcons": "ATL", "Baltimore Ravens": "BAL", "Buffalo Bills": "BUF",
         "Carolina Panthers": "CAR", "Chicago Bears": "CHI", "Cincinnati Bengals": "CIN", "Cleveland Browns": "CLE",
         "Dallas Cowboys": "DAL", "Denver Broncos": "DEN", "Detroit Lions": "DET", "Green Bay Packers": "GB",
         "Houston Texans": "HOU", "Indianapolis Colts": "IND", "Jacksonville Jaguars": "JAX", "Kansas City Chiefs": "KC",
         "Las Vegas Raiders": "LV", "Los Angeles Chargers": "LAC", "Los Angeles Rams": "LAR", "Miami Dolphins": "MIA",
         "Minnesota Vikings": "MIN", "New England Patriots": "NE", "New Orleans Saints": "NO", "New York Giants": "NYG",
         "New York Jets": "NYJ", "Philadelphia Eagles": "PHI", "Pittsburgh Steelers": "PIT", "San Francisco 49ers": "SF",
         "Seattle Seahawks": "SEA", "Tampa Bay Buccaneers": "TB", "Tennessee Titans": "TEN", "Washington Commanders": "WAS"}


def pull_injuries():
    """ESPN's public injury feed (free, no key). The app also refreshes it live in the browser."""
    try:
        body, _ = get("https://site.api.espn.com/apis/site/v2/sports/football/nfl/injuries")
        d = json.loads(body)
    except Exception as e:
        print(f"ESPN injuries unavailable: {e}", file=sys.stderr)
        return
    players = {}
    for t in d.get("injuries", []):
        team = TEAMS.get(t.get("displayName", ""), "")
        for i in t.get("injuries", []):
            a = i.get("athlete", {})
            n = a.get("displayName") or a.get("fullName")
            if not n:
                continue
            players[norm(n)] = {"n": n, "s": i.get("status") or (i.get("type") or {}).get("description", ""),
                                "pos": (a.get("position") or {}).get("abbreviation", ""), "team": team,
                                "note": (i.get("shortComment") or "")[:160], "src": "ESPN"}
    json.dump({"updated": NOW.isoformat(), "players": players}, open("data/injuries.json", "w"), separators=(",", ":"))
    print(f"injuries: {len(players)} players")


if __name__ == "__main__":
    pull_stats()
    pull_injuries()
    pull_odds()

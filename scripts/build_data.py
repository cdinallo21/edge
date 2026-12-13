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
BOOKS = os.environ.get("BOOKS", "fanduel,draftkings,betmgm,espnbet,fanatics,novig,bet365,williamhill_us,betrivers,hardrockbet")  # last 3: consensus only, not bet  # ESPN BET now returns as "theScore Bet"
ALL_PROPS = ("player_pass_yds,player_rush_yds,player_reception_yds,player_receptions,player_anytime_td,player_pass_tds,"
             "player_rush_reception_yds,player_pass_attempts,player_pass_completions,player_rush_attempts,"
             "player_reception_longest,player_pass_interceptions,player_tackles_assists,player_sacks,player_kicking_points,"
             "player_field_goals,player_solo_tackles,player_rush_longest,player_pass_longest_completion,player_pass_rush_yds,"
             "player_defensive_interceptions,player_1st_td,player_tds_over,player_rush_tds,player_reception_tds,"
             "player_rush_reception_tds,player_pass_rush_reception_tds,player_pass_rush_reception_yds,player_last_td,"
             "player_tds,player_pats,player_assists,player_pass_yds_q1")  # priority order: first ones kept when credits are short
PROPS = os.environ.get("PROP_MARKETS") or ALL_PROPS
RESERVE = int(os.environ.get("CREDIT_RESERVE", "25"))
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
    if os.environ.get("SKIP_ODDS"):
        print("SKIP_ODDS set: keeping existing odds (no credits used)", file=sys.stderr)
        return
    if not KEY:
        print("No ODDS_API_KEY; skipping odds", file=sys.stderr)
        return
    events = odds("odds", markets="h2h,spreads,totals")
    cutoff = NOW + dt.timedelta(days=DAYS)
    soon = [ev for ev in events if dt.datetime.fromisoformat(ev["commence_time"].replace("Z", "+00:00")) <= cutoff]
    mk = PROPS.split(",")
    # spread credits over the scheduled runs left this month (Thu + Sun); the free tier resets on the 1st
    d, runs = NOW.date(), 0
    while d.month == NOW.month:
        runs += d.weekday() in (3, 6)
        d += dt.timedelta(days=1)
    left = (int(num(remaining, 10**6)) - RESERVE) // (1 if os.environ.get('SPEND_ALL', 'no').lower().startswith('y') else max(runs, 1))
    print(f"credits: {remaining} left, {runs} scheduled runs left this month -> {left} for this run", file=sys.stderr)
    per = max(0, min(len(mk), left // max(len(soon), 1)))
    if per < len(mk):
        print(f"credit guard: {left} credits for {len(soon)} games -> keeping top {per} of {len(mk)} prop markets", file=sys.stderr)
    mk = ",".join(mk[:per])
    for ev in soon:
        if not mk:
            break
        d = odds(f"events/{ev['id']}/odds", markets=mk)
        for b in (d or {}).get("bookmakers", []):
            tgt = next((x for x in ev["bookmakers"] if x["key"] == b["key"]), None)
            if tgt:
                tgt["markets"] += b["markets"]
            else:
                ev["bookmakers"].append(b)
    track_openers(events)
    pull_weather(events)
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


def g2(r, *cols):
    for c in cols:
        if r.get(c) not in (None, "", "NA"):
            return num(r.get(c))
    return 0.0


OFF = ("QB", "RB", "WR", "TE", "FB")
DEF = ("DE", "DT", "NT", "LB", "ILB", "OLB", "MLB", "CB", "S", "FS", "SS", "DB", "DL", "EDGE")
EXTRA = {  # app market key -> value for this player-game (None = not applicable to this position)
    "ptd": lambda r, pos: g2(r, "passing_tds") if pos == "QB" else None,
    "int": lambda r, pos: g2(r, "passing_interceptions", "interceptions") if pos == "QB" else None,
    "pry": lambda r, pos: g2(r, "passing_yards") + g2(r, "rushing_yards") if pos == "QB" else None,
    "rry": lambda r, pos: g2(r, "rushing_yards") + g2(r, "receiving_yards") if pos in ("RB", "WR", "TE", "FB") else None,
    "atd": lambda r, pos: g2(r, "rushing_tds") + g2(r, "receiving_tds") if pos in OFF else None,
    "kp": lambda r, pos: 3 * g2(r, "fg_made") + g2(r, "pat_made") if pos == "K" else None,
    "fg": lambda r, pos: g2(r, "fg_made") if pos == "K" else None,
    "tka": lambda r, pos: g2(r, "def_tackles_solo") + g2(r, "def_tackle_assists", "def_tackles_with_assist") if pos in DEF else None,
    "solo": lambda r, pos: g2(r, "def_tackles_solo") if pos in DEF else None,
    "sack": lambda r, pos: g2(r, "def_sacks") if pos in DEF else None,
    "dint": lambda r, pos: g2(r, "def_interceptions") if pos in DEF else None,
    "rtd": lambda r, pos: g2(r, "rushing_tds") if pos in OFF else None,
    "retd": lambda r, pos: g2(r, "receiving_tds") if pos in OFF else None,
    "prrtd": lambda r, pos: g2(r, "passing_tds") + g2(r, "rushing_tds") + g2(r, "receiving_tds") if pos in OFF else None,
    "prry": lambda r, pos: g2(r, "passing_yards") + g2(r, "rushing_yards") + g2(r, "receiving_yards") if pos in OFF else None,
    "pat": lambda r, pos: g2(r, "pat_made") if pos == "K" else None,
    "ast": lambda r, pos: g2(r, "def_tackle_assists", "def_tackles_with_assist") if pos in DEF else None,
}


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
        for k, fn in EXTRA.items():
            v = fn(r, pos)
            if v is not None:
                p["logs"].setdefault(k, []).append(round(v, 1))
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
    league = player_usage(rows, players)
    add_snaps(players)
    add_ngs(players)
    add_depth(players)
    teams, tl = pull_team_and_usage()
    if tl:
        league.update(tl)
    out = {"updated": NOW.isoformat(), "season": SEASON, "last_week": last_week, "players": players, "dvp": dvp,
           "teams": teams or {}, "league": league}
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


# ---------------------------------------------------------------- advanced inputs
STADIUM = {  # home team: (lat, lon, roof)  roof: outdoor | dome (fixed or usually-closed retractable/canopy)
    "ARI": (33.528, -112.263, "dome"), "ATL": (33.755, -84.401, "dome"), "BAL": (39.278, -76.623, "outdoor"),
    "BUF": (42.774, -78.787, "outdoor"), "CAR": (35.226, -80.853, "outdoor"), "CHI": (41.862, -87.617, "outdoor"),
    "CIN": (39.095, -84.516, "outdoor"), "CLE": (41.506, -81.700, "outdoor"), "DAL": (32.748, -97.093, "dome"),
    "DEN": (39.744, -105.020, "outdoor"), "DET": (42.340, -83.046, "dome"), "GB": (44.501, -88.062, "outdoor"),
    "HOU": (29.685, -95.411, "dome"), "IND": (39.760, -86.164, "dome"), "JAX": (30.324, -81.637, "outdoor"),
    "KC": (39.049, -94.484, "outdoor"), "LV": (36.091, -115.184, "dome"), "LAC": (33.953, -118.339, "dome"),
    "LAR": (33.953, -118.339, "dome"), "MIA": (25.958, -80.239, "outdoor"), "MIN": (44.974, -93.258, "dome"),
    "NE": (42.091, -71.264, "outdoor"), "NO": (29.951, -90.081, "dome"), "NYG": (40.813, -74.074, "outdoor"),
    "NYJ": (40.813, -74.074, "outdoor"), "PHI": (39.901, -75.168, "outdoor"), "PIT": (40.447, -80.016, "outdoor"),
    "SF": (37.403, -121.970, "outdoor"), "SEA": (47.595, -122.332, "outdoor"), "TB": (27.976, -82.503, "outdoor"),
    "TEN": (36.166, -86.771, "outdoor"), "WAS": (38.908, -76.864, "outdoor")}


def read_gz_csv(url):
    import gzip
    try:
        body, _ = get(url)
        return csv.DictReader(io.StringIO(gzip.decompress(body).decode("utf-8")))
    except Exception as e:
        print(f"  {url}: {e}", file=sys.stderr)
        return []


def tm(t):
    return FIX.get(t, t)


def pull_team_and_usage():
    """Team pace, pass rate, PROE and defensive efficiency from play-by-play; player usage + efficiency."""
    rel = "https://github.com/nflverse/nflverse-data/releases/download/"
    off = defaultdict(lambda: defaultdict(float))
    dfn = defaultdict(lambda: defaultdict(float))
    games_o, games_d = defaultdict(set), defaultdict(set)
    lg = defaultdict(float)
    n = 0
    for r in read_gz_csv(rel + f"pbp/play_by_play_{SEASON}.csv.gz"):
        if r.get("season_type", "REG") not in ("REG", "POST"):
            continue
        pt = r.get("play_type")
        if pt not in ("pass", "run"):
            continue
        n += 1
        o, d, wk = tm(r.get("posteam", "")), tm(r.get("defteam", "")), r.get("week")
        games_o[o].add(wk); games_d[d].add(wk)
        yds, epa = num(r.get("yards_gained")), num(r.get("epa"))
        isp = pt == "pass"
        off[o]["plays"] += 1; dfn[d]["plays"] += 1
        k = "db" if isp else "ru"
        off[o][k] += 1; dfn[d][k] += 1
        dfn[d][k + "_yds"] += yds; dfn[d][k + "_epa"] += epa
        lg[k] += 1; lg[k + "_yds"] += yds
        wp, q = num(r.get("wp")), int(num(r.get("qtr")))
        if r.get("pass_oe") not in (None, "", "NA") and 0.2 <= wp <= 0.8 and q <= 3:
            off[o]["proe_s"] += num(r.get("pass_oe")); off[o]["proe_n"] += 1
    if not n:
        print("no pbp; skipping team model inputs", file=sys.stderr)
        return None, None
    teams = {}
    for t in set(off) | set(dfn):
        go, gd = max(len(games_o[t]), 1), max(len(games_d[t]), 1)
        a, b = off[t], dfn[t]
        teams[t] = {"ppg": round(a["plays"] / go, 1), "pr": round(a["db"] / max(a["plays"], 1), 3),
                    "proe": round(a["proe_s"] / a["proe_n"], 2) if a["proe_n"] else 0,
                    "dppg": round(b["plays"] / gd, 1), "ypd": round(b["db_yds"] / max(b["db"], 1), 2),
                    "ypc": round(b["ru_yds"] / max(b["ru"], 1), 2),
                    "epa_p": round(b["db_epa"] / max(b["db"], 1), 3), "epa_r": round(b["ru_epa"] / max(b["ru"], 1), 3)}
    league = {"ypd": round(lg["db_yds"] / max(lg["db"], 1), 2), "ypc_def": round(lg["ru_yds"] / max(lg["ru"], 1), 2),
              "ppg": round(sum(v["ppg"] for v in teams.values()) / len(teams), 1)}
    return teams, league


def player_usage(rows, players):
    """Adds per-player usage shares (recent first) and season efficiency to the players dict."""
    team_car = defaultdict(float)
    for r in rows:
        team_car[(tm(r.get("team") or r.get("recent_team") or ""), r.get("week"))] += num(r.get("carries"))
    lg = defaultdict(float)
    for r in rows:  # rows sorted newest week first
        p = players.get(norm(r.get("player_display_name") or r.get("player_name") or ""))
        if not p:
            continue
        t, wk = tm(r.get("team") or r.get("recent_team") or ""), r.get("week")
        u = p.setdefault("u", {"tsh": [], "csh": [], "snp": []})
        e = p.setdefault("e", defaultdict(float))
        tg, car = num(r.get("targets")), num(r.get("carries"))
        if r.get("target_share") not in (None, "", "NA"):
            u["tsh"].append(round(num(r.get("target_share")), 3))
        tc = team_car[(t, wk)]
        if tc:
            u["csh"].append(round(car / tc, 3))
        e["tgt"] += tg; e["rec"] += num(r.get("receptions")); e["recyd"] += num(r.get("receiving_yards"))
        e["car"] += car; e["ruyd"] += num(r.get("rushing_yards"))
        e["att"] += num(r.get("attempts")); e["cmp"] += num(r.get("completions")); e["payd"] += num(r.get("passing_yards"))
        for k in ("tgt", "rec", "recyd", "car", "ruyd", "att", "cmp", "payd"):
            lg[k] += num(r.get({"tgt": "targets", "rec": "receptions", "recyd": "receiving_yards", "car": "carries",
                                 "ruyd": "rushing_yards", "att": "attempts", "cmp": "completions",
                                 "payd": "passing_yards"}[k]))
    for p in players.values():
        e = p.pop("e", None)
        if e:
            p["eff"] = {"tgt": e["tgt"], "car": e["car"], "att": e["att"],
                        "ypt": round(e["recyd"] / e["tgt"], 2) if e["tgt"] else None,
                        "cr": round(e["rec"] / e["tgt"], 3) if e["tgt"] else None,
                        "ypc": round(e["ruyd"] / e["car"], 2) if e["car"] else None,
                        "ypa": round(e["payd"] / e["att"], 2) if e["att"] else None,
                        "cmp": round(e["cmp"] / e["att"], 3) if e["att"] else None}
    return {"ypt": round(lg["recyd"] / max(lg["tgt"], 1), 2), "cr": round(lg["rec"] / max(lg["tgt"], 1), 3),
            "ypc": round(lg["ruyd"] / max(lg["car"], 1), 2), "ypa": round(lg["payd"] / max(lg["att"], 1), 2),
            "cmp": round(lg["cmp"] / max(lg["att"], 1), 3)}


def add_snaps(players):
    rel = "https://github.com/nflverse/nflverse-data/releases/download/"
    rows = read_csv([rel + f"snap_counts/snap_counts_{SEASON}.csv"])
    rows.sort(key=lambda r: int(num(r.get("week"))), reverse=True)
    for r in rows:
        p = players.get(norm(r.get("player", "")))
        if p and r.get("offense_pct") not in (None, "", "NA"):
            v = num(r["offense_pct"])
            p.setdefault("u", {"tsh": [], "csh": [], "snp": []})["snp"].append(round(v / 100 if v > 1.5 else v, 3))


def pull_weather(events):
    """Kickoff-hour forecast (Open-Meteo, free, no key) for outdoor stadiums."""
    out = {}
    for ev in events:
        A, H = TEAMS.get(ev["away_team"]), TEAMS.get(ev["home_team"])
        if not A or not H or H not in STADIUM:
            continue
        lat, lon, roof = STADIUM[H]
        key = f"{A}-{H}"
        rec = {"lat": lat, "lon": lon, "roof": roof, "t": ev["commence_time"]}
        if roof == "outdoor":
            try:
                day = ev["commence_time"][:10]
                q = urllib.parse.urlencode({"latitude": lat, "longitude": lon, "hourly": "temperature_2m,wind_speed_10m,wind_gusts_10m,precipitation",
                                            "wind_speed_unit": "mph", "temperature_unit": "fahrenheit", "precipitation_unit": "inch",
                                            "timezone": "UTC", "start_date": day, "end_date": day})
                d = json.loads(get("https://api.open-meteo.com/v1/forecast?" + q)[0])
                hrs = d["hourly"]["time"]
                i = min(range(len(hrs)), key=lambda j: abs(dt.datetime.fromisoformat(hrs[j] + "+00:00") - dt.datetime.fromisoformat(ev["commence_time"].replace("Z", "+00:00"))))
                rec.update({"temp": d["hourly"]["temperature_2m"][i], "wind": d["hourly"]["wind_speed_10m"][i],
                            "gust": d["hourly"]["wind_gusts_10m"][i], "precip": d["hourly"]["precipitation"][i]})
            except Exception as e:
                print(f"  weather {key}: {e}", file=sys.stderr)
        out[key] = rec
    json.dump({"updated": NOW.isoformat(), "games": out}, open("data/weather.json", "w"), separators=(",", ":"))
    print(f"weather: {len(out)} games")


def track_openers(events):
    """First line we saw for each game market and prop, so the app can show line movement (steam)."""
    path = "data/open.json"
    try:
        op = json.load(open(path))
    except Exception:
        op = {}
    import statistics as st
    live = set()
    for ev in events:
        eid = ev["id"]; live.add(eid)
        sp, to, mlh, props = [], [], [], defaultdict(list)
        for b in ev.get("bookmakers", []):
            for m in b.get("markets", []):
                for o in m.get("outcomes", []):
                    if m["key"] == "spreads" and o["name"] == ev["home_team"] and o.get("point") is not None:
                        sp.append(o["point"])
                    elif m["key"] == "totals" and o["name"] == "Over" and o.get("point") is not None:
                        to.append(o["point"])
                    elif m["key"] == "h2h" and o["name"] == ev["home_team"]:
                        mlh.append(o["price"])
                    elif m["key"].startswith("player_") and o.get("point") is not None and o["name"] == "Over":
                        props[f"{norm(o.get('description', ''))}|{m['key']}"].append((o["point"], o["price"]))
        e = op.setdefault(eid, {"t": ev["commence_time"], "first": NOW.isoformat(), "p": {}})
        if sp and "sp" not in e: e["sp"] = st.median(sp)
        if to and "to" not in e: e["to"] = st.median(to)
        if mlh and "ml" not in e: e["ml"] = st.median(mlh)
        for k, v in props.items():
            if k not in e["p"]:
                e["p"][k] = [st.median([x[0] for x in v]), st.median([x[1] for x in v])]
    cutoff = (NOW - dt.timedelta(days=3)).isoformat()
    op = {k: v for k, v in op.items() if k in live or v.get("t", "") > cutoff}
    json.dump(op, open(path, "w"), separators=(",", ":"))
    print(f"openers: {len(op)} events tracked")


# ---------------------------------------------------------------- nflverse: NGS, depth charts, rosters, injuries, Elo
def read_any(urls, gz=False):
    for u in urls:
        try:
            if gz or u.endswith(".gz"):
                rows = list(read_gz_csv(u))
            else:
                rows = read_csv([u])
            if rows:
                return rows
        except Exception as e:
            print(f"  {u}: {e}", file=sys.stderr)
    return []


def add_ngs(players):
    """Next Gen Stats efficiency: CPOE, time to throw, RYOE/att, separation, YAC over expected, air-yard share."""
    rel = "https://github.com/nflverse/nflverse-data/releases/download/nextgen_stats/"
    spec = {"passing": {"cpoe": "completion_percentage_above_expectation", "ttt": "avg_time_to_throw"},
            "rushing": {"ryoe": "rush_yards_over_expected_per_att", "eff": "efficiency"},
            "receiving": {"sep": "avg_separation", "yacoe": "avg_yac_above_expectation", "iay": "avg_intended_air_yards",
                          "ays": "percent_share_of_intended_air_yards"}}
    n = 0
    for kind, cols in spec.items():
        rows = read_any([rel + f"ngs_{SEASON}_{kind}.csv.gz", rel + f"ngs_{kind}.csv.gz"])
        rows = [r for r in rows if int(num(r.get("season"))) == SEASON and r.get("season_type", "REG") == "REG"]
        wk = defaultdict(list)
        for r in rows:
            wk[norm(r.get("player_display_name", ""))].append(r)
        for k, rs in wk.items():
            p = players.get(k)
            if not p:
                continue
            tot = [r for r in rs if int(num(r.get("week"))) == 0]
            weekly = sorted([r for r in rs if int(num(r.get("week"))) > 0], key=lambda r: -int(num(r.get("week"))))
            g = p.setdefault("ngs", {})
            for short, col in cols.items():
                vals = [num(r.get(col)) for r in weekly if r.get(col) not in (None, "", "NA")]
                if tot and tot[0].get(col) not in (None, "", "NA"):
                    g[short] = round(num(tot[0][col]), 3)
                elif vals:
                    g[short] = round(sum(vals) / len(vals), 3)
                if vals:
                    g[short + "_w"] = [round(v, 2) for v in vals[:8]]
            n += 1
    print(f"ngs: {n} player rows")


def add_depth(players):
    """Latest weekly depth chart: role rank at position (1 = starter)."""
    rows = read_any([f"https://github.com/nflverse/nflverse-data/releases/download/depth_charts/depth_charts_{SEASON}.csv"])
    if not rows:
        return
    stamp = lambda r: r.get("dt") or str(int(num(r.get("week")))).zfill(2)
    latest = {}
    for r in rows:
        t = tm(r.get("team") or r.get("club_code") or "")
        s = stamp(r)
        if s > latest.get(t, ""):
            latest[t] = s
    n = 0
    for r in rows:
        t = tm(r.get("team") or r.get("club_code") or "")
        if stamp(r) != latest.get(t):
            continue
        p = players.get(norm(r.get("player_name") or r.get("full_name") or ""))
        rk = int(num(r.get("pos_rank") or r.get("depth_team") or 9))
        pos = r.get("pos_abb") or r.get("depth_position") or r.get("position") or ""
        if p and (p.get("dep") is None or rk < p["dep"]):
            p["dep"], p["dpos"] = rk, pos
            n += 1
    print(f"depth: {n} players ranked")


def pull_injuries():
    """nflverse injury reports (latest week) + weekly roster reserve/IR status. Replaces the ESPN feed."""
    rel = "https://github.com/nflverse/nflverse-data/releases/download/"
    out = {}
    inj = read_any([rel + f"injuries/injuries_{SEASON}.csv"])
    if inj:
        wk = max(int(num(r.get("week"))) for r in inj)
        for r in inj:
            if int(num(r.get("week"))) != wk:
                continue
            s = r.get("report_status") or ""
            pr = r.get("practice_status") or ""
            if not s and pr.lower().startswith("did not"):
                s = "DNP (practice)"
            if not s:
                continue
            n = r.get("full_name", "")
            out[norm(n)] = {"n": n, "s": s, "pos": r.get("position", ""), "team": tm(r.get("team", "")),
                            "note": " / ".join(x for x in (r.get("report_primary_injury"), pr) if x and x != "NA")[:160], "src": "nflverse"}
    ros = read_any([rel + f"weekly_rosters/roster_weekly_{SEASON}.csv"])
    if ros:
        wk = max(int(num(r.get("week"))) for r in ros)
        for r in ros:
            if int(num(r.get("week"))) == wk and r.get("status") == "RES":
                n = r.get("full_name", "")
                out.setdefault(norm(n), {"n": n, "s": "Injured Reserve", "pos": r.get("position", ""),
                                         "team": tm(r.get("team", "")), "note": "", "src": "nflverse"})
    json.dump({"updated": NOW.isoformat(), "players": out}, open("data/injuries.json", "w"), separators=(",", ":"))
    print(f"injuries: {len(out)} players")


def elo_run(games, k=20, hfa=48):
    """538-style Elo with margin-of-victory multiplier and 1/3 regression between seasons.
    Returns (ratings, list of (game, pre-game home elo spread in points, home win prob))."""
    import math
    r, season, pre = defaultdict(lambda: 1505.0), None, []
    for g in sorted(games, key=lambda g: (int(num(g["season"])), int(num(g["week"])), g.get("gameday", ""))):
        s = int(num(g["season"]))
        if s != season:
            for t in list(r):
                r[t] = r[t] * 2 / 3 + 1505 / 3
            season = s
        a, h = tm(g["away_team"]), tm(g["home_team"])
        dr = r[h] - r[a] + (hfa if g.get("location", "Home") == "Home" else 0)
        ph = 1 / (1 + 10 ** (-dr / 400))
        pre.append((g, dr / 25, ph))
        if g.get("result") in (None, "", "NA"):
            continue
        m = num(g["result"])
        win = 1.0 if m > 0 else 0.0 if m < 0 else 0.5
        wd = dr if m > 0 else -dr
        mult = math.log(abs(m) + 1) * 2.2 / (max(wd, -400) * .001 + 2.2) if m != 0 else 1
        d = k * mult * (win - ph)
        r[h] += d; r[a] -= d
    return r, pre


def pull_elo():
    try:
        rows = read_csv(["https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv"])
    except Exception as e:
        print(f"elo: {e}", file=sys.stderr); return
    games = [g for g in rows if int(num(g.get("season"))) >= SEASON - 6]
    ratings, pre = elo_run(games)
    up = {}
    for g, sp, ph in pre:
        if int(num(g["season"])) == SEASON and g.get("result") in (None, "", "NA"):
            up[f"{tm(g['away_team'])}-{tm(g['home_team'])}"] = {"sp": round(sp, 1), "ph": round(ph, 3), "wk": int(num(g["week"]))}
    json.dump({"updated": NOW.isoformat(), "ratings": {t: round(v) for t, v in ratings.items()}, "games": up},
              open("data/elo.json", "w"), separators=(",", ":"))
    print(f"elo: {len(ratings)} teams, {len(up)} upcoming games")


if __name__ == "__main__":
    pull_stats()
    pull_injuries()
    pull_elo()
    pull_odds()

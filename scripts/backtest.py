"""Walk-forward backtest of the Edge model on the current season (nflverse data; same closing lines ESPN shows).

For each week W >= START_WEEK, every projection uses only weeks < W.
  Props: projection accuracy (MAE, bias) of each estimate vs actual results, best blend weights,
         and a simulated betting test against a form-based proxy line (no free source keeps historical prop lines).
  Games: closing-line calibration (margin and total SDs), weather-unders rule, moneyline-vs-spread disagreement rule.
Writes data/backtest.json. Never fails the job: errors are written into the JSON.
"""
import csv, gzip, io, json, math, os, statistics as st, sys, traceback, urllib.request, datetime as dt
from collections import defaultdict

NOW = dt.datetime.now(dt.timezone.utc)
SEASON = int(os.environ.get("SEASON") or (NOW.year if NOW.month >= 8 else NOW.year - 1))
START_WEEK = int(os.environ.get("START_WEEK", "5"))
REL = "https://github.com/nflverse/nflverse-data/releases/download/"
FIX = {"LA": "LAR", "JAC": "JAX", "WSH": "WAS", "OAK": "LV", "SD": "LAC", "STL": "LAR"}
tm = lambda t: FIX.get(t, t)
OUT = {"generated": NOW.isoformat(), "season": SEASON, "start_week": START_WEEK}


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "edge-backtest/1.0"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def rows_csv(url, gz=False):
    b = get(url)
    if gz:
        b = gzip.decompress(b)
    return list(csv.DictReader(io.StringIO(b.decode("utf-8"))))


def num(v, d=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def mean(a):
    return sum(a) / len(a) if a else None


def cdf(z):
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def pois_cdf(k, lam):
    p = math.exp(-lam); s = p
    for i in range(1, int(k) + 1):
        p *= lam / i; s += p
    return min(s, 1.0)


def sd_of(m, l):
    return {"pass": max(58, .28 * l), "rush": max(20, .6 * l), "rec": max(18, .72 * l)}.get(m, max(1.6, .42 * l))


# ------------------------------------------------------------------ load
def load():
    stats = []
    for u in (REL + f"stats_player/stats_player_week_{SEASON}.csv", REL + f"player_stats/player_stats_{SEASON}.csv"):
        try:
            stats = rows_csv(u); break
        except Exception as e:
            print("stats", u, e, file=sys.stderr)
    stats = [r for r in stats if r.get("season_type", "REG") == "REG"]
    allg = rows_csv("https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv")
    OUT["_allgames"] = [g for g in allg if int(num(g.get("season"))) >= SEASON - 6]
    games = [r for r in allg if int(num(r.get("season"))) == SEASON and r.get("game_type") == "REG"]
    pbp = []
    try:
        for r in rows_csv(REL + f"pbp/play_by_play_{SEASON}.csv.gz", gz=True):
            if r.get("season_type", "REG") == "REG" and r.get("play_type") in ("pass", "run"):
                pbp.append((tm(r.get("posteam", "")), tm(r.get("defteam", "")), int(num(r.get("week"))),
                            r["play_type"] == "pass", num(r.get("yards_gained"))))
    except Exception as e:
        print("pbp", e, file=sys.stderr)
    return stats, games, pbp


# ------------------------------------------------------------------ team context by week
def team_weeks(pbp):
    off = defaultdict(lambda: defaultdict(float))  # (team, week) -> counters
    dfn = defaultdict(lambda: defaultdict(float))
    for o, d, w, isp, y in pbp:
        a, b = off[(o, w)], dfn[(d, w)]
        a["plays"] += 1; b["plays"] += 1
        if isp:
            a["db"] += 1; b["db"] += 1; b["db_y"] += y
        else:
            a["ru"] += 1; b["ru"] += 1; b["ru_y"] += y
    return off, dfn


def prior_team(off, dfn, t, W):
    ws = [w for (tt, w) in off if tt == t and w < W]
    wd = [w for (tt, w) in dfn if tt == t and w < W]
    if len(ws) < 2:
        return None
    s = lambda D, keys, k: sum(D[(t, w)][k] for w in keys)
    return {"ppg": s(off, ws, "plays") / len(ws), "pr": s(off, ws, "db") / max(s(off, ws, "plays"), 1),
            "dppg": s(dfn, wd, "plays") / max(len(wd), 1), "ypd": s(dfn, wd, "db_y") / max(s(dfn, wd, "db"), 1),
            "ypc": s(dfn, wd, "ru_y") / max(s(dfn, wd, "ru"), 1)}


def league_prior(dfn, W):
    db = sum(v["db"] for (t, w), v in dfn.items() if w < W); dby = sum(v["db_y"] for (t, w), v in dfn.items() if w < W)
    ru = sum(v["ru"] for (t, w), v in dfn.items() if w < W); ruy = sum(v["ru_y"] for (t, w), v in dfn.items() if w < W)
    return {"ypd": dby / max(db, 1), "ypc": ruy / max(ru, 1)}


def wx_mult(g):
    if not g or g.get("roof") not in ("outdoors", "open"):
        return 1, 1, 1, 1
    v, t = num(g.get("wind"), 0), num(g.get("temp"), 60)
    p = .81 if v >= 25 else .88 if v >= 20 else .93 if v >= 15 else .97 if v >= 10 else 1
    a = .94 if v >= 20 else .97 if v >= 15 else 1
    r = 1.03 if v >= 15 else 1
    if t <= 32:
        p *= .95; r *= 1.04
    return p, a, r, (.85 if v >= 25 else .91 if v >= 20 else .95 if v >= 15 else .98 if v >= 10 else 1)


# ------------------------------------------------------------------ props
def props_backtest(stats, games, pbp):
    off, dfn = team_weeks(pbp)
    gm = {}
    for g in games:
        w = int(num(g["week"])); a, h = tm(g["away_team"]), tm(g["home_team"])
        gm[(a, w)] = (g, False); gm[(h, w)] = (g, True)
    by_player = defaultdict(list)
    team_car = defaultdict(float)
    for r in stats:
        r["_t"] = tm(r.get("team") or r.get("recent_team") or ""); r["_w"] = int(num(r.get("week")))
        by_player[r.get("player_display_name") or r.get("player_name")].append(r)
        team_car[(r["_t"], r["_w"])] += num(r.get("carries"))
    lg = {"ypt": None}
    tot = defaultdict(float)
    for r in stats:
        for k, c in (("tgt", "targets"), ("rec", "receptions"), ("recy", "receiving_yards"), ("car", "carries"),
                     ("ruy", "rushing_yards"), ("att", "attempts"), ("pay", "passing_yards")):
            tot[k] += num(r.get(c))
    L = {"ypt": tot["recy"] / max(tot["tgt"], 1), "cr": tot["rec"] / max(tot["tgt"], 1),
         "ypc": tot["ruy"] / max(tot["car"], 1), "ypa": tot["pay"] / max(tot["att"], 1)}
    # (league efficiency uses full-season averages; a small, conservative leak only in the regression target)
    recs = defaultdict(list)
    maxw = max(r["_w"] for r in stats)
    for name, rs in by_player.items():
        rs.sort(key=lambda r: r["_w"])
        pos = rs[-1].get("position", "")
        for i, cur in enumerate(rs):
            W = cur["_w"]
            if W < START_WEEK:
                continue
            prev = [r for r in rs if r["_w"] < W]
            if len(prev) < 3 or (cur["_t"], W) not in gm:
                continue
            g, home = gm[(cur["_t"], W)]
            sp, tl = num(g.get("spread_line"), None), num(g.get("total_line"), None)
            if sp is None or tl is None:
                continue
            opp = tm(g["away_team"] if home else g["home_team"])
            tt = tl / 2 + (sp / 2 if home else -sp / 2)
            ts = -sp if home else sp  # team spread, negative = favored
            T, D = prior_team(off, dfn, cur["_t"], W), prior_team(off, dfn, opp, W)
            LD = league_prior(dfn, W)
            wp, wa, wr, _ = wx_mult(g)
            markets = []
            if pos == "QB" and mean([num(r.get("attempts")) for r in prev]) >= 20:
                markets.append(("pass", "passing_yards"))
            if pos == "RB" and mean([num(r.get("carries")) for r in prev]) >= 8:
                markets.append(("rush", "carries_y"))
            if pos in ("WR", "TE", "RB") and mean([num(r.get("targets")) for r in prev]) >= 4:
                markets += [("rec", "receiving_yards"), ("recs", "receptions")]
            for m, col in markets:
                c = {"pass": "passing_yards", "rush": "rushing_yards", "rec": "receiving_yards", "recs": "receptions"}[m]
                hist = [num(r.get(c)) for r in prev]
                season, l5 = mean(hist), mean(hist[-5:])
                form = .55 * season + .45 * l5 if len(hist) >= 5 else season
                env = 1 + .2 * (tt - 22) / 22 + (-.005 if m == "rush" else .004) * max(-14, min(14, ts))
                form_env = form * env
                us = None
                if T and D:
                    plays = .5 * T["ppg"] + .5 * D["dppg"]
                    pr = max(.42, min(.72, T["pr"] + .006 * max(-14, min(14, ts))))
                    att, rush = plays * pr * .93 * wa, plays * (1 - pr)
                    dP, dR = (D["ypd"] / LD["ypd"]) ** .75, (D["ypc"] / LD["ypc"]) ** .75
                    if m == "pass":
                        pa = mean([num(r.get("attempts")) for r in prev[-6:]]) * wa
                        qa = .5 * att + .5 * pa
                        n = sum(num(r.get("attempts")) for r in prev)
                        ypa = (sum(num(r.get("passing_yards")) for r in prev) + L["ypa"] * 150) / (n + 150)
                        us = qa * ypa * dP * wp
                    elif m in ("rec", "recs"):
                        sh = [num(r.get("target_share")) for r in prev if r.get("target_share") not in (None, "", "NA")]
                        if sh:
                            tsh = .6 * mean(sh[-4:]) + .4 * mean(sh)
                            n = sum(num(r.get("targets")) for r in prev)
                            if m == "rec":
                                ypt = (sum(num(r.get("receiving_yards")) for r in prev) + L["ypt"] * 40) / (n + 40)
                                us = att * tsh * ypt * dP * wp
                            else:
                                cr = (sum(num(r.get("receptions")) for r in prev) + L["cr"] * 40) / (n + 40)
                                us = att * tsh * cr
                    elif m == "rush":
                        sh = [num(r.get("carries")) / team_car[(r["_t"], r["_w"])] for r in prev if team_car[(r["_t"], r["_w"])]]
                        if sh:
                            csh = .6 * mean(sh[-4:]) + .4 * mean(sh)
                            n = sum(num(r.get("carries")) for r in prev)
                            ypc = (sum(num(r.get("rushing_yards")) for r in prev) + L["ypc"] * 60) / (n + 60)
                            us = rush * csh * ypc * dR * wr
                recs[m].append({"w": W, "actual": num(cur.get(c)), "season": season, "l5": l5, "form": form,
                                "form_env": form_env, "usage": us})
    out = {}
    for m, R in recs.items():
        R = [r for r in R if r["usage"] is not None]
        if len(R) < 50:
            continue
        def mae(k): return round(mean([abs(r[k] - r["actual"]) for r in R]), 2)
        def bias(k): return round(mean([r[k] - r["actual"] for r in R]), 2)
        # slate calibration like the app: rescale usage & form_env each week to the week's median form (proxy for market)
        for W in set(r["w"] for r in R):
            wk = [r for r in R if r["w"] == W]
            fu = st.median([r["usage"] / max(r["form"], .1) for r in wk]) or 1
            fe = st.median([r["form_env"] / max(r["form"], .1) for r in wk]) or 1
            for r in wk:
                r["usage_c"] = r["usage"] / fu; r["form_env_c"] = r["form_env"] / fe
        best = None
        for wu in [i / 20 for i in range(21)]:
            e = mean([abs(wu * r["usage_c"] + (1 - wu) * r["form_env_c"] - r["actual"]) for r in R])
            if best is None or e < best[1]:
                best = (wu, e)
        wu = best[0]
        for r in R:
            r["blend"] = wu * r["usage_c"] + (1 - wu) * r["form_env_c"]
        # simulated betting: proxy line = form rounded to .5 (books track form); bet when model P beats 54% at -110
        bets = []
        cal = defaultdict(lambda: [0, 0])
        for r in R:
            line = math.floor(r["form"]) + .5
            if m == "recs":
                p_over = 1 - pois_cdf(math.floor(line), max(r["blend"], .05))
            else:
                p_over = 1 - cdf((line - r["blend"]) / sd_of(m, line))
            p_over = .5 + max(-.08, min(.08, .7 * (p_over - .5)))  # same guardrail as the app
            hit = r["actual"] > line
            b = int(p_over * 10); cal[b][0] += 1; cal[b][1] += hit
            if p_over >= .54:
                bets.append(hit)
            elif p_over <= .46:
                bets.append(not hit)
        won = sum(bets); n = len(bets)
        out[m] = {"n": len(R), "mae": {k: mae(k) for k in ("season", "l5", "form", "form_env", "usage", "usage_c", "form_env_c", "blend")},
                  "bias": {k: bias(k) for k in ("season", "form_env", "usage")},
                  "best_usage_weight_vs_form": wu,
                  "proxy_bets": {"n": n, "win_pct": round(won / n * 100, 1) if n else None,
                                 "roi_at_-110": round((won * 100 / 110 - (n - won)) / n * 100, 1) if n else None},
                  "calibration": {f"{b*10}-{b*10+10}%": {"n": v[0], "hit": round(v[1] / v[0] * 100, 1)} for b, v in sorted(cal.items()) if v[0] >= 20}}
    return out


# ------------------------------------------------------------------ games
def games_backtest(games):
    G = [g for g in games if g.get("result") not in (None, "", "NA") and g.get("spread_line") not in (None, "", "NA")]
    res = {"n": len(G)}
    if not G:
        return res
    margin_res = [num(g["result"]) - num(g["spread_line"]) for g in G]  # home margin minus closing spread
    tot_res = [num(g["total"]) - num(g["total_line"]) for g in G if g.get("total_line") not in (None, "", "NA")]
    res["spread_residual_sd"] = round(st.pstdev(margin_res), 2)
    res["total_residual_sd"] = round(st.pstdev(tot_res), 2)
    res["home_cover_pct"] = round(mean([1 if m > 0 else 0 for m in margin_res if m != 0]) * 100, 1)
    res["over_pct"] = round(mean([1 if t > 0 else 0 for t in tot_res if t != 0]) * 100, 1)
    # win-prob calibration of spread with SD 13.5
    cal = defaultdict(lambda: [0, 0])
    for g in G:
        p = cdf(num(g["spread_line"]) / 13.5); b = min(int(p * 10), 9)
        cal[b][0] += 1; cal[b][1] += num(g["result"]) > 0
    res["spread_winprob_calibration"] = {f"{b*10}-{b*10+10}%": {"n": v[0], "home_win": round(v[1] / v[0] * 100, 1)} for b, v in sorted(cal.items())}
    # weather unders
    buckets = defaultdict(list)
    for g in G:
        if g.get("roof") in ("outdoors", "open") and g.get("wind") not in (None, "", "NA") and g.get("total_line") not in (None, "", "NA"):
            v = num(g["wind"]); k = "25+" if v >= 25 else "20-24" if v >= 20 else "15-19" if v >= 15 else "10-14" if v >= 10 else "0-9"
            buckets[k].append(num(g["total"]) - num(g["total_line"]))
    wx = {}
    for k, a in buckets.items():
        d = [x for x in a if x != 0]; u = sum(1 for x in d if x < 0)
        wx[k] = {"n": len(a), "avg_vs_total": round(mean(a), 2), "under_pct": round(u / len(d) * 100, 1) if d else None,
                 "roi_unders_-110": round((u * 100 / 110 - (len(d) - u)) / len(d) * 100, 1) if d else None}
    res["wind_unders"] = wx
    # moneyline vs spread disagreement (what the app's blend exploits)
    bets = []
    for g in G:
        ah, hh = num(g.get("away_moneyline"), None), num(g.get("home_moneyline"), None)
        if ah is None or hh is None:
            continue
        imp = lambda o: -o / (-o + 100) if o < 0 else 100 / (o + 100)
        ph = imp(hh) / (imp(hh) + imp(ah))
        m_ml = 13.5 * st.NormalDist().inv_cdf(min(max(ph, .01), .99))  # ML-implied home margin
        diff = m_ml - num(g["spread_line"])
        if abs(diff) >= 1.0:
            cover = num(g["result"]) - num(g["spread_line"])
            if cover != 0:
                bets.append((cover > 0) == (diff > 0))
    if bets:
        w = sum(bets); n = len(bets)
        res["ml_vs_spread_rule"] = {"n": n, "win_pct": round(w / n * 100, 1), "roi_at_-110": round((w * 100 / 110 - (n - w)) / n * 100, 1)}
    return res


def elo_backtest(allg):
    """Walk-forward Elo (ratings only use earlier games) vs closing spreads, last 4 seasons."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from build_data import elo_run
    _, pre = elo_run(allg)
    res = {}
    rows = [(g, sp) for g, sp, ph in pre if int(num(g["season"])) >= SEASON - 3 and g.get("game_type") == "REG"
            and g.get("result") not in (None, "", "NA") and g.get("spread_line") not in (None, "", "NA")]
    res["n_games"] = len(rows)
    res["elo_mae_vs_result"] = round(mean([abs(sp - num(g["result"])) for g, sp in rows]), 2)
    res["closing_mae_vs_result"] = round(mean([abs(num(g["spread_line"]) - num(g["result"])) for g, sp in rows]), 2)
    for T in (1, 2, 3, 4, 5):
        bets = []
        for g, sp in rows:
            d = sp - num(g["spread_line"])
            if abs(d) < T:
                continue
            c = num(g["result"]) - num(g["spread_line"])
            if c != 0:
                bets.append((c > 0) == (d > 0))
        if bets:
            w, n = sum(bets), len(bets)
            res[f"ats_gap_{T}+"] = {"n": n, "win_pct": round(w / n * 100, 1), "roi_at_-110": round((w * 100 / 110 - (n - w)) / n * 100, 1)}
    # best blend of closing spread and Elo for predicting margin (lower MAE = more information)
    best = None
    for i in range(0, 11):
        w = i / 10
        e = mean([abs((1 - w) * num(g["spread_line"]) + w * sp - num(g["result"])) for g, sp in rows])
        if best is None or e < best[1]:
            best = (w, e)
    res["best_elo_weight_in_blend"] = best[0]
    return res


def ryoe_backtest(stats):
    """Does prior-week NGS rushing yards over expected improve rushing-yard projections? (weekly NGS, walk-forward)"""
    rel = REL + "nextgen_stats/"
    ng = []
    for u in (rel + f"ngs_{SEASON}_rushing.csv.gz", rel + "ngs_rushing.csv.gz"):
        try:
            ng = [r for r in rows_csv(u, gz=True) if int(num(r.get("season"))) == SEASON and int(num(r.get("week"))) > 0]
            if ng: break
        except Exception as e:
            print("ngs", u, e, file=sys.stderr)
    if not ng:
        return {"error": "no NGS rushing rows"}
    ry = defaultdict(dict)
    for r in ng:
        ry[r.get("player_display_name")][int(num(r.get("week")))] = num(r.get("rush_yards_over_expected_per_att"))
    by = defaultdict(list)
    for r in stats:
        if r.get("position") == "RB":
            by[r.get("player_display_name")].append(r)
    e0, e1, n = [], [], 0
    for name, rs in by.items():
        rs.sort(key=lambda r: int(num(r.get("week"))))
        for cur in rs:
            W = int(num(cur.get("week")))
            prev = [r for r in rs if int(num(r.get("week"))) < W]
            car = sum(num(r.get("carries")) for r in prev)
            if W < START_WEEK or len(prev) < 3 or car < 30 or num(cur.get("carries")) < 5:
                continue
            ypc = sum(num(r.get("rushing_yards")) for r in prev) / car
            rp = [ry[name][w] for w in ry.get(name, {}) if w < W]
            if not rp:
                continue
            c = num(cur.get("carries"))  # condition on actual carries to isolate efficiency
            act = num(cur.get("rushing_yards"))
            lg = 4.3
            base = c * (ypc * car + lg * 60) / (car + 60)
            alt = c * (.5 * (ypc * car + lg * 60) / (car + 60) + .5 * (lg + mean(rp)))
            e0.append(abs(base - act)); e1.append(abs(alt - act)); n += 1
    return {"n": n, "mae_ypc_regressed": round(mean(e0), 2) if e0 else None, "mae_with_ryoe": round(mean(e1), 2) if e1 else None}


if __name__ == "__main__":
    os.makedirs("data", exist_ok=True)
    try:
        stats, games, pbp = load()
        OUT["rows"] = {"player_weeks": len(stats), "games": len(games), "plays": len(pbp)}
        OUT["games"] = games_backtest(games)
        OUT["props"] = props_backtest(stats, games, pbp)
        try:
            OUT["elo"] = elo_backtest(OUT["_allgames"])
        except Exception:
            OUT["elo"] = {"error": traceback.format_exc()[-1500:]}
        try:
            OUT["ryoe"] = ryoe_backtest(stats)
        except Exception:
            OUT["ryoe"] = {"error": traceback.format_exc()[-1500:]}
    except Exception:
        OUT["error"] = traceback.format_exc()[-3000:]
    OUT.pop("_allgames", None)
    json.dump(OUT, open("data/backtest.json", "w"), indent=1)
    print(json.dumps(OUT)[:3000])

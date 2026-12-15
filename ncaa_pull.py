#!/usr/bin/env python3
"""
diagnose_gaps.py -- find out WHY games are missing from games_season.csv.
Read-only: it changes none of your data files. Needs ncaa_pull.py in the same folder.
About 60 API requests.

    python diagnose_gaps.py
    python diagnose_gaps.py --team "Miami (OH)"     # also list that team's May-June games on file
    python diagnose_gaps.py --samples 20             # test more games per check

It tests four separate explanations and prints a verdict for each:
  1. Scoreboard pages: days with more games than fit on page 1 lose the rest.
  2. Games NCAA lists as FINAL with no score: does /game/<id> still have the score?
  3. Tournament games NCAA lists twice: does the copy ncaa_pull.py throws away hold the data?
  4. Games that are in no scoreboard at all (nothing here can recover those).
"""

import argparse
from collections import defaultdict
from datetime import date

import ncaa_pull as nc
from ncaa_pull import ApiError, api_get, is_final, read_csv, to_int


def safe_get(path, params=None):
    try:
        return api_get(path, params=params)
    except ApiError as e:
        print(f"      (request failed: {e})")
        return None


def schedule_counts(season):
    data = safe_get(f"/schedule-alt/{nc.SPORT}/{nc.DIVISION}/{season}")
    out = {}
    try:
        for g in data["data"]["schedules"]["games"]:
            if g.get("count", 0) > 0:
                m, d, y = g["contestDate"].split("/")
                out[date(int(y), int(m), int(d)).isoformat()] = int(g["count"])
    except (TypeError, KeyError, ValueError):
        pass
    return out


def ids_on_page(data):
    ids = set()
    for entry in (data or {}).get("games", []):
        g = entry.get("game", entry)
        gid = str(g.get("gameID") or "").strip()
        if gid:
            ids.add(gid)
    return ids


def spread(items, n):
    """n items spread evenly through a list."""
    if len(items) <= n:
        return list(items)
    step = len(items) / n
    return [items[int(i * step)] for i in range(n)]


def linescore_scores(gid):
    data = safe_get(f"/game/{gid}")
    if not data:
        return None
    contests = data.get("contests") or []
    if not contests:
        return None
    ls = contests[0].get("linescores") or []
    r = next((p for p in ls if str(p.get("period")).upper() == "R"), None)
    if r is None:
        return {"R": None}
    inn = [p for p in ls if str(p.get("period")).isdigit()]
    a_r, h_r = to_int(r.get("visit")), to_int(r.get("home"))
    a_sum = sum(to_int(p.get("visit")) or 0 for p in inn)
    h_sum = sum(to_int(p.get("home")) or 0 for p in inn)
    return {"R": (a_r, h_r), "consistent": (a_r == a_sum and h_r == h_sum)}


def has_box(gid):
    b = safe_get(f"/game/{gid}/boxscore")
    return bool(b and b.get("teamBoxscore"))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--season", type=int)
    ap.add_argument("--out-dir", default=".")
    ap.add_argument("--team")
    ap.add_argument("--samples", type=int, default=12)
    args = ap.parse_args(argv)
    season = args.season or nc.today_et().year

    import os
    rows = read_csv(os.path.join(args.out_dir, "games_season.csv"))[0]
    if not rows:
        print("games_season.csv is empty or missing -- run ncaa_pull.py first.")
        return 1
    by_date = defaultdict(list)
    for r in rows:
        by_date[r["date"]].append(r)
    state_final_no_score = [r for r in rows if r.get("state") == "final" and not is_final(r) and not r.get("duplicate_of")]
    dups = [r for r in rows if r.get("duplicate_of")]
    print(f"{len(rows)} games on file: {sum(1 for r in rows if is_final(r) and not r.get('duplicate_of'))} final with a score, "
          f"{len(state_final_no_score)} listed FINAL but with no score, {len(dups)} ignored duplicate copies, "
          f"{len(rows) - sum(1 for r in rows if is_final(r)) - len(state_final_no_score) - len(dups)} other (cancelled / not final).")

    # ---- 1. schedule count vs what we hold, per day; test paging on the worst days ----
    print("\n[1] SCOREBOARD PAGING + DAYS THAT ARE SHORT")
    sched = schedule_counts(season)
    if not sched:
        print("   could not read the schedule endpoint; skipping")
    else:
        short = sorted(((n - len(by_date.get(d, [])), d, n, len(by_date.get(d, []))) for d, n in sched.items()
                        if n > len(by_date.get(d, []))), reverse=True)
        never = [d for d, n in sched.items() if d not in by_date]
        print(f"   {len(short)} day(s) where NCAA's schedule lists more games than we hold "
              f"({sum(s[0] for s in short)} games in total).")
        if never:
            print(f"   {len(never)} day(s) with games on the schedule but NOTHING on file: {sorted(never)[:10]}")
        print("   worst days (missing, date, schedule says, we hold):")
        for s in short[:12]:
            print("     ", s)
        paged_total = 0
        for _, d, n, have in short[:6]:
            y, m, dd = d.split("-")
            path = f"/scoreboard/{nc.SPORT}/{nc.DIVISION}/{y}/{m}/{dd}"
            p1, p2 = ids_on_page(safe_get(path)), ids_on_page(safe_get(path, {"page": 2}))
            on_file = {r["game_id"] for r in by_date.get(d, [])}
            extra = p2 - p1 - on_file
            paged_total += len(extra)
            print(f"      {d}: page 1 holds {len(p1)} games, page 2 holds {len(p2)}; "
                  f"{len(extra)} game(s) exist ONLY on page 2 and are not on file")
        print("   VERDICT:", f"paging is dropping games ({paged_total} found on page 2 of the worst days)"
              if paged_total else "page 2 added nothing on the worst days -> paging is NOT the cause there")

    # ---- 2. FINAL-with-no-score games: does /game/<id> have the score? ----
    print("\n[2] GAMES LISTED FINAL WITH NO SCORE")
    sample = spread(sorted(state_final_no_score, key=lambda r: r["date"]), args.samples)
    ok = 0
    for r in sample:
        res = linescore_scores(r["game_id"])
        if res and res.get("R") and res.get("consistent"):
            ok += 1
            verdict = f"score {res['R'][0]}-{res['R'][1]} (line score adds up)"
        elif res and res.get("R"):
            verdict = f"score {res['R'][0]}-{res['R'][1]} but innings don't add up -- unreliable"
        else:
            verdict = "no line score"
        print(f"      {r['date']} {r['game_id']} {r['away_team']} @ {r['home_team']}: {verdict}")
    if sample:
        print(f"   VERDICT: {ok} of {len(sample)} sampled games have a usable score in /game/<id>"
              + (" -> they can be recovered (tell me and I'll patch ncaa_pull.py)" if ok else " -> not recoverable from this API"))
    else:
        print("   none on file")

    # ---- 3. duplicate copies: is the discarded copy the one with data? ----
    print("\n[3] TOURNAMENT GAMES NCAA LISTS TWICE")
    groups = spread(sorted(dups, key=lambda r: r["date"]), args.samples)
    tally = {"both": 0, "kept only": 0, "discarded only": 0, "neither": 0}
    for r in groups:
        kept_has, dup_has = has_box(r["duplicate_of"]), has_box(r["game_id"])
        key = "both" if kept_has and dup_has else "kept only" if kept_has else "discarded only" if dup_has else "neither"
        tally[key] += 1
        print(f"      {r['date']} kept {r['duplicate_of']} / discarded {r['game_id']}: box score -> {key}")
    if groups:
        print(f"   VERDICT: {tally}  ->",
              "ncaa_pull.py is throwing away the copy that has the box score in some games"
              if tally["discarded only"] else "the copy it keeps is never the poorer one in this sample")
    else:
        print("   no duplicates on file")

    # ---- 4. what no scoreboard lists at all ----
    print("\n[4] GAMES IN NO SCOREBOARD")
    print("   Any shortfall left on the days in [1] after paging is explained, and any team shortfall in the")
    print("   audit that is not a FINAL-without-score game, is a game NCAA's scoreboard never lists. Nothing in")
    print("   this API can recover those; they would need a different source (a conference site).")

    if args.team:
        print(f"\n[TEAM] {args.team}, May 1 onward, as saved:")
        for r in sorted(rows, key=lambda r: (r["date"], r["game_id"])):
            if r["date"] >= f"{season}-05-01" and args.team in (r["away_team"], r["home_team"]):
                print(f"   {r['date']} {r['game_id']} {r['away_team']} {r['away_score']} @ {r['home_team']} {r['home_score']}"
                      f"  state={r['state']} box={r.get('box_status')} dup_of={r.get('duplicate_of') or '-'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

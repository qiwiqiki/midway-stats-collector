"""
Fetch live Midway of Madness (Dark Carnival Act II) hero winrates, synergies,
and 4-hero team compositions from the free OpenDota Public API (/api/explorer).

No API key required. Uses primary-key match_id windowing on public_matches
(game_mode = 19, lobby_type = 12, duration >= 180) so every query finishes in ~2-5s.
Outputs compact web/public/data/winrates.json.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJ = Path(__file__).parent
DOTA_DIR = Path(r"D:\SteamLibrary\steamapps\common\dota 2 beta")
WEB_DATA = PROJ / "web" / "public" / "data"
OPENDOTA_EXPLORER = "https://api.opendota.com/api/explorer"

# Built-in verified fallback mapping (exact HeroIDs from Dota 2 pak01_dir.vpk)
FALLBACK_HERO_IDS: dict[int, str] = {
    2: "npc_dota_hero_axe",
    5: "npc_dota_hero_crystal_maiden",
    9: "npc_dota_hero_mirana",
    21: "npc_dota_hero_windrunner",
    23: "npc_dota_hero_kunkka",
    25: "npc_dota_hero_lina",
    35: "npc_dota_hero_sniper",
    40: "npc_dota_hero_venomancer",
    50: "npc_dota_hero_dazzle",
    55: "npc_dota_hero_dark_seer",
    70: "npc_dota_hero_ursa",
    71: "npc_dota_hero_spirit_breaker",
    72: "npc_dota_hero_gyrocopter",
    74: "npc_dota_hero_invoker",
    90: "npc_dota_hero_keeper_of_the_light",
    95: "npc_dota_hero_troll_warlord",
    98: "npc_dota_hero_shredder",
    104: "npc_dota_hero_legion_commander",
    105: "npc_dota_hero_techies",
    111: "npc_dota_hero_oracle",
    113: "npc_dota_hero_arc_warden",
    123: "npc_dota_hero_hoodwink",
    126: "npc_dota_hero_void_spirit",
    128: "npc_dota_hero_snapfire",
    129: "npc_dota_hero_mars",
    135: "npc_dota_hero_dawnbreaker",
    136: "npc_dota_hero_marci",
    138: "npc_dota_hero_muerta",
    145: "npc_dota_hero_kez",
    150: "npc_dota_hero_bex",
    155: "npc_dota_hero_largo",
}


def load_hero_id_map() -> dict[int, str]:
    """Load Dota 2 numeric HeroID -> npc_dota_hero_* directly from local VPK if available."""
    id_map = dict(FALLBACK_HERO_IDS)
    vpk_path = DOTA_DIR / "game" / "dota" / "pak01_dir.vpk"
    heroes_path = WEB_DATA / "heroes.json"
    if not vpk_path.exists() or not heroes_path.exists():
        return id_map
    try:
        from kv3_vpk import VPKArchive

        vpk = VPKArchive(vpk_path)
        heroes_json = json.loads(heroes_path.read_text(encoding="utf-8"))
        txt = vpk.read_file("scripts/npc/npc_heroes.txt").decode("utf-8-sig", errors="replace")
        for h in heroes_json:
            hid = h["id"]
            m = re.search(rf'"{re.escape(hid)}"\s*\{{[^}}]*?"HeroID"\s+"(\d+)"', txt, re.S)
            if m:
                id_map[int(m.group(1))] = hid
            else:
                fp = f"scripts/npc/heroes/{hid}.txt"
                if fp in vpk.entries:
                    htxt = vpk.read_file(fp).decode("utf-8-sig", errors="replace")
                    m2 = re.search(r'"HeroID"\s+"(\d+)"', htxt)
                    if m2:
                        id_map[int(m2.group(1))] = hid
    except Exception:
        pass
    return id_map


def run_sql(sql: str, timeout: int = 35, retries: int = 2) -> list[dict[str, Any]]:
    url = f"{OPENDOTA_EXPLORER}?sql={urllib.parse.quote(sql)}"
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "MidwayOfMadnessRef/1.0 (+https://api.opendota.com)"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                if body.get("err"):
                    raise RuntimeError(f"OpenDota SQL error: {body['err']}")
                return body.get("rows", [])
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"OpenDota request failed: {last_err}")


def fetch_winrates(window_ids: int = 2_000_000) -> dict[str, Any]:
    id_map = load_hero_id_map()
    allowed_ids_sql = ",".join(str(k) for k in sorted(id_map.keys()))

    print(f"[OpenDota] Fetching latest match_id...")
    mx_rows = run_sql("SELECT max(match_id) AS mx FROM public_matches")
    if not mx_rows or not mx_rows[0].get("mx"):
        raise RuntimeError("Could not retrieve max(match_id) from OpenDota")
    max_match_id = int(mx_rows[0]["mx"])
    min_match_id = max_match_id - window_ids

    base_where = (
        f"match_id > {min_match_id} "
        f"AND game_mode = 19 AND lobby_type = 12 "
        f"AND duration >= 180 "
        f"AND array_length(radiant_team, 1) = 4 "
        f"AND NOT (0 = ANY(radiant_team))"
    )

    print(f"[OpenDota] Querying summary (match_id > {min_match_id})...")
    sum_rows = run_sql(
        f"SELECT "
        f"count(*)::int AS total_runs, "
        f"sum(CASE WHEN radiant_win THEN 1 ELSE 0 END)::int AS total_wins, "
        f"round(avg(CASE WHEN radiant_win THEN duration END))::int AS avg_win_dur, "
        f"round(avg(duration))::int AS avg_dur, "
        f"min(start_time)::bigint AS min_ts, "
        f"max(start_time)::bigint AS max_ts, "
        f"sum(CASE WHEN avg_rank_tier >= 70 THEN 1 ELSE 0 END)::int AS hr_runs, "
        f"sum(CASE WHEN avg_rank_tier >= 70 AND radiant_win THEN 1 ELSE 0 END)::int AS hr_wins "
        f"FROM public_matches WHERE {base_where}"
    )
    sr = sum_rows[0]
    total_runs = int(sr["total_runs"] or 0)
    total_wins = int(sr["total_wins"] or 0)
    baseline_wr = round(total_wins * 100.0 / total_runs, 2) if total_runs else 0.0
    hr_runs = int(sr["hr_runs"] or 0)
    hr_wins = int(sr["hr_wins"] or 0)
    hr_baseline_wr = round(hr_wins * 100.0 / hr_runs, 2) if hr_runs else 0.0
    min_ts = int(sr["min_ts"] or 0)
    max_ts = int(sr["max_ts"] or 0)
    window_hours = round((max_ts - min_ts) / 3600.0, 1) if max_ts > min_ts else 0.0

    print(
        f"[OpenDota] Summary: {total_runs:,} valid runs, {baseline_wr:.2f}% avg WR "
        f"({window_hours}h window, High Rank: {hr_runs:,} runs / {hr_baseline_wr:.2f}% WR)"
    )

    print("[OpenDota] Querying per-hero stats (All + High Rank)...")
    hero_rows = run_sql(
        f"SELECT "
        f"h::int AS hero_id, "
        f"count(*)::int AS games, "
        f"sum(CASE WHEN radiant_win THEN 1 ELSE 0 END)::int AS wins, "
        f"round(avg(CASE WHEN radiant_win THEN duration END))::int AS avg_win_dur, "
        f"sum(CASE WHEN avg_rank_tier >= 70 THEN 1 ELSE 0 END)::int AS hr_games, "
        f"sum(CASE WHEN avg_rank_tier >= 70 AND radiant_win THEN 1 ELSE 0 END)::int AS hr_wins "
        f"FROM public_matches, unnest(radiant_team) AS h "
        f"WHERE {base_where} "
        f"GROUP BY 1 ORDER BY games DESC"
    )

    heroes_stats: dict[str, dict[str, Any]] = {}
    hero_wr_by_num: dict[int, float] = {}
    for row in hero_rows:
        hnum = int(row["hero_id"])
        hid = id_map.get(hnum)
        if not hid:
            continue
        games = int(row["games"] or 0)
        wins = int(row["wins"] or 0)
        if games < 10:
            continue
        wr = round(wins * 100.0 / games, 2)
        hero_wr_by_num[hnum] = wr
        pickrate = round(games * 100.0 / total_runs, 2) if total_runs else 0.0
        hr_g = int(row["hr_games"] or 0)
        hr_w = int(row["hr_wins"] or 0)
        hr_wr = round(hr_w * 100.0 / hr_g, 2) if hr_g >= 20 else None
        heroes_stats[hid] = {
            "hero_id": hid,
            "dota_hero_id": hnum,
            "games": games,
            "wins": wins,
            "winrate": wr,
            "delta": round(wr - baseline_wr, 2),
            "pickrate": pickrate,
            "avg_win_duration": int(row["avg_win_dur"] or 0),
            "high_rank_games": hr_g,
            "high_rank_winrate": hr_wr,
            "high_rank_delta": round(hr_wr - hr_baseline_wr, 2) if hr_wr is not None else None,
            "synergies": [],
        }

    print(f"[OpenDota] Mapped {len(heroes_stats)} active heroes. Querying 2-hero synergies...")
    pair_rows = run_sql(
        f"WITH m AS ("
        f"  SELECT radiant_win, radiant_team FROM public_matches WHERE {base_where}"
        f") "
        f"SELECT h1::int AS h1, h2::int AS h2, count(*)::int AS games, "
        f"sum(CASE WHEN radiant_win THEN 1 ELSE 0 END)::int AS wins "
        f"FROM m, unnest(m.radiant_team) AS h1, unnest(m.radiant_team) AS h2 "
        f"WHERE h1 < h2 AND h1 IN ({allowed_ids_sql}) AND h2 IN ({allowed_ids_sql}) "
        f"GROUP BY 1, 2 HAVING count(*) >= 250"
    )

    pair_lists: dict[str, list[dict[str, Any]]] = {hid: [] for hid in heroes_stats}
    for pr in pair_rows:
        h1, h2 = int(pr["h1"]), int(pr["h2"])
        id1, id2 = id_map.get(h1), id_map.get(h2)
        if not id1 or not id2 or id1 not in heroes_stats or id2 not in heroes_stats:
            continue
        g = int(pr["games"] or 0)
        w = int(pr["wins"] or 0)
        pwr = round(w * 100.0 / g, 2)
        # Expected pair winrate relative to baseline
        expected = hero_wr_by_num[h1] + hero_wr_by_num[h2] - baseline_wr
        syn_delta = round(pwr - expected, 2)
        pair_lists[id1].append({
            "partner": id2,
            "games": g,
            "wins": w,
            "winrate": pwr,
            "synergy_delta": syn_delta,
        })
        pair_lists[id2].append({
            "partner": id1,
            "games": g,
            "wins": w,
            "winrate": pwr,
            "synergy_delta": syn_delta,
        })

    for hid, plist in pair_lists.items():
        # Rank by combined winrate + synergy advantage (prefers genuinely high-WR strong combos)
        plist.sort(key=lambda x: (x["winrate"] + 0.5 * x["synergy_delta"], x["games"]), reverse=True)
        heroes_stats[hid]["synergies"] = plist[:5]

    print("[OpenDota] Querying top 4-hero team compositions...")
    comp_rows = run_sql(
        f"SELECT "
        f"  (SELECT array_agg(x ORDER BY x) FROM unnest(radiant_team) x) AS comp, "
        f"  count(*)::int AS games, "
        f"  sum(CASE WHEN radiant_win THEN 1 ELSE 0 END)::int AS wins, "
        f"  round(avg(CASE WHEN radiant_win THEN duration END))::int AS avg_win_dur "
        f"FROM public_matches WHERE {base_where} "
        f"GROUP BY 1 HAVING count(*) >= 40 "
        f"ORDER BY (sum(CASE WHEN radiant_win THEN 1 ELSE 0 END)::float / count(*)) DESC "
        f"LIMIT 25"
    )

    pop_comp_rows = run_sql(
        f"SELECT "
        f"  (SELECT array_agg(x ORDER BY x) FROM unnest(radiant_team) x) AS comp, "
        f"  count(*)::int AS games, "
        f"  sum(CASE WHEN radiant_win THEN 1 ELSE 0 END)::int AS wins, "
        f"  round(avg(CASE WHEN radiant_win THEN duration END))::int AS avg_win_dur "
        f"FROM public_matches WHERE {base_where} "
        f"GROUP BY 1 HAVING count(*) >= 40 "
        f"ORDER BY count(*) DESC "
        f"LIMIT 15"
    )

    def format_comps(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for r in rows:
            raw_comp = r.get("comp") or []
            if len(raw_comp) != 4:
                continue
            mapped = [id_map.get(int(x)) for x in raw_comp]
            if any(m is None for m in mapped):
                continue
            g = int(r["games"] or 0)
            w = int(r["wins"] or 0)
            wr = round(w * 100.0 / g, 2) if g else 0.0
            out.append({
                "heroes": mapped,
                "games": g,
                "wins": w,
                "winrate": wr,
                "delta": round(wr - baseline_wr, 2),
                "avg_win_duration": int(r["avg_win_dur"] or 0),
            })
        return out

    top_comps = format_comps(comp_rows)[:20]
    popular_comps = format_comps(pop_comp_rows)[:15]

    payload = {
        "source": "OpenDota Public API",
        "source_url": "https://api.opendota.com",
        "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "game_mode": 19,
        "lobby_type": 12,
        "min_duration_sec": 180,
        "match_id_min": min_match_id,
        "match_id_max": max_match_id,
        "window_hours": window_hours,
        "min_timestamp": min_ts,
        "max_timestamp": max_ts,
        "total_runs": total_runs,
        "total_wins": total_wins,
        "baseline_winrate": baseline_wr,
        "avg_win_duration": int(sr["avg_win_dur"] or 0),
        "high_rank_runs": hr_runs,
        "high_rank_baseline_winrate": hr_baseline_wr,
        "heroes": heroes_stats,
        "top_comps": top_comps,
        "popular_comps": popular_comps,
    }
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch live Midway of Madness winrates from OpenDota Public API")
    parser.add_argument("--window", type=int, default=2_000_000, help="match_id window size (default: 2,000,000 ~= 22h)")
    args = parser.parse_args()

    payload = fetch_winrates(window_ids=args.window)
    out_path = WEB_DATA / "winrates.json"
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"Saved {out_path.name}: {len(payload['heroes'])} heroes, "
        f"{len(payload['top_comps'])} top comps, {len(payload['popular_comps'])} popular comps "
        f"({payload['total_runs']:,} runs)."
    )


if __name__ == "__main__":
    main()

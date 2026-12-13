"""
Collect Midway of Madness item and relic winrates from Steam or OpenDota.

Steam scans batches of 100 matches and checkpoints them in a local SQLite database.
The OpenDota mode retains its separate random-sample cache.
Outputs web/public/data/item_winrates.json.
"""
from __future__ import annotations

import argparse
import getpass
import gzip
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from fetch_winrates import load_hero_id_map, run_sql

PROJ = Path(__file__).parent
DOTA_DIR = Path(r"D:\SteamLibrary\steamapps\common\dota 2 beta")
ADDON_DIR = DOTA_DIR / "game" / "dota_addons" / "dark_carnival"
DATA_DIR = PROJ / "data"
WEB_DATA = PROJ / "web" / "public" / "data"
CACHE_PATH = DATA_DIR / "item_matches_random_cache.jsonl"
LEGACY_CACHE_PATH = DATA_DIR / "item_matches_cache.jsonl"
STEAM_CACHE_PATH = DATA_DIR / "item_matches_steam_completed.sqlite3"
STEAM_GZ_CACHE_PATH = DATA_DIR / "steam_rolling_cache.jsonl.gz"
ITEM_ID_MAP_PATH = PROJ / "item_id_map.json"
OUT_PATH = WEB_DATA / "item_winrates.json"
HERO_OUT_PATH = WEB_DATA / "winrates.json"
STEAM_PAGE_SIZE = 100
STEAM_PAGE_INTERVAL = 3.0
STEAM_WINDOW_HOURS = 48.0
STEAM_SOURCE = "Steam Web API"
STEAM_SOURCE_URL = "https://developer.valvesoftware.com/wiki/Steam_Web_API"
OPENDOTA_SOURCE = "OpenDota Public API (/api/matches)"


def load_item_id_map() -> dict[int, str]:
    """Map Dota 2 numeric item ID -> item_* string ID from local VPK or portable item_id_map.json."""
    vpk_path = DOTA_DIR / "game" / "dota" / "pak01_dir.vpk"
    if not vpk_path.exists():
        if ITEM_ID_MAP_PATH.exists():
            raw = json.loads(ITEM_ID_MAP_PATH.read_text(encoding="utf-8"))
            return {int(k): str(v) for k, v in raw.items()}
        raise FileNotFoundError(
            f"Neither local Dota 2 VPK ({vpk_path}) nor portable {ITEM_ID_MAP_PATH.name} was found."
        )

    from kv3_vpk import VPKArchive

    vpk = VPKArchive(vpk_path)
    id_to_item: dict[int, str] = {}

    def scan_text(txt: str) -> None:
        for m in re.finditer(r'"(item_[A-Za-z0-9_]+)"\s*\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}', txt):
            name, block = m.group(1), m.group(2)
            idm = re.search(r'"ID"\s+"(\d+)"', block)
            if idm:
                id_to_item[int(idm.group(1))] = name
        for m in re.finditer(r'"(\d+)"\s+"(item_[A-Za-z0-9_]+)"', txt):
            id_to_item[int(m.group(1))] = m.group(2)
        for m in re.finditer(r'"(item_[A-Za-z0-9_]+)"\s+"(\d+)"', txt):
            id_to_item[int(m.group(2))] = m.group(1)

    for vpk_key in (
        "scripts/npc/items.txt",
        "scripts/npc/npc_ability_ids.txt",
        "scripts/npc/dark_carnival_addon_copy/npc_ability_ids_dark_carnival_addon.txt",
    ):
        if vpk_key in vpk.entries:
            scan_text(vpk.read_file(vpk_key).decode("utf-8-sig", errors="replace"))

    for fn in ("npc_ability_ids_custom.txt", "npc_items_custom.txt"):
        p = ADDON_DIR / "scripts" / "npc" / fn
        if p.exists():
            scan_text(p.read_text(encoding="utf-8-sig", errors="replace"))

    if id_to_item:
        ITEM_ID_MAP_PATH.write_text(
            json.dumps({str(k): id_to_item[k] for k in sorted(id_to_item)}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    return id_to_item


def load_cache(path: Path) -> dict[int, dict[str, Any]]:
    cached: dict[int, dict[str, Any]] = {}
    if not path.exists():
        return cached
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            cached[int(obj["match_id"])] = obj
        except Exception:
            continue
    return cached


def fetch_match_detail(match_id: int) -> dict[str, Any] | None:
    url = f"https://api.opendota.com/api/matches/{match_id}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "MidwayOfMadnessWiki/1.0 (+https://api.opendota.com)"},
    )
    for _ in range(2):
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code != 429:
                return None
            if error.headers.get("X-Rate-Limit-Remaining-Day", "").startswith("-"):
                raise RuntimeError("OpenDota daily quota exhausted; fetched matches remain in the cache") from error
            print(f"  [429] Rate limited on {match_id}, sleeping 60s...", flush=True)
            time.sleep(60)
        except (OSError, json.JSONDecodeError):
            return None
    return None


def compact_player(player: dict[str, Any]) -> dict[str, Any]:
    slots = [int(player.get(f"item_{slot}") or 0) for slot in range(6)]
    slots.extend(int(player.get(f"backpack_{slot}") or 0) for slot in range(3))
    rec: dict[str, Any] = {
        "hero_id": int(player.get("hero_id") or 0),
        "items": [item for item in slots if item > 0],
        "shard": bool(player.get("aghanims_shard")),
        "scepter": bool(player.get("aghanims_scepter")),
    }
    neutral = int(player.get("item_neutral") or 0)
    if neutral > 0:
        rec["neutral"] = neutral
    return rec


def build_signature(players: list[dict[str, Any]]) -> list[tuple[int, list[int], bool, bool]]:
    return sorted(
        (player["hero_id"], sorted(player["items"]), player["shard"], player["scepter"])
        for player in players
    )


class SteamPageError(RuntimeError):
    def __init__(self, message: str, *, retry_after: float | None = None, status: int | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.status = status


def steam_retry_delay(header: str) -> float:
    try:
        try:
            delay = int(header)
        except ValueError:
            date = parsedate_to_datetime(header)
            delay = date.timestamp() - time.time()
        return max(15, delay)
    except (ValueError, TypeError, OverflowError):
        return 15


def fetch_steam_history(method: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    query = urllib.parse.urlencode(params)
    url = f"https://api.steampowered.com/IDOTA2Match_570/{method}/v1/?{query}"
    try:
        with urllib.request.urlopen(url, timeout=20) as response:
            result = json.load(response)["result"]
    except urllib.error.HTTPError as error:
        retry_after = None
        if error.code == 429 or 500 <= error.code < 600:
            header = error.headers.get("Retry-After", "") if error.headers else ""
            retry_after = steam_retry_delay(header)
        raise SteamPageError(
            f"Steam Web API returned HTTP {error.code}.", retry_after=retry_after, status=error.code,
        ) from None
    except (OSError, ValueError, KeyError, TypeError):
        raise SteamPageError("Steam Web API did not return a readable match page.", retry_after=15) from None
    if not isinstance(result, dict) or result.get("status", 1) != 1 or not isinstance(result.get("matches"), list):
        raise SteamPageError("Steam Web API returned no usable match list.", retry_after=15)
    return result["matches"]


def fetch_steam_page(api_key: str, sequence: int) -> list[dict[str, Any]]:
    return fetch_steam_history("GetMatchHistoryBySequenceNum", {
        "start_at_match_seq_num": sequence,
        "matches_requested": STEAM_PAGE_SIZE,
        "key": api_key,
    })


def request_steam_with_retry(
    request: Callable[[], list[dict[str, Any]]],
    state: dict[str, float],
) -> list[dict[str, Any]]:
    for attempt in range(6):
        now = time.monotonic()
        available_at = max(now, state["next_request"])
        if available_at + 20 > state.get("deadline", float("inf")):
            raise SteamPageError("Collection paused before the next request.", retry_after=0)
        if available_at > now:
            time.sleep(available_at - now)
        state["next_request"] = time.monotonic() + state["interval"]
        try:
            matches = request()
        except SteamPageError as error:
            if error.retry_after is None:
                raise
            delay = max(error.retry_after, min(120, 15 * (2 ** attempt)))
            if error.status == 429:
                interval = state["interval"]
                state["interval"] = max(interval, min(8.0, round(interval + 0.5, 2)))
            state["successful_requests"] = 0
            state["retry_at"] = time.time() + delay
            state["next_request"] = time.monotonic() + delay
            if attempt == 5:
                raise
            print(f"[Steam] {error} Waiting {delay:g}s, request interval {state['interval']:g}s.", flush=True)
        else:
            state["retry_at"] = 0
            if "base_interval" in state:
                state["successful_requests"] = state.get("successful_requests", 0) + 1
                if state["successful_requests"] >= 100:
                    state["interval"] = max(state["base_interval"], state["interval"] - 0.25)
                    state["successful_requests"] = 0
            return matches
    raise AssertionError("Steam retry loop exited unexpectedly.")


def fetch_steam_page_retry(
    api_key: str,
    sequence: int,
    state: dict[str, float],
) -> list[dict[str, Any]]:
    return request_steam_with_retry(lambda: fetch_steam_page(api_key, sequence), state)


def fetch_steam_latest_seq(api_key: str, state: dict[str, float]) -> tuple[int, int]:
    """Return Steam's latest sequence number and its match start time."""
    matches = request_steam_with_retry(
        lambda: fetch_steam_history("GetMatchHistory", {"matches_requested": 1, "key": api_key}),
        state,
    )
    if not matches:
        raise SteamPageError("Steam GetMatchHistory returned no recent matches.", retry_after=15)
    match = matches[0]
    return int(match["match_seq_num"]), int(match.get("start_time") or time.time())


def page_end_timestamp(page: list[dict[str, Any]]) -> int:
    times = [
        int(m.get("start_time") or 0) + int(m.get("duration") or 0)
        for m in page
        if m.get("start_time")
    ]
    return int(sorted(times)[len(times) // 2]) if times else 0


def find_steam_seq_for_time(
    api_key: str,
    target_ts: int,
    anchor_seq: int,
    anchor_ts: int,
    state: dict[str, float],
    *,
    tolerance_sec: int = 240,
    max_probes: int = 6,
) -> int:
    """Locate a match_seq_num near target_ts using secant/interpolation probes (pure Steam API)."""
    seq_per_sec = 14.0
    cur_seq = max(1, int(anchor_seq - max(0, anchor_ts - target_ts) * seq_per_sec))
    prev_seq, prev_ts = anchor_seq, anchor_ts
    best_seq: int | None = None
    best_diff = float("inf")

    for _ in range(max_probes):
        page = fetch_steam_page_retry(api_key, cur_seq, state)
        if not page:
            cur_seq = max(1, cur_seq - 25_000)
            continue
        cur_ts = page_end_timestamp(page)
        if not cur_ts:
            break
        diff = cur_ts - target_ts
        if diff <= tolerance_sec and abs(diff) < best_diff:
            best_diff = abs(diff)
            best_seq = int(page[0]["match_seq_num"])
        if abs(diff) <= tolerance_sec:
            return int(page[0]["match_seq_num"])
        dt = prev_ts - cur_ts
        dseq = prev_seq - cur_seq
        if abs(dt) >= 30 and dseq != 0:
            est_rate = dseq / dt
            if 2.0 <= est_rate <= 80.0:
                seq_per_sec = est_rate
        prev_seq, prev_ts = cur_seq, cur_ts
        step = int(diff * seq_per_sec)
        if step == 0:
            step = 1000 if diff > 0 else -1000
        cur_seq = max(1, cur_seq - step)
    if best_seq is None:
        raise SteamPageError("Could not find a Steam page before the start of the window.", retry_after=15)
    return best_seq


def load_gz_cache(path: Path) -> dict[int, dict[str, Any]]:
    cached: dict[int, dict[str, Any]] = {}
    if not path.exists():
        return cached
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                cached[int(obj["match_id"])] = obj
            except Exception:
                continue
    return cached


def save_gz_cache(path: Path, cached: dict[int, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(dir=path.parent, suffix=path.suffix)
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)
    try:
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(tmp_path, "wt", encoding="utf-8", compresslevel=6) as fh:
            for mid in sorted(cached):
                fh.write(json.dumps(cached[mid], separators=(",", ":")) + "\n")
        tmp_path.replace(path)
    finally:
        tmp_path.unlink(missing_ok=True)


def run_steam_rolling_job(
    api_key: str,
    gz_cache_path: Path,
    hero_id_map: dict[int, str],
    item_id_map: dict[int, str],
    valid_item_ids: set[str],
    *,
    mode: str,
    window_hours: float,
    slice_pages: int,
    interval: float,
    max_minutes: float,
) -> None:
    progress_path = gz_cache_path.with_suffix("").with_suffix(".progress.json")
    progress = json.loads(progress_path.read_text(encoding="utf-8")) if progress_path.exists() else {}
    cached = load_gz_cache(gz_cache_path)
    now = time.time()
    cutoff = int(now - window_hours * 3600) if window_hours else 0
    retry_at = float(progress.get("retry_at", 0))
    cursors = {
        "next_sequence": int(progress.get("next_sequence", 0)),
        "recent_sequence": int(progress.get("recent_sequence", 0)),
    }
    repair_until = int(progress.get("repair_until", 0))
    last_page_end = int(progress.get("last_page_end", 0))
    if mode == "backfill":
        cursors["next_sequence"] = last_page_end = 0
        repair_until = cursors["recent_sequence"]
    pending_snapshot = bool(progress.get("pending_snapshot", False))

    request_state = {
        "interval": max(interval, float(progress.get("interval", 0))),
        "base_interval": interval,
        "retry_at": retry_at,
        "next_request": time.monotonic() + max(0, retry_at - now),
        "deadline": time.monotonic() + max_minutes * 60,
    }
    added = pages = 0
    print(
        f"[Steam] Loaded {len(cached):,} cached runs, recent sequence {cursors['recent_sequence'] or 'not set'}, "
        f"catch-up sequence {cursors['next_sequence'] or 'not set'}.",
        flush=True,
    )

    def save_progress() -> None:
        progress_path.parent.mkdir(parents=True, exist_ok=True)
        temp_fd, temp_name = tempfile.mkstemp(dir=progress_path.parent, suffix=".json")
        try:
            with os.fdopen(temp_fd, "w", encoding="utf-8") as output:
                json.dump({
                    **cursors,
                    "repair_until": repair_until,
                    "last_page_end": last_page_end,
                    "interval": request_state["interval"],
                    "retry_at": request_state["retry_at"],
                    "pending_snapshot": pending_snapshot,
                }, output)
            Path(temp_name).replace(progress_path)
        finally:
            Path(temp_name).unlink(missing_ok=True)

    def scan(cursor: str, until: int) -> None:
        nonlocal added, pages, last_page_end
        label = "recent" if cursor == "recent_sequence" else "catch-up"
        print(f"[Steam] Scanning {label} pages from {cursors[cursor]} to {until}.", flush=True)
        while pages < slice_pages and cursors[cursor] < until:
            sequence = cursors[cursor]
            page = fetch_steam_page_retry(api_key, sequence, request_state)
            if not page:
                print(f"[Steam] No {label} page available at sequence {sequence}.", flush=True)
                break
            following = max(int(match["match_seq_num"]) for match in page) + 1
            if following <= sequence:
                raise SteamPageError("Steam returned a page without advancing the sequence.", retry_after=15)
            for raw in page:
                match = compact_steam_match(raw)
                if match is None or match["start_time"] + match["duration"] < cutoff:
                    continue
                if match["match_id"] in cached or not all(p["hero_id"] in hero_id_map for p in match["players"]):
                    continue
                cached[match["match_id"]] = match
                added += 1
            cursors[cursor] = following
            if cursor == "next_sequence":
                last_page_end = max(last_page_end, page_end_timestamp(page))
            pages += 1
            if pages == 1 or pages % 25 == 0:
                print(f"[Steam] {pages} pages, +{added:,} new runs, next {label} sequence {following}.", flush=True)

    try:
        latest_seq, latest_start = fetch_steam_latest_seq(api_key, request_state)
        anchor_page = []
        anchor_time = latest_start
        anchor_seq = latest_seq
        if not cursors["recent_sequence"]:
            anchor_page = fetch_steam_page_retry(api_key, max(1, latest_seq - 200), request_state)
            anchor_time = page_end_timestamp(anchor_page) or latest_start
            anchor_seq = int(anchor_page[0]["match_seq_num"]) if anchor_page else latest_seq
            cursors["recent_sequence"] = find_steam_seq_for_time(
                api_key, max(cutoff, anchor_time - 35 * 60), anchor_seq, anchor_time, request_state,
            )
            repair_until = cursors["recent_sequence"]
        scan("recent_sequence", latest_seq + 1)

        repair_sequence = cursors["next_sequence"]
        if repair_sequence < repair_until:
            if not repair_sequence or (cutoff and last_page_end and last_page_end < cutoff - 3600):
                # The seek is approximate. Start before the boundary and filter records by finish time.
                cursors["next_sequence"] = find_steam_seq_for_time(
                    api_key, cutoff - 15 * 60, anchor_seq, anchor_time, request_state,
                ) if cutoff else anchor_seq
                last_page_end = 0
            scan("next_sequence", repair_until)
    except SteamPageError as error:
        if error.retry_after is None:
            raise
        print(f"[Steam] {error} Saving progress for the next run.", flush=True)
    finally:
        if added:
            cached = {mid: match for mid, match in cached.items() if match["start_time"] + match["duration"] >= cutoff}
            save_gz_cache(gz_cache_path, cached)
        # Write matches first. If interrupted before updating the cursor, re-reading a page is safe.
        pending_snapshot = pending_snapshot or bool(added)
        save_progress()

    if not pending_snapshot:
        print(f"[Steam] {pages} pages scanned, no new eligible matches to publish.", flush=True)
        return
    fetched_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = compile_and_save(cached, hero_id_map, item_id_map, valid_item_ids, source=STEAM_SOURCE, fetched_at=fetched_at)
    heroes = compile_and_save_heroes(cached, hero_id_map, source=STEAM_SOURCE, fetched_at=fetched_at)
    print(
        f"[OK] {pages} pages, +{added:,} new -> {heroes['total_runs']:,} runs, "
        f"{payload['sample_builds']:,} builds; saved recent sequence {cursors['recent_sequence']} "
        f"and catch-up sequence {cursors['next_sequence']}.",
        flush=True,
    )


def compact_steam_match(match: dict[str, Any]) -> dict[str, Any] | None:
    if match.get("game_mode") != 19 or match.get("lobby_type") != 12:
        return None
    duration = int(match.get("duration") or 0)
    start_time = int(match.get("start_time") or 0)
    won = match.get("radiant_win")
    if duration < 180 or not start_time or not isinstance(won, bool):
        return None

    players = [player for player in match.get("players", []) if player.get("player_slot") in range(4)]
    if len(players) != 4 or {player["player_slot"] for player in players} != {0, 1, 2, 3}:
        return None
    if any(not player.get("hero_id") or any(f"item_{slot}" not in player for slot in range(6)) for player in players):
        return None
    return {
        "match_id": int(match["match_id"]),
        "radiant_win": won,
        "duration": duration,
        "start_time": start_time,
        "players": [compact_player(player) for player in players],
    }


def probe_steam_inventory(api_key: str) -> bool:
    cached = load_cache(CACHE_PATH if CACHE_PATH.exists() else LEGACY_CACHE_PATH)
    timed_matches = sorted(
        (match for match in cached.values() if match.get("start_time")),
        key=lambda match: match["start_time"],
    )
    sample_size = min(6, len(timed_matches))
    if sample_size < 2:
        raise RuntimeError("Need at least two cached OpenDota matches with timestamps.")
    sample_indices = (index * (len(timed_matches) - 1) // (sample_size - 1) for index in range(sample_size))
    reference = {match["match_id"]: match for match in (timed_matches[index] for index in sample_indices)}
    ids = ", ".join(str(match_id) for match_id in reference)
    seeds = run_sql(
        f"SELECT match_id, match_seq_num FROM public_matches WHERE match_id IN ({ids}) "
        "AND match_seq_num IS NOT NULL ORDER BY match_seq_num"
    )
    if not seeds:
        raise RuntimeError("OpenDota Explorer returned no sequence numbers for the cached matches.")

    compared = equal = 0
    for index, seed in enumerate(seeds):
        if index:
            time.sleep(STEAM_PAGE_INTERVAL)
        match_id = int(seed["match_id"])
        page = fetch_steam_page(api_key, int(seed["match_seq_num"]))
        complete = {
            match["match_id"]: match
            for match in map(compact_steam_match, page)
            if match is not None
        }
        comparison = "missing complete inventory"
        if match_id in complete:
            compared += 1
            actual = complete[match_id]
            expected = reference[match_id]
            agrees = (
                actual["radiant_win"] == expected["radiant_win"]
                and build_signature(actual["players"]) == build_signature(expected["players"])
            )
            equal += int(agrees)
            comparison = "matches OpenDota" if agrees else "differs from OpenDota"
        print(f"{match_id}: {len(complete)}/{len(page)} complete Midway matches in page, reference {comparison}.", flush=True)

    print(f"Reference matches: {equal}/{len(reference)} agree with OpenDota, {compared} had complete Steam inventories.")
    return equal == len(reference)


def prune_steam_cache(db: sqlite3.Connection, cutoff: int) -> int:
    stale_ids = []
    for mid, raw in db.execute("SELECT match_id, payload FROM matches"):
        try:
            m = json.loads(raw)
            if int(m.get("start_time") or 0) + int(m.get("duration") or 0) < cutoff:
                stale_ids.append((mid,))
        except Exception:
            continue
    if not stale_ids:
        return 0
    with db:
        db.executemany("DELETE FROM matches WHERE match_id = ?", stale_ids)
        db.execute("UPDATE progress SET since = MAX(since, ?) WHERE id = 1", (cutoff,))
    return len(stale_ids)


def collect_steam_matches(
    db: sqlite3.Connection,
    api_key: str,
    since: int | None,
    target: int | None,
    hero_id_map: dict[int, str],
    interval: float = STEAM_PAGE_INTERVAL,
    window_hours: float = STEAM_WINDOW_HOURS,
) -> int:
    state = db.execute("SELECT since, next_sequence FROM progress WHERE id = 1").fetchone()
    if state is None:
        cutoff = since if since is not None else int(time.time() - window_hours * 3600)
        # Seed from a match that finished before the cutoff, since Steam orders batches by completion.
        rows = run_sql(
            "SELECT match_seq_num FROM public_matches WHERE match_seq_num IS NOT NULL "
            f"AND start_time <= {cutoff - 60} AND duration > 0 AND start_time + duration <= {cutoff - 60} "
            "ORDER BY match_id DESC LIMIT 1"
        )
        if not rows:
            raise RuntimeError("OpenDota returned no starting sequence for the Steam scan.")
        with db:
            db.execute("INSERT OR IGNORE INTO progress VALUES (1, ?, ?)", (cutoff, int(rows[0]["match_seq_num"])))
        state = db.execute("SELECT since, next_sequence FROM progress WHERE id = 1").fetchone()
    if since is not None and since != state[0]:
        raise RuntimeError("This Steam cache has a different start date. Use a separate --steam-cache.")
    since, sequence = state
    total = db.execute("SELECT count(*) FROM matches").fetchone()[0]
    print(f"[Steam] {total:,} cached runs, resuming from sequence {sequence}.", flush=True)

    requests = 0
    next_request = 0.0
    while target is None or total < target:
        for attempt in range(6):
            time.sleep(max(0, next_request - time.monotonic()))
            next_request = time.monotonic() + interval
            try:
                page = fetch_steam_page(api_key, sequence)
                break
            except SteamPageError as error:
                if error.retry_after is None or attempt == 5:
                    raise
                wait_s = min(120, max(error.retry_after, 15 * (2 ** attempt)))
                if "429" in str(error):
                    interval = min(6.0, round(interval + 0.5, 2))
                    print(
                        f"[Steam] {error} Slowing interval to {interval:g}s, retrying in {wait_s:g}s.",
                        flush=True,
                    )
                else:
                    print(f"[Steam] {error} Retrying in {wait_s:g}s.", flush=True)
                next_request = time.monotonic() + wait_s

        if not page:
            print("[Steam] No more matches are available at the current sequence.", flush=True)
            break
        next_sequence = max(int(match["match_seq_num"]) for match in page) + 1
        if next_sequence <= sequence:
            raise RuntimeError("Steam did not advance the match sequence; cache left at the previous checkpoint.")
        midway_matches = [
            match
            for match in map(compact_steam_match, page)
            if match is not None
            and all(player["hero_id"] in hero_id_map for player in match["players"])
        ]
        records = [
            (match["match_id"], json.dumps(match, separators=(",", ":")))
            for match in midway_matches
            if match["start_time"] + match["duration"] >= since
        ]
        with db:
            changed = db.execute(
                "UPDATE progress SET next_sequence = ? WHERE id = 1 AND next_sequence = ?",
                (next_sequence, sequence),
            ).rowcount
            if changed:
                before = db.total_changes
                db.executemany("INSERT OR IGNORE INTO matches VALUES (?, ?)", records)
                total += db.total_changes - before
        if not changed:
            sequence = db.execute("SELECT next_sequence FROM progress WHERE id = 1").fetchone()[0]
            total = db.execute("SELECT count(*) FROM matches").fetchone()[0]
            continue
        sequence = next_sequence
        requests += 1
        if requests == 1 or requests % 20 == 0:
            goal = f"/{target:,}" if target is not None else ""
            print(
                f"[Steam] {total:,}{goal} runs saved after {requests} pages "
                f"({len(records)}/{len(midway_matches)} Midway runs in the latest page passed the time cutoff).",
                flush=True,
            )
    return total


def random_candidate_ids(min_id: int, max_id: int, candidate_limit: int, seen_ids: set[int]) -> Iterator[int]:
    candidate_query = (
        "SELECT match_id FROM public_matches "
        f"WHERE match_id > {min_id} AND match_id <= {max_id} "
        "AND game_mode = 19 AND lobby_type = 12 AND radiant_win IS NOT NULL "
        "AND duration >= 180 AND array_length(radiant_team, 1) = 4 "
        "AND NOT (0 = ANY(radiant_team)) ORDER BY random()"
    )
    # Fetch the next batch only after processing the current one to spread Explorer requests out.
    batch_size = 600
    for offset in range(0, candidate_limit, batch_size):
        limit = min(batch_size, candidate_limit - offset)
        for row in run_sql(f"{candidate_query} LIMIT {limit}"):
            match_id = int(row["match_id"])
            if match_id not in seen_ids:
                seen_ids.add(match_id)
                yield match_id


def compile_and_save(
    cached: dict[int, dict[str, Any]],
    hero_id_map: dict[int, str],
    item_id_map: dict[int, str],
    valid_item_ids: set[str],
    *,
    source: str = OPENDOTA_SOURCE,
    fetched_at: str | None = None,
) -> dict[str, Any]:
    total_matches = len(cached)
    total_match_wins = sum(1 for m in cached.values() if m.get("radiant_win"))
    total_player_builds = 0
    total_player_wins = 0

    item_games: dict[str, int] = defaultdict(int)
    item_wins: dict[str, int] = defaultdict(int)
    item_by_hero: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    hero_builds: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [games, wins]
    hero_item_stats: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    hero_shard_stats: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    hero_scepter_stats: dict[str, list[int]] = defaultdict(lambda: [0, 0])

    min_ts = 0
    max_ts = 0

    # Aliases for recipe/variant IDs that map onto our wiki item IDs
    item_alias = {
        "item_ultimate_scepter_2": "item_ultimate_scepter",
        "item_tranquil_boots": "item_dc_tranquil_boots",
        "item_boots_of_bearing": "item_dc_boots_of_bearing",
    }

    for m in cached.values():
        win = bool(m.get("radiant_win"))
        ts = int(m.get("start_time") or 0)
        if ts:
            min_ts = ts if not min_ts else min(min_ts, ts)
            max_ts = max(max_ts, ts)
        for p in m.get("players", []):
            hnum = int(p.get("hero_id") or 0)
            hid = hero_id_map.get(hnum)
            if not hid:
                continue
            total_player_builds += 1
            if win:
                total_player_wins += 1
            hero_builds[hid][0] += 1
            if win:
                hero_builds[hid][1] += 1

            # Deduplicate items per player build (so e.g. 2x Heart counts as 1 build with Heart)
            seen_items: set[str] = set()
            for raw_id in p.get("items", []):
                iid = item_id_map.get(int(raw_id))
                if not iid:
                    continue
                if iid not in valid_item_ids and iid in item_alias:
                    iid = item_alias[iid]
                if iid not in valid_item_ids:
                    continue
                seen_items.add(iid)

            for iid in seen_items:
                item_games[iid] += 1
                if win:
                    item_wins[iid] += 1
                item_by_hero[iid][hid][0] += 1
                if win:
                    item_by_hero[iid][hid][1] += 1
                hero_item_stats[hid][iid][0] += 1
                if win:
                    hero_item_stats[hid][iid][1] += 1

            if p.get("shard"):
                hero_shard_stats[hid][0] += 1
                if win:
                    hero_shard_stats[hid][1] += 1
            if p.get("scepter") or "item_ultimate_scepter" in seen_items:
                hero_scepter_stats[hid][0] += 1
                if win:
                    hero_scepter_stats[hid][1] += 1

    baseline_wr = round(total_player_wins * 100.0 / total_player_builds, 2) if total_player_builds else 0.0

    # Build global item stats (min 5 games to filter pure noise)
    items_out: dict[str, dict[str, Any]] = {}
    for iid, g in sorted(item_games.items(), key=lambda kv: (-kv[1], kv[0])):
        if g < 5:
            continue
        w = item_wins[iid]
        wr = round(w * 100.0 / g, 2)
        pr = round(g * 100.0 / total_player_builds, 2) if total_player_builds else 0.0
        top_heroes = []
        for hid, (hg, hw) in sorted(item_by_hero[iid].items(), key=lambda kv: (-kv[1][0], kv[0])):
            if hg < 3:
                continue
            h_total = hero_builds[hid][0] or 1
            top_heroes.append({
                "hero_id": hid,
                "games": hg,
                "wins": hw,
                "winrate": round(hw * 100.0 / hg, 2),
                "pickrate": round(hg * 100.0 / h_total, 2),
            })
        items_out[iid] = {
            "item_id": iid,
            "games": g,
            "wins": w,
            "winrate": wr,
            "delta": round(wr - baseline_wr, 2),
            "pickrate": pr,
            "top_heroes": top_heroes[:6],
        }

    # Build per-hero item stats
    items_meta_list = json.loads((WEB_DATA / "items.json").read_text(encoding="utf-8"))
    item_cat = {it["id"]: it.get("category", "normal") for it in items_meta_list}

    heroes_out: dict[str, dict[str, Any]] = {}
    for hid, (hb_g, hb_w) in hero_builds.items():
        if hb_g < 5:
            continue
        h_wr = round(hb_w * 100.0 / hb_g, 2)
        relics_list = []
        normals_list = []
        for iid, (ig, iw) in sorted(hero_item_stats[hid].items(), key=lambda kv: (-kv[1][0], kv[0])):
            if ig < 3:
                continue
            entry = {
                "item_id": iid,
                "games": ig,
                "wins": iw,
                "winrate": round(iw * 100.0 / ig, 2),
                "pickrate": round(ig * 100.0 / hb_g, 2),
            }
            if item_cat.get(iid) == "antique":
                relics_list.append(entry)
            else:
                normals_list.append(entry)
        sh_g, sh_w = hero_shard_stats[hid]
        sc_g, sc_w = hero_scepter_stats[hid]
        heroes_out[hid] = {
            "hero_id": hid,
            "sample_builds": hb_g,
            "sample_winrate": h_wr,
            "shard": {
                "games": sh_g,
                "pickrate": round(sh_g * 100.0 / hb_g, 2),
                "winrate": round(sh_w * 100.0 / sh_g, 2) if sh_g >= 3 else None,
            },
            "scepter": {
                "games": sc_g,
                "pickrate": round(sc_g * 100.0 / hb_g, 2),
                "winrate": round(sc_w * 100.0 / sc_g, 2) if sc_g >= 3 else None,
            },
            "top_relics": relics_list[:8],
            "top_items": normals_list[:12],
            "item_stats": relics_list + normals_list,
        }

    payload = {
        "source": source,
        "fetched_at": fetched_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sample_matches": total_matches,
        "sample_builds": total_player_builds,
        "sample_match_winrate": round(total_match_wins * 100.0 / total_matches, 2) if total_matches else 0.0,
        "baseline_winrate": baseline_wr,
        "min_timestamp": min_ts,
        "max_timestamp": max_ts,
        "items": items_out,
        "heroes": heroes_out,
    }
    output = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=OUT_PATH.parent, delete=False)
    temporary_path = Path(output.name)
    try:
        with output:
            json.dump(payload, output, ensure_ascii=False, indent=2)
        temporary_path.replace(OUT_PATH)
    finally:
        temporary_path.unlink(missing_ok=True)
    return payload


def compile_and_save_heroes(
    cached: dict[int, dict[str, Any]],
    hero_id_map: dict[int, str],
    *,
    source: str = STEAM_SOURCE,
    fetched_at: str | None = None,
) -> dict[str, Any]:
    total_runs = len(cached)
    total_wins = 0
    win_dur_sum = 0
    min_ts = 0
    max_ts = 0
    match_id_min = 0
    match_id_max = 0

    hero_stats: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])  # [games, wins, win_dur_sum]
    hero_dota_id: dict[str, int] = {}
    pair_stats: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    comp_stats: dict[tuple[str, ...], list[int]] = defaultdict(lambda: [0, 0, 0])  # [games, wins, win_dur_sum]

    for mid, m in cached.items():
        won = bool(m.get("radiant_win"))
        dur = int(m.get("duration") or 0)
        ts = int(m.get("start_time") or 0)
        if ts:
            min_ts = ts if not min_ts else min(min_ts, ts)
            max_ts = max(max_ts, ts)
        match_id_min = mid if not match_id_min else min(match_id_min, mid)
        match_id_max = max(match_id_max, mid)
        if won:
            total_wins += 1
            win_dur_sum += dur

        hids: list[str] = []
        for p in m.get("players", []):
            num_id = int(p.get("hero_id") or 0)
            hid = hero_id_map.get(num_id)
            if not hid:
                continue
            hero_dota_id[hid] = num_id
            hids.append(hid)
            hs = hero_stats[hid]
            hs[0] += 1
            if won:
                hs[1] += 1
                hs[2] += dur

        uniq = sorted(set(hids))
        for i in range(len(uniq)):
            for j in range(i + 1, len(uniq)):
                ps = pair_stats[(uniq[i], uniq[j])]
                ps[0] += 1
                if won:
                    ps[1] += 1

        if len(uniq) == 4:
            cs = comp_stats[tuple(uniq)]
            cs[0] += 1
            if won:
                cs[1] += 1
                cs[2] += dur

    baseline_wr = round(total_wins * 100.0 / total_runs, 2) if total_runs else 0.0
    avg_win_dur = round(win_dur_sum / total_wins) if total_wins else 0
    window_hours = round((max_ts - min_ts) / 3600.0, 1) if (min_ts and max_ts > min_ts) else 0.0

    hero_wr_map = {
        hid: round(w * 100.0 / g, 2) if g else 0.0
        for hid, (g, w, _) in hero_stats.items()
    }

    heroes_out: dict[str, Any] = {}
    for hid, (g, w, wdur) in sorted(hero_stats.items(), key=lambda kv: kv[1][0], reverse=True):
        wr = hero_wr_map[hid]
        synergies = []
        for (a, b), (pg, pw) in pair_stats.items():
            if pg < 30:
                continue
            if a == hid:
                partner = b
            elif b == hid:
                partner = a
            else:
                continue
            pwr = round(pw * 100.0 / pg, 2)
            expected = wr + hero_wr_map.get(partner, baseline_wr) - baseline_wr
            synergies.append({
                "partner": partner,
                "games": pg,
                "wins": pw,
                "winrate": pwr,
                "synergy_delta": round(pwr - expected, 2),
            })
        synergies.sort(key=lambda s: (s["winrate"], s["games"]), reverse=True)
        heroes_out[hid] = {
            "hero_id": hid,
            "dota_hero_id": hero_dota_id.get(hid, 0),
            "games": g,
            "wins": w,
            "winrate": wr,
            "delta": round(wr - baseline_wr, 2),
            "pickrate": round(g * 100.0 / total_runs, 2) if total_runs else 0.0,
            "avg_win_duration": round(wdur / w) if w else 0,
            "high_rank_games": 0,
            "high_rank_winrate": None,
            "high_rank_delta": None,
            "synergies": synergies[:8],
            "teammate_stats": synergies,
        }

    def fmt_comp(heroes_tuple: tuple[str, ...], stats: list[int]) -> dict[str, Any]:
        cg, cw, cwdur = stats
        cwr = round(cw * 100.0 / cg, 2) if cg else 0.0
        return {
            "heroes": list(heroes_tuple),
            "games": cg,
            "wins": cw,
            "winrate": cwr,
            "delta": round(cwr - baseline_wr, 2),
            "avg_win_duration": round(cwdur / cw) if cw else 0,
        }

    min_comp_games = 40 if total_runs >= 10000 else 10
    top_comps = [
        fmt_comp(k, v)
        for k, v in sorted(
            ((k, v) for k, v in comp_stats.items() if v[0] >= min_comp_games),
            key=lambda kv: (kv[1][1] / kv[1][0], kv[1][0]),
            reverse=True,
        )[:25]
    ]
    popular_comps = [
        fmt_comp(k, v)
        for k, v in sorted(comp_stats.items(), key=lambda kv: kv[1][0], reverse=True)[:25]
    ]

    payload = {
        "source": source,
        "source_url": STEAM_SOURCE_URL,
        "fetched_at": fetched_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "game_mode": 19,
        "lobby_type": 12,
        "min_duration_sec": 180,
        "match_id_min": match_id_min,
        "match_id_max": match_id_max,
        "window_hours": window_hours,
        "min_timestamp": min_ts,
        "max_timestamp": max_ts,
        "total_runs": total_runs,
        "total_wins": total_wins,
        "baseline_winrate": baseline_wr,
        "avg_win_duration": avg_win_dur,
        "high_rank_runs": 0,
        "high_rank_baseline_winrate": 0.0,
        "heroes": heroes_out,
        "top_comps": top_comps,
        "popular_comps": popular_comps,
    }
    output = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=HERO_OUT_PATH.parent, delete=False)
    temporary_path = Path(output.name)
    try:
        with output:
            json.dump(payload, output, ensure_ascii=False, indent=2)
        temporary_path.replace(HERO_OUT_PATH)
    finally:
        temporary_path.unlink(missing_ok=True)
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch Midway of Madness item and relic winrates via Steam or OpenDota.")
    parser.add_argument("--target", type=int, help="Target total cached matches (OpenDota defaults to 260; Steam defaults to catching up)")
    parser.add_argument("--delay", type=float, default=1.08, help="Delay between requests in seconds (OpenDota free limit: 60/min)")
    parser.add_argument("--compile-only", action="store_true", help="Recompile item_winrates.json from existing cache without fetching")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--steam", action="store_true", help="Collect inventory in batches from Steam and resume using the SQLite cache")
    mode.add_argument("--steam-slice", action="store_true", help="Resume collecting Steam matches into the rolling cache")
    mode.add_argument("--steam-backfill", action="store_true", help="Restart the rolling scan at the beginning of the configured window")
    mode.add_argument("--probe-steam", action="store_true", help="Compare Steam batch responses with the OpenDota cache without writing data")
    parser.add_argument("--steam-since", help="Collect runs completed since this ISO timestamp with offset (default: --window-hours before now)")
    parser.add_argument("--steam-cache", type=Path, default=STEAM_CACHE_PATH, help="Steam SQLite cache file")
    parser.add_argument("--steam-gz-cache", type=Path, default=STEAM_GZ_CACHE_PATH, help="Portable gzipped JSONL rolling cache for --steam-slice / --steam-backfill")
    parser.add_argument("--slice-pages", type=int, default=45, help="Max 100-match Steam pages per --steam-slice run (default: 45)")
    parser.add_argument("--max-minutes", type=float, default=24, help="Time budget for one resumable Steam collection")
    parser.add_argument("--interval", type=float, default=STEAM_PAGE_INTERVAL, help="Seconds between Steam page requests (default: 3.0)")
    parser.add_argument("--window-hours", type=float, default=STEAM_WINDOW_HOURS, help="Rolling window in hours for Steam cache & compilation (default: 48; 0 disables pruning)")
    args = parser.parse_args()

    if args.target is not None and args.target < 1:
        parser.error("--target must be positive")
    if not 0.5 <= args.max_minutes <= 80 or args.slice_pages < 1 or not 1 <= args.interval <= 60 or args.window_hours < 0:
        parser.error("Use a positive Steam page limit, an interval of 1–60 seconds and a time budget of 0.5–80 minutes.")
    if args.steam_since and (not args.steam or args.compile_only):
        parser.error("--steam-since requires Steam collection")
    since = None
    if args.steam_since:
        try:
            start = datetime.fromisoformat(args.steam_since)
            if start.utcoffset() is None or start.timestamp() >= time.time():
                raise ValueError()
            since = int(start.timestamp())
        except ValueError:
            parser.error("--steam-since must be a past ISO timestamp with a time zone")

    api_key = ""
    if args.probe_steam or ((args.steam or args.steam_slice or args.steam_backfill) and not args.compile_only):
        api_key = os.environ.get("STEAM_API_KEY", "").strip()
        if not api_key and sys.stdin.isatty():
            api_key = getpass.getpass("Steam Web API key: ").strip()
        if not api_key:
            parser.error("Steam requests require STEAM_API_KEY or an interactive terminal")
    if args.probe_steam:
        try:
            confirmed = probe_steam_inventory(api_key)
        except RuntimeError as error:
            raise SystemExit(str(error)) from None
        if not confirmed:
            raise SystemExit(1)
        return

    hero_id_map = load_hero_id_map()
    item_id_map = load_item_id_map()
    valid_item_ids = {it["id"] for it in json.loads((WEB_DATA / "items.json").read_text(encoding="utf-8"))}

    if args.steam_slice or args.steam_backfill:
        run_steam_rolling_job(
            api_key,
            args.steam_gz_cache,
            hero_id_map,
            item_id_map,
            valid_item_ids,
            mode="backfill" if args.steam_backfill else "slice",
            window_hours=args.window_hours,
            slice_pages=args.slice_pages,
            interval=args.interval,
            max_minutes=args.max_minutes,
        )
        return

    if args.steam:
        if args.compile_only and not args.steam_cache.is_file():
            raise SystemExit("There is no Steam cache to compile yet.")
        args.steam_cache.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(args.steam_cache, timeout=30)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS progress (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    since INTEGER NOT NULL,
                    next_sequence INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS matches (
                    match_id INTEGER PRIMARY KEY,
                    payload TEXT NOT NULL
                );
            """)
            if not args.compile_only:
                try:
                    total = collect_steam_matches(
                        db,
                        api_key,
                        since,
                        args.target,
                        hero_id_map,
                        interval=args.interval,
                        window_hours=args.window_hours,
                    )
                except (RuntimeError, KeyboardInterrupt) as error:
                    raise SystemExit(f"{str(error) or 'Interrupted.'} Resume with the same Steam cache.") from None
                if args.window_hours > 0:
                    pruned = prune_steam_cache(db, int(time.time() - args.window_hours * 3600))
                    if pruned:
                        print(f"[Steam] Pruned {pruned:,} runs older than {args.window_hours:g}h from cache.", flush=True)
                        total = db.execute("SELECT count(*) FROM matches").fetchone()[0]
                if args.target is not None and total < args.target:
                    raise SystemExit(f"Saved {total:,}/{args.target:,} runs. Resume later with the same command.")
            cached = {mid: json.loads(payload) for mid, payload in db.execute("SELECT match_id, payload FROM matches")}
        if args.window_hours > 0 and cached:
            latest_end = max(int(m.get("start_time") or 0) + int(m.get("duration") or 0) for m in cached.values())
            cutoff = latest_end - int(args.window_hours * 3600)
            cached = {
                mid: m
                for mid, m in cached.items()
                if int(m.get("start_time") or 0) + int(m.get("duration") or 0) >= cutoff
            }
        if not cached:
            raise SystemExit("No complete Steam matches in the cache yet.")
        payload = compile_and_save(cached, hero_id_map, item_id_map, valid_item_ids, source=STEAM_SOURCE)
        hero_payload = compile_and_save_heroes(cached, hero_id_map, source=STEAM_SOURCE)
        print(
            f"[OK] Saved {OUT_PATH.name} ({payload['sample_matches']:,} matches, {payload['sample_builds']:,} builds) "
            f"and {HERO_OUT_PATH.name} ({hero_payload['total_runs']:,} runs, {len(hero_payload['heroes'])} heroes)."
        )
        return

    if args.target is None:
        args.target = 260
    cache_path = LEGACY_CACHE_PATH if args.compile_only and not CACHE_PATH.exists() else CACHE_PATH
    cached = load_cache(cache_path)
    print(f"[Items] Loaded {len(cached)} cached matches from {cache_path.name}.")

    if not args.compile_only and len(cached) < args.target:
        need = args.target - len(cached)
        print(f"[Items] Querying OpenDota for {need} fresh valid Midway of Madness match IDs...")
        # Reuse the hero snapshot's match ID bounds when they are available.
        wr_path = WEB_DATA / "winrates.json"
        wr_meta = json.loads(wr_path.read_text(encoding="utf-8")) if wr_path.exists() else {}
        max_id = int(wr_meta.get("match_id_max") or 0)
        if not max_id:
            mx_rows = run_sql("SELECT max(match_id) AS mx FROM public_matches")
            max_id = int(mx_rows[0]["mx"])
        min_id = int(wr_meta.get("match_id_min") or max_id - 2_000_000)
        candidate_limit = max(2 * need, 100)
        print(
            f"[Items] Up to {candidate_limit} random candidates over match IDs {min_id} to {max_id}. "
            f"Stopping at {args.target} complete matches.",
            flush=True,
        )

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with CACHE_PATH.open("a", encoding="utf-8") as cf:
            to_fetch = random_candidate_ids(min_id, max_id, candidate_limit, set(cached))
            for idx, mid in enumerate(to_fetch, 1):
                t0 = time.time()
                result = fetch_match_detail(mid) or {}
                players = result.get("players") or []
                won = result.get("radiant_win")
                if (
                    isinstance(won, bool) and len(players) == 4
                    and all(int(p.get("hero_id") or 0) in hero_id_map for p in players)
                ):
                    rec = {
                        "match_id": mid,
                        "radiant_win": won,
                        "duration": int(result.get("duration") or 0),
                        "start_time": int(result.get("start_time") or 0),
                        "players": [compact_player(player) for player in players],
                    }
                    cached[mid] = rec
                    cf.write(json.dumps(rec, separators=(",", ":")) + "\n")
                    cf.flush()
                if len(cached) >= args.target:
                    break
                if idx % 40 == 0:
                    print(f"  [{idx} requests] {len(cached)}/{args.target} complete matches", flush=True)
                elapsed = time.time() - t0
                if elapsed < args.delay:
                    time.sleep(args.delay - elapsed)

    if not cached:
        raise RuntimeError("No complete matches to compile")
    payload = compile_and_save(cached, hero_id_map, item_id_map, valid_item_ids)
    print(
        f"[OK] Saved {OUT_PATH.name}: {payload['sample_matches']} matches, "
        f"{payload['sample_builds']} builds, {len(payload['items'])} items, "
        f"{len(payload['heroes'])} heroes."
    )


if __name__ == "__main__":
    main()

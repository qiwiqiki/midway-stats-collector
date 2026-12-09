# MidwayWiki — Steam Web API 48h Stats Collector

Public automated collector for [MidwayWiki](https://midwaywiki.com/) (Dota 2 *Midway of Madness* / *Dark Carnival*).

- Runs every 30 minutes via GitHub Actions (`collect-steam-winrates.yml`) using Steam Web API (`GetMatchHistoryBySequenceNum`).
- Maintains a rolling 48-hour match cache on the orphan `data` branch (`winrates.json`, `item_winrates.json`, `steam_rolling_cache.jsonl.gz`).
- Syncs fresh compiled snapshots to the main site repository every ~2 hours.

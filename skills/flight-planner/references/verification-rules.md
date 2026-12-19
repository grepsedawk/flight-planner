# Verification Rules and Fare Traps

Automated aggregator scrapes discover candidate corridors fast, not final checkout prices. Apply these checks before finalizing any itinerary.

## Non-Aggregator Carriers

Check carrier websites directly whenever competing airlines are missing from Google Flights or omit exact fares:
- US domestic: Southwest (sometimes listed without live basic vs Wanna Get Away tier detail), Allegiant, Frontier bundle pricing.
- Europe and Mediterranean: Ryanair, Wizz Air, easyJet, Vueling, and regional flag carriers during holiday windows.
- Long-haul flag carriers with direct-only promos or loyalty/youth fares (check airline site even when Google Flights shows partner codeshares).

Ingest direct-site findings using `flight_store.py ingest --flights-json ...` or `--rt-json ...` with `"source": "<carrier>_direct"`.

## Baggage Traps

- **Basic economy exclusions:** Many US and transatlantic basic fares exclude full-sized overhead carry-on bags or checked bags, or allow carry-on only on long-haul routes while stripping it on short-haul feeder segments.
- **Per-direction fees:** Low-cost carriers and transatlantic basic tiers often charge checked and carry-on bag fees per direction or per bound. Seed `baggage_rules` with per-direction estimates so round-trips apply `2x` and multi-hop flights evaluate per carrier.
- **Codeshare rules:** Operating carrier baggage policies can override marketing carrier expectations on mixed-airline tickets. Verify the operating carrier fee page.
- **Gate vs online pricing:** Record online advance bag fees (not airport gate penalties), and inspect the final checkout summary right after selecting the fare tier and bag add-ons.

## Connection Buffers and Self-Transfers

- **Protected single-ticket international-to-domestic connections:** Recommend at least 2.5 to 3.0 hours when clearing immigration and rechecking bags is required.
- **Self-transfers (separate tickets):** Require at least 3.0 to 4.0 hours same-airport if checking a bag (reclaim + re-check before bag-drop cutoff), and account for delay risk with an explicit penalty in scoring.
- **Metro airport transfers (same city, different airports):** Require at least 5.0 hours between arrival at one airport and departure from another (for example `LHR` <-> `LGW`, `JFK` <-> `EWR`, `CDG` <-> `ORY`), plus ground transfer ticket cost.

## Ground Transit Verification

- Check the official transit operator site (Amtrak, commuter rail, intercity bus like FlixBus) for exact departures on the target travel date and day of week.
- Airport-to-city immigration egress takes longer on international arrivals than domestic arrivals. Set `intl_buffer_min` (default 45 min) separately from `buffer_min` (default 15 min) in `ground_legs`.
- Record holiday and weekend frequency reductions directly in `schedule_json` under `"dates": {"YYYY-MM-DD": [...]}`.

## CAPTCHA and Rate-Limit Handling

- Keep `--delay` >= 0.4s for `--mode ssr` and >= 0.6s for `--mode dom`.
- `scrape_gflights.py` stops automatically on `/sorry/`, HTTP 403/429 bot checks, or 3 consecutive empty/homepage throttling responses, flushing partial results to disk.
- Never attempt automated CAPTCHA solving. Ask the user to solve the challenge in Chrome before resuming remaining queries.

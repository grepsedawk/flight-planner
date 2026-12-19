# Multi-Leg Solver Patterns

Use `flight_store.py route` directly when a trip goes from `origin` to one destination node (`target`) through 1 to 3 flights plus optional airport rail/bus legs. Write a short trip-specific Python solver script over the SQLite database when multiple stops, round-trips, or multiple travelers interact.

## Built-In Modes vs Custom Solvers

- **`flight_store.py paths`**: Fast 1-hop or 2-hop air-only scan supporting `mixed_cabin` and same-city metro transfers.
- **`flight_store.py route`**: Time-expanded Dijkstra over `flights`, `METRO_PEERS`, `ground_legs`, and `baggage_rules`. Respects `earliest_departure`, `latest_departure`, `latest_arrival`, connection bounds, and per-hour time valuation (`--usd-per-hour`).
- **`flight_store.py round-trips`**: Ranks stored `round_trips` rows with 2-way `baggage_rules` fees included.
- **Custom script (`<trip>_solver.py`)**: Best when joining:
  - A transatlantic round-trip or open-jaw anchor (`round_trips`) with an internal multi-city loop (`flights`).
  - Multiple travelers sharing overlapping dates (`A` stays 30 days, `B` joins for the first or last 10 days).
  - Soft constraints such as preferred holiday arrivals, avoidable solo overnight layovers, or bonus weights for desirable daytime stopover cities.

## Reading Ground and Baggage Tables Uniformly

Load `baggage_rules` keyed by lowercase `carrier` and reuse the helper functions in `flight_store.py`:

```python
import sqlite3
from flight_store import METRO_PEERS, _estimate_bag_fee, _next_ground_options, find_dijkstra_paths

conn = sqlite3.connect("data/trip.db")
conn.row_factory = sqlite3.Row
```

## Joint Optimization Checklist

1. **Anchor long-haul options first:** Query `round_trips` (including open-jaw outbound/return pairs) and compare against two one-way tickets from `flights`. Add `ground_legs` cost for gateway airports outside the traveler's home city.
2. **Solve domestic or regional loops over feasible dates:** Enumerate valid date combinations matching min/max stay constraints per stop, pulling cheapest valid edge per `(origin_pool, dest_pool, date)` respecting bag tiers.
3. **Score tradeoffs explicitly in one comparable unit (effective USD):**
   - `all_in_usd = base_air + checked_or_carryon_bags + ground_transit`
   - `+ time_weight_usd_per_hr * total_transit_hours`
   - `+ overnight_penalty` for undesirable solo overnight layovers
   - `+ self_transfer_penalty` and `+ metro_transfer_penalty`
   - `- bonus` for desired daytime layover cities >= 9 hours
4. **Emit Pareto alternatives:** Present the cheapest option alongside balanced upgrades (nonstop, closer arrival airport, fewer connections) showing exact dollar deltas rather than picking only one route.

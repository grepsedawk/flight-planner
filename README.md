# Flight Planner

Find the cheapest way to get somewhere, including the parts airline sites hide: bag fees, the train from the airport, and the connection you might miss.

You describe a trip. An AI agent searches Google Flights for you, stores every fare it finds, and works out the best door-to-door route. It then checks the finalists on the airline's own site before it gives you a price.

It uses very little AI. The agent only plans and checks. The searching, storing, and route math are plain scripts, so the agent does not have to read every fare itself.

## What it looks like

A 2-night trip out of Bangkok (`BKK` and `DMK`), capped at 48 hours, to 7 nearby countries a US passport can enter without a prior visa or with a visa on arrival, between Dec 21 and Dec 27, 2026. It was checked live on Dec 20, 2026 across 900 one-ways and 58 round trips.

Lowest all-in price: a nonstop to Phu Quoc, Vietnam, at **$135**, with a free carry-on and no entry fee. Kuala Lumpur came next at $147, and Phnom Penh at $198 including a $30 visa.

![Bangkok 2-night getaway flight itinerary infographic](docs/example-infographic.png)

The picture is drawn from [`docs/example-spec.json`](docs/example-spec.json).

## What it does

- **Searches Google Flights** through a Chrome window you already have open. There is no Google Flights API, so it reads the pages.
- **Stores everything** in a small database file (SQLite), one per trip, so searches don't mix.
- **Adds the costs that aren't in the ticket:** bag fees per airline, and rail or bus legs to and from airports.
- **Finds the best route** from your front door to your destination, including connections, with a minimum time between legs.
- **Draws an infographic** of the result as a PNG.

## What you need

- Python 3.10 or newer. The scripts use only the standard library.
- Google Chrome or Chromium, to search and to render the picture.
- Optional: Pillow (`pip install pillow`) trims blank space around the PNG.
- An AI coding agent, if you want the guided version. Claude Code and Antigravity (`agy`) work, as does any tool that reads Agent Skills.

## Install

### Claude Code (recommended)

Claude Code installs it straight from GitHub. Inside Claude Code, run:

```
/plugin marketplace add grepsedawk/flight-planner
/plugin install flight-planner@flight-planner
```

### Other agents (Antigravity, and anything that reads Agent Skills)

Clone the repo and link the skill folder into your agent's skills directory:

```sh
git clone https://github.com/grepsedawk/flight-planner.git
mkdir -p ~/.agents/skills
ln -s "$PWD/flight-planner/skills/flight-planner" ~/.agents/skills/flight-planner
```

You can also copy `skills/flight-planner/` into one project's `.agents/skills/` folder.

Then ask your agent something like: "Plan a trip from JFK to Barcelona, July 2 to July 12, carry-on only, under $1,200." The skill walks the agent through the steps below.

### Scripts only

Nothing to install. Run the scripts in `skills/flight-planner/scripts/` with `python3`.

## Try it without Chrome

This part runs anywhere and does not touch Google. It makes a trip database and builds the search links.

```sh
cd flight-planner
S=skills/flight-planner/scripts

# 1. Make an empty database for this trip
python3 $S/flight_store.py --db trip.db init

# 2. Describe two searches: a one-way, and a round trip
cat > queries.json <<'EOF'
[
  ["JFK", "BCN", "2027-07-02", "economy"],
  {"orig": "JFK", "dest": "BCN", "date": "2027-07-02", "ret_date": "2027-07-12"}
]
EOF

# 3. Turn them into Google Flights links you can open yourself
python3 $S/scrape_gflights.py queries.json urls.json --url-only

# 4. Check what the database holds
python3 $S/flight_store.py --db trip.db audit
```

Each search is either a list `[from, to, date, cabin]`, or an object with `ret_date` for a round trip. Airports are three-letter codes.

## Search for real

1. Start Chrome with remote debugging on, and open a Google Flights tab:

   ```sh
   google-chrome --remote-debugging-port=9222
   ```

   On a Mac, use `/Applications/Google\ Chrome.app/Contents/MacOS/Google\ Chrome` in place of `google-chrome`.

2. Run the searches and save the results into the database:

   ```sh
   python3 $S/scrape_gflights.py queries.json out.json \
     --mode ssr --ingest --db trip.db --graph flight_graph.json
   ```

   `--mode ssr` is fast. If a result is missing the Cheapest tab, or it reports `no_ds1`, run again with `--mode dom`, which is slower and reads both the Best and Cheapest tabs.

3. Be gentle. Google can show a CAPTCHA if you search too fast. Use `--delay` to slow down, and solve any CAPTCHA by hand in the window.

This reads public web pages and may break whenever Google changes them. It may also go against Google's terms of service. Use it for your own trips, and at your own risk.

## Add ground travel and bag fees

Airline sites rarely show the full cost, so you add it yourself in two small JSON files.

`bags.json` holds one row per airline:

```json
[
  {
    "carrier": "CarrierOne",
    "carryon_included": 1,
    "carryon_est_usd": 0.0,
    "checked_included": 0,
    "checked_est_usd": 70.0
  }
]
```

`ground.json` holds one row per train, metro, or bus leg:

```json
[
  {
    "operator": "Rodalies R2",
    "origin": "BCN",
    "destination": "BCN_CITY",
    "duration_min": 25,
    "price_usd": 6.0,
    "buffer_min": 15,
    "intl_buffer_min": 45,
    "schedule_json": {"times": ["17:15", "17:45", "18:15"]}
  }
]
```

Load them:

```sh
python3 $S/flight_store.py --db trip.db seed-bags bags.json
python3 $S/flight_store.py --db trip.db seed-ground ground.json
python3 $S/flight_store.py --db trip.db audit --strict
```

`audit --strict` checks for broken rows before you rely on any answer.

## Find the best route

```sh
python3 $S/flight_store.py --db trip.db route \
  --origin JFK --targets BCN_CITY --bags carryon \
  --min-connect-hours 3.0 --max-price 1400
```

This returns the cheapest door-to-door options, with flights, ground legs, bag fees, and connection times counted. `--bags` takes `none`, `carryon`, or `checked`.

To rank stored round trips, use `round-trips`. To see simple one- or two-hop flight paths, use `paths`. Run any command with `--help` to see its options.

## Draw the infographic

Write a short JSON file that describes the trip (the format is in [`infographic-spec.md`](skills/flight-planner/references/infographic-spec.md), and a full example is [`docs/example-spec.json`](docs/example-spec.json)), then:

```sh
python3 $S/render_infographic.py --spec trip_spec.json --out trip.png
```

Pass `--html-only --html-out trip.html` to write the HTML file without starting Chrome.

## Check before you buy

The stored fares come from Google, and prices change. For your best 2 to 4 options, open the airline's own page and go as far as the fare and bag choices, stopping before you enter passenger details. Record the real total, and quote it with the date you checked. The skill tells the agent to do this and to stamp every price with the date it was checked.

Nothing here books or pays for anything.

## More detail

- [`SKILL.md`](skills/flight-planner/SKILL.md): the full step-by-step workflow the agent follows.
- [`verification-rules.md`](skills/flight-planner/references/verification-rules.md): carrier exceptions, minimum connection times, and bag traps.
- [`multi-leg-solver.md`](skills/flight-planner/references/multi-leg-solver.md): open-jaw trips, multi-city loops, and meeting up with friends.
- [`infographic-spec.md`](skills/flight-planner/references/infographic-spec.md): the picture format.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

## License

MIT. See [`LICENSE`](LICENSE).

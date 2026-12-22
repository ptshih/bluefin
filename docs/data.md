---
name: data
description: What each data layer holds, how records are matched to a home, what is withheld, and how to rebuild the layers.
type: procedure
covers:
  - scripts/schema.sql
  - scripts/bluefin_db.py
  - src/db.mjs
  - scripts/public_fetch.py
  - scripts/layer_public.py
  - scripts/permit_words.txt
  - scripts/rentcast_fetch.py
  - scripts/layer_rentcast.py
  - scripts/zillow_fetch.py
  - scripts/layer_zillow.py
---

# Data layers

The server reads one SQLite database, `data/bluefin.db` (git-ignored), into memory at startup. The database holds three layers (`public`, `rentcast`, `zillow`), each built by a script from raw replies kept outside the project in `~/.local/share/bluefin/raw/` and written atomically through `scripts/bluefin_db.py`. Rebuilding a layer makes no outside request. Only the fetch scripts do.

| Layer | Name in `layers` | Homes | Built from |
| --- | --- | --- | --- |
| Public | `public` | 28,347 (every residential address) | City of Palo Alto address points, parcels and permits; California HCD Table A2 |
| RentCast | `rentcast` | 19,620 with at least one fact | RentCast property records and listings |
| Zillow | `zillow` | 890 | Zillow home pages, fetched through treg |

## The layering rule

The public layer decides which homes exist and wins every disagreement. A paid layer can only fill a field the layers before it left empty. It never adds a home, removes one or overwrites a value. RentCast is applied before Zillow.

When two sources disagree, the home keeps the earlier value and records the conflict: lot size by 10% or more, living area by 5% or more, year built by more than one year, other numbers by 1% or more.

## What each layer holds

**Public.** Address, unit, ZIP, neighborhood, location, parcel number, lot size, zoning, land use, year built and effective year where the city has them, historic status, flag lot, near a creek, the city's flood zone, and how many homes share the parcel. Permits: 42,974 records from 2011 to 2026 (January to June 2011 and July to December 2012 are missing from the city's files), plus ADU records from the state table for 2018 to 2025.

Permit tags and the homes carrying each: remodel 4,500, reroof 3,859, kitchen remodel 2,439, solar 1,896, addition 1,569, ADU 1,429, pool permit 338. Parcel tags: near a creek 2,270, historic 1,210, flag lot 593, Eichler district 272.

**RentCast.** Beds for 18,255 homes, baths for 18,264, living area for 18,328, year built for 18,803, a last sale for 12,699, tax assessments for 18,624, property type for 19,107. Listings: 71 homes had an active listing on the build date, 28 for sale and 43 for rent.

**Zillow.** Fetched for 2,037 homes in two passes: a 500-home pilot across all home types, then 1,537 houses that had no living area after RentCast. Zillow had a page for 890 of them. It holds an estimate for 417, beds for 494, living area for 468 and a listing description for 146.

## How a record is matched to a home

- **Permits:** the permit's address must match a home exactly (house number, direction, street name, street type and unit), or its house number and parcel number must both match and the ZIP must agree. Nothing looser. Nearly all match by address; about 250 match by parcel number.
- **A unit-less address that stands for a building** gets no permits and no unit facts. That is a home with no unit whose parcel holds five or more homes, or three or four when the parcel isn't single-family, or one with no parcel record that the city marks multi-family. There are 2,504. Homes RentCast calls multi-family or apartment are treated the same way.
- **RentCast records:** exact address and ZIP, or parcel number and house number. 3,723 RentCast records in the same ZIP codes belong to East Palo Alto and are left out.
- **Zillow pages:** a web search finds the page, and the reply must give back the same house number, street, unit, city and ZIP, or it is discarded.

## Rules that keep the data honest

- **Unknown is not a match and not a miss.** A home with no value for a filtered field is listed after the matches. Permit tags are the exception: a missing tag is simply no match, because the files don't cover older work.
- **Partial sales.** A sale under 20% of the assessed value within two years of it, or under $100,000 since 2000 where no assessment is near, is kept as a transfer and never used as the last sale. 100 are flagged.
- **Boilerplate descriptions** on Zillow pages that are not real listings are dropped.

## What is withheld

- No owner, resident, agent, broker or contractor fields reach the app. They stay in the raw replies outside the project.
- Permit text ships only words from `scripts/permit_words.txt`, a reviewed list of 1,657 words that appear in at least ten permits. Any other word becomes "…". Numbers and sizes are kept. Phone numbers, emails and links are removed first. 8,964 of the 42,800 permit texts have at least one word replaced and 174 are withheld entirely. Tags are computed before this step, so it doesn't change them.

## Building from a fresh clone

The repository does not commit `data/bluefin.db`. Without it, `npm test` skips the real-data tests and passes, and `npm start` exits with the build command.

To build a free, public-only database from scratch:

```sh
python3 scripts/public_fetch.py
python3 scripts/layer_public.py
```

The server starts on a public-only database and `npm test` still passes (real-data tests require all three layers; set `BLUEFIN_REQUIRE_DATA=1` to fail on any skipped test). Adding `rentcast` and `zillow` requires raw replies in `~/.local/share/bluefin/raw/` or new fetches with API keys (see below).

## Rebuilding and checking

Build in this order. Each script reads the raw folder, imports its layer into `data/bluefin.db` atomically through `scripts/bluefin_db.py`, and writes a git-ignored gap report under `data/`.

```sh
python3 scripts/layer_public.py
python3 scripts/layer_rentcast.py
python3 scripts/layer_zillow.py
```

Verify the database before starting or deploying:

```sh
python3 scripts/bluefin_db.py check
```

`check` verifies `PRAGMA integrity_check`, `user_version = 1`, that no SQLite side files (`-journal`, `-wal`, `-shm`) are left behind, and that every layer's actual row count matches `layers.rows` (exiting 1 on any mismatch). `scripts/bluefin_db.py` also supports `import <name> <json>` and `export <name> <json>` (with `--db` defaulting to `data/bluefin.db`). Restart the server to load the updated database.

Run one layer script at a time: each rewrites the whole file, so two at once would lose one update. A script that is killed part-way leaves the database untouched, and may leave a `data/.bluefin.db.*` file and a `bluefin-*` folder in the system temp folder. Both are safe to delete.

## Inspecting the database

The server reads only the `layers`, `homes`, and `facts` tables (`scripts/schema.sql`). Three read-only SQL views are defined for ad-hoc inspection with `sqlite3`:

- `home_fields`: `id`, `address`, `unit`, `zip`, `neighborhood`, `lot_sqft`, `year_built` from `homes`.
- `permits`: one row per permit (`home_id`, `date`, `year`, `source`, `tags`, `text`, `value`).
- `fact_values`: one row per paid fact (`layer`, `home_id`, `field`, `value`).

```sh
sqlite3 -readonly data/bluefin.db "SELECT name, rows FROM layers;"
sqlite3 -readonly data/bluefin.db "SELECT year, count(*) FROM permits GROUP BY year ORDER BY year;"
sqlite3 -readonly data/bluefin.db "SELECT neighborhood, count(*) FROM home_fields GROUP BY neighborhood ORDER BY 2 DESC LIMIT 10;"
```

## Fetching again

Fetching costs money except for the public layer, and every reply is saved before it is checked, so nothing is bought twice.

- `python3 scripts/public_fetch.py` downloads the city and state files. Free.
- `python3 scripts/rentcast_fetch.py plan` prints the requests a full fetch needs without making any. `fetch --max-requests N` runs it. It needs a RentCast key in a private file. The full city took 93 requests.
- `python3 scripts/zillow_fetch.py plan --ids-file FILE` prints the expected and worst-case cost for a list of home ids. `run --ids-file FILE --max-usd X` runs it through the `treg` command line and stops at the cap. The 1,537-house pass cost $2.56.

Nothing is collected from Redfin, whose terms forbid automated queries.

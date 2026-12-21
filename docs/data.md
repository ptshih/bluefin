---
name: data
description: What each data layer holds, how records are matched to a home, what is withheld, and how to rebuild the layers.
type: procedure
covers:
  - scripts/public_fetch.py
  - scripts/layer_public.py
  - scripts/permit_words.txt
  - scripts/rentcast_fetch.py
  - scripts/layer_rentcast.py
  - scripts/zillow_fetch.py
  - scripts/layer_zillow.py
---

# Data layers

The server reads three files from `data/layers/` at startup. Each is built by a script from raw replies kept outside the project, in `~/.local/share/bluefin/raw/`. Rebuilding a layer makes no outside request. Only the fetch scripts do.

| Layer | File | Homes | Built from |
| --- | --- | --- | --- |
| Public | `public.json` | 28,347 (every residential address) | City of Palo Alto address points, parcels and permits; California HCD Table A2 |
| RentCast | `rentcast.json` | 19,620 with at least one fact | RentCast property records and listings |
| Zillow | `zillow.json` | 890 | Zillow home pages, fetched through treg |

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

## Rebuilding

Build in this order. Each command reads the raw folder and writes its layer and a gap report.

```sh
python3 scripts/layer_public.py
python3 scripts/layer_rentcast.py
python3 scripts/layer_zillow.py
```

Restart the server to load the new files.

## Fetching again

Fetching costs money except for the public layer, and every reply is saved before it is checked, so nothing is bought twice.

- `python3 scripts/public_fetch.py` downloads the city and state files. Free.
- `python3 scripts/rentcast_fetch.py plan` prints the requests a full fetch needs without making any. `fetch --max-requests N` runs it. It needs a RentCast key in a private file. The full city took 93 requests.
- `python3 scripts/zillow_fetch.py plan --ids-file FILE` prints the expected and worst-case cost for a list of home ids. `run --ids-file FILE --max-usd X` runs it through the `treg` command line and stops at the cap. The 1,537-house pass cost $2.56.

Nothing is collected from Redfin, whose terms forbid automated queries.

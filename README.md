# Bluefin

Bluefin is a ChatGPT plugin that finds a home in Palo Alto from a description. Say what you want, or what you remember about a house you saw, and it narrows every residential address in the city down in conversation. When a few are left it lists them, and it opens any one of them as a full listing, all inside the chat.

I kept it to one city on purpose. The brief asks for homes that fit any criteria a person needs, and that takes depth: every address, its lot and zoning, its building permits, its sales. A thin sample of the whole country can't answer "the 1920s house in Crescent Park that put in a pool a few years ago". All 28,347 addresses in one city can.

## Try it in ChatGPT

**The hosted demo is offline.** I took the server down in December 2026, so any URL I sent you no longer works.

To try Bluefin, [build the data](#run-it-locally) and [host your own copy](#host-it). ChatGPT needs a public HTTPS address, so it can't reach a server running only on your computer. Then:

1. Open [chatgpt.com/plugins](https://chatgpt.com/plugins) on the web.
2. Press **+**, then **Add custom MCP server**.
3. Name it Bluefin, paste your server's `/mcp` URL and choose **No authentication**.
4. Create the plugin and install it.
5. Start a chat and type `@Bluefin`.

Bluefin draws nothing of its own. Everything it finds shows up in ChatGPT's reply.

## Things to ask

Start broad and let it narrow.

> Find 3-bedroom homes in Midtown between 1,500 and 2,000 sq ft that have a solar permit.

> Only the ones built in the 2020s.

> Tell me about the second one.

Look for a house you half remember.

> I'm trying to find a house I saw in Crescent Park. Built in the 1920s, big lot, I think they put in a pool a few years ago.

Shop.

> What's for sale right now under $3.5M?

> Just the single-family houses.

> Show me the Monroe one.

Ask about one address.

> Tell me about 1021 California Av.

Ask about a building. It asks which unit.

> Tell me about 430 Forest Av.

Ask for something outside the city. It declines and doesn't guess.

> Find me a 4-bedroom in Menlo Park.

## How a conversation goes

Home search sites all work the same way: set filters, scan a list of results, click one to see more, go back to the list. Bluefin keeps that shape and moves it into the conversation.

1. **Many matches.** ChatGPT gives the count, how the set splits (by neighborhood, decade built, beds, home type) and one question to narrow. Nothing is drawn.
2. **A handful.** ChatGPT shows them in its reply, on its own map when it can and as bullets when it can't, each with the facts that make it fit, and asks which one you want to open.
3. **One home.** A full listing written into the reply: price, beds, baths, size, lot and year built, the listing description, sales and taxes, permits, where sources disagree, what isn't on file, and links to Google Maps and Zillow. Ask one specific question about a home and you get a one-line answer.

The list stays in the chat above, so going back to the results is scrolling up or asking for the next one.

ChatGPT sometimes adds its own map, or photos and links from the web. Bluefin asks it to say when something came from the web.

## What it knows

Bluefin holds every residential address in the City of Palo Alto, built in layers. City records come first. Paid sources only fill gaps: they never add or remove a home, and they never overwrite a city value. Where two sources disagree, the home says so.

- **City of Palo Alto records, all 28,347 addresses:** lot size, zoning, land use, year built where the city has it, historic status, flag lots, creek-side lots, the city's flood zone, and neighborhood.
- **Building permits since 2011:** about 43,000 permit records matched to an exact address, tagged as ADU, solar, kitchen remodel, remodel, addition, pool or reroof, with the year.
- **RentCast, about 19,600 homes:** beds, baths, living area, property type, last sale, tax assessments, and a snapshot of homes for sale and for rent.
- **Zillow, about 900 homes with gaps after RentCast:** estimate, beds, baths, size, and listing descriptions.

The [data guide](docs/data.md) has the exact counts, the matching rules and how to rebuild each layer.

## What it doesn't know

- Only Palo Alto. East Palo Alto and Stanford are separate and not covered.
- A missing fact is unknown, never a guess. A home with no bedroom count on file doesn't pass or fail a bedroom filter. It is listed after the matches, marked as missing that fact.
- About 2,600 houses have no living area in any source. Their listing says "not on file".
- A permit tag means a permit was filed at that address since 2011. No tag doesn't mean no pool or no solar: older work isn't in the files, and permits filed for a whole complex aren't attached to its units.
- An address that stands for a whole building shows building facts only. One unit's bedrooms would mislead.
- Listings are a snapshot from the day the data was built, not a live feed.
- Schools, drive times, FEMA flood maps and crime are not loaded.
- No owner, resident or contractor names. Permit text ships only words from a reviewed list, so a name in a city record becomes "…". One exception: the city's historic register names some landmark houses after the people they were built for.

## How it works

Bluefin is a read-only MCP server with two tools and no interface of its own.

- `search_homes` finds and counts. It returns a small result: the count, the split, a few homes and what to do next.
- `home_details` returns everything held on one home, each fact with its source. An address with several homes returns its units to pick from.

I built a widget first and took it out. ChatGPT on the web opened it in a side panel, the desktop and phone apps didn't draw it at all, and either way it pulled the search out of the conversation. Text is the one thing every ChatGPT app shows the same way. So Bluefin returns clean facts (addresses, coordinates, dated events) and lets ChatGPT present them with whatever its app has: bullets everywhere, its own map and place list where it can.

Each search result carries a line that tells ChatGPT what to do next: narrow, list, or open one home. That line is what keeps a broad search from turning into a wall of homes.

ChatGPT sends the whole search every turn, so a follow-up keeps the earlier requirements. The server holds all three layers in memory and answers in a few hundred milliseconds.

Choices worth explaining:

- **Protocol.** The server speaks the current MCP revision (2026-07-28), which has no sessions and no handshake, and the earlier handshake for clients that still use it.
- **Access.** The address holds a long secret rather than an OAuth sign-in. The server is read-only and has no accounts, so a sign-in would add a step for a reviewer and protect nothing more. A product with user accounts would use OAuth.
- **Storage.** The data is one SQLite file, read into memory at startup. Search runs in memory and takes a few milliseconds, so SQLite isn't here for speed. It gives me one file to ship, a check at startup that refuses a damaged or half-written file, and SQL for looking at the data. It uses the SQLite built into Node, so there is nothing to install.
- **Results.** Both tools declare the shape of what they return, and a test checks every one of the 28,347 homes against it.
- **Logging.** Each tool call writes one line: the tool, how it ended, how many homes matched, which filters were used and how long it took. It never records what was typed, so an address someone looked up isn't in the logs. A call rejected for invalid arguments isn't logged yet.

## Run it locally

Use Node.js 26 or newer.

```sh
npm ci
npm start
```

The MCP endpoint is `http://127.0.0.1:8787/mcp`. There is no web page.

This repository has the code and no home data. To run your own copy, build the city layer first. It is free and needs no key:

```sh
python3 scripts/public_fetch.py
python3 scripts/layer_public.py
```

That writes `data/bluefin.db`, and the server runs on it. It has no bedrooms, living area, sale prices or listings. Those come from the RentCast and Zillow layers, which need paid keys. The [data guide](docs/data.md) covers them.

## Host it

The server runs as one container. Hosted mode turns on when these are all set:

| Variable | Value |
| --- | --- |
| `HOST` | `0.0.0.0` |
| `PUBLIC_HOST` | The public hostname, without `https://` |
| `ACCESS_TOKEN` | A URL-safe secret of 32 characters or more |

The MCP endpoint is then `/t/<ACCESS_TOKEN>/mcp`. Any other path returns an empty 404. There is no other sign-in, so treat the URL as a password.

## Verify

The tests make no outside requests.

```sh
npm test
python3 scripts/test_layer_public.py
python3 scripts/test_rentcast.py
python3 scripts/test_zillow.py
python3 scripts/test_zillow_fetch.py
python3 scripts/test_bluefin_db.py
```

Tests that need the full data are skipped when it isn't there.

## Data and credits

- Addresses, parcels and permits: City of Palo Alto GIS and Open Data. ADU records: California HCD Annual Progress Report, Table A2.
- Interior facts, sales, assessments and listings: [RentCast](https://developers.rentcast.io/reference/property-records).
- Estimates and listing descriptions for homes RentCast lacked: Zillow.

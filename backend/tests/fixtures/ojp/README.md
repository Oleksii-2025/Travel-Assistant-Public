# OJP 2.0 response fixtures

Real OJP 2.0 responses copied **unchanged** from the official SDK of the Swiss open data
platform, for local parser tests. No request to the OJP API was made to obtain them.

| File | Content |
|---|---|
| `lir-response-be.xml` | `OJPLocationInformationDelivery` for the search text "Bern" (9 stop places, 2 topographic places), 2025-04-15 |
| `tr-response-zh-be.xml` | `OJPTripDelivery` with 3 trips: Bern → Zürich HB direct (IC1), Bern → Zürich HB via Aarau with a walking `TransferLeg`, and a Bern bus + tram trip of another day marked `<Infeasible>true</Infeasible>`; `LegTrack` positions were shortened by the SDK authors (see the XML comment) |

## Source

- Repository: <https://github.com/openTdataCH/ojp-js>, directory `tests/ojp-fixtures/`
- Commit: `2bd2c7bd451629bd0cc1053edbe3df504fac6745` (branch `main`)
- Downloaded: 2026-12-08, from `https://raw.githubusercontent.com/openTdataCH/ojp-js/<commit>/tests/ojp-fixtures/<file>`
- License: MIT, "Copyright (c) 2022 openTdataCH" — full text in `LICENSE-ojp-js.txt`
  (copied from the same commit)

SHA-256 of the files as downloaded (they are kept byte-for-byte):

| File | SHA-256 |
|---|---|
| `lir-response-be.xml` | `28D23C8D06435899B2C89F7740F8BD8CBC9EB9A4BCBDFA9E63254ECA6C481E90` |
| `tr-response-zh-be.xml` | `F4ABDD80060F43606D39601A3E4C1B836ADC081C445258690CB0B125B340B1C0` |
| `LICENSE-ojp-js.txt` | `36535E5D4FCF1FE69374A0E8241740624D4910CE4768CD1514953896EB913F63` |

## Personal data check (2026-12-08)

Both files were read in full before copying. They contain only public timetable data:
stop names and identifiers, stop coordinates, lines, train numbers, times, platforms,
service attributes and occupancy levels, plus request message UUIDs
(`siri:RequestMessageRef`). No names of persons, user identifiers, addresses, e-mail
addresses, tokens or keys.

## Rules

- Do not edit these files: tests that need other shapes (empty result, errors, broken or
  dangerous XML) build them in the test code, derived from these responses by removing
  elements or changing values — no element is invented.
- Stop identifiers in them (numeric `StopPlaceRef` such as `8507000`, SLOIDs such as
  `ch:1:sloid:7000:4:8`) are fixture data only; code never hard-codes them.

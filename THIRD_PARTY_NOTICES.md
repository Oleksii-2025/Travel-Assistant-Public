# Third-party notices

Travel Assistant's own code, documentation and illustrations are available under the
[MIT License](LICENSE). It does not automatically extend to third-party material, including icon
shapes. What is known about that material is listed below.

## Icons

All icons are in [`miniapp/src/components/Icons.tsx`](miniapp/src/components/Icons.tsx). The React
code of that file is MIT-licensed; the notes below are about the shapes (the SVG path data).

Except for `TrainIcon`, the project has no record of where the shapes were taken from, so their origin
is not documented. The notes on them rest only on a comparison of the SVG path data with published icon sets, made in December 2026.

### Matching Google Material Icons

- Icon set: [Material Icons](https://github.com/google/material-design-icons) by Google
- License: Apache License 2.0, full text in [LICENSES/Apache-2.0.txt](LICENSES/Apache-2.0.txt)

Every corner and end point of these shapes is also in the linked Google original, so they are treated
as Material Icons and used under the Apache License 2.0. "Changed" shapes differ from the original as
stated. Some of them are also part of [Material Design Icons](https://github.com/Templarian/MaterialDesign)
by Pictogrammers, which includes icons from Google's set and uses the same license.

| Component | Google original | Compared with the original |
|---|---|---|
| `CityIcon` | [`location_city`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/social/location_city/materialicons/24px.svg) | same shape |
| `SwapIcon` | [`swap_vert`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/action/swap_vert/materialicons/24px.svg) | same shape |
| `BackIcon` | [`arrow_back`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/navigation/arrow_back/materialicons/24px.svg) | same shape |
| `CloseIcon` | [`close`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/navigation/close/materialicons/24px.svg) | same shape |
| `ChevronIcon` | [`chevron_left`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/navigation/chevron_left/materialicons/24px.svg), [`chevron_right`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/navigation/chevron_right/materialicons/24px.svg) | same shape |
| `PlusIcon` | [`add`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/content/add/materialicons/24px.svg) | same shape |
| `MinusIcon` | [`remove`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/content/remove/materialicons/24px.svg) | same shape |
| `PlaneIcon` | [`flight`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/maps/flight/materialicons/24px.svg) | changed: curves simplified |
| `PersonIcon` | [`person`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/social/person/materialicons/24px.svg) | changed: curves simplified |
| `SearchIcon` | [`search`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/action/search/materialicons/24px.svg) | changed: curves simplified |
| `SettingsIcon` | [`settings`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/action/settings/materialicons/24px.svg) | changed: curves simplified |
| `CalendarIcon` | [`event` outlined](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/action/event/materialiconsoutlined/24px.svg) | changed: curves simplified, day mark removed |
| `ClockIcon` | [`watch_later` outlined](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/action/watch_later/materialiconsoutlined/24px.svg) | changed: curves simplified |

### Drawn for this project

- `TrainIcon`: drawn from scratch for Travel Assistant and covered by the project's MIT License.

### Source not confirmed

- `BrandMark`: a plain cross made of straight lines. Its source is unknown and none is credited; the
  project claims no rights in the shape.

## Data and test fixtures

- `data/places/` and `backend/app/modules/places/city_names.json`: data from Wikidata,
  [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/). The selection of places
  (`selection.json`) and the manually added names (`manual_names.json`) were compiled for this project.
- `backend/tests/fixtures/ojp/`: responses from
  [openTdataCH/ojp-js](https://github.com/openTdataCH/ojp-js), MIT License, Copyright (c) 2022
  openTdataCH. See [the full text](backend/tests/fixtures/ojp/LICENSE-ojp-js.txt).

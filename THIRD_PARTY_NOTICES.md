# Third-party notices

Travel Assistant's own code, documentation and illustrations are available under the
[MIT License](LICENSE), to the extent that the project holds rights in them. The license does not
extend to third-party material, which is listed below.

## Icons

All icons in [`miniapp/src/components/Icons.tsx`](miniapp/src/components/Icons.tsx) are taken from:

- Icon set: [Material Icons](https://github.com/google/material-design-icons) by Google, commit
  [`10ecc14`](https://github.com/google/material-design-icons/tree/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7)
- License: [Apache License 2.0](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/LICENSE), full text in
  [LICENSES/Apache-2.0.txt](LICENSES/Apache-2.0.txt)
- Changes: the path data is unchanged. The SVG around it was adapted: React components, the color of
  the surrounding text, no transparent background box.

| Component | Source |
|---|---|
| `PlaneIcon` | [`flight`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/maps/flight/materialicons/24px.svg) |
| `CityIcon` | [`location_city`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/social/location_city/materialicons/24px.svg) |
| `SwapIcon` | [`swap_vert`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/action/swap_vert/materialicons/24px.svg) |
| `BackIcon` | [`arrow_back`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/navigation/arrow_back/materialicons/24px.svg) |
| `CloseIcon` | [`close`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/navigation/close/materialicons/24px.svg) |
| `ChevronIcon` | [`chevron_left`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/navigation/chevron_left/materialicons/24px.svg), [`chevron_right`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/navigation/chevron_right/materialicons/24px.svg) |
| `CalendarIcon` | [`event` outlined](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/action/event/materialiconsoutlined/24px.svg) |
| `PlusIcon` | [`add`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/content/add/materialicons/24px.svg) |
| `MinusIcon` | [`remove`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/content/remove/materialicons/24px.svg) |
| `PersonIcon` | [`person`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/social/person/materialicons/24px.svg) |
| `SettingsIcon` | [`settings`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/action/settings/materialicons/24px.svg) |
| `SearchIcon` | [`search`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/action/search/materialicons/24px.svg) |
| `TrainIcon` | [`train`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/maps/train/materialicons/24px.svg) |
| `ClockIcon` | [`watch_later` outlined](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/action/watch_later/materialiconsoutlined/24px.svg) |
| `BrandMark` | [`explore`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/action/explore/materialicons/24px.svg) |

This applies to the current files. Earlier commits, `v1.0.0` included, contain other icons: some were
created with an AI tool, and the origin of the rest is not established. The project claims no rights in
those earlier shapes and does not offer them under the MIT License.

## Data and test fixtures

- `data/places/` and `backend/app/modules/places/city_names.json`: data from Wikidata,
  [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/). The selection of places
  (`selection.json`) and the manually added names (`manual_names.json`) were compiled for this project.
- `backend/tests/fixtures/ojp/`: responses from
  [openTdataCH/ojp-js](https://github.com/openTdataCH/ojp-js), MIT License, Copyright (c) 2022
  openTdataCH. See [the full text](backend/tests/fixtures/ojp/LICENSE-ojp-js.txt).

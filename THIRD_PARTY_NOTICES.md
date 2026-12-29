# Third-party notices

Travel Assistant's own code, documentation and illustrations are available under the
[MIT License](LICENSE), to the extent that the project holds rights in them. The license does not
automatically extend to third-party material or to the icon shapes. What is known about them is listed
below.

## Icons

All icons are in [`miniapp/src/components/Icons.tsx`](miniapp/src/components/Icons.tsx). The notes
below are about their shapes (the SVG path data), not about the React code around them.

### What is known about their origin

- `TrainIcon`, `ClockIcon` and `BrandMark` were created with an AI tool while this project was being
  developed. No source was recorded. An AI tool can reproduce existing shapes, so this does not show
  that they are original.
- The origin of the other 12 icons is not established.

The project does not claim that it holds copyright in any of these shapes, or that the MIT License
covers them.

### Visual similarity to Google Material Icons

13 icons, `ClockIcon` among them, look the same as or similar to icons of a published set:

- Icon set: [Material Icons](https://github.com/google/material-design-icons) by Google
- License of that set: Apache License 2.0, full text in [LICENSES/Apache-2.0.txt](LICENSES/Apache-2.0.txt)

This rests only on a comparison of the SVG path data, made in December 2026. Similarity does not prove
that the icons were taken from Google's set. The license text is included as a precaution, in case some
of them were. It is the license of Google's set, not evidence of a license for the icons in this
repository. Some of the similar icons are also part of [Material Design Icons](https://github.com/Templarian/MaterialDesign)
by Pictogrammers, which includes icons from Google's set and uses the same license.

| Component | Similar Google icon | Compared with that icon |
|---|---|---|
| `CityIcon` | [`location_city`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/social/location_city/materialicons/24px.svg) | same shape |
| `SwapIcon` | [`swap_vert`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/action/swap_vert/materialicons/24px.svg) | same shape |
| `BackIcon` | [`arrow_back`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/navigation/arrow_back/materialicons/24px.svg) | same shape |
| `CloseIcon` | [`close`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/navigation/close/materialicons/24px.svg) | same shape |
| `ChevronIcon` | [`chevron_left`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/navigation/chevron_left/materialicons/24px.svg), [`chevron_right`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/navigation/chevron_right/materialicons/24px.svg) | same shape |
| `PlusIcon` | [`add`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/content/add/materialicons/24px.svg) | same shape |
| `MinusIcon` | [`remove`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/content/remove/materialicons/24px.svg) | same shape |
| `PlaneIcon` | [`flight`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/maps/flight/materialicons/24px.svg) | similar: simpler curves |
| `PersonIcon` | [`person`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/social/person/materialicons/24px.svg) | similar: simpler curves |
| `SearchIcon` | [`search`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/action/search/materialicons/24px.svg) | similar: simpler curves |
| `SettingsIcon` | [`settings`](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/action/settings/materialicons/24px.svg) | similar: simpler curves |
| `CalendarIcon` | [`event` outlined](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/action/event/materialiconsoutlined/24px.svg) | similar: simpler curves, no day mark |
| `ClockIcon` | [`watch_later` outlined](https://github.com/google/material-design-icons/blob/10ecc14790612ca8fd164e3f4ffe9c16fc50d5b7/src/action/watch_later/materialiconsoutlined/24px.svg) | similar: simpler curves |

### Other icons

- `TrainIcon`: the front view of a train. The comparison in December 2026 found no close match, which
  does not rule one out.
- `BrandMark`: a plain cross made of straight lines.

## Data and test fixtures

- `data/places/` and `backend/app/modules/places/city_names.json`: data from Wikidata,
  [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/). The selection of places
  (`selection.json`) and the manually added names (`manual_names.json`) were compiled for this project.
- `backend/tests/fixtures/ojp/`: responses from
  [openTdataCH/ojp-js](https://github.com/openTdataCH/ojp-js), MIT License, Copyright (c) 2022
  openTdataCH. See [the full text](backend/tests/fixtures/ojp/LICENSE-ojp-js.txt).

# Street-address search on the Routes page

`/api/places?q=200 Lincoln Ave Salinas` returns street addresses (offline, statewide California) as well as the
named places the page always found. A query that starts with a house number is looked up in
`routing/addresses.db` first; if nothing matches it falls through to the normal place search.

The index holds about 8.15 million unique addresses (built 2026-12-06). Earlier government sources win when two
points share a number and street within 300 m; OpenStreetMap fills remaining gaps.

## Data sources (all usable offline)

Existing sources kept from the previous build:

| Source | Rows in / kept | License |
|---|---|---|
| USDOT National Address Database r24 (CA rows: San Bernardino, Sacramento, Ventura, Solano, San Joaquin, Santa Cruz, Merced, Shasta, Santa Barbara, Costa Mesa) | 2,533,433 in / 1,983,643 kept | [CC0](https://creativecommons.org/publicdomain/zero/1.0/) / public domain |
| Monterey County GIS open-data Addresses layer | 143,522 in / 112,596 kept | Public open data, provided "AS IS" (disclaimer only, no use restriction) |
| Orange County address points | 1,163,098 in / 828,880 kept | [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/) |
| San Mateo County address points | 270,538 in / 215,316 kept | [Public Domain](https://www.smcgov.org/endorsement-disclaimers) |
| Napa County address points | 64,723 in / 53,581 kept | [PDDL v1.0](https://opendatacommons.org/licenses/pddl/1-0/) |
| OpenStreetMap `addr:housenumber` + `addr:street` (Geofabrik California extract) | 3,775,964 in / 1,417,121 kept | [ODbL](https://opendatacommons.org/licenses/odbl/), (c) OpenStreetMap contributors |

Added in this rebuild (clearly free, redistributable licenses only):

| Source | Rows in / kept | License |
|---|---|---|
| Los Angeles County CAMS address points | 2,614,601 in / 2,296,684 kept | County [open-data terms](https://lacounty.maps.arcgis.com/sharing/rest/content/items/fa47b95a2f704df094cc19b834f4fb07/data): license to copy, publish, distribute, adapt, and use commercially or personally; no share-alike; no attribution required |
| City of San Diego Open Data "Address Points to APN" (county-wide SanGIS file published on the city portal) | 1,129,518 in / 842,447 kept | [ODC PDDL](https://opendefinition.org/licenses/odc-pddl/) ([dataset](https://data.sandiego.gov/datasets/address-points-apn/)) |
| City and County of San Francisco Enterprise Addressing System | 388,499 in / 224,153 kept | [PDDL v1.0](https://opendatacommons.org/licenses/pddl/1-0/) |
| Sacramento County address points | 710,358 in / 5,331 kept | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), attribution: Sacramento County. Most of this county was already in NAD r24; only unmatched points were added. |
| Nevada County parcel situs addresses | 64,438 in / 61,854 kept | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), attribution: Nevada County |
| City of Santa Clara site addresses | 67,349 in / 30,483 kept | [PDDL](https://public-gis-missioncity.opendata.arcgis.com/pages/terms-of-use) |
| Santa Cruz County address points | 115,500 in / 79,914 kept | [Free to download, use, and share without attribution](https://www.santacruzcountyca.gov/departments/geographicinformationsystems(gis).aspx) |

Sources from the California inventory that were **not** added, because the license was share-alike, only an indemnity/disclaimer, or otherwise not clearly free:

* San Diego County / SanGIS download (inventory text is only "Indemnification"; the SanGIS end-user agreement discourages redistribution and older layer metadata asks for written consent). The city portal copy above is used instead.
* Riverside County, City of Riverside, and City of Temecula (no license stated).
* Fresno County (inventory points at a public-records request page, not a reuse license).
* Kern County and City of Bakersfield (no clearly free license; the Kern inventory layer was not a public unauthenticated service).
* City of Los Angeles address file ([CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/)) was skipped as redundant: County CAMS already covers the city.
* City of Manteca ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)) was skipped: the layer is a single unparsed situs string, and San Joaquin County is already in NAD r24.
* Mono County ([CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/)) was skipped because share-alike is not allowed here.
* Other inventory layers with empty, "presumed," or URL-only licenses were skipped.

OpenAddresses' own bulk downloads now need a login, so the underlying public publishers were used directly instead.
The generated `addresses.db` is not committed (size and attribution); rebuild it on the device. The National Address
Database zip used to extract the CA NAD rows has been removed after that extract; keep `nad_ca.tsv` and do not
re-download the zip unless the extract needs to be rebuilt.

In the database, government sources are numbered 1, 2, … in the order passed to the build script (earlier ones win
duplicates). OpenStreetMap is source code 100 so it always sorts after the government files.

## Rebuild

```
# Government TSVs use the nad_extract.py layout (AddNo_Full, StNam_Full, Post_City, ...).
# ArcGIS Feature/Map layers:
routing/arcgis_fetch.py <layer url> out.tsv '{"number":[...],"street":[...],"city":"...","zip":"...","name":"..."}'
# Then merge. Earlier NAME=FILE arguments win duplicates; OSM is added last (source 100).
ADDR_WORK=/path/to/work routing/build_address_index.py california-latest.osm.pbf addresses.db \
  nad=nad_ca.tsv mry=mry_addr.tsv orange=orange_addr.tsv sanmateo=sanmateo_addr.tsv napa=napa_addr.tsv \
  lacounty=la_county_addr.tsv sandiego=sandiego_addr.tsv sf=sf_addr.tsv sacramento=sacramento_addr.tsv \
  nevada=nevada_addr.tsv santaclara=santaclara_city_addr.tsv santacruz=santacruz_addr.tsv
```

The build streams (normalise, external sort, one merge pass). On a Pi 5 this rebuild took about 7 minutes; peak RAM stays under 1 GB. Write the new file next to the live database, then replace it atomically.

## How lookup works (`ask/addrsearch.py`)

* Street names are normalised the same way for the index and the query (Ave/Avenue, N/North, St/Saint, 1st/First ...).
* Optional city, ZIP and `, CA` are understood; partial street names work while typing.
* If the exact number is not on the street the point is interpolated between the nearest numbers (labelled
  `address (approx.)`), never across towns.
* Duplicates between sources are dropped when a point for the same number and street is within 300 m.

## Limits

Unit/apartment numbers are ignored (the building point is returned). Coverage depends on the source: places with
neither a government file nor OSM address tags only get interpolated (approximate) results. `routing/test_addresses.sh` runs a smoke test.

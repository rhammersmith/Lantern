# Street-address search on the Routes page

`/api/places?q=200 Lincoln Ave Salinas` returns street addresses (offline, statewide California) as well as the
named places the page always found. A query that starts with a house number is looked up in
`routing/addresses.db` first; if nothing matches it falls through to the normal place search.

## Data sources (all usable offline)

| Source | Rows used | License |
|---|---|---|
| USDOT National Address Database r24 (CA rows: San Bernardino, Sacramento, Ventura, Solano, San Joaquin, Santa Cruz, Merced, Shasta, Santa Barbara, Costa Mesa) | ~2.0 M | CC0 / public domain |
| Example County GIS open-data "Addresses" layer (public ArcGIS service) | ~0.11 M | Public open data, provided "AS IS" (disclaimer only, no use restriction) |
| Orange County, San Mateo County, Napa County open-data address points | ~1.4 M (0.22 M after de-duplication) | CC0 / public domain / PDDL |
| OpenStreetMap `addr:housenumber` + `addr:street` (Geofabrik California extract) | ~2.4 M after de-duplication | ODbL, (c) OpenStreetMap contributors |

OpenAddresses' own bulk downloads now need a login, so the underlying public publishers were used directly instead.
The generated `addresses.db` is not committed (size and attribution); rebuild it on the box.

## Rebuild

```
7z e -so NAD_TXT.zip TXT/NAD_r24.txt | grep -a -e '^.\{0,3\}OID_' -e ',CA,' | routing/nad_extract.py nad_ca.tsv
routing/county_fetch.py <arcgis layer url> county_addr.tsv                 # one county, paged
routing/arcgis_fetch.py <layer url> out.tsv '{"number":[..],"street":[..],"city":"..","zip":".."}'
routing/build_address_index.py california-latest.osm.pbf addresses.db nad=nad_ca.tsv county=county_addr.tsv ...
```
The build streams (normalise, external sort, one merge pass) and takes ~5 minutes on a Pi 5; peak RAM < 1 GB.

## How lookup works (`ask/addrsearch.py`)

* Street names are normalised the same way for the index and the query (Ave/Avenue, N/North, St/Saint, 1st/First ...).
* Optional city, ZIP and `, CA` are understood; partial street names work while typing.
* If the exact number is not on the street the point is interpolated between the nearest numbers (labelled
  `address (approx.)`), never across towns.
* Duplicates between sources are dropped when a point for the same number and street is within 300 m.

## Limits

Unit/apartment numbers are ignored (the building point is returned). Coverage depends on the source: places with
neither a government file nor OSM address tags only get interpolated (approximate) results. `routing/test_addresses.sh` runs a smoke test.

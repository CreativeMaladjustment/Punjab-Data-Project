# Analysis & tooling evaluation (Issue #170)

Evaluates open-source GIS and network-analysis tooling for the Punjab Data Project
ahead of initial analytical runs (see [Issue #170](https://github.com/CreativeMaladjustment/Punjab-Data-Project/issues/170)
and [SCHEMA_DESIGN.md](SCHEMA_DESIGN.md)).

---

## 1. GIS tooling (printing & publishing geography)

### Recommended open-source stack
1. **QGIS** (desktop, GPL):
   - Connects directly to Supabase Postgres (or imports CSV/GeoJSON exports) without
     any license fee.
   - Strong support for **origin–destination flow lines** (`pubcity` → `pcity`
     weighted by entry count / copies), graduated symbols by city, and time-sliced
     layers by `quarter`.
2. **Python (`geopandas` + `shapely` + `folium` / `kepler.gl`)**:
   - Best for reproducible distance calculations (haversine / great-circle distance
     between publisher city and printer city) and scripted charts.

### ArcGIS license status
- [ ] Follow up on Professor Emmett Davis's check with Biology / IT regarding campus
  ArcGIS availability. (QGIS covers the same workflows with zero licensing friction.)

### Prerequisite in the database
- A small `city_coordinates (canonical_city text primary key, lat double precision, lon double precision, region text)`
  lookup table keyed on `field_value_map` canonical city names (`pubcity`, `pcity`)
  so both QGIS and Python can join coordinates directly without re-geocoding.

---

## 2. Network analysis tooling (entities, roles & cities)

Migration 2 (`20261212200000_add_classifications_and_roles.sql`) provides `entities`
(39,229 unified names) and `entry_roles` (`printer`, `publisher`, `bookseller`,
`author`, `translator`, `editor`, `compiler`, `self_published`) with `city` and
`quarter`.

### Recommended stack
1. **PostgreSQL edge/node queries** (source of truth):
   - Export clean **Nodes** (`id`, `label`, `primary_city`) and **Edges**
     (`source`, `target`, `source_city`, `target_city`, `quarter`, `weight`) tables.
   - Naturally preserves **node attributes**, **edge attributes**, and **self-loops**
     (e.g. `Lahore → Lahore` vs. `Lahore → Multan`, or same-entity printer-publisher).
   - See [scripts/network_edge_example.sql](scripts/network_edge_example.sql) for
     a starter query.
2. **Gephi** (desktop, open-source):
   - Best for visual exploration, ForceAtlas2 layouts, community detection
     (modularity), and sharing static network figures with collaborators.
   - Imports the Postgres node/edge CSVs directly.
3. **Python (`networkx` / `python-igraph`)**:
   - Best for reproducible quantitative metrics over time: degree/betweenness
     centrality, regional printer-loyalty ratios by `quarter`, and graph density.
4. **LLM / AI-assisted querying**:
   - Works best for **writing and iterating on SQL/Python analyses** against the
     schema rather than replacing `networkx`/Gephi for graph algorithms on tens of
     thousands of nodes.

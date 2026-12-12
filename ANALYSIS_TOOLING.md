# Analysis & tooling evaluation (Issue #170)

Evaluates open-source GIS and network-analysis tooling for the Punjab Data Project
ahead of initial analytical runs (see [Issue #170](https://github.com/CreativeMaladjustment/Punjab-Data-Project/issues/170)
and [SCHEMA_DESIGN.md](SCHEMA_DESIGN.md)).

---

## 1. GIS tooling (printing & publishing geography)

### Primary choice: Python GIS stack
Start with Python rather than a desktop app so distance calculations, flow maps,
and longitudinal slices by `quarter` are scripted, repeatable, and easy to re-run
as data quality improves:

- **`geopandas` + `shapely` + `pyproj`**: great-circle / geodesic distances
  (`pubcity` → `pcity`), spatial joins, and GeoJSON/Parquet exports.
- **`folium` or `lonboard` / `matplotlib`**: interactive web maps (flow lines
  weighted by entry count or `copies`) and static publication figures.
- **Direct Postgres input**: queries `catalogue_entries_canonical` / `entry_roles`
  joined to `city_coordinates` (no manual CSV round-trips required).

### Secondary / optional desktop viewers
- **QGIS** (open-source desktop, GPL): useful later if you want ad-hoc visual
  layering or print-layout styling on top of the GeoJSON/PostGIS layers.
- **ArcGIS license check**:
  - [ ] Follow up on Professor Emmett Davis's check with Biology / IT regarding
    campus ArcGIS availability (optional — the Python GIS stack covers the
    project's analytical needs with zero licensing friction).

### Prerequisite in the database
- A small `city_coordinates (canonical_city text primary key, lat double precision, lon double precision, region text)`
  lookup table keyed on `field_value_map` canonical city names (`pubcity`, `pcity`)
  so Python scripts can join coordinates and compute distances directly in SQL or
  `geopandas` without re-geocoding.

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

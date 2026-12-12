"""Read-only city & publishing-flow summary + Folium HTML map for Python GIS (#170).

Queries canonical publisher cities (pubcity), printer cities (pcity), and
pubcity -> pcity origin-destination pairs (including self-loops such as
Lahore -> Lahore) using field_value_map canonical spellings.

Generates an interactive Folium HTML map (gis_publishing_map.html) using
city_coordinates in Postgres if present, falling back to STARTER_CITY_COORDS
for major Punjab / North Indian / UK publishing cities.
"""
import math
import os

import folium
import psycopg2

SUPABASE_DB_URL = os.environ["SUPABASE_DB_URL"]
TOP_LIMIT = int(os.environ.get("TOP_LIMIT", "50"))
MAP_OUTPUT_PATH = os.environ.get("MAP_OUTPUT_PATH", "gis_publishing_map.html")

# Starter coordinates (lat, lon) keyed by lowercase city name so the map works
# immediately before a full city_coordinates table is populated in Postgres.
STARTER_CITY_COORDS = {
    "lahore": (31.5497, 74.3436),
    "amritsar": (31.6340, 74.8723),
    "delhi": (28.6139, 77.2090),
    "multan": (30.1575, 71.5249),
    "rawalpindi": (33.5651, 73.0169),
    "sialkot": (32.4945, 74.5229),
    "ludhiana": (30.9010, 75.8573),
    "jullundur": (31.3260, 75.5762),
    "jalandhar": (31.3260, 75.5762),
    "ambala": (30.3782, 76.7767),
    "simla": (31.1048, 77.1734),
    "shimla": (31.1048, 77.1734),
    "patiala": (30.3398, 76.3869),
    "ferozepur": (30.9257, 74.6131),
    "firozpur": (30.9257, 74.6131),
    "gujranwala": (32.1877, 74.1945),
    "jhelum": (32.9425, 73.7257),
    "hoshiarpur": (31.5143, 75.9115),
    "karnal": (29.6857, 76.9905),
    "rohtak": (28.8955, 76.6066),
    "hisar": (29.1492, 75.7217),
    "hissar": (29.1492, 75.7217),
    "gurdaspur": (32.0414, 75.4053),
    "montgomery": (30.6682, 73.1114),
    "sahiwal": (30.6682, 73.1114),
    "lyallpur": (31.4504, 73.1350),
    "faisalabad": (31.4504, 73.1350),
    "peshawar": (34.0151, 71.5249),
    "karachi": (24.8607, 67.0011),
    "bombay": (19.0760, 72.8777),
    "mumbai": (19.0760, 72.8777),
    "calcutta": (22.5726, 88.3639),
    "kolkata": (22.5726, 88.3639),
    "lucknow": (26.8467, 80.9462),
    "agra": (27.1767, 78.0081),
    "allahabad": (25.4358, 81.8463),
    "benares": (25.3176, 82.9739),
    "varanasi": (25.3176, 82.9739),
    "aligarh": (27.8974, 78.0880),
    "meerut": (28.9845, 77.7064),
    "moradabad": (28.8386, 78.7733),
    "bareilly": (28.3670, 79.4304),
    "kanpur": (26.4499, 80.3319),
    "cawnpore": (26.4499, 80.3319),
    "jaipur": (26.9124, 75.7873),
    "hyderabad": (17.3850, 78.4867),
    "madras": (13.0827, 80.2707),
    "london": (51.5072, -0.1276),
    "oxford": (51.7520, -1.2577),
    "cambridge": (52.2053, 0.1218),
    "edinburgh": (55.9533, -3.1883),
}

FLOWS_SQL = """
    SELECT
        coalesce(mc.canonical_value, cec.pubcity) AS pub_city,
        coalesce(mpc.canonical_value, cec.pcity) AS prn_city,
        count(*) AS entries
    FROM catalogue_entries_canonical cec
    LEFT JOIN field_value_map mc  ON mc.field  = 'pubcity' AND mc.raw_value  = cec.pubcity
    LEFT JOIN field_value_map mpc ON mpc.field = 'pcity'   AND mpc.raw_value = cec.pcity
    WHERE nullif(btrim(cec.pubcity), '') IS NOT NULL
      AND nullif(btrim(cec.pcity), '') IS NOT NULL
    GROUP BY 1, 2
    ORDER BY entries DESC
    LIMIT %s
"""

DISTINCT_CITIES_SQL = """
    WITH cities AS (
        SELECT coalesce(mc.canonical_value, cec.pubcity) AS city
        FROM catalogue_entries_canonical cec
        LEFT JOIN field_value_map mc ON mc.field = 'pubcity' AND mc.raw_value = cec.pubcity
        WHERE nullif(btrim(cec.pubcity), '') IS NOT NULL
        UNION
        SELECT coalesce(mpc.canonical_value, cec.pcity) AS city
        FROM catalogue_entries_canonical cec
        LEFT JOIN field_value_map mpc ON mpc.field = 'pcity' AND mpc.raw_value = cec.pcity
        WHERE nullif(btrim(cec.pcity), '') IS NOT NULL
    )
    SELECT count(*) FROM cities
"""


def load_city_coords(conn):
    coords = dict(STARTER_CITY_COORDS)
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.city_coordinates') IS NOT NULL")
        (has_table,) = cur.fetchone()
        if has_table:
            cur.execute("SELECT lower(canonical_city), lat, lon FROM city_coordinates")
            for city, lat, lon in cur.fetchall():
                if city and lat is not None and lon is not None:
                    coords[city] = (float(lat), float(lon))
    return coords


def build_map(flows, coords, output_path):
    m = folium.Map(location=[31.1, 74.8], zoom_start=6, tiles="CartoDB positron")
    cross_layer = folium.FeatureGroup(name="Cross-city flows (pubcity -> pcity)")
    city_layer = folium.FeatureGroup(name="Cities (entries)")

    city_totals = {}
    city_self = {}
    mapped_flows = 0
    unmapped_cities = set()

    for pub_city, prn_city, entries in flows:
        pub_key = pub_city.strip().lower()
        prn_key = prn_city.strip().lower()
        pub_ll = coords.get(pub_key)
        prn_ll = coords.get(prn_key)
        if pub_ll is None:
            unmapped_cities.add(pub_city)
        else:
            city_totals[pub_city] = city_totals.get(pub_city, 0) + entries
        if prn_ll is None:
            unmapped_cities.add(prn_city)
        elif prn_key != pub_key:
            city_totals[prn_city] = city_totals.get(prn_city, 0) + entries

        if pub_ll is None or prn_ll is None:
            continue
        mapped_flows += 1

        if pub_key == prn_key:
            city_self[pub_city] = city_self.get(pub_city, 0) + entries
        else:
            weight = max(1.5, min(8.0, math.log10(entries + 1) * 2.5))
            folium.PolyLine(
                locations=[pub_ll, prn_ll],
                weight=weight,
                color="#8a4028",
                opacity=0.65,
                tooltip=f"{pub_city} → {prn_city}: {entries:,} entries",
            ).add_to(cross_layer)

    for city, total in city_totals.items():
        ll = coords[city.strip().lower()]
        self_count = city_self.get(city, 0)
        radius = max(4.0, min(22.0, math.sqrt(total) * 0.25))
        folium.CircleMarker(
            location=ll,
            radius=radius,
            color="#241f1a",
            fill=True,
            fill_color="#2f6b47",
            fill_opacity=0.75,
            tooltip=f"{city}: {total:,} entries ({self_count:,} self-loop)",
        ).add_to(city_layer)

    cross_layer.add_to(m)
    city_layer.add_to(m)
    folium.LayerControl().add_to(m)
    m.save(output_path)
    return mapped_flows, sorted(unmapped_cities)


def main():
    with psycopg2.connect(SUPABASE_DB_URL) as conn:
        coords = load_city_coords(conn)
        with conn.cursor() as cur:
            cur.execute(DISTINCT_CITIES_SQL)
            (distinct_cities,) = cur.fetchone()
            cur.execute(FLOWS_SQL, (TOP_LIMIT,))
            flows = cur.fetchall()

    mapped_flows, unmapped_cities = build_map(flows, coords, MAP_OUTPUT_PATH)

    lines = [
        "## GIS city & flow summary",
        "",
        f"- Distinct canonical cities (`pubcity` ∪ `pcity` to geocode): **{distinct_cities:,}**",
        f"- Map artifact (`{MAP_OUTPUT_PATH}`): **{mapped_flows}/{len(flows)}** top flows plotted"
        + (f" (unmapped cities: {', '.join(unmapped_cities)})" if unmapped_cities else " (all top cities mapped)"),
        "",
        f"### Top {TOP_LIMIT} `pubcity` → `pcity` flows",
        "",
        "| Publisher city | Printer city | Entries | Self-loop |",
        "|---|---|---:|---|",
    ]
    for pub_city, prn_city, entries in flows:
        self_loop = "yes" if pub_city.lower() == prn_city.lower() else "no"
        lines.append(f"| {pub_city} | {prn_city} | {entries:,} | {self_loop} |")

    report = "\n".join(lines)
    print(report)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(report + "\n")


if __name__ == "__main__":
    main()

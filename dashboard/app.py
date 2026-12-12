"""Earthquake Tracker dashboard. Local run: DATABASE_URL=... uv run streamlit run dashboard/app.py

DATABASE_URL comes from Streamlit secrets (Community Cloud) or the environment. Only queries.py is imported
from this project, never the quake package: Cloud installs just dashboard/requirements.txt.
"""

import os
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import psycopg
import queries  # `streamlit run` puts this file's folder on sys.path
import streamlit as st

THAI_TIME = timezone(timedelta(hours=7))
PERIODS = {1: "Last 24 hours", 7: "Last 7 days", 30: "Last 30 days"}
MAG_SCALE = (2.5, 8.0)  # fixed, so a filter never rescales marker colour or size
MAP_CONFIG = {"scrollZoom": False}  # the mouse wheel scrolls the page instead of zooming a map
SETUP_HELP = """**No earthquakes stored yet.** From the project folder, create the tables and load data:

```
uv run quake migrate
uv run quake ingest
```

`quake ingest` loads the last 24 hours; the README Quickstart has the 5-year backfill.
Then reload this page."""

# Colours from the dataviz reference palette. Dark mode uses its own steps rather than an inversion: the
# sequential magnitude ramp runs light -> dark on a light page and dark -> light on a dark one.
LIGHT = {
    "ink": "#0b0b0b",
    "surface": "#fcfcfb",
    "land": "#e1e0d9",
    "border": "#c3c2b7",
    "accent": "#2a78d6",
    "ramp": ["#86b6ef", "#5598e7", "#2a78d6", "#1c5cab", "#0d366b"],
}
DARK = {
    "ink": "#f0efec",
    "surface": "#1a1a19",
    "land": "#2c2c2a",
    "border": "#383835",
    "accent": "#3987e5",
    "ramp": ["#184f95", "#256abf", "#3987e5", "#6da7ec", "#cde2fb"],
}
EVENT_COLUMNS = {
    "time_utc7": st.column_config.DatetimeColumn("Time (UTC+7)", format="YYYY-MM-DD HH:mm"),
    "mag": st.column_config.NumberColumn("Magnitude", format="%.1f"),
    "distance_km": st.column_config.NumberColumn("Distance (km)", format="%.0f"),
    "place": st.column_config.TextColumn("Place"),
    "depth_km": st.column_config.NumberColumn("Depth (km)", format="%.0f"),
    "url": st.column_config.LinkColumn("USGS", display_text="event page"),
}


def database_url() -> str | None:
    """Streamlit secrets first (Community Cloud), then the environment (local runs)."""
    try:
        return st.secrets["DATABASE_URL"]
    except (FileNotFoundError, KeyError):  # no secrets file at all, or one without DATABASE_URL
        return os.environ.get("DATABASE_URL")


@st.cache_data(ttl=600, show_spinner="Querying the database...")
def fetch(url: str, query: str, *args: Any) -> Any:
    """Run queries.<query>(conn, *args) on a short-lived connection. Results are cached for 10 minutes
    because every read through the Supabase pooler counts toward the free plan's egress."""
    with queries.connect(url) as conn:
        return getattr(queries, query)(conn, *args)


def quake_map(events: pd.DataFrame, colors: dict[str, Any], height: int, **geo: Any) -> go.Figure:
    """Markers sized and coloured by magnitude; the biggest are drawn last so they stay on top."""
    events = events.sort_values("mag")
    low, high = MAG_SCALE
    hover = pd.DataFrame(
        {
            "mag": events["mag"],
            "place": events["place"].fillna(""),
            "time": events["time_utc7"].dt.strftime("%Y-%m-%d %H:%M"),
            "depth": events["depth_km"],
        }
    )
    fig = go.Figure(
        go.Scattergeo(
            lat=events["lat"],
            lon=events["lon"],
            mode="markers",
            marker={
                "size": 8 + (events["mag"].clip(low, high) - low) * 5,  # 8 px at M2.5 up to 35.5 px at M8
                "color": events["mag"],
                "cmin": low,
                "cmax": high,
                "colorscale": colors["ramp"],
                "colorbar": {"title": {"text": "Magnitude"}, "thickness": 12},
                "line": {"width": 1, "color": colors["surface"]},
            },
            customdata=hover,
            hovertemplate="<b>M %{customdata[0]:.1f}</b> %{customdata[1]}<br>"
            "%{customdata[2]} UTC+7, depth %{customdata[3]:.0f} km<extra></extra>",
            showlegend=False,
        )
    )
    # Streamlit's plotly theme styles axes but not maps, so the map colours are set here for both modes.
    fig.update_geos(
        bgcolor="rgba(0,0,0,0)",
        showframe=False,
        showland=True,
        landcolor=colors["land"],
        showcountries=True,
        countrycolor=colors["border"],
        coastlinecolor=colors["border"],
        **geo,
    )
    fig.update_layout(height=height, margin={"l": 0, "r": 0, "t": 0, "b": 0})
    return fig


def bangkok_map(near: pd.DataFrame, colors: dict[str, Any]) -> go.Figure:
    """The regional map around Bangkok, with Bangkok marked."""
    # About 1,000 km either side of Bangkok; the longitude span is wider so the map fills its column.
    fig = quake_map(
        near,
        colors,
        420,
        projection_type="mercator",
        resolution=50,
        lataxis_range=[3, 25],
        lonaxis_range=[86, 115],
    )
    fig.add_trace(
        go.Scattergeo(
            lat=[queries.BANGKOK["lat"]],
            lon=[queries.BANGKOK["lon"]],
            mode="markers+text",
            text=["Bangkok"],
            textposition="top center",
            textfont={"color": colors["ink"]},
            marker={"symbol": "star", "size": 12, "color": colors["ink"]},
            hoverinfo="skip",
            showlegend=False,
        )
    )
    return fig


def magnitude_chart(bins: pd.DataFrame, colors: dict[str, Any]) -> go.Figure:
    """Counts per 0.5 bin on a log axis, where the steady fall-off with magnitude reads as a straight line."""
    fig = go.Figure(
        go.Scatter(
            x=bins["mag_bin"],
            y=bins["events"],
            mode="lines+markers",
            line={"color": colors["accent"], "width": 2},
            marker={"size": 8, "color": colors["accent"], "line": {"width": 2, "color": colors["surface"]}},
            customdata=bins["mag_bin"] + 0.5,
            hovertemplate="<b>%{y:,}</b> earthquakes of M %{x:.1f} to %{customdata:.1f}<extra></extra>",
        )
    )
    fig.update_xaxes(title_text="Magnitude (lower edge of each 0.5 bin)", dtick=0.5, tickformat=".1f")
    # One tick per power of ten: 1, 10, 100, 1k, ...
    fig.update_yaxes(title_text="Earthquakes (log scale)", type="log", dtick=1, tickformat="~s")
    fig.update_layout(height=340, margin={"l": 0, "r": 0, "t": 8, "b": 0})
    return fig


def show_kpis(kpi: dict[str, Any]) -> None:
    day, week, largest, ingest = st.columns(4)
    day.metric("Earthquakes, last 24 h", f"{kpi['last_24h']:,}")
    week.metric("Earthquakes, last 7 days", f"{kpi['last_7d']:,}")
    if biggest := kpi["largest"]:
        largest.metric("Largest, last 7 days", f"M {biggest['mag']:.1f}")
        largest.caption(f"{biggest['place'] or 'Unknown place'}, {biggest['time_utc7']:%Y-%m-%d %H:%M} UTC+7")
    else:
        largest.metric("Largest, last 7 days", "none")
    if finished := kpi["last_ingest"]:
        # Computed now, not in SQL: the query result may be up to 10 minutes old.
        minutes = int((datetime.now(UTC) - finished).total_seconds() // 60)
        ingest.metric("Last hourly ingest", f"{minutes:,} min ago")
        ingest.caption(f"{finished.astimezone(THAI_TIME):%Y-%m-%d %H:%M} UTC+7")
    else:
        ingest.metric("Last hourly ingest", "never")


def show_recent(url: str, colors: dict[str, Any]) -> None:
    st.sidebar.header("World map")
    days = st.sidebar.radio("Period", list(PERIODS), index=1, format_func=PERIODS.__getitem__)
    min_mag = st.sidebar.slider("Minimum magnitude", 2.5, 7.0, 2.5, step=0.5)
    events = fetch(url, "recent_events", days, min_mag)

    st.subheader("Recent earthquakes")
    st.caption(
        f"{PERIODS[days]}, magnitude {min_mag:.1f} and above: {len(events):,} earthquakes. "
        "Marker size and colour show magnitude; change the filters in the sidebar."
    )
    if events.empty:
        st.info("No earthquakes match these filters.")
        return
    # A fixed, Pacific-centred world: plotly would otherwise zoom to wherever the filtered events are.
    world = quake_map(
        events,
        colors,
        460,
        projection_type="natural earth",
        projection_rotation_lon=150,
        fitbounds=False,
        lataxis_range=[-60, 85],
    )
    st.plotly_chart(world, config=MAP_CONFIG, alt="World map of the filtered earthquakes")
    with st.expander("Table view"):
        st.dataframe(
            events,
            column_order=["time_utc7", "mag", "place", "depth_km", "url"],
            column_config=EVENT_COLUMNS,
            hide_index=True,
        )


def show_near_thailand(url: str, colors: dict[str, Any]) -> None:
    near = fetch(url, "near_bangkok")
    st.subheader("Near Thailand")
    st.caption(
        f"Within {queries.NEAR_RADIUS_KM:,} km of Bangkok in the last {queries.NEAR_DAYS} days: "
        f"{len(near):,} earthquakes."
    )
    if near.empty:
        st.info("No earthquakes near Thailand in this period.")
        return
    map_column, table_column = st.columns([3, 2])
    map_column.plotly_chart(
        bangkok_map(near, colors), config=MAP_CONFIG, alt="Map of the earthquakes within 1,000 km of Bangkok"
    )
    table_column.dataframe(
        near,
        column_order=["time_utc7", "mag", "distance_km", "place", "depth_km", "url"],
        column_config=EVENT_COLUMNS,
        hide_index=True,
    )


def show_magnitudes(url: str, colors: dict[str, Any]) -> None:
    bins = fetch(url, "magnitude_bins")
    st.subheader("Magnitude distribution")
    st.caption("Every stored earthquake, counted in 0.5-magnitude bins.")
    st.plotly_chart(magnitude_chart(bins, colors), alt="Earthquake counts per 0.5 magnitude bin, log scale")
    with st.expander("Table view"):
        st.dataframe(
            bins,
            column_config={
                "mag_bin": st.column_config.NumberColumn("Magnitude from", format="%.1f"),
                "events": st.column_config.NumberColumn("Earthquakes", format="localized"),
            },
            hide_index=True,
        )


def show_pipeline_health(url: str) -> None:
    runs = fetch(url, "ingest_runs")
    st.subheader("Pipeline health")
    st.caption("The 20 most recent runs: `incremental` is the hourly job, `backfill` loads history by month.")
    st.dataframe(
        runs,
        column_config={
            "run_id": "Run",
            "mode": "Mode",
            "status": "Status",
            "started_utc7": st.column_config.DatetimeColumn("Started (UTC+7)", format="YYYY-MM-DD HH:mm"),
            "fetched": "Fetched",
            "inserted": "Inserted",
            "updated": "Updated",
            "duration_s": st.column_config.NumberColumn("Duration (s)", format="%.1f"),
            "error": "Error",
        },
        hide_index=True,
    )


st.set_page_config(page_title="Earthquake Tracker", layout="wide")
st.title("Earthquake Tracker")
st.caption("USGS earthquakes of magnitude 2.5 and above, updated hourly. All times are Thai time (UTC+7).")

url = database_url()
if not url:
    st.error(
        "DATABASE_URL is not set. Add it to `.streamlit/secrets.toml` (on Streamlit Community Cloud: the "
        "app's Secrets) or export it before `streamlit run`."
    )
    st.stop()

try:
    kpi = fetch(url, "kpis")
except psycopg.errors.UndefinedTable:  # the database has not been migrated yet
    kpi = None
if kpi is None or kpi["total"] == 0:
    st.info(SETUP_HELP)
    st.stop()

colors = DARK if st.context.theme.type == "dark" else LIGHT
show_kpis(kpi)
show_recent(url, colors)
show_near_thailand(url, colors)
show_magnitudes(url, colors)
show_pipeline_health(url)
st.caption(
    "Data: [USGS Earthquake Hazards Program](https://earthquake.usgs.gov/earthquakes/search/). "
    "Query results are cached for 10 minutes."
)

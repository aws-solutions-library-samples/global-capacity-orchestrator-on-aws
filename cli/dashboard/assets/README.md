# Dashboard Assets

Data files the dashboard reads at run time and ships inside the package, so the pages need no network access beyond AWS.

## Table of Contents

- [Files](#files)
- [Updating the World Map](#updating-the-world-map)
- [Packaging](#packaging)

## Files

| File | Description |
|------|-------------|
| `world_land.json` | The land outlines the Fleet page's world map draws: the 1:110m land polygons of [Natural Earth](https://www.naturalearthdata.com/) v5.1.2, reduced to each polygon's outer ring with coordinates rounded to 0.1 degree (127 rings, 5,070 points). The file records its own source, URL, SHA-256 and license next to the polygons. Natural Earth data is in the public domain. |

[`../charts.py`](../charts.py) reads the file in `land_polygons()`, so the map needs no tile server.

## Updating the World Map

The [dashboard guide](../../../docs/DASHBOARD.md#development) has the download command and the script that rebuilds the file from the pinned Natural Earth release, byte for byte.
[`tests/test_dashboard_charts.py`](../../../tests/test_dashboard_charts.py) pins the source, the checksum, the license and the ring and point counts.

## Packaging

`pyproject.toml` ships every `*.json` file here as `cli.dashboard.assets` package data, and [`tests/test_packaging_config.py`](../../../tests/test_packaging_config.py) fails when a data file in this directory is not covered.
This README is documentation and does not ship in the wheel.

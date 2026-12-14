# Dashboard Streamlit Configuration

The Streamlit configuration of the GCO dashboard, which Streamlit reads because the directory sits next to the dashboard's entrypoint, [`app.py`](../app.py).

## Table of Contents

- [Files](#files)
- [What Belongs Here](#what-belongs-here)

## Files

| File | Description |
|------|-------------|
| `config.toml` | The dashboard's light and dark themes, in the project logo's palette ([`images/README.md`](../../../images/README.md)), with Streamlit's bundled fonts so a page makes no font requests. |

## What Belongs Here

Only presentation.
The security-relevant `[server]`, `[browser]` and `[client]` settings are not left to this file: `gco dashboard serve` passes them as command-line flags ([`../server.py`](../server.py)), which take precedence, so a `config.toml` in the directory the dashboard is started from cannot loosen them.

`.streamlit` is not a valid Python package name, so `pyproject.toml` ships `config.toml` as `cli.dashboard` package data.

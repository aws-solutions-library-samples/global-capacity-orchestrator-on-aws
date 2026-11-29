"""The GCO MCP server: the ``gco`` CLI exposed as MCP tools and resources.

``gco_mcp.run_mcp`` is the entry point (the ``gco-mcp`` console script, or
``python gco_mcp/run_mcp.py`` from a checkout). The modules import each other
relatively, so the package needs nothing added to ``sys.path``. This file
stays empty: importing one module, for example ``gco_mcp.mission.state``,
must not start the server or register its tools.
"""

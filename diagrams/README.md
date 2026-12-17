# Diagrams

Auto-generated views of the GCO project. Split into four catalogues so the
reference architecture figures, infrastructure topologies, code control-flow
charts, and the HTTP API surface stay out of each other's way:

## Table of Contents

- [Catalogues](#catalogues)
- [Quick reference](#quick-reference)
- [Prerequisites](#prerequisites)

## Catalogues

| Catalogue | What it shows | Canonical generator |
|-----------|---------------|---------------------|
| [`reference_diagrams/`](reference_diagrams/README.md) | The three reference architecture figures the README and the wiki embed: every Region, one Region with the NodePools and platform services read from the Kubernetes manifests, and the security controls on a request. SVG, written to [`images/`](../images/README.md#reference-architecture-diagrams). | `python diagrams/generate.py --reference-only` |
| [`infra_diagrams/`](infra_diagrams/README.md) | Per-stack and whole-architecture [CloudFormation](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/Welcome.html) topologies synthesised from the [CDK](https://docs.aws.amazon.com/cdk/v2/guide/home.html) app ([cdk-dia](https://github.com/pistazie/cdk-dia)). PNG outputs for embedding in READMEs. | `python diagrams/generate.py --infra-only` |
| [`code_diagrams/`](code_diagrams/README.md) | Per-function control-flow charts for [Lambda](https://docs.aws.amazon.com/lambda/latest/dg/welcome.html) handlers, CLI entry points, CDK stack constructors, backend services, and the release-validation harnesses (pyflowchart + Playwright). Interactive HTML + rasterised PNG. | `python diagrams/generate.py --code-only` |
| [`api_specs/`](api_specs/README.md) | One API spec sheet per HTTP surface — the two AWS API Gateways (read out of the synthesized CDK stacks), the in-cluster Gateway (composed from its HTTPRoute) and the four FastAPI services (their own `app.openapi()` exports) — with the endpoint table, every operation's parameters, request body and responses, every component schema, and for the gateways the servers, deployment, routing and backend hops; plus `api-topology.svg`, the interaction diagram drawn from the same documents (`docs/openapi/*.json`). Markdown for GitHub and the wiki; the generator also builds a Swagger UI console per document for the project site. | `python diagrams/generate.py --api-only` |

Use `python diagrams/generate.py` to reconcile all four catalogues in one run,
or `python diagrams/generate.py --check` for the read-only contract. Neither
needs a commit SHA, a timestamp or any environment variable, and both work
from any checkout, shallow or not.

- **Code flowcharts** are keyed to the code each chart draws: the charted
  function's body as `ast.unparse` prints it, which is also what pyflowchart
  builds its labels from. A change to that function and its regenerated charts
  go in one commit. A comment, a reformat or an edit to any other function in
  the file leaves every chart current, so nothing needs regenerating.
  `code_diagrams/provenance.json` records the SHA-256 of that code per chart
  and each chart's HTML and PNG carry the same digest, so the check proves
  every artifact matches its source without rendering anything. See
  [Freshness](code_diagrams/README.md#freshness).
- **API spec sheets** are a deterministic rendering of committed documents, so
  their part of the contract is a byte-for-byte re-render.
- **Reference figures** are a deterministic rendering too, of the figure
  definitions and the Kubernetes manifests, and are compared byte for byte. A
  NodePool or a `gco-system` service added to the manifests makes the regional
  figure stale until it is regenerated.
- **Infrastructure diagrams** are checked for presence: one PNG per catalogued
  stack view and no stray Graphviz output.

Rendering is not byte-identical across Chromium or Graphviz versions and
platforms, so the contract never compares pixels;
`tests/test_diagram_artifact_contract.py` also uses Pillow to verify that each
committed PNG is valid with nonzero dimensions. Output files are committed so
GitHub's Markdown renderer can embed them in docs and pull requests.
Interactive HTML is intended for local browsing because GitHub does not
execute JavaScript from repository files.

## Quick reference

```bash
# Regenerate everything that is stale, in all four catalogues
python diagrams/generate.py

# Read-only contract; each failure names the command that fixes it
python diagrams/generate.py --check

# Reconcile just one catalogue
python diagrams/generate.py --code-only    # only stale charts are re-rendered
python diagrams/generate.py --infra-only
python diagrams/generate.py --api-only     # after `python scripts/generate_openapi.py`
python diagrams/generate.py --reference-only

# Direct code-generator maintenance operations
python diagrams/code_diagrams/generate.py --all --require-png  # every chart, stale or not
python diagrams/code_diagrams/generate.py --skip-png           # HTML only
python diagrams/code_diagrams/generate.py --strip-markers
```

Consequences of keying code charts to the drawn code:

- A chart is the unit of regeneration. Editing one charted function re-renders
  that chart alone, and charting another function of a charted file leaves the
  file's existing charts untouched.
- A docstring counts, because pyflowchart draws it as the first box of the
  chart. A function's signature and decorators do not.
- The source marker in each charted file lists its charts and the command to
  run. It changes only when the set of charts for that file changes.
- Each directory under `code_diagrams/` has a README the generator writes,
  which lists the charts in it and the directories under it. It changes
  only when the charts in or under that directory change, and the check
  compares it byte for byte.
- After a generator change that alters the artifacts of unchanged code, bump
  `RENDERER_VERSION` in `code_diagrams/_provenance.py`; the check then reports
  every chart stale until the catalogue is regenerated.
- Charted sources must live under `app.py`, `cli/`, `gco/`, `gco_mcp/`,
  `lambda/`, or `scripts/` (`MARKER_SOURCE_ROOTS` in
  `code_diagrams/_source_marker.py`), the only roots that marker pruning and
  the contract walk.

## Prerequisites

The four generators have independent dependency chains — only install
what you need. The reference figures, the API spec sheets and the interaction
diagram need nothing beyond the standard library
(`python diagrams/generate.py --reference-only`, `--api-only`); only
the optional Swagger UI consoles need the project's FastAPI and the locked
`swagger-ui-dist` package (`npm ci --ignore-scripts --no-audit --no-fund`, then
`python diagrams/api_specs/generate.py --swagger-ui-dir <dir> --swagger-assets node_modules/swagger-ui-dist`).
Refreshing the documents the sheets are rendered from is a separate step:
`python scripts/generate_openapi.py` (the services),
`python scripts/generate_api_gateway_openapi.py` (the API Gateways; needs the
CDK toolchain below) and `python scripts/generate_cluster_gateway_openapi.py`
(the cluster gateway).

The interaction diagram, the reference figures and the project logo
([`images/`](../images/README.md#project-logo)) are the repository's tracked
SVGs, and every tracked SVG is published as its own document on the Pages
origin — so besides the byte-exact `--check`,
`.github/scripts/validate_svg_assets.py` (run by the security workflow and by
`tests/test_validate_svg_assets.py`) holds them to a content policy: an
explicit path allowlist, drawing primitives, text and same-site `<a href>`
links only, the default SVG namespace only, no DOCTYPE.
A renderer change that needs a new element or attribute widens that policy in
the same PR.

**Infrastructure diagrams** ([cdk-dia](https://github.com/pistazie/cdk-dia) + Graphviz + Node):

```bash
python3 .github/scripts/use_pinned_npm.py package.json
npm ci --ignore-scripts --no-audit --no-fund  # locked cdk-dia + CDK CLI
pip install -e '.[cdk]'                       # CDK libs used to synthesize the app in-process
brew install graphviz                         # or: apt-get install graphviz  (provides `dot`)
```

**Code flowcharts** (`pyflowchart` + `playwright` + Chromium):

```bash
pip install -e '.[diagrams]'
playwright install chromium
```

The HTML pages load flowchart.js from cdnjs, so rendering code-chart PNGs
needs network access.

See each catalogue's own README for the full reference, including
the list of stacks / targets each one chart.

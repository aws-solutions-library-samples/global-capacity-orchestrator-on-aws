"""The reference architecture figures (`diagrams/reference_diagrams/`): what the
regional figure reads from the Kubernetes manifests, the SVG the three figures
emit, and the byte-exact contract that keeps the committed files current.

The manifest reader runs on synthetic manifests (NodePools by instance family
and by category, several documents in a file, a manifest that holds no NodePool
until deploy time, the Deployments and ScaledJobs of `gco-system`, every shape
it refuses) and is held to what PyYAML reads from the shipped manifests. The
drawing primitives are checked one at a time, including the label that does not
fit its box. Each figure is deterministic, well-formed, built from the elements
the SVG content policy allows, and numbered without gaps; the regional figure
names every NodePool and platform service and stops on a service, a templated
manifest or a storage manifest nobody described. Against the real repository:
the committed files are current, every entry the regional figure keeps by hand
still matches a manifest, the README and the wiki embed exactly these files, and
each figure has as many steps as the numbered list beside it in the README.
"""

from __future__ import annotations

import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

from diagrams.reference_diagrams import (
    _inventory,
    _multi_region,
    _regional,
    _security,
    _svg,
)
from diagrams.reference_diagrams import generate as reference
from diagrams.reference_diagrams._inventory import InventoryError, NodePool
from tests._ci_scripts import load_ci_script

svg_policy = load_ci_script("validate_svg_assets")

ROOT = Path(__file__).resolve().parents[1]
SVG_NS = "{http://www.w3.org/2000/svg}"

NODE_POOL = """\
apiVersion: karpenter.sh/v1
kind: NodePool
metadata:
  name: {name}
spec:
  template:
    spec:
      requirements:
        - key: "{key}"
          operator: In
          values: [{values}]
        - key: "kubernetes.io/arch"
          operator: In
          values: ["amd64"]
  limits:
    cpu: "100"
"""

WORKLOAD = """\
apiVersion: apps/v1
kind: {kind}
metadata:
  name: {name}
  namespace: {namespace}
  labels:
    app: {name}
spec:
  replicas: 1
"""


def _manifest(root: Path, name: str, text: str) -> None:
    directory = root / _inventory.MANIFESTS
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(text, encoding="utf-8")


def _pool(name: str, *values: str, key: str = _inventory.FAMILY_KEY) -> str:
    return NODE_POOL.format(name=name, key=key, values=", ".join(f'"{value}"' for value in values))


def _workload(name: str, *, kind: str = "Deployment", namespace: str = "gco-system") -> str:
    return WORKLOAD.format(name=name, kind=kind, namespace=namespace)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A checkout with the least a figure can be drawn from: one NodePool, one service."""
    _manifest(tmp_path, "40-nodepool-gpu.yaml", _pool("gpu-pool", "g5", "g6"))
    _manifest(tmp_path, "30-health-monitor.yaml", _workload("health-monitor"))
    return tmp_path


# ─── the manifest reader ─────────────────────────────────────────────────────


class TestInventory:
    def test_node_pools_come_in_manifest_order_with_their_instance_families(
        self, repo: Path
    ) -> None:
        _manifest(repo, "39-nodepool-arm.yaml", _pool("arm-pool", "g5g"))
        assert _inventory.read_inventory(repo).node_pools == (
            NodePool("arm-pool", ("g5g",), by_category=False),
            NodePool("gpu-pool", ("g5", "g6"), by_category=False),
        )

    def test_a_pool_selected_by_instance_category_says_so(self, repo: Path) -> None:
        _manifest(
            repo, "45-nodepool-cpu.yaml", _pool("cpu-pool", "c", "m", key=_inventory.CATEGORY_KEY)
        )
        assert _inventory.read_inventory(repo).node_pools[-1] == NodePool(
            "cpu-pool", ("c", "m"), by_category=True
        )

    def test_quotes_around_a_key_or_a_name_are_optional(self, repo: Path) -> None:
        text = (
            _pool("plain", "p5")
            .replace(f'"{_inventory.FAMILY_KEY}"', _inventory.FAMILY_KEY)
            .replace("name: plain", 'name: "quoted-pool"')
        )
        _manifest(repo, "41-nodepool-quoted.yaml", text)
        assert _inventory.read_inventory(repo).node_pools[-1] == NodePool(
            "quoted-pool", ("p5",), by_category=False
        )

    def test_a_requirement_without_a_values_list_is_passed_over(self, repo: Path) -> None:
        """``operator: Exists`` on the family key first, then the list that names families."""
        text = _pool("efa-pool", "p5", "p6").replace(
            "      requirements:\n",
            "      requirements:\n"
            f'        - key: "{_inventory.FAMILY_KEY}"\n'
            "          operator: Exists\n",
        )
        _manifest(repo, "43-nodepool-efa.yaml", text)
        assert _inventory.read_inventory(repo).node_pools[-1].instances == ("p5", "p6")

    def test_every_document_of_a_manifest_is_read(self, repo: Path) -> None:
        node_class = (
            "apiVersion: eks.amazonaws.com/v1\nkind: NodeClass\nmetadata:\n  name: custom\n"
        )
        _manifest(repo, "44-nodepool-two.yaml", f"{node_class}---\n{_pool('second-pool', 'trn2')}")
        assert [pool.name for pool in _inventory.read_inventory(repo).node_pools] == [
            "gpu-pool",
            "second-pool",
        ]

    def test_a_node_pool_manifest_with_no_node_pool_is_reported_as_templated(
        self, repo: Path
    ) -> None:
        _manifest(repo, "48-nodepool-local-zones.yaml", "# rendered at deploy time\n# {{POOLS}}\n")
        inventory = _inventory.read_inventory(repo)
        assert inventory.templated_pool_manifests == ("48-nodepool-local-zones.yaml",)
        assert [pool.name for pool in inventory.node_pools] == ["gpu-pool"]

    def test_platform_services_are_the_deployments_and_scaled_jobs_of_gco_system(
        self, repo: Path
    ) -> None:
        _manifest(
            repo,
            "31-others.yaml",
            "---\n".join(
                [
                    _workload("manifest-processor"),
                    _workload("tenant-app", namespace="gco-jobs"),
                    _workload("dcgm-exporter", kind="DaemonSet"),
                    "kind: Deployment\nspec:\n  replicas: 1\n",
                    "kind: ConfigMap\nmetadata:\n  name: settings\n  namespace: gco-system",
                ]
            ),
        )
        _manifest(
            repo, "post-helm-sqs-consumer.yaml", _workload("sqs-queue-processor", kind="ScaledJob")
        )
        assert _inventory.read_inventory(repo).platform_services == (
            "health-monitor",
            "manifest-processor",
            "sqs-queue-processor",
        )

    def test_storage_manifests_are_listed_by_name(self, repo: Path) -> None:
        _manifest(repo, "21-storage-fsx.yaml", "kind: StorageClass\n")
        _manifest(repo, "20-storage-efs.yaml", "kind: StorageClass\n")
        assert _inventory.read_inventory(repo).storage_manifests == (
            "20-storage-efs.yaml",
            "21-storage-fsx.yaml",
        )

    def test_a_node_pool_without_a_name_cannot_be_drawn(self, repo: Path) -> None:
        text = _pool("nameless", "g5").replace("  name: nameless\n", "  labels:\n    a: b\n")
        _manifest(repo, "41-nodepool-nameless.yaml", text)
        with pytest.raises(InventoryError, match=r"41-nodepool-nameless\.yaml: a NodePool needs"):
            _inventory.read_inventory(repo)

    def test_a_node_pool_without_instance_families_or_categories_cannot_be_drawn(
        self, repo: Path
    ) -> None:
        text = (
            "kind: NodePool\nmetadata:\n  name: anything\nspec:\n  requirements:\n"
            f'    - key: "{_inventory.FAMILY_KEY}"\n      operator: Exists\n'
        )
        _manifest(repo, "41-nodepool-anything.yaml", text)
        with pytest.raises(InventoryError, match="an inline values list"):
            _inventory.read_inventory(repo)

    def test_a_platform_service_without_a_name_is_an_error(self, repo: Path) -> None:
        _manifest(repo, "32-broken.yaml", "kind: Deployment\nmetadata:\n  namespace: gco-system\n")
        with pytest.raises(
            InventoryError, match=r"32-broken\.yaml: a Deployment without a metadata\.name"
        ):
            _inventory.read_inventory(repo)

    def test_a_checkout_without_manifests_cannot_be_drawn(self, tmp_path: Path) -> None:
        with pytest.raises(InventoryError, match="holds 0 NodePools and 0 gco-system services"):
            _inventory.read_inventory(tmp_path)

    def test_node_pools_alone_are_not_enough(self, tmp_path: Path) -> None:
        _manifest(tmp_path, "40-nodepool-gpu.yaml", _pool("gpu-pool", "g5"))
        with pytest.raises(InventoryError, match="holds 1 NodePools and 0 gco-system services"):
            _inventory.read_inventory(tmp_path)

    def test_the_reader_agrees_with_pyyaml_on_the_shipped_manifests(self) -> None:
        """The standard-library reader is a shortcut; PyYAML is the authority."""
        placeholder = re.compile(r"\{\{[A-Z0-9_]+\}\}")
        pools: list[NodePool] = []
        templated: list[str] = []
        services: list[str] = []
        for path in sorted((ROOT / _inventory.MANIFESTS).glob("*.yaml")):
            text = placeholder.sub("placeholder", path.read_text(encoding="utf-8"))
            documents = [doc for doc in yaml.safe_load_all(text) if isinstance(doc, dict)]
            if "-nodepool-" in path.name:
                node_pools = [doc for doc in documents if doc.get("kind") == "NodePool"]
                if not node_pools:
                    templated.append(path.name)
                for doc in node_pools:
                    requirements = {
                        item["key"]: tuple(item.get("values", ()))
                        for item in doc["spec"]["template"]["spec"]["requirements"]
                    }
                    families = requirements.get(_inventory.FAMILY_KEY, ())
                    pools.append(
                        NodePool(
                            doc["metadata"]["name"],
                            families or requirements[_inventory.CATEGORY_KEY],
                            by_category=not families,
                        )
                    )
            services.extend(
                doc["metadata"]["name"]
                for doc in documents
                if doc.get("kind") in _inventory.SERVICE_KINDS
                and (doc.get("metadata") or {}).get("namespace") == _inventory.PLATFORM_NAMESPACE
            )
        inventory = _inventory.read_inventory(ROOT)
        assert list(inventory.node_pools) == pools
        assert list(inventory.templated_pool_manifests) == templated
        assert list(inventory.platform_services) == services
        assert pools, "the shipped manifests declare NodePools"
        assert services, "the shipped manifests declare platform services"


# ─── the drawing primitives ──────────────────────────────────────────────────


def _canvas() -> _svg.Canvas:
    return _svg.Canvas(200, title="T", description="D")


def _painted(canvas: _svg.Canvas) -> list[str]:
    """What a canvas painted, in order, without the document around it."""
    return [line.strip() for line in canvas.render(100).splitlines()[8:-1]]


class TestText:
    def test_width_grows_with_the_text_the_size_and_the_weight(self) -> None:
        assert _svg.text_width("ill", 10) < _svg.text_width("abc", 10) < _svg.text_width("MMM", 10)
        assert _svg.text_width("abc", 20) == pytest.approx(2 * _svg.text_width("abc", 10))
        assert _svg.text_width("abc", 10, bold=True) > _svg.text_width("abc", 10)

    def test_an_unlisted_character_counts_as_a_full_em(self) -> None:
        assert _svg.text_width("→", 10) == pytest.approx(10)

    def test_monospace_is_one_advance_for_every_character(self) -> None:
        assert _svg.text_width("ill", 10, mono=True) == pytest.approx(18.3)
        assert _svg.text_width("MMM", 10, mono=True) == pytest.approx(18.3)

    def test_wrap_keeps_a_line_that_fits(self) -> None:
        assert _svg.wrap("one short line", 500, 12) == ["one short line"]

    def test_wrap_evens_out_the_lines_it_needs(self) -> None:
        """Filling leaves one word on the last line; wrapping shares the words out."""
        text = "alpha beta gamma delta epsilon"
        width = _svg.text_width("alpha beta gamma delta", 12) * _svg.FIT_MARGIN + 1
        assert _svg._fill(text, width, 12, False) == ["alpha beta gamma delta", "epsilon"]
        assert _svg.wrap(text, width, 12) == ["alpha beta gamma", "delta epsilon"]

    def test_a_word_wider_than_the_box_stays_whole(self) -> None:
        assert _svg.wrap("incompressible", 20, 12) == ["incompressible"]

    def test_wrapped_monospace_lines_fit_the_width(self) -> None:
        lines = _svg.wrap("p4d, p4de, p5, p5e, p5en, p6-b200, p6-b300", 150, 11, mono=True)
        assert len(lines) > 1
        assert all(_svg.text_width(line, 11, mono=True) * _svg.FIT_MARGIN <= 150 for line in lines)

    def test_escape_covers_markup_and_attribute_delimiters(self) -> None:
        assert _svg.escape('a<b & "c">') == "a&lt;b &amp; &quot;c&quot;&gt;"


class TestCanvas:
    def test_a_plain_rectangle_carries_only_geometry_and_fill(self) -> None:
        canvas = _canvas()
        canvas.rect(1, 2, 30.5, 40, fill="#fff")
        assert _painted(canvas) == ['<rect x="1" y="2" width="30.5" height="40" fill="#fff"/>']

    def test_a_rectangle_can_be_rounded_outlined_and_dashed(self) -> None:
        canvas = _canvas()
        canvas.rect(
            0, 0, 10, 10, fill="#fff", stroke="#000", stroke_width=1.5, radius=4, dash="6 4"
        )
        assert _painted(canvas) == [
            '<rect x="0" y="0" width="10" height="10" rx="4" fill="#fff" stroke="#000" '
            'stroke-width="1.5" stroke-dasharray="6 4"/>'
        ]

    def test_text_is_escaped_and_styled(self) -> None:
        canvas = _canvas()
        canvas.text(5, 10, "a & b")
        canvas.text(5, 10, "id", size=11, bold=True, mono=True, anchor="middle", fill="#123456")
        assert _painted(canvas) == [
            f'<text x="5" y="10" font-family="{_svg.SANS}" font-size="13" fill="{_svg.INK}">'
            "a &amp; b</text>",
            f'<text x="5" y="10" font-family="{_svg.MONO}" font-size="11" font-weight="bold" '
            'text-anchor="middle" fill="#123456">id</text>',
        ]

    def test_a_line_runs_through_its_points_to_an_arrowhead(self) -> None:
        canvas = _canvas()
        canvas.line((0, 0), (10, 0), (10, 5.25))
        assert _painted(canvas) == [
            f'<path d="M 0 0 L 10 0 L 10 5.25" fill="none" stroke="{_svg.LINE}" '
            'stroke-width="1.5" marker-end="url(#arrow)"/>'
        ]

    def test_a_line_can_be_dashed_and_headless(self) -> None:
        canvas = _canvas()
        canvas.line((0, 0), (10, 0), arrow=False, dashed=True)
        assert _painted(canvas) == [
            f'<path d="M 0 0 L 10 0" fill="none" stroke="{_svg.LINE}" stroke-width="1.5" '
            'stroke-dasharray="6 4"/>'
        ]

    def test_fit_returns_a_label_that_fits_and_names_one_that_does_not(self) -> None:
        assert _svg.Canvas.fit("ok", 100, 12) == "ok"
        with pytest.raises(
            _svg.LayoutError,
            match=r"'a label that is far too long' needs \d+ px at 12 px but its box has 40 px",
        ):
            _svg.Canvas.fit("a label that is far too long", 40, 12)

    def test_a_badge_is_a_numbered_disc_and_is_recorded(self) -> None:
        canvas = _canvas()
        canvas.badge(50, 50, 1)
        disc, number = _painted(canvas)
        assert canvas.badges == [1]
        assert disc == f'<rect x="39" y="39" width="22" height="22" rx="11" fill="{_svg.INK}"/>'
        assert 'text-anchor="middle"' in number and number.endswith(f'fill="{_svg.PAPER}">1</text>')

    def test_steps_are_numbered_from_one_without_a_gap(self) -> None:
        """The README walks through a figure by badge number, so a gap is a missing step."""
        canvas = _canvas()
        for number in (1, 2, 2, 4):
            canvas.badge(50, 50, number)
        with pytest.raises(
            _svg.LayoutError, match=r"numbered from 1 without a gap, not \[1, 2, 4\]"
        ):
            canvas.render(100)

    def test_a_group_is_a_border_a_tab_and_a_label(self) -> None:
        canvas = _canvas()
        canvas.group(10, 10, 180, 60, "Region", colour="#00a4a6", dashed=True)
        border, tab, label = _painted(canvas)
        assert 'stroke="#00a4a6"' in border and 'stroke-dasharray="6 4"' in border
        assert tab == '<rect x="10" y="10" width="22" height="22" rx="4" fill="#00a4a6"/>'
        assert label.startswith('<text x="40" y="26"') and label.endswith(">Region</text>")
        assert canvas.badges == []

    def test_a_numbered_group_puts_its_badge_before_the_label(self) -> None:
        canvas = _canvas()
        canvas.group(10, 10, 180, 60, "NodePools", colour="#000000", badge=1)
        painted = _painted(canvas)
        assert canvas.badges == [1]
        assert painted[2].startswith('<rect x="40" y="10" width="22" height="22" rx="11"')
        assert (
            painted[-1].startswith('<text x="70" y="26"') and "stroke-dasharray" not in painted[0]
        )

    def test_a_group_drawn_after_its_contents_is_painted_behind_them(self) -> None:
        canvas = _canvas()
        canvas.rect(0, 0, 5, 5, fill="#111111")
        mark = canvas.mark()
        canvas.rect(20, 20, 10, 10, fill="#222222")
        canvas.group(10, 10, 100, 60, "Late", colour="#000000", behind=mark)
        painted = _painted(canvas)
        assert [line.split(" fill=")[1][1:8] for line in (painted[0], painted[-1])] == [
            "#111111",
            "#222222",
        ]
        assert painted[3].endswith(">Late</text>")

    def test_a_tile_is_as_tall_as_its_lines(self) -> None:
        canvas = _canvas()
        assert canvas.tile(0, 0, 150, "Title", style=_svg.COMPUTE) == 31
        assert canvas.tile(0, 40, 150, "Title", ["one", "two"], style=_svg.COMPUTE) == 61

    def test_a_taller_tile_centres_its_text(self) -> None:
        canvas = _canvas()
        assert canvas.tile(0, 0, 150, "Title", ["one"], style=_svg.COMPUTE, height=66) == 66
        box, title, detail = _painted(canvas)
        assert 'height="66"' in box and f'stroke="{_svg.COMPUTE.stroke}"' in box
        assert title.startswith('<text x="14" y="30"') and detail.startswith('<text x="14" y="47"')

    def test_a_tile_carries_its_step_on_its_corner_and_its_references_on_its_top_edge(self) -> None:
        canvas = _canvas()
        canvas.tile(100, 50, 180, "Hop", ["detail"], style=_svg.NETWORK, badge=3, refs=(1, 2))
        discs = [line for line in _painted(canvas) if 'rx="11"' in line]
        assert canvas.badges == [3, 2, 1]
        assert [disc.split('"')[1] for disc in discs] == ["89", "251", "225"]
        assert {disc.split('"')[3] for disc in discs} == {"39"}

    def test_references_take_room_from_the_title(self) -> None:
        title = "A title of some length"
        width = (
            _svg.text_width(title, _svg.TITLE_SIZE, bold=True) * _svg.FIT_MARGIN + 2 * _svg.PAD + 1
        )
        _canvas().tile(0, 0, width, title, style=_svg.NETWORK)
        with pytest.raises(_svg.LayoutError, match="A title of some length"):
            _canvas().tile(0, 0, width, title, style=_svg.NETWORK, refs=(1,))

    def test_a_row_is_a_monospace_name_and_its_details(self) -> None:
        canvas = _canvas()
        height = canvas.row(
            0, 0, 190, "pool", ["g5, g6,", "g7"], style=_svg.KUBERNETES, name_width=60, mono=True
        )
        box, name, first, second = _painted(canvas)
        assert height == 42 and 'height="42"' in box
        assert name.startswith('<text x="10" y="17.5"') and 'font-weight="bold"' in name
        assert first.startswith('<text x="70" y="17.5"') and second.startswith(
            '<text x="70" y="32.5"'
        )
        assert all(_svg.MONO in line for line in (name, first, second))

    def test_a_row_refuses_a_name_wider_than_its_column(self) -> None:
        with pytest.raises(_svg.LayoutError, match="a-very-long-pool-name"):
            _canvas().row(
                0, 0, 300, "a-very-long-pool-name", ["x"], style=_svg.KUBERNETES, name_width=40
            )

    def test_a_footer_is_small_print_along_the_bottom(self) -> None:
        canvas = _canvas()
        canvas.footer(100, "small print")
        assert _painted(canvas) == [
            f'<text x="16" y="88" font-family="{_svg.SANS}" font-size="10" fill="{_svg.FAINT}">'
            "small print</text>"
        ]
        with pytest.raises(_svg.LayoutError, match="small print small print"):
            canvas.footer(100, "small print " * 20)

    def test_render_is_a_standalone_document_with_a_title_and_a_description(self) -> None:
        canvas = _svg.Canvas(200, title="Regions & clusters", description='The "what"')
        root = ET.fromstring(canvas.render(120.5))
        assert root.tag == f"{SVG_NS}svg"
        assert (root.get("width"), root.get("height")) == ("200", "120.5")
        assert root.get("viewBox") == "0 0 200 120.5"
        assert root.get("aria-labelledby") == "title desc"
        assert root.findtext(f"{SVG_NS}title") == "Regions & clusters"
        assert root.findtext(f"{SVG_NS}desc") == 'The "what"'
        background = root.findall(f"{SVG_NS}rect")[0]
        assert (background.get("width"), background.get("height")) == ("200", "120.5")


# ─── the figures ─────────────────────────────────────────────────────────────

FIGURE_FILES = (_multi_region.FILE, _regional.FILE, _security.FILE)


def _render_all(root: Path) -> dict[str, str]:
    return {path.name: content for path, content in reference.expected_outputs(root).items()}


@pytest.fixture(scope="module")
def figures() -> dict[str, str]:
    """The three figures as the real repository draws them."""
    return _render_all(ROOT)


def _texts(svg: str) -> list[str]:
    return [element.text or "" for element in ET.fromstring(svg).iter(f"{SVG_NS}text")]


def _badges(svg: str) -> list[int]:
    """The numbers on a figure's badges: white text centred on a disc."""
    return [
        int(element.text or "")
        for element in ET.fromstring(svg).iter(f"{SVG_NS}text")
        if element.get("fill") == _svg.PAPER and element.get("text-anchor") == "middle"
    ]


class TestFigures:
    def test_the_catalogue_is_three_figures_under_images(self, figures: dict[str, str]) -> None:
        assert sorted(figures) == sorted(FIGURE_FILES)
        assert {path.parent for path in reference.expected_outputs(ROOT)} == {ROOT / "images"}

    @pytest.mark.parametrize("name", FIGURE_FILES)
    def test_a_figure_satisfies_the_svg_content_policy_within_its_size_limit(
        self, figures: dict[str, str], name: str
    ) -> None:
        svg = figures[name].encode("utf-8")
        parser = svg_policy._PolicyParser(Path(name), "https://example.test/site/")
        parser.feed(svg)
        assert parser.element_count > 50
        assert parser.link_count == 0
        assert len(svg) <= svg_policy.SVG_POLICIES[Path("images") / name].max_bytes

    @pytest.mark.parametrize("name", FIGURE_FILES)
    def test_a_figure_is_titled_described_and_says_how_to_regenerate_it(
        self, figures: dict[str, str], name: str
    ) -> None:
        root = ET.fromstring(figures[name])
        assert root.findtext(f"{SVG_NS}title")
        assert len(root.findtext(f"{SVG_NS}desc") or "") > 100
        assert reference.REGENERATION_COMMAND in _texts(figures[name])[-1]

    @pytest.mark.parametrize("name", FIGURE_FILES)
    def test_the_steps_of_a_figure_are_numbered_without_gaps(
        self, figures: dict[str, str], name: str
    ) -> None:
        numbers = set(_badges(figures[name]))
        assert numbers == set(range(1, max(numbers) + 1))

    def test_drawing_twice_gives_the_same_bytes(self, figures: dict[str, str]) -> None:
        assert _render_all(ROOT) == figures


class TestMultiRegionFigure:
    def test_every_region_has_a_load_balancer_and_a_cluster(self, figures: dict[str, str]) -> None:
        texts = _texts(figures[_multi_region.FILE])
        badges = _badges(figures[_multi_region.FILE])
        assert texts.count("Region") == _multi_region.REGIONS
        assert texts.count("Application Load Balancer") == _multi_region.REGIONS
        assert texts.count("Amazon EKS Auto Mode") == _multi_region.REGIONS
        assert badges.count(7) == badges.count(8) == _multi_region.REGIONS

    def test_what_the_regions_share_is_drawn_once(self, figures: dict[str, str]) -> None:
        texts = _texts(figures[_multi_region.FILE])
        assert [texts.count(title) for title, _, _ in _multi_region.SHARED_STATE] == [1] * len(
            _multi_region.SHARED_STATE
        )


class TestRegionalFigure:
    def test_every_node_pool_and_platform_service_of_the_manifests_is_named(
        self, figures: dict[str, str]
    ) -> None:
        inventory = _inventory.read_inventory(ROOT)
        texts = _texts(figures[_regional.FILE])
        expected = [
            *(name for name, _ in _regional.BUILT_IN_POOLS),
            *(pool.name for pool in inventory.node_pools),
            *inventory.platform_services,
        ]
        assert [name for name in expected if texts.count(name) != 1] == []

    def test_a_pool_row_lists_the_instances_its_manifest_allows(self, repo: Path) -> None:
        _manifest(
            repo, "45-nodepool-cpu.yaml", _pool("cpu-pool", "c", "m", key=_inventory.CATEGORY_KEY)
        )
        texts = _texts(_regional.render(_inventory.read_inventory(repo)))
        assert "g5, g6" in texts
        assert "c, m (instance categories)" in texts

    def test_a_new_node_pool_adds_a_row(self, repo: Path) -> None:
        before = _regional.render(_inventory.read_inventory(repo))
        _manifest(repo, "41-nodepool-new.yaml", _pool("brand-new-pool", "g7"))
        after = _regional.render(_inventory.read_inventory(repo))
        assert "brand-new-pool" not in _texts(before)
        assert "brand-new-pool" in _texts(after)
        assert after.count("<rect ") == before.count("<rect ") + 1

    def test_a_long_instance_list_wraps_inside_its_row(self, repo: Path) -> None:
        families = [f"family{number}" for number in range(12)]
        _manifest(repo, "42-nodepool-many.yaml", _pool("many-pool", *families))
        texts = _texts(_regional.render(_inventory.read_inventory(repo)))
        lines = [text for text in texts if "family" in text]
        assert len(lines) == 2
        assert lines[0].endswith(",")
        assert " ".join(lines).split(", ") == families

    def test_a_templated_manifest_is_drawn_as_the_row_that_describes_it(self, repo: Path) -> None:
        manifest, (name, detail) = next(iter(_regional.TEMPLATED_POOLS.items()))
        _manifest(repo, manifest, "# rendered at deploy time\n")
        texts = _texts(_regional.render(_inventory.read_inventory(repo)))
        assert name in texts and detail in texts

    def test_a_templated_manifest_nobody_described_stops_generation(self, repo: Path) -> None:
        _manifest(repo, "49-nodepool-mystery.yaml", "# rendered at deploy time\n")
        with pytest.raises(
            InventoryError, match=r"49-nodepool-mystery\.yaml holds no NodePool .* TEMPLATED_POOLS"
        ):
            _regional.render(_inventory.read_inventory(repo))

    def test_a_platform_service_nobody_described_stops_generation(self, repo: Path) -> None:
        _manifest(repo, "35-new-service.yaml", _workload("brand-new-service"))
        with pytest.raises(InventoryError, match="says what brand-new-service does"):
            _regional.render(_inventory.read_inventory(repo))

    def test_a_storage_manifest_nobody_described_stops_generation(self, repo: Path) -> None:
        _manifest(repo, "29-storage-tape.yaml", "kind: StorageClass\n")
        with pytest.raises(
            InventoryError, match=r"29-storage-tape\.yaml: add a box to STORAGE_BOXES"
        ):
            _regional.render(_inventory.read_inventory(repo))

    def test_every_entry_kept_by_hand_still_names_something_in_the_manifests(self) -> None:
        """A note, a templated row or a storage entry for a manifest that is gone is dead text."""
        inventory = _inventory.read_inventory(ROOT)
        described = {name for _, manifests in _regional.STORAGE_BOXES for name in manifests}
        assert set(_regional.SERVICE_NOTES) == set(inventory.platform_services)
        assert set(_regional.TEMPLATED_POOLS) == set(inventory.templated_pool_manifests)
        assert described | set(_regional.STORAGE_NOT_DRAWN) == set(inventory.storage_manifests)
        assert described.isdisjoint(_regional.STORAGE_NOT_DRAWN)


class TestSecurityFigure:
    def test_the_controls_are_drawn_in_order_and_each_acts_on_some_hop(
        self, figures: dict[str, str]
    ) -> None:
        hops = (*_security.GLOBAL_PATH, *_security.REGIONAL_PATH, *_security.SHARED_PATH)
        texts = _texts(figures[_security.FILE])
        positions = [texts.index(control.title) for control in _security.CONTROLS]
        assert positions == sorted(positions)
        assert {number for hop in hops for number in hop.controls} == set(
            range(1, len(_security.CONTROLS) + 1)
        )

    def test_both_paths_meet_at_the_load_balancer(self, figures: dict[str, str]) -> None:
        texts = _texts(figures[_security.FILE])
        assert [texts.count(hop.title) for hop in _security.SHARED_PATH] == [1] * len(
            _security.SHARED_PATH
        )
        assert texts.index(_security.GLOBAL_PATH[-1].title) < texts.index(
            _security.SHARED_PATH[0].title
        )
        assert texts.index(_security.REGIONAL_PATH[-1].title) < texts.index(
            _security.SHARED_PATH[0].title
        )


# ─── the catalogue contract ──────────────────────────────────────────────────


class TestContract:
    def test_the_committed_figures_are_current(self) -> None:
        assert reference.reference_contract_issues(ROOT) == []

    def test_writing_creates_the_figures_once(self, repo: Path) -> None:
        assert reference.write_outputs(repo) == [f"images/{name}" for name in sorted(FIGURE_FILES)]
        assert reference.write_outputs(repo) == []
        assert reference.reference_contract_issues(repo) == []

    def test_a_missing_and_an_edited_figure_are_named_with_the_command_that_fixes_them(
        self, repo: Path
    ) -> None:
        reference.write_outputs(repo)
        (repo / "images" / _security.FILE).unlink()
        regional = repo / "images" / _regional.FILE
        regional.write_text(
            regional.read_text(encoding="utf-8").replace("gpu-pool", "edited-by-hand"),
            encoding="utf-8",
        )
        assert reference.reference_contract_issues(repo) == [
            f"stale reference figure: images/{_regional.FILE}",
            f"missing reference figure: images/{_security.FILE}",
            f"regenerate with `{reference.REGENERATION_COMMAND}`",
        ]

    def test_a_manifest_change_makes_the_committed_figure_stale(self, repo: Path) -> None:
        reference.write_outputs(repo)
        _manifest(repo, "41-nodepool-new.yaml", _pool("new-pool", "g7"))
        assert reference.reference_contract_issues(repo) == [
            f"stale reference figure: images/{_regional.FILE}",
            f"regenerate with `{reference.REGENERATION_COMMAND}`",
        ]

    def test_a_checkout_without_manifests_is_one_issue_not_a_traceback(
        self, tmp_path: Path
    ) -> None:
        issues = reference.reference_contract_issues(tmp_path)
        assert len(issues) == 1
        assert issues[0].startswith(
            "reference figures cannot be drawn: lambda/kubectl-applier-simple/manifests holds 0"
        )

    def test_a_label_that_does_not_fit_is_reported_the_same_way(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(_regional.SERVICE_NOTES, "health-monitor", "x" * 200)
        issues = reference.reference_contract_issues(repo)
        assert len(issues) == 1
        assert issues[0].startswith("reference figures cannot be drawn: 'xxx")
        assert "shorten the label or widen the box" in issues[0]

    def test_a_manifest_that_cannot_be_read_is_reported_the_same_way(self, repo: Path) -> None:
        (repo / _inventory.MANIFESTS / "50-nodepool-directory.yaml").mkdir()
        issues = reference.reference_contract_issues(repo)
        assert len(issues) == 1
        assert issues[0].startswith("reference figures cannot be drawn: ")
        assert "50-nodepool-directory.yaml" in issues[0]


class TestCli:
    @pytest.fixture
    def checkout(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.setattr(reference, "REPO_ROOT", repo)
        return repo

    def test_writes_each_figure_then_reports_nothing_to_do(
        self, checkout: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert reference.main([]) == 0
        assert capsys.readouterr().out.splitlines() == [
            f"images/{name}: written" for name in sorted(FIGURE_FILES)
        ]
        assert reference.main([]) == 0
        assert capsys.readouterr() == ("Reference figures unchanged\n", "")

    def test_check_passes_on_current_figures(
        self, checkout: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        reference.write_outputs(checkout)
        assert reference.main(["--check"]) == 0
        assert capsys.readouterr() == ("Reference figures are current\n", "")

    def test_check_names_each_issue_exits_one_and_writes_nothing(
        self, checkout: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert reference.main(["--check"]) == 1
        out, err = capsys.readouterr()
        assert out == ""
        assert err.splitlines() == [
            *(f"ERROR: missing reference figure: images/{name}" for name in sorted(FIGURE_FILES)),
            f"ERROR: regenerate with `{reference.REGENERATION_COMMAND}`",
        ]
        assert not (checkout / "images").exists()

    def test_a_checkout_that_cannot_be_drawn_exits_two(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(reference, "REPO_ROOT", tmp_path)
        assert reference.main([]) == 2
        out, err = capsys.readouterr()
        assert out == ""
        assert err.startswith("ERROR: lambda/kubectl-applier-simple/manifests holds 0 NodePools")

    def test_the_script_checks_the_repository_without_site_packages(self) -> None:
        result = subprocess.run(
            [sys.executable, "-S", "diagrams/reference_diagrams/generate.py", "--check"],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        assert (result.returncode, result.stdout, result.stderr) == (
            0,
            "Reference figures are current\n",
            "",
        )


# ─── the documents that embed the figures ────────────────────────────────────


def _architecture_overview() -> str:
    """The README from its architecture figures to the start of the feature list."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    return readme.split("\n## Architecture Overview\n", 1)[1].split("\n## Key Features\n", 1)[0]


def _ordered_lists(markdown: str) -> list[list[str]]:
    """The top-level numbered lists of ``markdown``, each as its items' first lines."""
    lists: list[list[str]] = []
    for line in markdown.splitlines():
        item = re.fullmatch(r"(\d+)\. (.+)", line)
        if item is None:
            continue
        if item[1] == "1":
            lists.append([])
        lists[-1].append(item[2])
    return lists


class TestDocuments:
    def test_the_readme_and_the_wiki_embed_exactly_these_figures(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        wiki = (ROOT / "wiki_source" / "how-it-works.md").read_text(encoding="utf-8")
        in_readme = re.findall(r'<img src="images/(gco-architecture-[a-z-]+\.svg)"', readme)
        in_wiki = re.findall(r"\]\(assets/images/(gco-architecture-[a-z-]+\.svg)\)", wiki)
        assert in_readme == list(FIGURE_FILES)
        assert in_wiki == list(FIGURE_FILES)

    def test_each_figure_has_as_many_steps_as_the_list_beside_it_in_the_readme(
        self, figures: dict[str, str]
    ) -> None:
        """The README walks through each figure by badge number, so the counts must agree.

        The architecture overview holds three numbered lists, in the order of
        the figures: the multi-Region workflow, the regional architecture and
        the security controls.
        """
        lists = _ordered_lists(_architecture_overview())
        assert [len(items) for items in lists] == [
            max(_badges(figures[name])) for name in FIGURE_FILES
        ]

    def test_the_security_figure_names_the_controls_as_the_readme_does(self) -> None:
        controls = _ordered_lists(_architecture_overview())[2]
        names = [re.findall(r"\*\*(.+?)\*\*", control)[0] for control in controls]
        without_links = [re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", name) for name in names]
        assert without_links == [control.title for control in _security.CONTROLS]

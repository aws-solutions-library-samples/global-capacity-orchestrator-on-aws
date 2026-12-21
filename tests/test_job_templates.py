"""Job template rendering in gco/job_templates.py: the parameter order and the placeholder substitution the template API and `gco templates run --auto-region` share.

``template_parameters`` merges a template's defaults, the caller's overrides
and the job name, in that order. ``apply_template_parameters`` replaces every
``{{ key }}`` in a manifest's strings, verbatim and in one pass, so a value
cannot add structure to the manifest. The API route renders with both
(tests/test_manifest_api_new_endpoints.py drives it), and the CLI renders the
same way to read a template's GPUs and HyperPod routing before it ranks the
Regions (tests/test_cli_queue_templates_webhooks.py). The last test keeps the
module importable without FastAPI or the Kubernetes client, which is why it
exists.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from gco.job_templates import apply_template_parameters, template_parameters

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestTemplateParameters:
    def test_overrides_win_over_defaults_and_the_job_name_over_both(self):
        parameters = template_parameters(
            {"image": "default:1", "gpus": "1", "name": "from-defaults"},
            {"gpus": "4", "name": "from-overrides"},
            "my-job",
        )
        assert parameters == {"image": "default:1", "gpus": "4", "name": "my-job"}

    @pytest.mark.parametrize(
        ("defaults", "overrides"), [(None, None), ({}, None), (None, {}), ({}, {})]
    )
    def test_a_template_without_parameters_still_has_the_job_name(self, defaults, overrides):
        assert template_parameters(defaults, overrides, "my-job") == {"name": "my-job"}

    def test_the_inputs_are_left_as_they_were(self):
        defaults = {"gpus": "1"}
        overrides = {"gpus": "2"}
        template_parameters(defaults, overrides, "my-job")
        assert defaults == {"gpus": "1"}
        assert overrides == {"gpus": "2"}


class TestApplyTemplateParameters:
    def test_basic_substitution(self):
        manifest = {"metadata": {"name": "{{ job_name }}"}}
        result = apply_template_parameters(manifest, {"job_name": "my-job"})
        assert result["metadata"]["name"] == "my-job"

    def test_multiple_parameters(self):
        manifest = {
            "metadata": {"name": "{{ name }}", "namespace": "{{ ns }}"},
            "spec": {"image": "{{ image }}"},
        }
        params = {"name": "my-job", "ns": "gco-jobs", "image": "nginx:latest"}
        result = apply_template_parameters(manifest, params)
        assert result["metadata"]["name"] == "my-job"
        assert result["metadata"]["namespace"] == "gco-jobs"
        assert result["spec"]["image"] == "nginx:latest"

    def test_no_match_leaves_template(self):
        manifest = {"metadata": {"name": "{{ job_name }}"}}
        result = apply_template_parameters(manifest, {"other_key": "value"})
        assert result["metadata"]["name"] == "{{ job_name }}"

    def test_whitespace_variants(self):
        manifest = {"a": "{{key}}", "b": "{{  key  }}"}
        result = apply_template_parameters(manifest, {"key": "val"})
        assert result["a"] == "val"
        assert result["b"] == "val"

    def test_numeric_value(self):
        manifest = {"spec": {"replicas": "{{ count }}"}}
        result = apply_template_parameters(manifest, {"count": 3})
        assert result["spec"]["replicas"] == "3"

    def test_empty_parameters(self):
        manifest = {"metadata": {"name": "static"}}
        result = apply_template_parameters(manifest, {})
        assert result["metadata"]["name"] == "static"
        assert result is not manifest

    @pytest.mark.parametrize(
        "value",
        ['say "hi"', "C:\\path\\to", "\\1 and \\g<0>", "line\nbreak"],
        ids=["quotes", "backslashes", "regex-group-syntax", "newline"],
    )
    def test_a_value_is_inserted_verbatim(self, value):
        """Substitution used to run re.sub over the manifest's JSON text, so a
        quote broke the JSON and a backslash broke the regex replacement (a
        500 from create-job-from-template either way)."""
        manifest = {"spec": {"args": ["--message={{ msg }}"]}}
        result = apply_template_parameters(manifest, {"msg": value})
        assert result["spec"]["args"] == [f"--message={value}"]

    def test_a_value_cannot_add_structure_to_the_manifest(self):
        """A parameter is text inside its string, never JSON spliced into the manifest."""
        manifest = {"spec": {"containers": [{"name": "main", "image": "{{ image }}"}]}}
        injected = 'busybox", "securityContext": {"privileged": true}, "x": "'
        result = apply_template_parameters(manifest, {"image": injected})
        assert result["spec"]["containers"] == [{"name": "main", "image": injected}]

    def test_placeholders_in_keys_are_substituted_and_values_are_not_re_expanded(self):
        manifest = {"metadata": {"labels": {"{{ key }}": "{{ first }}"}}, "spec": {"replicas": 2}}
        result = apply_template_parameters(
            manifest, {"key": "team", "first": "{{ second }}", "second": "never"}
        )
        assert result == {"metadata": {"labels": {"team": "{{ second }}"}}, "spec": {"replicas": 2}}
        # The template itself is left as it was.
        assert manifest["metadata"]["labels"] == {"{{ key }}": "{{ first }}"}

    def test_a_gpu_count_placeholder_renders_to_a_quantity_the_placement_reads(self):
        """What `gco templates run --auto-region` relies on: the rendered request is countable."""
        from cli.capacity import manifest_placement

        template = {
            "kind": "Job",
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {"name": "t", "resources": {"limits": {"nvidia.com/gpu": "{{ gpus }}"}}}
                        ]
                    }
                }
            },
        }
        assert manifest_placement([template]).gpu_count == 0
        rendered = apply_template_parameters(
            template, template_parameters({"gpus": 1}, {"gpus": "4"}, "j")
        )
        assert manifest_placement([rendered]).gpu_count == 4


def test_the_module_imports_without_the_service_dependencies():
    """The CLI imports it; FastAPI, pydantic and the Kubernetes client must stay out of it."""
    script = (
        "import sys\n"
        "import gco.job_templates\n"
        "heavy = sorted(name for name in ('fastapi', 'pydantic', 'kubernetes') if name in sys.modules)\n"
        "print(','.join(heavy))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        cwd=PROJECT_ROOT,
        check=True,
    )
    assert result.stdout.strip() == ""

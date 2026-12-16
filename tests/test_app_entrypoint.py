"""Covers ``app.py``, the CDK application entry point. `app.py`, the CDK entry
point `cdk synth`/`cdk deploy` execute — runs `main()` for real (a full
in-process synth into `tmp_path`, the repository `cdk.json` context supplied
the way the CDK CLI does, Docker image assets stubbed) and pins the stack graph
it builds: global → API Gateway → one regional stack plus one regional API
bridge per configured region → monitoring, with the optional analytics stack
constructed only when `analytics_environment.enabled` is set and the API
Gateway stack then depending on it; the `tags` context applied to every stack;
only the global stack carrying the `SO9707` solution identifier;
`CDK_DEFAULT_ACCOUNT` unset leaving stacks environment-agnostic and set making
them account-specific; the X-Ray `LambdaTracingAspect`, the
`LambdaLogRetentionAspect` with the cdk.json `cloudwatch_logs` retention, the
`LambdaPermissionOrderAspect` and the five cdk-nag rule packs registered at
the app scope, the configured retention reaching every function's default log
group in every stack (the analytics stack's too) except the stack's
LogRetention function, every function's permissions chained one after another;
and a second
synth into the same output directory, which reuses copies the first left
owner-only, publishing every staged copy with git's directory modes and
removing the zips cached from them. Also unit-tests the aspects themselves
(every `AWS::Lambda::Function` gains `TracingConfig: Active`; every function,
`aws_lambda.CfnFunction` or plain `CfnResource` such as S3 auto-delete's
handler, that logs to its default group gets one `LogRetention`, a function
with a group of its own none, a second aspect instance adds nothing; each
`AWS::Lambda::Permission` depends on the previous one for the same function
in the same stack, with logical IDs and properties unchanged; other constructs
are untouched).

``app.py::main`` is what ``cdk synth`` / ``cdk deploy`` execute: it builds the
global, API Gateway, per-region regional and bridge, monitoring and (optional)
analytics stacks, wires their deployment order, applies the ``tags`` context,
resolves ``CDK_DEFAULT_ACCOUNT`` into every stack's environment, registers the
X-Ray tracing aspect plus the cdk-nag rule packs, and synthesizes. The tests
here run that function for real — a full in-process synth into ``tmp_path`` —
and pin the stack graph it produces. Whether the synthesized templates pass the
rule packs is the business of ``tests/test_nag_compliance.py``; this suite only
pins the wiring.

``main()`` constructs a bare ``cdk.App()`` with no arguments, which would write
the cloud assembly into a temporary directory of CDK's choosing and read no
context, so ``app.py``'s ``cdk`` module reference is swapped for a proxy whose
``App`` injects an ``outdir`` under ``tmp_path`` and the context the test wants.
Everything else on the proxy is the real ``aws_cdk``. Two seams keep the run
offline — the Docker image asset (no container daemon under pytest, as in every
other regional-stack suite) and the regional stack's credentialed EC2
Availability-Zone lookup — and ``boto3.client`` is replaced with a raiser so
nothing else can reach AWS. See :func:`_run_main`.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any
from unittest.mock import patch

import aws_cdk as cdk
import pytest
from aws_cdk import assertions, aws_apigateway, aws_iam, aws_lambda, aws_logs, aws_s3

import app as app_module
from gco.stacks import log_retention

ROOT = Path(__file__).resolve().parents[1]

# Context override that enables the optional analytics environment (the same
# shape the cdk-nag and synthesis matrices use).
_ANALYTICS_CONTEXT: dict[str, Any] = {
    "analytics_environment": {"enabled": True, "hyperpod": {"enabled": False}},
}


class _CdkProxy:
    """``aws_cdk`` as seen by ``app.py``, with ``App`` bound to a known outdir/context."""

    def __init__(self, *, outdir: Path, context: dict[str, Any] | None) -> None:
        self._outdir = outdir
        self._context = context
        self.apps: list[cdk.App] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(cdk, name)

    def App(self) -> cdk.App:
        """Stand in for the ``cdk.App`` class ``main()`` instantiates (hence the name)."""
        app = cdk.App(outdir=str(self._outdir), context=self._context)
        self.apps.append(app)
        return app


def _cdk_json_context(overrides: dict[str, Any]) -> dict[str, Any]:
    """The repository's ``cdk.json`` context with ``overrides`` merged in.

    ``cdk synth`` hands ``app.py`` everything under ``cdk.json``'s ``context``
    — the deployment configuration *and* the CDK feature flags (for example
    ``@aws-cdk/aws-ec2:restrictDefaultSecurityGroup``, without which the VPC
    stacks fail the rule packs). Mapping values are merged one level deep so a
    partial override keeps its siblings, mirroring ``tests/test_nag_compliance``.
    """
    context: dict[str, Any] = dict(json.loads((ROOT / "cdk.json").read_text())["context"])
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(context.get(key), dict):
            context[key] = {**context[key], **value}
        else:
            context[key] = value
    return context


def _run_main(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    overrides: dict[str, Any],
    account: str | None = None,
) -> cdk.App:
    """Run ``app.main()`` with its assembly written under ``tmp_path``; return the app.

    Two seams keep this offline. ``DockerImageAsset`` is stubbed (no container
    daemon), and ``GCORegionalStack._resolve_unsupported_az_names`` — the one
    AWS call a *credentialed* synth makes, an EC2 AZ-ID-to-name lookup that the
    regional stack performs only when ``CDK_DEFAULT_ACCOUNT`` is set — returns
    an empty list. Without that, setting the variable to exercise
    account-specific rendering would reach EC2 and fail wherever credentials
    are absent (which is CI). The exclusion logic behind that lookup is covered
    by ``tests/test_regional_stack.py``; ``boto3.client`` is replaced with a
    raiser here so any other attempt to reach AWS during synthesis fails loudly
    rather than depending on the developer's credentials.
    """
    from gco.stacks.regional_stack import GCORegionalStack

    monkeypatch.chdir(ROOT)
    if account is None:
        monkeypatch.delenv("CDK_DEFAULT_ACCOUNT", raising=False)
    else:
        monkeypatch.setenv("CDK_DEFAULT_ACCOUNT", account)
    proxy = _CdkProxy(outdir=tmp_path / "cdk.out", context=_cdk_json_context(overrides))
    monkeypatch.setattr(app_module, "cdk", proxy)

    def _no_aws(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"synthesis must not construct an AWS client: {args} {kwargs}")

    with (
        patch("gco.stacks.regional.images.ecr_assets.DockerImageAsset") as mock_docker,
        patch.object(GCORegionalStack, "_resolve_unsupported_az_names", return_value=[]),
        patch("boto3.client", _no_aws),
    ):
        mock_docker.return_value.image_uri = (
            "123456789012.dkr.ecr.us-east-1.amazonaws.com/test:latest"
        )
        app_module.main()
    (app,) = proxy.apps
    return app


def _stacks(app: cdk.App) -> dict[str, cdk.Stack]:
    return {child.node.id: child for child in app.node.children if isinstance(child, cdk.Stack)}


def _depends_on(stack: cdk.Stack) -> set[str]:
    return {dependency.node.id for dependency in stack.dependencies}


def _regions(app: cdk.App) -> dict[str, Any]:
    return app_module.ConfigLoader(app).get_deployment_regions()


class TestLambdaTracingAspect:
    def test_every_lambda_function_gets_active_tracing(self) -> None:
        """Provider-framework functions the app never creates directly are traced too."""
        stack = cdk.Stack(cdk.App(), "s")
        function = aws_lambda.CfnFunction(
            stack, "Fn", code={"zip_file": "pass"}, role="arn:aws:iam::123456789012:role/r"
        )
        assert function.tracing_config is None

        app_module.LambdaTracingAspect().visit(function)

        assert function.tracing_config.mode == "Active"
        assertions.Template.from_stack(stack).has_resource_properties(
            "AWS::Lambda::Function", {"TracingConfig": {"Mode": "Active"}}
        )

    def test_other_constructs_are_left_alone(self) -> None:
        """The aspect visits every node; only ``AWS::Lambda::Function`` is touched."""
        stack = cdk.Stack(cdk.App(), "s")
        cdk.CfnResource(stack, "Bucket", type="AWS::S3::Bucket")

        app_module.LambdaTracingAspect().visit(stack)
        app_module.LambdaTracingAspect().visit(stack.node.find_child("Bucket"))

        assert assertions.Template.from_stack(stack).to_json()["Resources"] == {
            "Bucket": {"Type": "AWS::S3::Bucket"}
        }


def _default_group(logical_id: str) -> dict[str, Any]:
    """The ``LogGroupName`` of a ``LogRetention`` for a function's default log group."""
    return {"Fn::Join": ["", ["/aws/lambda/", {"Ref": logical_id}]]}


def _log_retentions(resources: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        resource["Properties"]
        for resource in resources.values()
        if resource["Type"] == "Custom::LogRetention"
    ]


class TestLambdaLogRetentionAspect:
    @staticmethod
    def _synth(build: Any, *, instances: int = 1) -> dict[str, Any]:
        """The resources of one stack ``build`` fills, after ``instances`` aspects ran."""
        app = cdk.App()
        stack = cdk.Stack(app, "s", env=cdk.Environment(region="us-east-1"))
        build(stack)
        for _ in range(instances):
            cdk.Aspects.of(app).add(app_module.LambdaLogRetentionAspect(90))
        resources: dict[str, Any] = assertions.Template.from_stack(stack).to_json()["Resources"]
        return resources

    @staticmethod
    def _functions(stack: cdk.Stack) -> None:
        """A function of each kind: L1, plain CfnResource, log format only, own group."""
        role = "arn:aws:iam::123456789012:role/r"
        aws_lambda.CfnFunction(stack, "L1", code={"zip_file": "pass"}, role=role)
        cdk.CfnResource(stack, "Plain", type="AWS::Lambda::Function", properties={"Role": role})
        aws_lambda.CfnFunction(
            stack,
            "FormatOnly",
            code={"zip_file": "pass"},
            role=role,
            logging_config=aws_lambda.CfnFunction.LoggingConfigProperty(log_format="JSON"),
        )
        aws_lambda.Function(
            stack,
            "OwnGroup",
            code=aws_lambda.Code.from_inline("def handler(event, context): pass"),
            handler="index.handler",
            runtime=aws_lambda.Runtime.PYTHON_3_13,
            log_group=aws_logs.LogGroup(stack, "Group"),
        )

    def test_every_function_logging_to_its_default_group_gets_one_log_retention(self) -> None:
        resources = self._synth(self._functions)
        retentions = _log_retentions(resources)
        assert sorted(json.dumps(r["LogGroupName"]) for r in retentions) == sorted(
            json.dumps(_default_group(logical_id)) for logical_id in ("L1", "Plain", "FormatOnly")
        )
        assert {(r["RetentionInDays"], r["RemovalPolicy"]) for r in retentions} == {(90, "destroy")}

    def test_the_log_retention_function_gets_none_and_nothing_recurses(self) -> None:
        """Its own group gets a one-day retention from CDK's handler instead."""
        resources = self._synth(self._functions)
        [provider] = [
            logical_id
            for logical_id, resource in resources.items()
            if resource["Type"] == "AWS::Lambda::Function"
            and logical_id.startswith(log_retention.LOG_RETENTION_PROVIDER_ID)
        ]
        assert _default_group(provider) not in [
            r["LogGroupName"] for r in _log_retentions(resources)
        ]
        assert len(_log_retentions(resources)) == 3

    def test_a_second_instance_adds_nothing(self) -> None:
        resources = self._synth(self._functions, instances=2)
        assert len(_log_retentions(resources)) == 3

    def test_cdk_custom_resource_handlers_are_covered(self) -> None:
        """S3 auto-delete's handler is a plain CfnResource aws-cdk-lib builds."""

        def bucket(stack: cdk.Stack) -> None:
            aws_s3.Bucket(
                stack,
                "Bucket",
                removal_policy=cdk.RemovalPolicy.DESTROY,
                auto_delete_objects=True,
            )

        resources = self._synth(bucket)
        [handler] = [
            logical_id
            for logical_id, resource in resources.items()
            if resource["Type"] == "AWS::Lambda::Function"
            and logical_id.startswith("CustomS3AutoDeleteObjectsCustomResourceProviderHandler")
        ]
        assert [r["LogGroupName"] for r in _log_retentions(resources)] == [_default_group(handler)]

    def test_other_constructs_are_left_alone(self) -> None:
        resources = self._synth(
            lambda stack: cdk.CfnResource(stack, "Bucket", type="AWS::S3::Bucket")
        )
        assert resources == {"Bucket": {"Type": "AWS::S3::Bucket"}}

    def test_cross_region_export_functions_are_covered_after_cdk_creates_them(self) -> None:
        """CDK adds the export writer and reader while resolving references, after Aspects.

        ``add_app_aspects`` registers ``LateLambdaLogRetention``, which runs
        the aspect once more when CDK validates the tree; the functions the
        aspect already covered gain nothing.
        """
        app = cdk.App()
        producer = cdk.Stack(app, "producer", env=cdk.Environment(region="us-east-1"))
        consumer = cdk.Stack(
            app,
            "consumer",
            env=cdk.Environment(region="us-east-2"),
            cross_region_references=True,
        )
        queue = cdk.CfnResource(producer, "Queue", type="AWS::SQS::Queue")
        cdk.CfnOutput(consumer, "QueueName", value=queue.get_att("QueueName").to_string())
        aws_lambda.CfnFunction(
            producer, "Fn", code={"zip_file": "pass"}, role="arn:aws:iam::123456789012:role/r"
        )
        config = app_module.ConfigLoader.from_context(_cdk_json_context({}))
        app_module.add_app_aspects(app, config)

        handlers: dict[str, str] = {}
        for stack, prefix in (
            (producer, "CustomCrossRegionExportWriterCustomResourceProviderHandler"),
            (consumer, "CustomCrossRegionExportReaderCustomResourceProviderHandler"),
        ):
            resources = assertions.Template.from_stack(stack).to_json()["Resources"]
            [handler] = [
                logical_id
                for logical_id, resource in resources.items()
                if resource["Type"] == "AWS::Lambda::Function" and logical_id.startswith(prefix)
            ]
            handlers[stack.stack_name] = handler
            names = [r["LogGroupName"] for r in _log_retentions(resources)]
            assert names.count(_default_group(handler)) == 1
            if stack is producer:
                assert names.count(_default_group("Fn")) == 1
        assert set(handlers) == {"producer", "consumer"}


def _permission_chains(resources: dict[str, Any]) -> dict[str, list[list[str]]]:
    """Each function's permissions, as chains of ``DependsOn`` between them.

    A chain starts at a permission that waits for none of the function's
    others and follows the one permission that waits for it. A function whose
    permissions CloudFormation changes one at a time has exactly one chain
    holding every permission.
    """
    permissions = {
        logical_id: resource
        for logical_id, resource in resources.items()
        if resource["Type"] == "AWS::Lambda::Permission"
    }
    by_function: dict[str, list[str]] = {}
    for logical_id, resource in permissions.items():
        function = json.dumps(resource["Properties"]["FunctionName"], sort_keys=True)
        by_function.setdefault(function, []).append(logical_id)
    chains: dict[str, list[list[str]]] = {}
    for function, members in by_function.items():
        waits_for = {
            member: [d for d in permissions[member].get("DependsOn", []) if d in members]
            for member in members
        }
        followers: dict[str, list[str]] = {member: [] for member in members}
        for member, before in waits_for.items():
            for earlier in before:
                followers[earlier].append(member)
        found = []
        for head in (member for member, before in waits_for.items() if not before):
            chain = [head]
            while len(followers[chain[-1]]) == 1 and len(waits_for[followers[chain[-1]][0]]) == 1:
                chain.append(followers[chain[-1]][0])
            found.append(chain)
        chains[function] = found
    return chains


class TestLambdaPermissionOrderAspect:
    @staticmethod
    def _api(stack: cdk.Stack, methods: dict[str, tuple[str, ...]]) -> list[aws_lambda.Function]:
        """A REST API with one Lambda proxy integration per function, on the given methods."""
        functions = []
        api = aws_apigateway.RestApi(stack, "Api")
        for name, verbs in methods.items():
            function = aws_lambda.Function(
                stack,
                name,
                code=aws_lambda.Code.from_inline("def handler(event, context): pass"),
                handler="index.handler",
                runtime=aws_lambda.Runtime.PYTHON_3_13,
            )
            resource = api.root.add_resource(name.lower()).add_resource("{proxy+}")
            integration = aws_apigateway.LambdaIntegration(function, proxy=True)
            for verb in verbs:
                resource.add_method(verb, integration)
            functions.append(function)
        return functions

    def test_each_functions_permissions_wait_for_the_one_before_in_construct_order(
        self,
    ) -> None:
        """Two permissions per method (stage and test invoke), one chain per function."""
        app = cdk.App()
        stack = cdk.Stack(app, "s", env=cdk.Environment(region="us-east-1"))
        control, inference = self._api(
            stack, {"Control": ("GET", "POST", "DELETE"), "Inference": ("GET", "POST")}
        )
        control.add_permission(
            "Invoker", principal=aws_iam.ServicePrincipal("events.amazonaws.com")
        )
        cdk.Aspects.of(app).add(app_module.LambdaPermissionOrderAspect())
        resources = assertions.Template.from_stack(stack).to_json()["Resources"]

        in_construct_order: dict[str, list[str]] = {}
        for node in stack.node.find_all():
            if isinstance(node, aws_lambda.CfnPermission):
                function = json.dumps(stack.resolve(node.function_name), sort_keys=True)
                in_construct_order.setdefault(function, []).append(stack.get_logical_id(node))
        chains = _permission_chains(resources)
        assert {function: len(members) for function, members in in_construct_order.items()} == {
            json.dumps({"Fn::GetAtt": [stack.get_logical_id(fn.node.default_child), "Arn"]}): n
            for fn, n in ((control, 7), (inference, 4))
        }
        for function, members in in_construct_order.items():
            assert chains[function] == [members]

    def test_permissions_of_other_functions_and_stacks_do_not_wait_for_each_other(
        self,
    ) -> None:
        app = cdk.App()
        first = cdk.Stack(app, "first", env=cdk.Environment(region="us-east-1"))
        second = cdk.Stack(app, "second", env=cdk.Environment(region="us-east-1"))
        self._api(first, {"A": ("GET",), "B": ("GET",)})
        self._api(second, {"A": ("GET",)})
        cdk.Aspects.of(app).add(app_module.LambdaPermissionOrderAspect())

        for stack in (first, second):
            resources = assertions.Template.from_stack(stack).to_json()["Resources"]
            permissions = {
                logical_id
                for logical_id, resource in resources.items()
                if resource["Type"] == "AWS::Lambda::Permission"
            }
            for chains in _permission_chains(resources).values():
                assert len(chains) == 1 and len(chains[0]) == 2
                stage, test_invoke = chains[0]
                assert set(resources[test_invoke]["DependsOn"]) & permissions == {stage}

    def test_a_lone_permission_and_other_constructs_are_left_alone(self) -> None:
        app = cdk.App()
        stack = cdk.Stack(app, "s", env=cdk.Environment(region="us-east-1"))
        function = aws_lambda.Function(
            stack,
            "Fn",
            code=aws_lambda.Code.from_inline("def handler(event, context): pass"),
            handler="index.handler",
            runtime=aws_lambda.Runtime.PYTHON_3_13,
        )
        function.add_permission(
            "Invoker", principal=aws_iam.ServicePrincipal("events.amazonaws.com")
        )
        cdk.Aspects.of(app).add(app_module.LambdaPermissionOrderAspect())
        resources = assertions.Template.from_stack(stack).to_json()["Resources"]

        [permission] = [r for r in resources.values() if r["Type"] == "AWS::Lambda::Permission"]
        assert "DependsOn" not in permission


class TestMain:
    def test_default_config_builds_the_stack_graph_without_analytics(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Global → API Gateway → regional + bridge per region → monitoring; no analytics.

        With ``CDK_DEFAULT_ACCOUNT`` unset the stacks stay environment-agnostic,
        the ``tags`` context is applied to every stack, only the global stack
        carries the solution identifier, and the tracing aspect plus the five
        rule packs are registered at the app scope.
        """
        app = _run_main(tmp_path, monkeypatch, overrides={})
        regions = _regions(app)
        stacks = _stacks(app)

        expected = {
            "gco-global",
            "gco-api-gateway",
            "gco-monitoring",
            *(f"gco-{region}" for region in regions["regional"]),
            *(f"gco-regional-api-{region}" for region in regions["regional"]),
            *(f"gco-{region}-persistent" for region in regions["regional"]),
        }
        assert set(stacks) == expected
        assembly = app.synth()  # already synthesized by main(); returns the cached assembly
        assert {artifact.stack_name for artifact in assembly.stacks} == expected
        assert Path(assembly.directory) == tmp_path / "cdk.out"

        assert stacks["gco-global"].region == regions["global"]
        assert stacks["gco-api-gateway"].region == regions["api_gateway"]
        assert stacks["gco-monitoring"].region == regions["monitoring"]
        for region in regions["regional"]:
            assert stacks[f"gco-{region}"].region == region
            assert stacks[f"gco-regional-api-{region}"].region == region
            assert stacks[f"gco-{region}-persistent"].region == region
        assert all(cdk.Token.is_unresolved(stack.account) for stack in stacks.values())

        assert _depends_on(stacks["gco-api-gateway"]) == {"gco-global"}
        for region in regions["regional"]:
            assert _depends_on(stacks[f"gco-{region}"]) == {
                "gco-global",
                "gco-api-gateway",
                f"gco-{region}-persistent",
            }
            assert _depends_on(stacks[f"gco-regional-api-{region}"]) == {f"gco-{region}"}
            assert _depends_on(stacks[f"gco-{region}-persistent"]) == set()
        assert _depends_on(stacks["gco-monitoring"]) >= {
            f"gco-{region}" for region in regions["regional"]
        }

        tags = _cdk_json_context({})["tags"]
        assert tags  # cdk.json ships common tags; every stack must carry them
        for stack in stacks.values():
            assert stack.tags.tag_values() == tags
        assert stacks["gco-global"].template_options.description.startswith(
            f"({app_module.SOLUTION_ID}) - Guidance for EKS AutoMode Clusters"
        )
        assert not any(
            (stack.template_options.description or "").startswith(f"({app_module.SOLUTION_ID})")
            for name, stack in stacks.items()
            if name != "gco-global"
        )

        assert len(app.policy_validation_beta1) == 5
        applied = [applied.aspect for applied in cdk.Aspects.of(app).applied]
        assert any(isinstance(aspect, app_module.LambdaTracingAspect) for aspect in applied)
        [retention_aspect] = [
            aspect for aspect in applied if isinstance(aspect, app_module.LambdaLogRetentionAspect)
        ]
        assert retention_aspect.retention_days == 30
        assert any(isinstance(aspect, app_module.LambdaPermissionOrderAspect) for aspect in applied)
        # The two API stacks give functions several permissions each (two per
        # method): every function's permissions form one chain.
        chained = 0
        for artifact in assembly.stacks:
            for chains in _permission_chains(artifact.template["Resources"]).values():
                assert len(chains) == 1, (artifact.stack_name, chains)
                chained += len(chains[0]) > 1
        assert chained >= 5

    @pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
    def test_staged_copies_are_published_with_git_modes_whoever_staged_them(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An owner-only copy from an earlier synth is corrected before the CLI publishes it.

        CDK reuses the staged copy of unchanged content as it is, so the second
        synth below finds the owner-only directories this test gives the first
        synth's copies, as a synth from a ``umask 077`` shell leaves them. The
        zips cdk-assets cached from those copies go too.
        """
        _run_main(tmp_path, monkeypatch, overrides={})
        outdir = tmp_path / "cdk.out"
        copies = sorted(path for path in outdir.glob("asset.*") if path.is_dir())
        assert copies
        for copy in copies:
            for directory in (copy, *(path for path in copy.rglob("*") if path.is_dir())):
                # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
                os.chmod(directory, 0o700)
        zipped = {
            asset_id
            for manifest in outdir.glob("*.assets.json")
            for asset_id, asset in json.loads(manifest.read_text())["files"].items()
            if asset["source"].get("packaging") == "zip"
        }
        assert zipped
        (outdir / ".cache").mkdir()
        for asset_id in zipped:
            (outdir / ".cache" / f"{asset_id}.zip").write_bytes(b"zipped from an owner-only copy")

        _run_main(tmp_path, monkeypatch, overrides={})

        assert sorted(path for path in outdir.glob("asset.*") if path.is_dir()) == copies
        owner_only = [
            path
            for copy in copies
            for path in (copy, *copy.rglob("*"))
            if path.is_dir() and stat.S_IMODE(path.stat().st_mode) != 0o755
        ]
        assert owner_only == []
        assert list((outdir / ".cache").iterdir()) == []

    def test_a_cdk_json_without_the_persistent_bucket_block_builds_no_persistent_stacks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An upgraded v9.1.0 cdk.json has no ``regional_persistent_bucket`` block.

        Its upgrade runs v9.1.0's CLI, which cannot deploy a persistent stack,
        so without the block the app keeps the stack graph that release knows.
        """
        app = _run_main(tmp_path, monkeypatch, overrides={"regional_persistent_bucket": None})
        regions = _regions(app)
        stacks = _stacks(app)
        assert not [name for name in stacks if name.endswith("-persistent")]
        for region in regions["regional"]:
            assert _depends_on(stacks[f"gco-{region}"]) == {"gco-global", "gco-api-gateway"}

    def test_every_default_lambda_log_group_gets_the_configured_retention(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``cloudwatch_logs.retention_days`` reaches every stack, the analytics stack too.

        Each function that does not name a log group of its own has exactly
        one ``LogRetention`` for ``/aws/lambda/<function>``; a function that
        does has none; the stack's LogRetention function is the one exception
        (CDK's handler gives its group a one-day retention); and every
        ``LogRetention`` of every stack carries the configured period.
        """
        app = _run_main(
            tmp_path,
            monkeypatch,
            overrides={**_ANALYTICS_CONTEXT, "cloudwatch_logs": {"retention_days": 90}},
        )
        covered: dict[str, int] = {}
        for artifact in app.synth().stacks:
            resources = artifact.template["Resources"]
            retentions = _log_retentions(resources)
            assert {r["RetentionInDays"] for r in retentions} <= {90}
            named = [json.dumps(r["LogGroupName"], sort_keys=True) for r in retentions]
            for logical_id, resource in resources.items():
                if resource["Type"] != "AWS::Lambda::Function":
                    continue
                expected = (
                    0
                    if logical_id.startswith(log_retention.LOG_RETENTION_PROVIDER_ID)
                    or "LogGroup" in resource["Properties"].get("LoggingConfig", {})
                    else 1
                )
                group = json.dumps(_default_group(logical_id), sort_keys=True)
                assert named.count(group) == expected, (artifact.stack_name, logical_id)
                covered[artifact.stack_name] = covered.get(artifact.stack_name, 0) + expected
        assert covered["gco-analytics"] > 0
        assert covered["gco-global"] > 0
        assert covered["gco-monitoring"] > 0
        assert all(covered[f"gco-{region}"] > 0 for region in _regions(app)["regional"])

    def test_analytics_enabled_wires_studio_into_the_api_gateway(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The optional analytics stack is built and the API Gateway stack depends on it.

        ``CDK_DEFAULT_ACCOUNT`` makes every stack environment-specific, which is
        the rendering ``cdk deploy`` uses.
        """
        app = _run_main(tmp_path, monkeypatch, overrides=_ANALYTICS_CONTEXT, account="123456789012")
        regions = _regions(app)
        stacks = _stacks(app)

        assert "gco-analytics" in stacks
        assert stacks["gco-analytics"].region == regions["api_gateway"]
        assert _depends_on(stacks["gco-analytics"]) == {"gco-global"}
        assert _depends_on(stacks["gco-api-gateway"]) == {"gco-global", "gco-analytics"}
        assert all(stack.account == "123456789012" for stack in stacks.values())

        assembly = app.synth()
        assert "gco-analytics" in {artifact.stack_name for artifact in assembly.stacks}
        api_template = assembly.get_stack_by_name("gco-api-gateway").template
        assert any(
            resource["Type"] == "AWS::ApiGateway::Resource"
            and resource["Properties"].get("PathPart") == "studio"
            for resource in api_template["Resources"].values()
        )

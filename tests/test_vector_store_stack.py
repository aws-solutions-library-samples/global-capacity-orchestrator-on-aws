"""CDK synthesis tests for the vector-store add-on across both stacks (gated by
`vector_store.enabled`, OFF by default). GCOGlobalStack: the
`AWS::DynamoDB::GlobalTable` shape (PITR per replica, SSE, on-demand), replica
derivation (regional deployments minus the global region; explicit
`replica_regions` win and the primary is stripped), the index custom resource's
live-earned payload pins (flat CreateVectorIndexAction + same-call
AttributeDefinitions, InstallLatestAwsSdk, botocore model walk, and the absence
of any on-delete call — an index delete parks the table in `UPDATING` and
deadlocks CFN's GlobalTable replica removal into an endless
`ResourceInUseException` retry, caught live 2026-08-14 as a 2.5h wedge ending
in `DELETE_FAILED`; `RemovalPolicy.DESTROY` is pinned alongside it because
deleting the table is what removes the index), table-scoped index role,
SSM wiring (the names, and the corpus prefix, embedding model and width
`gco vector` reads, the values the ingest Lambda runs with), backup wiring,
and the ingest pipeline (prefix-filtered OBJECT_CREATED
notification, 5min/512MB function with async DLQ and env contract, write-only
role with no read-path actions). GCORegionalStack: the `{{VECTOR_STORE_*}}`
ConfigMap replacements as synth-time literals and the workload read grant on
LOCAL-region exact ARNs (`SearchVectors`/`GetItem`/`Query` +
`bedrock:InvokeModel` on the embedding model). Disabled paths carry zero
feature traces in either stack — no bucket notification, no replacements, no
grants.

CDK synthesis tests for the vector-store add-on folded into GCOGlobalStack
(gated by vector_store.enabled, OFF by default; the shared MockConfigLoader
mirrors that so unrelated stack tests keep their pre-feature templates).

The table is a TableV2 — AWS::DynamoDB::GlobalTable, not AWS::DynamoDB::Table —
so replica assertions read the Replicas list (which always includes the stack's
own region as the primary replica). TableV2 replicas require a region-bound
stack, so the enabled synths here pass an explicit env, exactly as app.py does
for the real global stack. The vector index cannot be expressed in
CloudFormation, so the index assertions target the Custom::AWS resource's
Create/Delete payloads, mirroring tests/test_mission_memory_stack.py (which
also documents the three live-earned custom-resource gotchas pinned again here:
flat action + same-call AttributeDefinitions, InstallLatestAwsSdk, and
delete-path error swallowing).
"""

import json
from unittest.mock import MagicMock, patch

import aws_cdk as cdk
from aws_cdk import assertions

from gco.stacks.global_stack import GCOGlobalStack
from tests.test_mission_memory_stack import _resolve_joins
from tests.test_regional_stack import MockConfigLoader

_ENV = cdk.Environment(account="111111111111", region="us-east-2")


class _EnabledConfig(MockConfigLoader):
    """MockConfigLoader variant with the vector store enabled.

    ``replica_regions`` stays empty, exercising the derivation default:
    follow ``deployment_regions.regional`` (us-east-1 in this mock) minus
    the global region (us-east-2, the primary).
    """

    def get_vector_store_config(self):
        return {
            "enabled": True,
            "dimensions": 1024,
            "distance_function": "COSINE",
            "embedding_model_id": "amazon.titan-embed-text-v2:0",
            "replica_regions": [],
            "corpus_prefix": "vector-corpus/",
        }


class _ExplicitReplicasConfig(_EnabledConfig):
    """Enabled variant pinning replica_regions explicitly.

    The list deliberately includes the global region to prove the
    derivation strips it: a global table cannot replicate into its own
    (primary) region.
    """

    def get_vector_store_config(self):
        config = super().get_vector_store_config()
        return {**config, "replica_regions": ["eu-west-1", "us-east-2"]}


class _CustomSettingsConfig(_EnabledConfig):
    """Enabled variant with a corpus prefix, model and width other than the defaults."""

    def get_vector_store_config(self):
        config = super().get_vector_store_config()
        return {
            **config,
            "corpus_prefix": "team-docs/",
            "embedding_model_id": "amazon.titan-embed-text-v1",
            "dimensions": 1536,
        }


def _synth(cfg, *, env=_ENV):
    app = cdk.App()
    kwargs = {"env": env} if env is not None else {}
    stack = GCOGlobalStack(app, "id", config=cfg, **kwargs)
    return assertions.Template.from_stack(stack)


#: The SSM names, after the project, of the settings ``gco vector`` reads.
_SETTING_SUFFIXES = (
    "vector-store-corpus-prefix",
    "vector-store-embedding-model-id",
    "vector-store-dimensions",
)


def _published_settings(template):
    """The value of every published SSM parameter that holds a vector-store setting."""
    return {
        res["Properties"]["Name"]: res["Properties"]["Value"]
        for res in template.find_resources("AWS::SSM::Parameter").values()
        if str(res["Properties"].get("Name", "")).rsplit("/", 1)[-1] in _SETTING_SUFFIXES
    }


def _ingest_environment(template):
    """The ingest Lambda's environment variables."""
    (function,) = [
        res
        for res in template.find_resources("AWS::Lambda::Function").values()
        if "Vector-store ingest" in str(res.get("Properties", {}).get("Description", ""))
    ]
    return function["Properties"]["Environment"]["Variables"]


def _store_tables(template):
    out = {}
    for lid, res in template.find_resources("AWS::DynamoDB::GlobalTable").items():
        name = res.get("Properties", {}).get("TableName")
        if isinstance(name, str) and name.endswith("-vector-store"):
            out[lid] = res
    return out


def _index_custom_resources(template):
    out = {}
    for lid, res in template.find_resources("Custom::AWS").items():
        create = res.get("Properties", {}).get("Create")
        if create is not None and "corpus-embedding-index" in json.dumps(create):
            out[lid] = res
    return out


class TestVectorStoreEnabled:
    def test_global_table_present_with_pitr_sse_and_no_vector_property(self):
        template = _synth(_EnabledConfig())
        tables = _store_tables(template)
        assert len(tables) == 1
        props = next(iter(tables.values()))["Properties"]
        assert props["BillingMode"] == "PAY_PER_REQUEST"
        assert props["KeySchema"] == [{"AttributeName": "doc_id", "KeyType": "HASH"}]
        assert props["SSESpecification"]["SSEEnabled"] is True
        # PITR rides per replica on a GlobalTable resource.
        for replica in props["Replicas"]:
            assert replica["PointInTimeRecoverySpecification"] == {
                "PointInTimeRecoveryEnabled": True
            }
        # CloudFormation cannot express vector indexes; if this key ever
        # appears, the custom resource should be replaced with the native
        # property and this suite rewritten.
        assert "VectorIndexes" not in props

    def test_default_replicas_follow_regional_deployments(self):
        # Mock topology: regional=[us-east-1], global=us-east-2. The
        # GlobalTable resource lists the primary (stack) region as a replica
        # too, so the expected set is exactly {primary, derived replica}.
        template = _synth(_EnabledConfig())
        props = next(iter(_store_tables(template).values()))["Properties"]
        regions = sorted(replica["Region"] for replica in props["Replicas"])
        assert regions == ["us-east-1", "us-east-2"]

    def test_configured_replicas_win_and_the_global_region_is_stripped(self):
        # replica_regions=["eu-west-1", "us-east-2"]: the explicit list
        # replaces the regional-deployments derivation, and the global
        # region entry is dropped because the primary already lives there.
        template = _synth(_ExplicitReplicasConfig())
        props = next(iter(_store_tables(template).values()))["Properties"]
        regions = sorted(replica["Region"] for replica in props["Replicas"])
        assert regions == ["eu-west-1", "us-east-2"]

    def test_vector_index_custom_resource_create_payload(self):
        template = _synth(_EnabledConfig())
        custom = _index_custom_resources(template)
        assert len(custom) == 1
        create = json.loads(_resolve_joins(next(iter(custom.values()))["Properties"]["Create"]))
        assert create["service"] == "DynamoDB"
        assert create["action"] == "updateTable"
        # The INLINE_FILTER attribute must be declared in the same
        # UpdateTable call (live-verified on mission memory; re-verified
        # against a 2019.11.21 global table in the Phase 2 spike).
        assert create["parameters"]["AttributeDefinitions"] == [
            {"AttributeName": "source", "AttributeType": "S"}
        ]
        updates = create["parameters"]["VectorIndexUpdates"]
        assert len(updates) == 1
        spec = updates[0]["Create"]
        # CreateVectorIndexAction is FLAT (the nested draft shape deploys
        # as nulls and fails; see the mission-memory suite for history).
        assert spec["IndexName"] == "corpus-embedding-index"
        assert spec["VectorAttribute"] == {"AttributeName": "embedding"}
        assert spec["Dimensions"] == 1024
        assert spec["DistanceFunction"] == "COSINE"
        assert spec["SearchSchema"] == [
            {"AttributeName": "source", "SearchSchemaElementType": "INLINE_FILTER"}
        ]
        projection = spec["Projection"]
        assert projection["ProjectionType"] == "INCLUDE"
        assert set(projection["NonKeyAttributes"]) == {
            "text",
            "source",
            "chunk_index",
            "title",
            "embedding_model_id",
        }

    def test_no_index_delete_call_so_teardown_cannot_deadlock(self):
        """Teardown must NOT delete the vector index. Live incident pin.

        UpdateTable{VectorIndexUpdates:[Delete]} returns when the call is
        accepted and leaves the table UPDATING. CFN then deletes the
        GlobalTable, whose replica removal requires ACTIVE — so it fails
        ResourceInUseException and retries forever. Caught live
        2026-08-14: ~130 refusals, table still UPDATING 2.5h later, stack
        DELETE_FAILED, every manual recovery path refused too.

        Deleting the index is also pointless: RemovalPolicy.DESTROY means
        teardown deletes the table, which removes its indexes. So the
        contract is "no Delete call at all", and it is asserted on the
        synthesized template rather than trusted to a comment.
        """
        template = _synth(_EnabledConfig())
        custom = _index_custom_resources(template)
        props = next(iter(custom.values()))["Properties"]
        assert "Delete" not in props, (
            "VectorStoreIndex must not carry an on_delete call — an index "
            "delete parks the table in UPDATING and deadlocks the "
            "GlobalTable replica removal (live 2026-08-14)"
        )

    def test_table_removal_policy_is_delete(self):
        """The premise that makes dropping the index delete safe.

        The index is only guaranteed to disappear at teardown because the
        table itself is deleted. If someone flips this to Retain, the
        index-delete question has to be reopened (with a wait-for-ACTIVE
        poller, not a bare UpdateTable).
        """
        template = _synth(_EnabledConfig())
        table = next(iter(_store_tables(template).values()))
        assert table.get("DeletionPolicy") == "Delete"
        assert table.get("UpdateReplacePolicy") == "Delete"

    def test_custom_resource_installs_a_current_sdk(self):
        """The index call must not run on the runtime's bundled SDK.

        Same live-deploy regression pinned for mission memory: a bundled
        SDK that predates vector indexes silently drops the unknown
        ``VectorIndexUpdates`` member at serialization and the create
        fails at deploy time.
        """
        template = _synth(_EnabledConfig())
        custom = _index_custom_resources(template)
        props = next(iter(custom.values()))["Properties"]
        assert props["InstallLatestAwsSdk"] is True

    def test_failed_create_rolls_back_without_a_delete_call(self):
        """A failed create must roll back cleanly, not strand the stack.

        This used to be handled by swallowing ResourceNotFoundException /
        ValidationException on the delete call. With no delete call at all
        the rollback is a no-op, which is strictly stronger — there is no
        API interaction left to fail. Pinned so nobody "restores" the
        delete path in the name of rollback safety.
        """
        template = _synth(_EnabledConfig())
        custom = _index_custom_resources(template)
        props = next(iter(custom.values()))["Properties"]
        assert "Delete" not in props
        assert "Update" not in props

    def test_payloads_validate_against_the_botocore_api_model(self):
        """Every member the custom resource sends must exist in the API model.

        Unknown members are silently dropped at SDK serialization, so a
        wrong shape only surfaces at deploy time; walking the synthesized
        payloads against botocore's UpdateTable model catches reshaping at
        unit-test time (see the mission-memory suite for the incident
        history behind this).
        """
        import botocore.session

        model = botocore.session.get_session().get_service_model("dynamodb")
        update_table = model.operation_model("UpdateTable").input_shape

        def check(payload, shape, path):
            if shape.type_name == "structure":
                assert isinstance(payload, dict), f"{path}: expected object"
                unknown = set(payload) - set(shape.members)
                assert not unknown, (
                    f"{path}: members {sorted(unknown)} do not exist in the API model "
                    "and would be silently dropped at SDK serialization"
                )
                missing = set(shape.required_members) - set(payload)
                assert not missing, f"{path}: required members {sorted(missing)} absent"
                for key, value in payload.items():
                    check(value, shape.members[key], f"{path}.{key}")
            elif shape.type_name == "list":
                assert isinstance(payload, list), f"{path}: expected list"
                for index, entry in enumerate(payload):
                    check(entry, shape.member, f"{path}[{index}]")
            # Scalars: resolved refs and literals both acceptable here — the
            # shape walk is about member names, not value types.

        template = _synth(_EnabledConfig())
        custom = _index_custom_resources(template)
        props = next(iter(custom.values()))["Properties"]
        # Create is the only lifecycle call now (teardown deliberately makes
        # no API call — see the deadlock pin above).
        for call_name in ("Create",):
            call = json.loads(_resolve_joins(props[call_name]))
            check(call["parameters"], update_table, f"{call_name}.parameters")

    def test_index_role_scoped_to_the_table_only(self):
        # Mission memory is disabled in this mock, so exactly one
        # UpdateTable-bearing policy statement exists: the vector store's.
        template = _synth(_EnabledConfig())
        policies = template.find_resources("AWS::IAM::Policy")
        update_statements = []
        for res in policies.values():
            for stmt in res["Properties"]["PolicyDocument"]["Statement"]:
                actions = stmt.get("Action")
                actions = [actions] if isinstance(actions, str) else actions
                if actions and "dynamodb:UpdateTable" in actions:
                    update_statements.append(stmt)
        assert len(update_statements) == 1
        stmt = update_statements[0]
        assert sorted([stmt["Action"]] if isinstance(stmt["Action"], str) else stmt["Action"]) == [
            "dynamodb:DescribeTable",
            "dynamodb:UpdateTable",
        ]
        # The resource is a Fn::GetAtt on the vector-store table — never a
        # wildcard.
        assert "Fn::GetAtt" in json.dumps(stmt["Resource"])
        assert "*" not in json.dumps(stmt["Resource"])

    def test_ssm_parameters_publish_table_and_index_names(self):
        template = _synth(_EnabledConfig())
        params = template.find_resources("AWS::SSM::Parameter")
        names = {
            res["Properties"]["Name"]: res["Properties"]["Value"]
            for res in params.values()
            if isinstance(res["Properties"].get("Name"), str)
        }
        assert any(name.endswith("/vector-store-table-name") for name in names)
        index_values = [
            value for name, value in names.items() if name.endswith("/vector-store-index-name")
        ]
        assert index_values == ["corpus-embedding-index"]

    def test_ssm_parameters_publish_the_settings_gco_vector_reads(self):
        # cli/vector_store.py reads these three names; with the shipped
        # defaults they hold the defaults.
        settings = _published_settings(_synth(_EnabledConfig()))

        assert settings == {
            "/gco-test/vector-store-corpus-prefix": "vector-corpus/",
            "/gco-test/vector-store-embedding-model-id": "amazon.titan-embed-text-v2:0",
            "/gco-test/vector-store-dimensions": "1024",
        }

    def test_published_settings_are_the_ones_the_ingest_lambda_runs_with(self):
        # One deploy writes both, so the CLI's upload prefix and query model
        # and width cannot drift from the Lambda's.
        template = _synth(_CustomSettingsConfig())
        settings = _published_settings(template)
        env = _ingest_environment(template)
        (notification,) = template.find_resources("Custom::S3BucketNotifications").values()
        (lambda_config,) = notification["Properties"]["NotificationConfiguration"][
            "LambdaFunctionConfigurations"
        ]

        prefix = settings["/gco-test/vector-store-corpus-prefix"]
        assert lambda_config["Filter"]["Key"]["FilterRules"] == [
            {"Name": "prefix", "Value": prefix}
        ]
        assert env["CORPUS_PREFIX"] == prefix == "team-docs/"
        model_id = settings["/gco-test/vector-store-embedding-model-id"]
        assert env["EMBEDDING_MODEL_ID"] == model_id == "amazon.titan-embed-text-v1"
        width = settings["/gco-test/vector-store-dimensions"]
        assert env["EMBEDDING_DIMENSIONS"] == width == "1536"

    def test_table_joins_the_backup_plan_selection(self):
        template = _synth(_EnabledConfig())
        selections = template.find_resources("AWS::Backup::BackupSelection")
        blob = json.dumps(selections)
        assert "VectorStoreTable" in blob


class TestVectorIngestWiring:
    def test_notification_watches_the_corpus_prefix_for_creates(self):
        template = _synth(_EnabledConfig())
        notifications = template.find_resources("Custom::S3BucketNotifications")
        assert len(notifications) == 1
        config = next(iter(notifications.values()))["Properties"]["NotificationConfiguration"]
        (lambda_config,) = config["LambdaFunctionConfigurations"]
        assert lambda_config["Events"] == ["s3:ObjectCreated:*"]
        assert lambda_config["Filter"]["Key"]["FilterRules"] == [
            {"Name": "prefix", "Value": "vector-corpus/"}
        ]

    def test_ingest_function_shape_env_and_dlq(self):
        template = _synth(_EnabledConfig())
        functions = {
            lid: res
            for lid, res in template.find_resources("AWS::Lambda::Function").items()
            if "Vector-store ingest" in str(res.get("Properties", {}).get("Description", ""))
        }
        assert len(functions) == 1
        props = next(iter(functions.values()))["Properties"]
        assert props["Timeout"] == 300
        assert props["MemorySize"] == 512
        env = props["Environment"]["Variables"]
        assert env["EMBEDDING_MODEL_ID"] == "amazon.titan-embed-text-v2:0"
        assert env["EMBEDDING_DIMENSIONS"] == "1024"
        assert env["CORPUS_PREFIX"] == "vector-corpus/"
        assert "Ref" in json.dumps(env["VECTOR_STORE_TABLE_NAME"])
        # Async failures land in the dedicated DLQ after Lambda's retries.
        assert "TargetArn" in props["DeadLetterConfig"]

    def test_ingest_role_carries_the_write_only_identity(self):
        # GetObject scoped to the corpus prefix, PutItem on the table,
        # InvokeModel on the one embedding model — and none of the read
        # path (SearchVectors/GetItem/Query belong to workloads and the
        # CLI, never to ingest).
        template = _synth(_EnabledConfig())
        statements = []
        for res in template.find_resources("AWS::IAM::Policy").values():
            statements.extend(res["Properties"]["PolicyDocument"]["Statement"])
        blob = json.dumps(statements)
        actions = {
            action
            for stmt in statements
            for action in (
                [stmt["Action"]] if isinstance(stmt.get("Action"), str) else stmt.get("Action", [])
            )
        }
        assert "dynamodb:PutItem" in actions
        assert "bedrock:InvokeModel" in actions
        assert "s3:GetObject" in actions
        assert "vector-corpus/*" in blob
        assert "foundation-model/amazon.titan-embed-text-v2:0" in blob
        assert "dynamodb:SearchVectors" not in actions
        assert "dynamodb:GetItem" not in actions
        assert "dynamodb:Query" not in actions


def _mock_helm_installer(stack):
    """Stand-in for the Docker-building helm-installer construct (synth only)."""
    stack.helm_installer_lambda = MagicMock()
    stack.helm_installer_provider = MagicMock()
    stack.helm_installer_provider.service_token = (
        "arn:aws:lambda:us-east-1:123456789012:function:mock"  # nosec B106  # test fixture ARN
    )


def _synth_regional(config):
    """Synthesize GCORegionalStack the way test_regional_stack.py does."""
    from gco.stacks.regional_stack import GCORegionalStack

    app = cdk.App()
    with (
        patch("gco.stacks.regional.images.ecr_assets.DockerImageAsset") as mock_docker,
        patch.object(GCORegionalStack, "_create_helm_installer_lambda", _mock_helm_installer),
    ):
        mock_image = MagicMock()
        mock_image.image_uri = "123456789012.dkr.ecr.us-east-1.amazonaws.com/test:latest"
        mock_docker.return_value = mock_image
        stack = GCORegionalStack(
            app,
            "vs-regional",
            config=config,
            region="us-east-1",
            auth_secret_arn="arn:aws:secretsmanager:us-east-1:123456789012:secret:test-secret",  # nosec B106  # test fixture ARN
            env=cdk.Environment(account="123456789012", region="us-east-1"),
        )
        return assertions.Template.from_stack(stack)


def _convergence_replacements(template):
    """The ImageReplacements map on the convergence-trigger custom resource."""
    resources = template.to_json().get("Resources", {})
    trigger = resources.get("HelmInstallCharts")
    assert trigger is not None, "HelmInstallCharts CustomResource must be present"
    return trigger.get("Properties", {}).get("ImageReplacements", {})


def _workload_statements(template) -> list[dict]:
    """Statements of every IAM policy attached to the workload pod role.

    The MCP server role also holds ``bedrock:InvokeModel`` (for the capacity
    advisor tools), so the vector-store grants are checked on the role
    workloads run as, ``ServiceAccountRole``.
    """
    resources = template.to_json()["Resources"]
    role_ids = {
        logical_id
        for logical_id, res in resources.items()
        if res["Type"] == "AWS::IAM::Role" and logical_id.startswith("ServiceAccountRole")
    }
    assert role_ids, "could not locate the workload pod role"
    statements: list[dict] = []
    for res in resources.values():
        if res["Type"] != "AWS::IAM::Policy":
            continue
        roles = res["Properties"].get("Roles", [])
        if any(isinstance(ref, dict) and ref.get("Ref") in role_ids for ref in roles):
            statements.extend(res["Properties"]["PolicyDocument"]["Statement"])
    return statements


class TestRegionalWiring:
    """Regional-stack wiring: ConfigMap replacements and workload read grants.

    Every replacement value is a synth-time literal (the global stack names
    the table and index from the same config), and the IAM grants point at
    the cluster's LOCAL global-table replica — the whole point of paying for
    replication.
    """

    def test_enabled_populates_the_vector_store_replacements(self):
        replacements = _convergence_replacements(_synth_regional(_EnabledConfig()))

        assert replacements["{{VECTOR_STORE_TABLE_NAME}}"] == "gco-test-vector-store"
        assert replacements["{{VECTOR_STORE_INDEX_NAME}}"] == "corpus-embedding-index"
        assert replacements["{{VECTOR_STORE_EMBEDDING_MODEL_ID}}"] == "amazon.titan-embed-text-v2:0"
        assert replacements["{{VECTOR_STORE_DIMENSIONS}}"] == "1024"

    def test_disabled_leaves_the_placeholders_unreplaced(self):
        # The applier skips 26-storage-vector-store.yaml when its
        # placeholders survive replacement — absence of the keys IS the
        # disable mechanism, so none may leak into a disabled synth.
        replacements = _convergence_replacements(_synth_regional(MockConfigLoader()))

        vector_keys = [key for key in replacements if "VECTOR_STORE" in key]
        assert vector_keys == []

    def test_enabled_grants_local_region_read_path_to_workloads(self):
        template = _synth_regional(_EnabledConfig())
        statements = _workload_statements(template)

        search_statements = [
            stmt
            for stmt in statements
            if "dynamodb:SearchVectors"
            in ([stmt["Action"]] if isinstance(stmt.get("Action"), str) else stmt.get("Action", []))
        ]
        assert len(search_statements) == 1
        stmt = search_statements[0]
        assert sorted(stmt["Action"]) == [
            "dynamodb:GetItem",
            "dynamodb:Query",
            "dynamodb:SearchVectors",
        ]
        # LOCAL-region (us-east-1 cluster), exact table + exact index — the
        # store's primary lives in the global region, but reads stay local.
        # The partition rides as a CloudFormation token, so assert the
        # deterministic remainder of each ARN.
        assert len(stmt["Resource"]) == 2
        table_arn, index_arn = (json.dumps(entry) for entry in stmt["Resource"])
        assert ":dynamodb:us-east-1:123456789012:table/gco-test-vector-store" in table_arn
        assert table_arn.count("index") == 0
        assert (
            ":dynamodb:us-east-1:123456789012:table/gco-test-vector-store"
            "/index/corpus-embedding-index"
        ) in index_arn

        bedrock_statements = [
            stmt
            for stmt in statements
            if "bedrock:InvokeModel"
            in ([stmt["Action"]] if isinstance(stmt.get("Action"), str) else stmt.get("Action", []))
        ]
        assert len(bedrock_statements) == 1
        assert (":bedrock:us-east-1::foundation-model/amazon.titan-embed-text-v2:0") in json.dumps(
            bedrock_statements[0]["Resource"]
        )

    def test_disabled_grants_no_vector_store_access(self):
        template = _synth_regional(MockConfigLoader())
        blob = json.dumps(template.to_json())
        assert "dynamodb:SearchVectors" not in blob
        assert "vector-store" not in blob
        assert "bedrock:InvokeModel" not in json.dumps(_workload_statements(template))


class _BothIndexFeaturesConfig(_EnabledConfig):
    """Vector store AND mission memory enabled — the singleton-role case."""

    def get_mission_memory_enabled(self):
        return True

    def get_mission_memory_config(self):
        return {
            "enabled": True,
            "retention_days": 365,
            "distance_function": "COSINE",
            "top_k": 3,
        }


class TestSingletonCustomResourceRole:
    """Both vector-index features must share one custom-resource role.

    ``cr.AwsCustomResource`` Lambdas are a per-stack singleton that runs
    with the role of whichever instance is constructed first. The first
    live deploy with both features enabled failed exactly here: the
    vector-store index's UpdateTable executed under the mission-memory
    role and was denied. These tests pin the fix — one shared role,
    each feature contributing only its own table-scoped statement.
    """

    def test_both_index_custom_resources_share_one_service_token(self):
        template = _synth(_BothIndexFeaturesConfig())
        custom = {
            lid: res
            for lid, res in template.find_resources("Custom::AWS").items()
            if "VectorIndexUpdates" in json.dumps(res.get("Properties", {}).get("Create"))
        }
        assert len(custom) == 2
        tokens = {json.dumps(res["Properties"]["ServiceToken"]) for res in custom.values()}
        assert len(tokens) == 1, "both index custom resources must hit the singleton Lambda"

    def test_the_shared_role_carries_both_tables_scoped_statements(self):
        template = _synth(_BothIndexFeaturesConfig())
        update_statements = []
        for res in template.find_resources("AWS::IAM::Policy").values():
            for stmt in res["Properties"]["PolicyDocument"]["Statement"]:
                actions = stmt.get("Action")
                actions = [actions] if isinstance(actions, str) else actions
                if actions and "dynamodb:UpdateTable" in actions:
                    update_statements.append(stmt)

        # Two statements — one per feature — each scoped to exactly its
        # own table, never a wildcard.
        assert len(update_statements) == 2
        resources_blob = json.dumps([stmt["Resource"] for stmt in update_statements])
        assert "MissionMemoryTable" in resources_blob
        assert "VectorStoreTable" in resources_blob
        assert "*" not in resources_blob

        # And both statements live on the ONE shared role.
        roles = {
            lid
            for lid, res in template.find_resources("AWS::IAM::Policy").items()
            if "dynamodb:UpdateTable" in json.dumps(res["Properties"]["PolicyDocument"])
            for lid in [json.dumps(res["Properties"]["Roles"])]
        }
        assert len(roles) == 1

    def test_single_feature_deployments_carry_only_their_own_grant(self):
        # Vector store alone: one UpdateTable statement, vector table only.
        template = _synth(_EnabledConfig())
        blob = json.dumps(template.to_json())
        assert "MissionMemoryTable" not in blob
        statements = [
            stmt
            for res in template.find_resources("AWS::IAM::Policy").values()
            for stmt in res["Properties"]["PolicyDocument"]["Statement"]
            if "dynamodb:UpdateTable" in json.dumps(stmt.get("Action"))
        ]
        assert len(statements) == 1


class TestVectorStoreDisabled:
    def test_no_store_table_or_custom_resource(self):
        # Region-agnostic synth on purpose: every pre-existing global-stack
        # test synthesizes without an env, and TableV2 replicas would throw
        # there — proving the disabled gate never constructs the table.
        template = _synth(MockConfigLoader(), env=None)
        assert template.find_resources("AWS::DynamoDB::GlobalTable") == {}
        assert _index_custom_resources(template) == {}

    def test_disabled_path_leaves_the_shared_bucket_unwatched(self):
        # The ingest notification is additive (a separate
        # Custom::S3BucketNotifications resource); disabled deployments
        # must carry neither it nor its singleton handler, leaving the
        # cluster-shared bucket's template exactly as before the feature.
        template = _synth(MockConfigLoader(), env=None)
        assert template.find_resources("Custom::S3BucketNotifications") == {}

    def test_disabled_template_carries_no_feature_traces(self):
        # With the feature shipped OFF by default, the disabled path is the
        # compatibility contract: no resource names, SSM paths, or exports
        # of the feature may appear anywhere in the template.
        template = _synth(MockConfigLoader(), env=None).to_json()
        blob = json.dumps(template)
        assert "vector-store" not in blob
        assert "VectorStore" not in blob
        assert "vector-corpus" not in blob
        assert "VectorIngest" not in blob

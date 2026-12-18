"""Judging a CloudFormation change set: can it delete or replace a stateful resource?

``gco upgrade --in-place`` updates each stack through a change set that it
reads before it executes it. :func:`classify_change_set` takes the ``Changes``
of a described change set and returns a :class:`ChangeSetVerdict`.

A change blocks the change set when it can delete or replace a resource whose
type is in :data:`STATEFUL_RESOURCE_TYPES`, or a custom resource: a ``Remove``,
a ``Modify`` whose ``Replacement`` is ``True`` or ``Conditional``, and every
other action CloudFormation reports except ``Add`` and ``Import``. A
``Conditional`` replacement blocks because CloudFormation decides it only
while the change set runs, so it cannot be ruled out beforehand. A change the
check cannot read, and a nested stack whose own change set it was not given,
block as well: what cannot be shown to be safe counts as unsafe.

One kind of possible recreation is shown not to happen. CloudFormation
reports a property that takes its value from another resource (a ``Ref`` or
``Fn::GetAtt``) as possibly recreating whenever that resource changes, even in
place: a Lambda function whose code, environment or tags change makes every
custom resource whose ``ServiceToken`` is its ARN read ``Conditional``. Such a
property keeps its value when the resource it refers to keeps its ``Ref`` and
ARN, as an in-place update does, or keeps every attribute, as a resource the
change set does not list does, and one whose update changes only its tags and
properties of this same kind. A change whose every possible recreation is
such a property is in place (:func:`_keeps_identity`).

The functions here take the plain dictionaries ``DescribeChangeSet`` returns
and make no AWS call.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

#: Resource types whose deletion or replacement loses something a new resource
#: does not bring back: data, or an identity that clients and operators hold.
#: Every type of ``tests/_cdk_logical_ids.STATEFUL_TYPES`` is here (a test
#: keeps it so). A ``Custom::<name>`` type counts too (:func:`is_stateful_type`).
STATEFUL_RESOURCE_TYPES: frozenset[str] = frozenset(
    {
        # Storage, databases, queues and logs: the resource holds the data.
        "AWS::Backup::BackupVault",
        "AWS::DynamoDB::GlobalTable",
        "AWS::DynamoDB::Table",
        "AWS::ECR::Repository",
        "AWS::EFS::FileSystem",
        "AWS::ElastiCache::CacheCluster",
        "AWS::ElastiCache::ReplicationGroup",
        "AWS::ElastiCache::ServerlessCache",
        "AWS::FSx::FileSystem",
        "AWS::Logs::LogGroup",
        "AWS::RDS::DBCluster",
        "AWS::RDS::DBInstance",
        "AWS::S3::Bucket",
        "AWS::SQS::Queue",
        # Keys and secrets: data encrypted under a deleted key cannot be read,
        # and a new secret holds a new value.
        "AWS::KMS::Key",
        "AWS::SecretsManager::Secret",
        # Users, and their Studio profiles and spaces.
        "AWS::Cognito::UserPool",
        "AWS::SageMaker::Domain",
        # Clusters: a new cluster starts without the workloads, nodes, volumes
        # and job state of the old one.
        "AWS::EKS::Cluster",
        "AWS::PCS::Cluster",
        "AWS::SageMaker::Cluster",
        # Identities held outside the stack. A REST API's ID is part of its
        # invoke URL; an Elastic IP is a NAT gateway's public address; an
        # accelerator's static addresses and DNS name are what clients
        # connect to; a topic's subscriptions are made outside CloudFormation.
        "AWS::ApiGateway::RestApi",
        "AWS::EC2::EIP",
        "AWS::GlobalAccelerator::Accelerator",
        "AWS::SNS::Topic",
        # Custom resources: deleting one runs its provider's code, which can
        # remove what the provider created (Helm releases and their volumes,
        # a bucket's objects, a Studio domain's spaces). A change set cannot
        # show what that code does.
        "AWS::CloudFormation::CustomResource",
    }
)

#: Custom resources whose provider keeps the resource on every update: it
#: answers ``Update`` with the physical ID CloudFormation sent, so a change to
#: their properties never replaces them, whatever ``Replacement`` the change set
#: reports. ``HelmInstallCharts`` is the regional stack's add-on convergence
#: trigger (``gco/stacks/regional/manifests.py``): its ``DeploymentTimestamp``
#: changes on every deploy, and its provider, ``lambda/helm-orchestrator``, only
#: starts a state machine execution and keeps the ID
#: (``tests/test_helm_orchestrator_handler.py``, ``test_preserves_existing_physical_id``).
IN_PLACE_CUSTOM_RESOURCES: frozenset[str] = frozenset({"HelmInstallCharts"})

#: The prefix of a custom resource type a template names itself, such as
#: ``Custom::S3AutoDeleteObjects``.
CUSTOM_RESOURCE_TYPE_PREFIX = "Custom::"

#: A nested stack: its resources' changes are in a change set of their own.
NESTED_STACK_TYPE = "AWS::CloudFormation::Stack"

#: Actions that never delete or replace an existing resource.
_ADDING_ACTIONS = frozenset({"Add", "Import"})

#: ``RequiresRecreation`` values that mean a changed property can replace the resource.
_RECREATING = frozenset({"Always", "Conditionally"})

#: The ``ChangeSource`` of a property whose value is another resource's ``Ref``
#: (``ResourceReference``) or ``Fn::GetAtt`` (``ResourceAttribute``).
_REFERENCE_SOURCES = frozenset({"ResourceReference", "ResourceAttribute"})

#: What a ``CausingEntity`` names after its logical ID: nothing for a ``Ref``,
#: ``Arn`` for an ARN. An in-place update changes neither; other attributes,
#: such as a launch template's ``LatestVersionNumber``, can change in place.
_IDENTITY_ATTRIBUTES = frozenset({"", "Arn"})

#: The ``Attribute`` of a change to a resource's tags, which leaves every other
#: attribute of the resource as it is.
_TAGS_ATTRIBUTE = "Tags"

#: How many blocking resources the summary names before it counts the rest.
_SUMMARY_NAMES = 5


def is_stateful_type(resource_type: str) -> bool:
    """Whether deleting or replacing a resource of ``resource_type`` can lose data or identity.

    True for :data:`STATEFUL_RESOURCE_TYPES`, for every ``Custom::<name>``
    type, and for an empty type: a change that does not name its type cannot
    be shown to be harmless.
    """
    return (
        not resource_type
        or resource_type in STATEFUL_RESOURCE_TYPES
        or resource_type.startswith(CUSTOM_RESOURCE_TYPE_PREFIX)
    )


@dataclass(frozen=True)
class ReplacementCause:
    """A changed property that CloudFormation says can recreate the resource."""

    #: The property's name (its path, or the changed attribute, when CloudFormation gives no name).
    property: str
    #: ``Always`` or ``Conditionally``.
    requires_recreation: str
    #: What changed the property, when it is not the template itself: a
    #: parameter, or another resource (``Ref`` or ``Fn::GetAtt``).
    causing_entity: str = ""

    def describe(self) -> str:
        """``Name`` or ``Name (conditionally)``, then ``via <entity>`` when one caused it."""
        text = self.property
        if self.requires_recreation == "Conditionally":
            text += " (conditionally)"
        if self.causing_entity:
            text += f" via {self.causing_entity}"
        return text

    def to_dict(self) -> dict[str, str]:
        return {
            "property": self.property,
            "requires_recreation": self.requires_recreation,
            "causing_entity": self.causing_entity,
        }


@dataclass(frozen=True)
class BlockingChange:
    """One change that keeps a change set from running in place."""

    #: The resource's logical ID; a nested stack's resource is ``Parent/Child``.
    logical_id: str
    resource_type: str
    #: CloudFormation's ``Action`` (``Remove``, ``Modify``, ...), or ``unknown``.
    action: str
    #: CloudFormation's ``Replacement`` (``True``, ``Conditional``, ``False``),
    #: empty when it gave none.
    replacement: str
    #: Why the change blocks, in a sentence for the operator.
    reason: str
    physical_id: str = ""
    #: CloudFormation's ``PolicyAction`` (``Delete``, ``Retain``, ``ReplaceAndDelete``, ...).
    policy_action: str = ""
    causes: tuple[ReplacementCause, ...] = ()

    def describe(self) -> str:
        """One line: the resource, why it blocks, and the properties that cause it."""
        text = f"{self.logical_id} ({self.resource_type}): {self.reason}"
        if self.causes:
            text += "; caused by " + ", ".join(cause.describe() for cause in self.causes)
        return text

    def to_dict(self) -> dict[str, Any]:
        return {
            "logical_id": self.logical_id,
            "resource_type": self.resource_type,
            "action": self.action,
            "replacement": self.replacement,
            "reason": self.reason,
            "physical_id": self.physical_id,
            "policy_action": self.policy_action,
            "causes": [cause.to_dict() for cause in self.causes],
        }


@dataclass(frozen=True)
class ChangeSetVerdict:
    """Whether a change set can run without deleting or replacing a stateful resource."""

    #: How many resource changes were judged, nested stacks' included.
    changes: int
    #: Every change that blocks, in the change set's order.
    blocking: tuple[BlockingChange, ...] = ()

    @property
    def safe(self) -> bool:
        return not self.blocking

    @property
    def summary(self) -> str:
        """One sentence for the operator."""
        if not self.changes:
            return "No resource changes."
        counted = _count(self.changes, "resource change")
        if self.safe:
            return f"{counted}; none deletes or replaces a stateful resource."
        named = [
            f"{change.logical_id} ({change.resource_type})"
            for change in self.blocking[:_SUMMARY_NAMES]
        ]
        rest = len(self.blocking) - len(named)
        if rest:
            named.append(f"{rest} more")
        return (
            f"{len(self.blocking)} of {counted} can delete or replace a stateful resource: "
            + ", ".join(named)
            + "."
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "safe": self.safe,
            "summary": self.summary,
            "changes": self.changes,
            "blocking": [change.to_dict() for change in self.blocking],
        }


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def classify_change_set(
    changes: Any,
    *,
    nested: Mapping[str, Any] | None = None,
) -> ChangeSetVerdict:
    """Judge the ``Changes`` of a described change set (every page of them).

    ``nested`` maps the ID of each nested change set (the ``ChangeSetId`` of
    a nested stack's change, when the change set was created with nested
    stacks included) to that change set's ``Changes``. A nested stack whose
    change set is not in it blocks.
    """
    count, blocking = _classify(changes, nested or {}, prefix="", seen=frozenset())
    return ChangeSetVerdict(changes=count, blocking=tuple(blocking))


def _classify(
    changes: Any,
    nested: Mapping[str, Any],
    *,
    prefix: str,
    seen: frozenset[str],
) -> tuple[int, list[BlockingChange]]:
    """Count and judge ``changes``; ``prefix`` is the nested stack path of their logical IDs."""
    if not isinstance(changes, list | tuple):
        return 1, [_unreadable(prefix, "the change set's list of changes could not be read")]
    keeping = _keeps_identity(changes)
    count = 0
    blocking: list[BlockingChange] = []
    for change in changes:
        count += 1
        resource = change.get("ResourceChange") if isinstance(change, Mapping) else None
        if not isinstance(resource, Mapping) or change.get("Type", "Resource") != "Resource":
            blocking.append(_unreadable(prefix, "this change is not a resource change it can read"))
            continue
        logical_id = prefix + str(resource.get("LogicalResourceId") or "unnamed")
        resource_type = str(resource.get("ResourceType") or "")
        raw_id = str(resource.get("LogicalResourceId") or "")
        in_place = (
            _in_place(resource, _replacement_causes(resource))
            or raw_id in keeping
            or _updated_by_a_provider_that_keeps_it(resource, raw_id)
        )
        if resource_type == NESTED_STACK_TYPE:
            nested_count, nested_blocking = _classify_nested_stack(
                resource, logical_id, nested, seen, in_place=in_place
            )
            count += nested_count
            blocking.extend(nested_blocking)
            continue
        found = _judge(resource, logical_id, resource_type, in_place=in_place)
        if found is not None:
            blocking.append(found)
    return count, blocking


def _unreadable(prefix: str, reason: str) -> BlockingChange:
    """A change the check cannot read: it cannot be shown to be safe."""
    return BlockingChange(
        logical_id=prefix.rstrip("/") or "unknown",
        resource_type="unknown",
        action="unknown",
        replacement="",
        reason=f"{reason}, so it cannot be shown to leave stateful resources alone",
    )


def _blocking(
    resource: Mapping[str, Any],
    logical_id: str,
    resource_type: str,
    reason: str,
    causes: tuple[ReplacementCause, ...] = (),
) -> BlockingChange:
    return BlockingChange(
        logical_id=logical_id,
        resource_type=resource_type or "unknown",
        action=str(resource.get("Action") or "unknown"),
        replacement=str(resource.get("Replacement") or ""),
        reason=reason,
        physical_id=str(resource.get("PhysicalResourceId") or ""),
        policy_action=str(resource.get("PolicyAction") or ""),
        causes=causes,
    )


def _in_place(resource: Mapping[str, Any], causes: tuple[ReplacementCause, ...]) -> bool:
    """Whether the change adds the resource or provably modifies it in place."""
    action = str(resource.get("Action") or "")
    if action in _ADDING_ACTIONS:
        return True
    return action == "Modify" and resource.get("Replacement") == "False" and not causes


def _judge(
    resource: Mapping[str, Any], logical_id: str, resource_type: str, *, in_place: bool
) -> BlockingChange | None:
    """The blocking change ``resource`` is, or ``None`` when it is safe.

    ``in_place`` says the change adds the resource or provably keeps it.
    """
    if in_place or not is_stateful_type(resource_type):
        return None
    causes = _replacement_causes(resource)
    return _blocking(resource, logical_id, resource_type, _reason(resource, causes), causes)


def _updated_by_a_provider_that_keeps_it(resource: Mapping[str, Any], logical_id: str) -> bool:
    """Whether ``resource`` is a :data:`IN_PLACE_CUSTOM_RESOURCES` entry that only gets updated."""
    return (
        logical_id in IN_PLACE_CUSTOM_RESOURCES
        and resource.get("ResourceType") == "AWS::CloudFormation::CustomResource"
        and resource.get("Action") == "Modify"
        and resource.get("Replacement") in ("False", "Conditional")
    )


def _reference(detail: Any) -> tuple[str, str] | None:
    """The resource a property's new value comes from while the change set runs, or ``None``.

    ``(logical ID, attribute)``, the attribute empty for a ``Ref``: the
    property is evaluated only while the change set runs (``Dynamic``), from
    another resource's ``Ref`` or ``Fn::GetAtt``.
    """
    if not isinstance(detail, Mapping) or detail.get("Evaluation") != "Dynamic":
        return None
    if detail.get("ChangeSource") not in _REFERENCE_SOURCES:
        return None
    logical_id, _, attribute = str(detail.get("CausingEntity") or "").partition(".")
    return (logical_id, attribute) if logical_id else None


def _target(detail: Any) -> Mapping[str, Any]:
    target = detail.get("Target") if isinstance(detail, Mapping) else None
    return target if isinstance(target, Mapping) else {}


def _references(resource: Mapping[str, Any]) -> tuple[frozenset[tuple[str, str]] | None, ...]:
    """What a ``Modify`` depends on to keep the resource, and to leave it unchanged.

    The first set is the references of every property that can recreate the
    resource, ``None`` when one of them is not a reference (or CloudFormation
    reports a ``Conditional`` replacement without naming a cause). The second
    is the references of every changed property when the only other changes
    are to its tags, ``None`` when anything else changes. Both are ``None``
    unless the action is ``Modify`` and the replacement ``False`` or ``Conditional``.
    """
    if resource.get("Action") != "Modify" or resource.get("Replacement") not in (
        "False",
        "Conditional",
    ):
        return None, None
    details = resource.get("Details")
    details = details if isinstance(details, list | tuple) else ()
    recreating: set[tuple[str, str]] | None = set()
    changing: set[tuple[str, str]] | None = set() if details else None
    for detail in details:
        reference = _reference(detail)
        recreates = _target(detail).get("RequiresRecreation") in _RECREATING
        if recreates and recreating is not None:
            recreating = None if reference is None else recreating | {reference}
        if changing is not None and reference is not None:
            changing.add(reference)
        elif changing is not None and not (
            _target(detail).get("Attribute") == _TAGS_ATTRIBUTE and not recreates
        ):
            changing = None
    if resource.get("Replacement") == "Conditional" and not recreating:
        recreating = None
    return (
        None if recreating is None else frozenset(recreating),
        None if changing is None else frozenset(changing),
    )


def _keeps_identity(changes: Any) -> frozenset[str]:
    """The logical IDs among ``changes`` whose update keeps the resource, its ID and ARN.

    A ``Modify`` keeps them when every property that can recreate it refers to
    a value that stays: a resource's ``Ref`` or ARN when that resource keeps
    its identity, or any attribute of a resource left unchanged, which is a
    resource the change set does not list, or one whose update only changes
    its tags and properties that refer to values that stay. Resources that
    refer to each other in a loop keep nothing, since none of them can be
    shown to first.
    """
    listed: set[str] = set()
    depends: dict[str, tuple[frozenset[tuple[str, str]] | None, ...]] = {}
    for change in changes:
        resource = change.get("ResourceChange") if isinstance(change, Mapping) else None
        if not isinstance(resource, Mapping):
            continue
        logical_id = str(resource.get("LogicalResourceId") or "")
        listed.add(logical_id)
        if logical_id:
            depends[logical_id] = _references(resource)
    keeping: set[str] = set()
    unchanged: set[str] = set()

    def stays(reference: tuple[str, str]) -> bool:
        logical_id, attribute = reference
        if logical_id not in listed or logical_id in unchanged:
            return True
        return attribute in _IDENTITY_ATTRIBUTES and logical_id in keeping

    grew = True
    while grew:
        grew = False
        for logical_id, (recreating, changing) in depends.items():
            if logical_id not in keeping and recreating is not None and all(map(stays, recreating)):
                keeping.add(logical_id)
                grew = True
            if (
                logical_id in keeping
                and logical_id not in unchanged
                and changing is not None
                and all(map(stays, changing))
            ):
                unchanged.add(logical_id)
                grew = True
    return frozenset(keeping)


def _classify_nested_stack(
    resource: Mapping[str, Any],
    logical_id: str,
    nested: Mapping[str, Any],
    seen: frozenset[str],
    *,
    in_place: bool,
) -> tuple[int, list[BlockingChange]]:
    """Judge a nested stack's change through its own change set, when it was given."""
    if not in_place:
        reason = (
            "CloudFormation deletes this nested stack, and every resource in it"
            if resource.get("Action") == "Remove"
            else "CloudFormation can replace this nested stack, deleting every resource in it"
        )
        return 0, [_blocking(resource, logical_id, NESTED_STACK_TYPE, reason)]
    change_set_id = str(resource.get("ChangeSetId") or "")
    if change_set_id in seen:
        reason = "its nested change set refers back to one that is already being judged"
        return 0, [_blocking(resource, logical_id, NESTED_STACK_TYPE, reason)]
    if change_set_id not in nested:
        reason = (
            "a nested stack's resource changes are not in its parent's change set, "
            "so they cannot be judged from it"
        )
        return 0, [_blocking(resource, logical_id, NESTED_STACK_TYPE, reason)]
    return _classify(
        nested[change_set_id], nested, prefix=f"{logical_id}/", seen=seen | {change_set_id}
    )


def _replacement_causes(resource: Mapping[str, Any]) -> tuple[ReplacementCause, ...]:
    """The changed properties CloudFormation says can recreate the resource, in order."""
    details = resource.get("Details")
    causes: dict[ReplacementCause, None] = {}
    for detail in details if isinstance(details, list | tuple) else ():
        target = detail.get("Target") if isinstance(detail, Mapping) else None
        if not isinstance(target, Mapping):
            continue
        recreation = str(target.get("RequiresRecreation") or "")
        if recreation not in _RECREATING:
            continue
        name = target.get("Name") or target.get("Path") or target.get("Attribute")
        cause = ReplacementCause(
            property=str(name or "unnamed"),
            requires_recreation=recreation,
            causing_entity=str(detail.get("CausingEntity") or ""),
        )
        causes[cause] = None
    return tuple(causes)


#: Why removing a stateful resource blocks, by the change's ``PolicyAction``.
_REMOVALS = {
    "Retain": (
        "CloudFormation drops it from the stack: the resource is kept, but the stack "
        "no longer manages it"
    ),
    "Snapshot": "CloudFormation deletes it, after a final snapshot",
}

#: Why replacing a stateful resource blocks, by the change's ``PolicyAction``.
_REPLACEMENTS = {
    "ReplaceAndRetain": (
        "CloudFormation replaces it with a new resource and keeps the old one outside the stack"
    ),
    "ReplaceAndSnapshot": (
        "CloudFormation replaces it with a new resource and deletes the old one after a "
        "final snapshot"
    ),
}


def _reason(resource: Mapping[str, Any], causes: tuple[ReplacementCause, ...]) -> str:
    """Why a change to a stateful resource blocks, in one sentence."""
    action = str(resource.get("Action") or "")
    replacement = str(resource.get("Replacement") or "")
    policy = str(resource.get("PolicyAction") or "")
    if action == "Remove":
        return _REMOVALS.get(policy, "CloudFormation deletes it")
    if action == "Dynamic":
        return "CloudFormation cannot tell what it does to this resource until the change set runs"
    if action != "Modify":
        return (
            f"CloudFormation reports the action {action or 'none'}, which this check "
            "cannot show to leave the resource in place"
        )
    if replacement == "True":
        return _REPLACEMENTS.get(
            policy, "CloudFormation replaces it with a new resource and deletes the old one"
        )
    if replacement == "Conditional":
        return (
            "CloudFormation replaces it if a value it learns only while the change set "
            "runs requires that, so a replacement cannot be ruled out"
        )
    if replacement == "False" and causes:
        return "a changed property can recreate it, although CloudFormation reports no replacement"
    return (
        "CloudFormation does not say whether it replaces it "
        f"(Replacement {replacement or 'not given'})"
    )

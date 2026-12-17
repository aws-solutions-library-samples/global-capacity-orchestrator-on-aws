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

#: The prefix of a custom resource type a template names itself, such as
#: ``Custom::S3AutoDeleteObjects``.
CUSTOM_RESOURCE_TYPE_PREFIX = "Custom::"

#: A nested stack: its resources' changes are in a change set of their own.
NESTED_STACK_TYPE = "AWS::CloudFormation::Stack"

#: Actions that never delete or replace an existing resource.
_ADDING_ACTIONS = frozenset({"Add", "Import"})

#: ``RequiresRecreation`` values that mean a changed property can replace the resource.
_RECREATING = frozenset({"Always", "Conditionally"})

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
        """``Name``, ``Name (conditionally)``, and ``via <entity>`` when another value changed it."""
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
        if resource_type == NESTED_STACK_TYPE:
            nested_count, nested_blocking = _classify_nested_stack(
                resource, logical_id, nested, seen
            )
            count += nested_count
            blocking.extend(nested_blocking)
            continue
        found = _judge(resource, logical_id, resource_type)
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
    resource: Mapping[str, Any], logical_id: str, resource_type: str
) -> BlockingChange | None:
    """The blocking change ``resource`` is, or ``None`` when it is safe."""
    causes = _replacement_causes(resource)
    if _in_place(resource, causes) or not is_stateful_type(resource_type):
        return None
    return _blocking(resource, logical_id, resource_type, _reason(resource, causes), causes)


def _classify_nested_stack(
    resource: Mapping[str, Any],
    logical_id: str,
    nested: Mapping[str, Any],
    seen: frozenset[str],
) -> tuple[int, list[BlockingChange]]:
    """Judge a nested stack's change through its own change set, when it was given."""
    if not _in_place(resource, _replacement_causes(resource)):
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

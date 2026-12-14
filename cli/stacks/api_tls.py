"""Asking API Gateway, before a deploy, whether it accepts the APIs' TLS security policy.

``api_gateway.tls_security_policy`` (``gco/api_gateway_tls.py``) names an
enhanced security policy on the global API and on each regional API bridge.
API Gateway does not offer the enhanced policies in every Region, publishes no
list of the Regions that have them, and has no call that reports it: it says
so only when a REST API asks for one. A deploy into such a Region would fail
at the API's stack, after the stacks before it had deployed. So before a
deploy changes any stack, :meth:`ApiTlsPolicyMixin.check_api_tls_policies`
asks about every API the deploy can create or update:

* An API whose stack is deployed and whose REST API already carries the policy
  needs nothing more.
* For any other, it creates a REST API with the policy in that Region, named
  ``<project>-tls-policy-check``, and deletes it again. When API Gateway
  refuses, the deploy stops with API Gateway's own message and the way out
  (``legacy``), before any stack changes.

An identity that may not create REST APIs gets a warning and the deploy goes
ahead; CloudFormation then reports a refusal itself. A Region is asked once per
process, so ``gco stacks deploy-all`` asks up front and its per-stack deploys
reuse the answers.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from gco.api_gateway_tls import (
    DEFAULT_TLS_SECURITY_POLICY,
    ENDPOINT_ACCESS_MODE,
    TLS_SECURITY_POLICIES,
    security_policy,
)

from .base import StackManagerBase
from .cdk_json import _find_cdk_json
from .ordering import _is_analytics_stack, _is_persistent_stack

#: Seconds between attempts at a throttled call. API Gateway allows one REST
#: API deletion, and one edge-optimized creation, every 30 seconds per account.
_THROTTLE_WAIT_SECONDS = 31

#: Attempts at each call of the probe before the check gives up on it.
_ATTEMPTS = 5

#: Error codes that mean the caller may not make the call.
_NOT_ALLOWED = frozenset({"AccessDeniedException", "UnauthorizedException", "AccessDenied"})

#: Error codes with which API Gateway refuses the request itself.
_REFUSED = frozenset({"BadRequestException", "ValidationException"})

#: The stack outputs that carry each API's URL.
_ENDPOINT_OUTPUTS = ("ApiEndpoint", "RegionalApiEndpoint")

#: A Region's cached answer when it could not be asked: the deploy goes ahead.
_UNKNOWN = ""


class ApiTlsPolicyRefusedError(RuntimeError):
    """API Gateway refused the security policy ``cdk.json`` asks for, in at least one Region."""


class _CannotCheck(RuntimeError):
    """The probe could not ask API Gateway: no permission, always throttled, or another error."""


@dataclass(frozen=True)
class ApiTlsTarget:
    """One REST API a deploy can create or update."""

    scope: str  # how messages name the API
    stack_name: str
    region: str
    edge_optimized: bool


def _client(service: str, region: str) -> Any:
    import boto3

    from gco.aws_client_config import api_tls_policy_check_config

    return boto3.client(service, region_name=region, config=api_tls_policy_check_config())


def _error(exc: Exception) -> tuple[str, str]:
    """The code and message of a botocore ``ClientError``; an empty code for anything else."""
    response = getattr(exc, "response", None)
    error = response.get("Error", {}) if isinstance(response, dict) else {}
    return str(error.get("Code") or ""), str(error.get("Message") or exc)


def _api_id(url: object) -> str | None:
    """The REST API ID in an execute-api URL (``https://<id>.execute-api.<region>...``)."""
    host = urlsplit(url).hostname if isinstance(url, str) else None
    if not host or ".execute-api." not in host:
        return None
    return host.split(".", 1)[0]


def _read_setting() -> str | None:
    """``api_gateway.tls_security_policy`` from cdk.json; ``None`` for a value the synth refuses."""
    path = _find_cdk_json()
    context: Any = {}
    if path is not None:
        with open(path, encoding="utf-8") as handle:
            context = json.load(handle).get("context") or {}
    block = context.get("api_gateway") if isinstance(context, dict) else None
    setting = (block if isinstance(block, dict) else {}).get(
        "tls_security_policy", DEFAULT_TLS_SECURITY_POLICY
    )
    # The configuration loader fails the synth on any other value, with its message.
    return setting if setting in TLS_SECURITY_POLICIES else None


def _throttled(
    call: Callable[[], Any], *, log: Callable[[str], None], conflict: bool = False
) -> Any:
    """``call()``, waited out while API Gateway throttles it (and, for a delete, conflicts).

    Raises:
        _CannotCheck: the caller may not make the call, or every attempt was throttled.
    """
    retryable = {"TooManyRequestsException", *(("ConflictException",) if conflict else ())}
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            return call()
        except Exception as exc:
            code, message = _error(exc)
            if code in _NOT_ALLOWED:
                raise _CannotCheck(f"{code}: {message}") from exc
            if code not in retryable:
                raise
            if attempt == _ATTEMPTS:
                raise _CannotCheck(f"{code} after {_ATTEMPTS} attempts: {message}") from exc
            if attempt == 1:
                log(
                    "  API Gateway allows one REST API deletion, and one edge-optimized "
                    "creation, every 30 seconds per account; waiting "
                    f"{_THROTTLE_WAIT_SECONDS}s..."
                )
            time.sleep(_THROTTLE_WAIT_SECONDS)
    raise AssertionError("unreachable")  # pragma: no cover - the loop returns or raises


def _refusal_message(setting: str, refusals: Sequence[str]) -> str:
    lines = "\n".join(f"  {refusal}" for refusal in refusals)
    return (
        "API Gateway refused the TLS security policy that "
        f'api_gateway.tls_security_policy ("{setting}") names, so the deploy stopped '
        f"before changing any stack.\n{lines}\n"
        "To deploy there with API Gateway's default policy, which also accepts TLS 1.0 "
        'and 1.1, set "tls_security_policy": "legacy" in the api_gateway block of '
        "cdk.json (docs/CUSTOMIZATION.md, API Gateway TLS Security Policy)."
    )


class ApiTlsPolicyMixin(StackManagerBase):
    """Check, before a deploy, that API Gateway accepts each API's TLS security policy."""

    def _api_tls_answers(self) -> dict[tuple[str, str], str | None]:
        """``(Region, policy)`` -> ``None`` when accepted, ``_UNKNOWN``, or API Gateway's refusal."""
        answers: dict[tuple[str, str], str | None] | None = getattr(
            self, "_api_tls_policy_answers", None
        )
        if answers is None:
            answers = {}
            self._api_tls_policy_answers = answers
        return answers

    def api_tls_targets(
        self,
        stack_name: str | None = None,
        *,
        all_stacks: bool = True,
        exclusively: bool = False,
    ) -> list[ApiTlsTarget]:
        """The REST APIs a deploy of ``stack_name``, or of every stack, can create or update.

        Every API of the deployment for ``all_stacks``. Otherwise the named
        stack's own API and, unless ``exclusively``, the global API when the
        stack depends on the API Gateway stack, which CDK then deploys first:
        every stack does except the global, analytics and persistent stacks.
        """
        from gco.partitions import gap_for, partition_of

        from ..config import _load_cdk_json

        project = self.config.project_name
        regions = _load_cdk_json()
        api_region = str(regions.get("api_gateway") or self.config.api_gateway_region)
        partition = partition_of(api_region)
        # app.py makes the global API edge-optimized where Global Accelerator exists.
        edge = partition is not None and gap_for(partition, "global_accelerator") is None
        global_api = ApiTlsTarget("the global API", f"{project}-api-gateway", api_region, edge)
        every = [global_api] + [
            ApiTlsTarget(
                f"the regional API bridge in {region}",
                f"{project}-regional-api-{region}",
                str(region),
                False,
            )
            for region in regions.get("regional") or []
        ]
        if all_stacks or stack_name is None:
            return every
        named = [target for target in every if target.stack_name == stack_name]
        independent = (
            stack_name == f"{project}-global"
            or _is_analytics_stack(stack_name, project_name=project)
            or _is_persistent_stack(stack_name, project_name=project)
        )
        if exclusively or independent or global_api in named:
            return named
        return [global_api, *named]

    def check_api_tls_policies(
        self,
        targets: Sequence[ApiTlsTarget] | None = None,
        *,
        log: Callable[[str], None] = print,
    ) -> None:
        """Ask API Gateway whether it accepts the policy of each API in ``targets``.

        ``targets`` defaults to every API of the deployment. Nothing is asked
        under ``legacy``, which names no policy.

        Raises:
            ApiTlsPolicyRefusedError: API Gateway refused a policy; the message
                names each API and Region, API Gateway's answer and the way out.
        """
        setting = _read_setting()
        if setting is None or setting == "legacy":
            return
        refusals: list[str] = []
        for target in self.api_tls_targets() if targets is None else targets:
            policy = security_policy(setting, edge_optimized=target.edge_optimized)
            assert policy is not None  # every setting but legacy names a policy
            refusal = self._api_tls_answer(target, policy, log=log)
            if refusal:
                kind = "an edge-optimized" if target.edge_optimized else "a Regional"
                refusals.append(
                    f"{target.scope}: asked for {kind} REST API with {policy} in "
                    f"{target.region}, API Gateway answered: {refusal}"
                )
        if refusals:
            raise ApiTlsPolicyRefusedError(_refusal_message(setting, refusals))

    def _api_tls_answer(
        self, target: ApiTlsTarget, policy: str, *, log: Callable[[str], None]
    ) -> str | None:
        """API Gateway's refusal of ``policy`` for ``target``; ``None`` or empty to go ahead."""
        answers = self._api_tls_answers()
        key = (target.region, policy)
        if key not in answers:
            if self._deployed_api_policy(target) == policy:
                answers[key] = None
            else:
                answers[key] = self._ask_api_gateway(target, policy, log=log)
        return answers[key]

    def _ask_api_gateway(
        self, target: ApiTlsTarget, policy: str, *, log: Callable[[str], None]
    ) -> str | None:
        log(
            f"  Checking that API Gateway in {target.region} accepts {policy} for {target.scope}..."
        )
        try:
            return self._probe_api_tls_policy(target, policy, log=log)
        except _CannotCheck as exc:
            log(
                f"  Warning: could not check that API Gateway in {target.region} accepts "
                f"{policy} ({exc}). The deploy goes ahead; if API Gateway refuses the "
                "policy, CloudFormation reports it."
            )
            return _UNKNOWN

    def _deployed_api_policy(self, target: ApiTlsTarget) -> str | None:
        """The security policy of the target's deployed REST API; ``None`` when there is none."""
        try:
            stacks = _client("cloudformation", target.region).describe_stacks(
                StackName=target.stack_name
            )["Stacks"]
            outputs = (stacks[0].get("Outputs") or []) if stacks else []
            api_ids = [
                _api_id(output.get("OutputValue"))
                for output in outputs
                if output.get("OutputKey") in _ENDPOINT_OUTPUTS
            ]
            api_id = next((value for value in api_ids if value), None)
            if api_id is None:
                return None
            api = _client("apigateway", target.region).get_rest_api(restApiId=api_id)
        except Exception:  # an absent stack or API, or no permission: the probe decides
            return None
        policy = api.get("securityPolicy")
        return str(policy) if policy else None

    def _probe_api_tls_policy(
        self, target: ApiTlsTarget, policy: str, *, log: Callable[[str], None]
    ) -> str | None:
        """Create a REST API with ``policy`` and delete it; API Gateway's refusal, if it refuses.

        Raises:
            _CannotCheck: API Gateway could not be asked.
        """
        client = _client("apigateway", target.region)
        name = f"{self.config.project_name}-tls-policy-check"
        request = {
            "name": name,
            "description": f"Created and deleted by gco to check that API Gateway accepts {policy}",
            "endpointConfiguration": {"types": ["EDGE" if target.edge_optimized else "REGIONAL"]},
            "securityPolicy": policy,
            "endpointAccessMode": ENDPOINT_ACCESS_MODE,
        }
        try:
            created = _throttled(lambda: client.create_rest_api(**request), log=log)
        except _CannotCheck:
            raise
        except Exception as exc:
            code, message = _error(exc)
            if code in _REFUSED:
                return f"{message} ({code})"
            raise _CannotCheck(f"{code or type(exc).__name__}: {message}") from exc
        api_id = str(created["id"])
        try:
            _throttled(lambda: client.delete_rest_api(restApiId=api_id), log=log, conflict=True)
        except Exception as exc:
            code, message = _error(exc)
            if code != "NotFoundException":
                log(
                    f"  Warning: could not delete the REST API {api_id} ({name}) that checked "
                    f"the TLS security policy in {target.region} ({message}). Delete it with: "
                    f"aws apigateway delete-rest-api --region {target.region} "
                    f"--rest-api-id {api_id}"
                )
        return None

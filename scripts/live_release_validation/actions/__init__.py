"""One module per live-validation action.

Each module here owns exactly one registry entry (``actions/deploy.py`` ->
``deploy``), so the file you open matches the action name printed in the run
log and the row in the ``docs/LIVE_RELEASE_VALIDATION.md`` contract table.
Two of them pair naturally and share a module: ``api`` and ``sqs`` are the
same Job lifecycle over two transports, so both live in ``actions/jobs.py``.

Action handlers take a ``RunContext`` and return the JSON-able evidence dict
the runner stores in the checkpoint and both reports. They compose helpers
from the sibling packages rather than reaching into each other:

* ``..ownership`` — proves what this run created and may destroy
* ``..cleanup`` — deletes exactly those proven-owned resources
* ``..checks`` — reusable polling/validation helpers
* ``..protected`` / ``..context`` — ownership boundary and run identity

See ``scripts/live_release_validation/README.md`` for when to add a new
action versus extending an existing one.
"""

from .analytics import action_analytics
from .baseline import action_baseline
from .central_queue import action_central_queue_lifecycle
from .convergence import action_convergence
from .deploy import action_deploy
from .destroy import action_destroy, destroy_deployment
from .eks_capabilities import action_eks_capabilities
from .final_inventory import action_final_inventory
from .hyperpod import action_hyperpod
from .inference import action_inference
from .jobs import action_api_lifecycle, action_sqs_lifecycle
from .keep_warm import action_keep_warm
from .network_posture import action_network_posture
from .opencost import action_opencost
from .platform_workloads import action_platform_workloads
from .pod_terminations import action_pod_terminations
from .policy import action_policy
from .preflight import action_preflight
from .sandboxes import action_sandboxes
from .schedulers import action_schedulers
from .topology import action_topology
from .tracing import action_tracing

__all__ = [
    "action_analytics",
    "action_api_lifecycle",
    "action_baseline",
    "action_central_queue_lifecycle",
    "action_convergence",
    "action_deploy",
    "action_destroy",
    "action_eks_capabilities",
    "action_final_inventory",
    "action_hyperpod",
    "action_inference",
    "action_keep_warm",
    "action_network_posture",
    "action_opencost",
    "action_platform_workloads",
    "action_pod_terminations",
    "action_policy",
    "action_preflight",
    "action_sandboxes",
    "action_schedulers",
    "action_sqs_lifecycle",
    "action_topology",
    "action_tracing",
    "destroy_deployment",
]

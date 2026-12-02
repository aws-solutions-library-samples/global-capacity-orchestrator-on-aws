"""Three groups against `gco_mcp/mission/criteria_scaffold.py`. Deterministic
generator — keyword-template lookups produce the expected criterion shape with
the placeholder fallback when no keyword matches. Validator contract — every
output of the deterministic generator is accepted by `validate_criteria` (so
the file is immediately usable with `mission start --criteria-file`). Sampling
path — `generate_sampled_criteria` walks the retry loop correctly: well-formed
array succeeds in one attempt; garbage-then-valid succeeds on retry; garbage
every attempt eventually raises `ScaffoldSamplingError`. Plus the metric-path
normaliser, the predicate-attribute autofix, and the prompt-content assertions
(rejected examples, `tool_call_succeeded` guidance, dict-method allowlist).

Three groups of tests:

* **Deterministic generator** — keyword-template lookups produce the
  expected criterion shape, with a fallback placeholder when no
  keyword matches.
* **Validator contract** — every output of the deterministic generator
  is accepted by :func:`mission.validation.validate_criteria`. This
  is a **contract test**: no matter what directive shape we throw at
  the generator, the result has to be a file the operator can hand to
  ``mission start --criteria-file`` without further editing.
* **Sampling path** — :func:`generate_sampled_criteria` walks its
  retry loop correctly: a backend that returns a well-formed JSON
  array succeeds in one attempt; a backend that returns garbage and
  then a valid array succeeds on the retry; a backend that returns
  garbage on every attempt eventually raises
  :class:`ScaffoldSamplingError`.
"""

from __future__ import annotations

import ast
import json
from typing import Any

import pytest

from gco_mcp.mission import criteria_scaffold
from gco_mcp.mission import validation as mission_validation

# ---------------------------------------------------------------------------
# Deterministic generator
# ---------------------------------------------------------------------------


class TestDeterministicLossKeyword:
    """Loss-flavoured directives produce a metric_threshold with op '<='."""

    def test_loss_keyword_produces_metric_threshold(self) -> None:
        result = criteria_scaffold.generate_deterministic_criteria(
            "Drive validation loss below 0.1."
        )
        assert len(result) == 1
        c = result[0]
        assert c["kind"] == "metric_threshold"
        assert c["op"] == "<="
        assert c["required"] is True
        # The metric name reflects the captured keyword.
        assert "loss" in c["metric"]

    def test_latency_keyword_produces_metric_threshold(self) -> None:
        result = criteria_scaffold.generate_deterministic_criteria("Reduce request latency.")
        assert len(result) == 1
        c = result[0]
        assert c["kind"] == "metric_threshold"
        assert c["op"] == "<="
        # The metric path is prefixed with ``metrics.`` so the engine's
        # dot-path resolver against the Observation root picks up the
        # value the dispatcher returns under ``{"metrics": {...}}``.
        # Without the prefix the criterion would land as
        # ``inconclusive: metric_path_missing`` on every iteration.
        assert c["metric"] == "metrics.latency"


class TestDeterministicHigherIsBetter:
    """Accuracy-flavoured directives produce a metric_threshold with op '>='."""

    def test_accuracy_keyword_produces_metric_threshold(self) -> None:
        result = criteria_scaffold.generate_deterministic_criteria(
            "Improve validation accuracy above 90 percent."
        )
        assert len(result) == 1
        c = result[0]
        assert c["kind"] == "metric_threshold"
        assert c["op"] == ">="
        assert "accuracy" in c["metric"]

    def test_throughput_keyword_produces_metric_threshold(self) -> None:
        result = criteria_scaffold.generate_deterministic_criteria("Increase throughput.")
        assert len(result) == 1
        assert result[0]["op"] == ">="
        # See the latency-keyword test above for the ``metrics.`` prefix
        # rationale — the dispatcher emits ``{"metrics": {...}}`` and the
        # engine's metric-path resolver walks against the Observation root.
        assert result[0]["metric"] == "metrics.throughput"


class TestDeterministicSearchKeyword:
    """Search-flavoured directives produce a predicate criterion."""

    def test_find_keyword_produces_predicate(self) -> None:
        result = criteria_scaffold.generate_deterministic_criteria(
            "Find documentation about inference endpoints."
        )
        assert len(result) == 1
        c = result[0]
        assert c["kind"] == "predicate"
        assert c["required"] is True
        assert "tool_results" in c["expression"]

    def test_search_keyword_produces_predicate(self) -> None:
        result = criteria_scaffold.generate_deterministic_criteria(
            "Search the AWS catalog for GPU instance types."
        )
        assert result[0]["kind"] == "predicate"

    def test_discover_keyword_produces_predicate(self) -> None:
        result = criteria_scaffold.generate_deterministic_criteria(
            "Discover suitable training images."
        )
        assert result[0]["kind"] == "predicate"


class TestDeterministicEventKeyword:
    """Event-flavoured directives produce an event criterion."""

    def test_succeeded_keyword_produces_event(self) -> None:
        result = criteria_scaffold.generate_deterministic_criteria(
            "Wait for the training job to have succeeded."
        )
        assert len(result) == 1
        c = result[0]
        assert c["kind"] == "event"
        assert c["event_name"]


class TestDeterministicDefaultFallback:
    """Generic directives produce a single placeholder predicate."""

    def test_generic_directive_produces_placeholder(self) -> None:
        result = criteria_scaffold.generate_deterministic_criteria(
            "Make the cluster better somehow."
        )
        assert len(result) == 1
        c = result[0]
        assert c["kind"] == "predicate"
        assert c["expression"] == "True"
        assert c["required"] is True
        # The TODO note signals the operator to edit before use.
        assert "TODO" in c["description"]

    def test_empty_directive_produces_placeholder(self) -> None:
        result = criteria_scaffold.generate_deterministic_criteria("")
        assert len(result) == 1
        assert result[0]["kind"] == "predicate"
        assert result[0]["expression"] == "True"


class TestValidatesAgainstValidateCriteria:
    """Every deterministic output is accepted by validate_criteria.

    Contract test: the scaffolder's job is to produce a file the
    operator can use immediately. A regression that emitted a missing
    or malformed key would surface here. Coverage spans every keyword
    template plus the placeholder fallback.
    """

    @pytest.mark.parametrize(
        "directive",
        [
            "Drive validation loss below 0.1.",
            "Reduce inference latency.",
            "Drop the error rate.",
            "Lower training cost.",
            "Improve validation accuracy.",
            "Increase throughput.",
            "Boost recall on the test set.",
            "Push F1 higher.",
            "Find related examples.",
            "Search for matching docs.",
            "Discover usable images.",
            "Locate the nearest GPU pool.",
            "Wait for the job to have succeeded.",
            "Confirm the model has finished.",
            "Make things better.",  # default fallback
            "",  # empty falls back to placeholder
            "Drive XYZ to ABC.",  # unmatched keyword falls back
        ],
    )
    def test_directive_produces_accepted_criteria(self, directive: str) -> None:
        result = criteria_scaffold.generate_deterministic_criteria(directive)
        # validate_criteria mutates the dicts to attach _parsed_ast for
        # predicate entries; we don't care about the return value.
        mission_validation.validate_criteria(result)


# ---------------------------------------------------------------------------
# Sampling path
# ---------------------------------------------------------------------------


class _FakeBackend:
    """Test-only stub backend with a canned response queue."""

    backend_name = "mcp"
    model_id = "test-model"

    def __init__(self, responses: list[str | Exception]) -> None:
        self._queue: list[str | Exception] = list(responses)
        self.calls: list[str] = []

    async def sample(self, prompt: Any) -> str:
        rendered = prompt.assemble()
        self.calls.append(rendered)
        if not self._queue:
            raise RuntimeError("no canned response left")
        next_response = self._queue.pop(0)
        if isinstance(next_response, Exception):
            raise next_response
        return next_response


class TestGenerateSampledCriteria:
    """Drive the sampling loop with a stub backend."""

    @pytest.mark.asyncio
    async def test_first_attempt_succeeds(self) -> None:
        canned = (
            "["
            '{"criterion_id": "loss", "kind": "metric_threshold", '
            '"required": true, "metric": "val_loss", "op": "<=", '
            '"target": 0.1}'
            "]"
        )
        backend = _FakeBackend([canned])
        result = await criteria_scaffold.generate_sampled_criteria(
            backend,  # type: ignore[arg-type]
            "Drive validation loss below 0.1.",
            allowlist=["find_examples"],
        )
        assert len(result) == 1
        assert result[0]["criterion_id"] == "loss"
        assert "_parsed_ast" not in result[0]  # private keys stripped
        assert len(backend.calls) == 1

    @pytest.mark.asyncio
    async def test_retry_after_garbage(self) -> None:
        valid = (
            "["
            '{"criterion_id": "loss", "kind": "metric_threshold", '
            '"required": true, "metric": "val_loss", "op": "<=", '
            '"target": 0.1}'
            "]"
        )
        backend = _FakeBackend(["this is not JSON", valid])
        result = await criteria_scaffold.generate_sampled_criteria(
            backend,  # type: ignore[arg-type]
            "Drive validation loss below 0.1.",
            retries=3,
        )
        assert len(result) == 1
        # The second prompt should carry a feedback block.
        assert "Feedback on previous attempt" in backend.calls[1]
        assert len(backend.calls) == 2

    @pytest.mark.asyncio
    async def test_all_retries_fail(self) -> None:
        backend = _FakeBackend(["garbage1", "garbage2", "garbage3"])
        with pytest.raises(criteria_scaffold.ScaffoldSamplingError) as excinfo:
            await criteria_scaffold.generate_sampled_criteria(
                backend,  # type: ignore[arg-type]
                "Drive validation loss below 0.1.",
                retries=2,
            )
        assert excinfo.value.last_reason == "json_parse"
        # retries=2 means 3 total attempts (initial + 2 retries).
        assert len(backend.calls) == 3

    @pytest.mark.asyncio
    async def test_validator_rejection_triggers_retry(self) -> None:
        bad_payload = '[{"criterion_id": "x"}]'  # missing kind/required
        good_payload = (
            '[{"criterion_id": "x", "kind": "predicate", "required": true, "expression": "True"}]'
        )
        backend = _FakeBackend([bad_payload, good_payload])
        result = await criteria_scaffold.generate_sampled_criteria(
            backend,  # type: ignore[arg-type]
            "Make things great.",
            retries=2,
        )
        assert len(result) == 1
        # Feedback prompt mentions the rejection reason.
        assert "Rejection reason" in backend.calls[1]

    @pytest.mark.asyncio
    async def test_transport_error_propagates(self) -> None:
        backend = _FakeBackend([RuntimeError("network down")])
        with pytest.raises(criteria_scaffold.ScaffoldSamplingError) as excinfo:
            await criteria_scaffold.generate_sampled_criteria(
                backend,  # type: ignore[arg-type]
                "anything",
            )
        assert excinfo.value.last_reason == "transport_error"

    @pytest.mark.asyncio
    async def test_max_criteria_truncates(self) -> None:
        # Backend emits 6 entries; max_criteria=3 should truncate.
        entries = [
            f'{{"criterion_id": "c{i}", "kind": "predicate", '
            f'"required": false, "expression": "True"}}'
            for i in range(6)
        ]
        canned = "[" + ",".join(entries) + "]"
        backend = _FakeBackend([canned])
        result = await criteria_scaffold.generate_sampled_criteria(
            backend,  # type: ignore[arg-type]
            "anything",
            max_criteria=3,
        )
        assert len(result) == 3

    @pytest.mark.asyncio
    async def test_markdown_fenced_response_is_parsed(self) -> None:
        fenced = (
            "```json\n"
            "["
            '{"criterion_id": "loss", "kind": "metric_threshold", '
            '"required": true, "metric": "val_loss", "op": "<=", '
            '"target": 0.1}'
            "]\n"
            "```"
        )
        backend = _FakeBackend([fenced])
        result = await criteria_scaffold.generate_sampled_criteria(
            backend,  # type: ignore[arg-type]
            "Drive validation loss below 0.1.",
        )
        assert len(result) == 1
        assert result[0]["criterion_id"] == "loss"


# ---------------------------------------------------------------------------
# Prompt builder
# ---------------------------------------------------------------------------


class TestBuildScaffoldPrompt:
    """The prompt builder produces stable, parseable output."""

    def test_prompt_contains_directive(self) -> None:
        prompt = criteria_scaffold.build_scaffold_prompt("Lower latency.")
        assert "Lower latency." in prompt
        # Always asks for JSON array output.
        assert "JSON array" in prompt

    def test_prompt_lists_allowlist(self) -> None:
        prompt = criteria_scaffold.build_scaffold_prompt(
            "Lower latency.",
            allowlist=["find_examples", "find_docs"],
        )
        assert "find_examples" in prompt
        assert "find_docs" in prompt

    def test_prompt_with_no_allowlist_says_none(self) -> None:
        prompt = criteria_scaffold.build_scaffold_prompt("Lower latency.")
        assert "(none specified)" in prompt

    def test_feedback_appended_when_provided(self) -> None:
        prompt = criteria_scaffold.build_scaffold_prompt(
            "Lower latency.",
            feedback="Previous attempt missing required key 'kind'.",
        )
        assert "Feedback on previous attempt" in prompt
        assert "missing required key" in prompt

    def test_max_criteria_in_prompt(self) -> None:
        prompt = criteria_scaffold.build_scaffold_prompt(
            "Lower latency.",
            max_criteria=7,
        )
        assert "at most 7" in prompt


class TestPromptObservationSchema:
    """The prompt teaches the model the Observation shape and metric path convention.

    A live smoke test against Bedrock revealed that without explicit
    schema documentation the model emits bare metric names
    (``"val_loss"``) instead of the dot-path
    (``"metrics.val_loss"``) the engine actually walks. Sessions
    built from those criteria silently evaluated
    ``inconclusive: metric_path_missing`` on every iteration. The
    prompt now documents the Observation shape and the metric-path
    convention; pin those documentation strings here so a future
    edit that drops them flips this test red.
    """

    def test_prompt_describes_observation_fields(self) -> None:
        """The prompt names every Observation field the validator exposes."""
        prompt = criteria_scaffold.build_scaffold_prompt("Lower latency.")
        assert "Observation shape" in prompt
        # Each canonical Observation field is mentioned by name so
        # the model knows what subscripts predicates can reach.
        assert "tool_results" in prompt
        assert '"metrics"' in prompt
        assert '"events"' in prompt

    def test_prompt_documents_metric_dot_path_convention(self) -> None:
        """The prompt explicitly says metric paths are dot-paths into ``metrics``."""
        prompt = criteria_scaffold.build_scaffold_prompt("Lower latency.")
        # The prompt names the canonical example so the model emits
        # ``metrics.val_loss`` rather than ``val_loss``.
        assert "metrics.val_loss" in prompt
        # And explicitly warns about the bare-name failure mode so a
        # future model that needs more hand-holding understands the
        # consequence.
        assert "metric_path_missing" in prompt

    def test_prompt_warns_about_attribute_access(self) -> None:
        """The prompt tells the model attribute access is rejected.

        The predicate AST validator rejects attribute access on
        ``obs`` (``obs.metrics`` raises ``attribute_target_not_allowed``)
        but accepts subscript notation (``obs['metrics']``). Models
        that emit attribute access burn retries; the prompt now
        flags this convention explicitly.
        """
        prompt = criteria_scaffold.build_scaffold_prompt("Lower latency.")
        assert "subscript" in prompt.lower()


class TestNormalizeMetricPath:
    """``_normalize_metric_path`` injects ``metrics.`` prefix on bare names."""

    def test_bare_name_gets_metrics_prefix(self) -> None:
        """A metric_threshold criterion with no ``.`` gets ``metrics.`` prefix."""
        out = criteria_scaffold._normalize_metric_path(
            {
                "criterion_id": "loss",
                "kind": "metric_threshold",
                "metric": "val_loss",
                "op": "<",
                "target": 0.1,
            }
        )
        assert out["metric"] == "metrics.val_loss"

    def test_already_qualified_path_passes_through(self) -> None:
        """A metric path that already contains a ``.`` is left alone."""
        out = criteria_scaffold._normalize_metric_path(
            {
                "criterion_id": "loss",
                "kind": "metric_threshold",
                "metric": "metrics.val_loss",
                "op": "<",
                "target": 0.1,
            }
        )
        assert out["metric"] == "metrics.val_loss"

    def test_arbitrary_dot_path_passes_through(self) -> None:
        """Tool-results dot-paths are not rewritten — only bare names are."""
        out = criteria_scaffold._normalize_metric_path(
            {
                "criterion_id": "score",
                "kind": "metric_threshold",
                "metric": "tool_results.0.score",
                "op": ">=",
                "target": 0.9,
            }
        )
        assert out["metric"] == "tool_results.0.score"

    def test_non_metric_threshold_passes_through(self) -> None:
        """``predicate`` and ``event`` criteria are never touched."""
        pred = {
            "criterion_id": "p",
            "kind": "predicate",
            "expression": "obs['x'] > 0",
            "required": True,
        }
        assert criteria_scaffold._normalize_metric_path(pred) is pred
        evt = {
            "criterion_id": "e",
            "kind": "event",
            "event_name": "started",
            "required": True,
        }
        assert criteria_scaffold._normalize_metric_path(evt) is evt

    def test_does_not_mutate_input(self) -> None:
        """The normaliser returns a shallow copy; the input is untouched."""
        original = {
            "criterion_id": "loss",
            "kind": "metric_threshold",
            "metric": "val_loss",
            "op": "<",
            "target": 0.1,
        }
        out = criteria_scaffold._normalize_metric_path(original)
        assert out is not original
        assert original["metric"] == "val_loss"  # input still bare
        assert out["metric"] == "metrics.val_loss"  # output prefixed

    def test_empty_or_non_string_metric_passes_through(self) -> None:
        """Defensive: a malformed metric value triggers the ``return criterion`` path."""
        # The validator will reject these later; the normaliser just
        # passes them through so the validator's error message stays
        # the canonical signal.
        empty = {"kind": "metric_threshold", "metric": ""}
        assert criteria_scaffold._normalize_metric_path(empty) is empty
        non_str = {"kind": "metric_threshold", "metric": 42}
        assert criteria_scaffold._normalize_metric_path(non_str) is non_str


class TestNormalizeKindName:
    """``_normalize_kind_name`` rewrites known typo aliases to canonical kind names.

    The closed alias map covers every typo we have observed in the
    captured fixture corpus under
    ``tests/fixtures/scaffold_responses/``. Adding a new entry to
    the map is the right move only when a captured model produces a
    near-miss that the rejection-feedback retry loop does not
    rescue on the next attempt.
    """

    def test_canonical_kind_passes_through(self) -> None:
        """A criterion with the canonical kind is returned unchanged."""
        crit = {
            "criterion_id": "x",
            "kind": "tool_call_succeeded",
            "required": True,
            "tool_name": "find_docs",
        }
        assert criteria_scaffold._normalize_kind_name(crit) is crit

    def test_pluralised_alias_canonicalised(self) -> None:
        """``tool_calls_succeeded`` -> ``tool_call_succeeded`` (Llama 4 Scout)."""
        crit = {
            "criterion_id": "x",
            "kind": "tool_calls_succeeded",
            "required": True,
            "tool_name": "find_docs",
        }
        out = criteria_scaffold._normalize_kind_name(crit)
        assert out is not crit
        assert out["kind"] == "tool_call_succeeded"
        # Non-kind fields pass through verbatim.
        assert out["tool_name"] == "find_docs"

    def test_hyphenated_alias_canonicalised(self) -> None:
        """``tool-call-succeeded`` -> ``tool_call_succeeded`` (kebab-case)."""
        crit = {
            "criterion_id": "x",
            "kind": "tool-call-succeeded",
            "required": True,
            "tool_name": "find_docs",
        }
        out = criteria_scaffold._normalize_kind_name(crit)
        assert out["kind"] == "tool_call_succeeded"

    def test_metric_threshold_hyphen_alias_canonicalised(self) -> None:
        """``metric-threshold`` -> ``metric_threshold`` (kebab-case)."""
        crit = {
            "criterion_id": "x",
            "kind": "metric-threshold",
            "required": True,
            "metric": "metrics.val_loss",
            "op": "<",
            "target": 0.1,
        }
        out = criteria_scaffold._normalize_kind_name(crit)
        assert out["kind"] == "metric_threshold"

    def test_unknown_kind_passes_through(self) -> None:
        """A kind not in the alias map is left for the validator to reject."""
        crit = {"criterion_id": "x", "kind": "totally-made-up-kind"}
        assert criteria_scaffold._normalize_kind_name(crit) is crit

    def test_missing_or_non_string_kind_passes_through(self) -> None:
        """Defensive: malformed kinds are handed to the validator unchanged."""
        empty = {"criterion_id": "x"}
        assert criteria_scaffold._normalize_kind_name(empty) is empty
        non_str: dict[str, object] = {"kind": 42}
        assert criteria_scaffold._normalize_kind_name(non_str) is non_str

    def test_does_not_mutate_input(self) -> None:
        """The normaliser returns a shallow copy when it rewrites."""
        original = {
            "criterion_id": "x",
            "kind": "tool_calls_succeeded",
            "required": True,
            "tool_name": "find_docs",
        }
        out = criteria_scaffold._normalize_kind_name(original)
        assert original["kind"] == "tool_calls_succeeded"  # input untouched
        assert out["kind"] == "tool_call_succeeded"

    @pytest.mark.asyncio
    async def test_sampling_loop_recovers_kind_alias(self) -> None:
        """End-to-end: a pluralised kind is canonicalised before the validator."""
        canned = (
            "["
            '{"criterion_id": "find_docs_called", "kind": "tool_calls_succeeded", '
            '"required": true, "tool_name": "find_docs"}'
            "]"
        )
        backend = _FakeBackend([canned])
        result = await criteria_scaffold.generate_sampled_criteria(
            backend,  # type: ignore[arg-type]
            "Find documentation.",
            allowlist=["find_docs"],
        )
        assert len(result) == 1
        assert result[0]["kind"] == "tool_call_succeeded"
        # And the backend was hit exactly once — no retry burned.
        assert len(backend.calls) == 1


class TestAutofixPredicate:
    """``_autofix_predicate`` rewrites attribute-walk predicates into subscript form.

    The scaffold loop runs this best-effort rewrite after the metric-path
    normaliser and before the validator. Mechanical attribute-to-subscript
    rewrites cover the most common rejection class (``call_target_not_name``
    on attribute walks) without burning a retry; method-call shapes that
    cannot be rewritten safely fall through to the standard
    retry-with-feedback path.
    """

    def test_already_valid_predicate_unchanged(self) -> None:
        """A predicate that already validates is returned verbatim."""
        crit = {
            "criterion_id": "x",
            "kind": "predicate",
            "required": True,
            "expression": "len(obs['tool_results']) > 0",
        }
        out = criteria_scaffold._autofix_predicate(crit)
        # When the source already validates, return the input dict
        # unchanged so the caller can detect "did nothing" by identity.
        assert out is crit

    def test_nested_attribute_walk_rewritten_to_subscript(self) -> None:
        """``obs.metrics.val_loss`` -> ``obs['metrics']['val_loss']``."""
        crit = {
            "criterion_id": "loss",
            "kind": "predicate",
            "required": True,
            "expression": "obs.metrics.val_loss < 0.1",
        }
        out = criteria_scaffold._autofix_predicate(crit)
        assert out is not crit
        assert out["expression"] == "obs['metrics']['val_loss'] < 0.1"

    def test_single_level_attribute_rewritten_to_subscript(self) -> None:
        """``obs.events`` is rejected by the validator, so it is rewritten too."""
        crit = {
            "criterion_id": "events",
            "kind": "predicate",
            "required": True,
            "expression": "len(obs.events) > 0",
        }
        out = criteria_scaffold._autofix_predicate(crit)
        assert out["expression"] == "len(obs['events']) > 0"

    def test_mixed_subscript_then_attribute_rewritten(self) -> None:
        """``obs.tool_results[0].score`` -> ``obs['tool_results'][0]['score']``."""
        crit = {
            "criterion_id": "score",
            "kind": "predicate",
            "required": True,
            "expression": "obs.tool_results[0].score > 0.9",
        }
        out = criteria_scaffold._autofix_predicate(crit)
        assert out["expression"] == "obs['tool_results'][0]['score'] > 0.9"

    def test_method_call_on_obs_left_unchanged(self) -> None:
        """``obs.tool_results.any()`` cannot be safely rewritten — left alone.

        The standard retry-with-feedback loop is responsible for teaching
        the model to use ``any(... for ... in obs[...])`` instead.
        """
        crit = {
            "criterion_id": "x",
            "kind": "predicate",
            "required": True,
            "expression": "obs.tool_results.any()",
        }
        out = criteria_scaffold._autofix_predicate(crit)
        # Returned verbatim so the validator emits the original
        # rejection token the model needs as feedback.
        assert out is crit

    def test_obs_get_method_left_unchanged(self) -> None:
        """``obs.get('x')`` is a method call on obs — autofix bails."""
        crit = {
            "criterion_id": "x",
            "kind": "predicate",
            "required": True,
            "expression": "obs.get('tool_results') is not None",
        }
        out = criteria_scaffold._autofix_predicate(crit)
        assert out is crit

    def test_non_predicate_passes_through(self) -> None:
        """``metric_threshold`` and ``event`` criteria are never touched."""
        metric = {
            "criterion_id": "loss",
            "kind": "metric_threshold",
            "metric": "metrics.val_loss",
            "op": "<",
            "target": 0.1,
        }
        assert criteria_scaffold._autofix_predicate(metric) is metric
        evt = {
            "criterion_id": "e",
            "kind": "event",
            "event_name": "done",
            "required": True,
        }
        assert criteria_scaffold._autofix_predicate(evt) is evt

    def test_missing_or_non_string_expression_passes_through(self) -> None:
        """Defensive: malformed expressions are handed to the validator unchanged."""
        empty = {"kind": "predicate", "expression": ""}
        assert criteria_scaffold._autofix_predicate(empty) is empty
        non_str = {"kind": "predicate", "expression": 42}
        assert criteria_scaffold._autofix_predicate(non_str) is non_str

    def test_syntax_error_passes_through(self) -> None:
        """A predicate with bad Python syntax is left alone for the validator."""
        crit = {
            "criterion_id": "x",
            "kind": "predicate",
            "required": True,
            "expression": "obs..tool_results > 0",  # SyntaxError
        }
        out = criteria_scaffold._autofix_predicate(crit)
        assert out is crit

    def test_does_not_mutate_input(self) -> None:
        """The autofix returns a shallow copy; the input dict is untouched."""
        original = {
            "criterion_id": "loss",
            "kind": "predicate",
            "required": True,
            "expression": "obs.metrics.val_loss < 0.1",
        }
        out = criteria_scaffold._autofix_predicate(original)
        assert out is not original
        assert original["expression"] == "obs.metrics.val_loss < 0.1"

    @pytest.mark.asyncio
    async def test_sampling_loop_recovers_attribute_walk(self) -> None:
        """End-to-end: an attribute-walk response is autofixed and accepted.

        The sampling loop should run the autofix before the validator so a
        single ``obs.metrics.val_loss``-style response succeeds on the
        first attempt — no retry needed.
        """
        canned = (
            "["
            '{"criterion_id": "loss", "kind": "predicate", "required": true, '
            '"expression": "obs.metrics.val_loss < 0.1"}'
            "]"
        )
        backend = _FakeBackend([canned])
        result = await criteria_scaffold.generate_sampled_criteria(
            backend,  # type: ignore[arg-type]
            "Drive validation loss below 0.1.",
            allowlist=[],
        )
        assert len(result) == 1
        # The autofix injected subscript notation before the validator
        # ever saw the source.
        assert result[0]["expression"] == "obs['metrics']['val_loss'] < 0.1"
        # And the backend was hit exactly once — no retry burned.
        assert len(backend.calls) == 1


class TestPromptRejectedExamples:
    """The scaffolder prompt shows concrete REJECTED predicate forms.

    Negative examples land harder than allowlist-only prose for catching
    the model's default Pythonic idioms.
    """

    def test_prompt_shows_method_call_rejection(self) -> None:
        prompt = criteria_scaffold.build_scaffold_prompt("Find documents.")
        assert "REJECTED predicate expressions" in prompt
        # Concrete examples covering the two main rejection classes the
        # validator surfaces today: nested attribute walks and method
        # calls outside the read-only-accessor allowlist.
        assert "obs.metrics.val_loss" in prompt
        assert ".count(" in prompt
        assert "getattr" in prompt

    def test_prompt_shows_accepted_examples(self) -> None:
        prompt = criteria_scaffold.build_scaffold_prompt("Find documents.")
        assert "ACCEPTED predicate expressions" in prompt
        assert "len(obs['tool_results']) > 0" in prompt
        # The relaxed validator now accepts dict-method calls; the
        # prompt must teach that explicitly so the model reaches for
        # ``r.get(...)`` instead of writing a less-readable predicate.
        assert "r.get('_status')" in prompt


class TestDeterministicAllowlistAware:
    """When a search-flavoured directive ships with an allowlist, the
    deterministic generator emits per-tool ``tool_call_succeeded`` criteria.

    This keeps the most common Mission goal — "this tool ran" — out of
    the predicate AST sandbox entirely, sidestepping the whole class of
    rejection failures the sampling path was hitting.
    """

    def test_search_with_allowlist_emits_tool_call_succeeded(self) -> None:
        result = criteria_scaffold.generate_deterministic_criteria(
            "Find documentation about inference endpoints.",
            allowlist=["find_docs", "find_examples"],
        )
        assert len(result) == 2
        assert {c["kind"] for c in result} == {"tool_call_succeeded"}
        assert {c["tool_name"] for c in result} == {"find_docs", "find_examples"}
        for c in result:
            assert c["required"] is True

    def test_search_without_allowlist_falls_back_to_predicate(self) -> None:
        # No allowlist -> the existing predicate-fallback shape stays put.
        result = criteria_scaffold.generate_deterministic_criteria(
            "Find documentation about inference endpoints."
        )
        assert len(result) == 1
        assert result[0]["kind"] == "predicate"
        assert "tool_results" in result[0]["expression"]

    def test_max_criteria_caps_per_tool_emission(self) -> None:
        """``max_criteria`` truncates the per-tool list."""
        result = criteria_scaffold.generate_deterministic_criteria(
            "Find documents.",
            allowlist=["a", "b", "c", "d", "e", "f"],
            max_criteria=3,
        )
        assert len(result) == 3
        assert [c["tool_name"] for c in result] == ["a", "b", "c"]

    def test_non_search_directive_ignores_allowlist(self) -> None:
        # Loss directives still produce metric_threshold; the allowlist
        # is a hint for search-flavoured goals only.
        result = criteria_scaffold.generate_deterministic_criteria(
            "Drive validation loss below 0.1.",
            allowlist=["foo", "bar"],
        )
        assert len(result) == 1
        assert result[0]["kind"] == "metric_threshold"

    def test_each_tool_call_succeeded_validates_through_validate_criteria(self) -> None:
        """Output of the new path round-trips through the structural validator."""
        from gco_mcp.mission.validation import validate_criteria

        result = criteria_scaffold.generate_deterministic_criteria(
            "Find documentation.",
            allowlist=["find_docs", "find_examples"],
        )
        # Should not raise.
        validated = validate_criteria(result)
        assert len(validated) == 2


class TestPromptToolCallSucceededTeach:
    """The scaffolder prompt teaches the model about the new criterion kind."""

    def test_prompt_documents_tool_call_succeeded(self) -> None:
        prompt = criteria_scaffold.build_scaffold_prompt("Find docs.")
        assert "tool_call_succeeded" in prompt
        # The prompt must steer the model toward the new kind for
        # tool-success goals so it stops reaching for predicates.
        assert "PREFER" in prompt

    def test_prompt_documents_relaxed_predicate_vocabulary(self) -> None:
        """The prompt teaches that ``.get()``, ``.keys()``, etc. are allowed."""
        prompt = criteria_scaffold.build_scaffold_prompt("Find docs.")
        assert ".get(" in prompt
        assert ".items()" in prompt
        assert ".keys()" in prompt
        assert ".values()" in prompt


class TestReasoningEnvelopeBoundaries:
    """Reasoning delimiters require an unambiguous complete JSON suffix."""

    @pytest.mark.parametrize(
        ("payload", "message"),
        [
            (
                "```json\nrationale\n</think>\n[]",
                "unclosed Markdown fence",
            ),
            (
                "rationale\n</think>\n",
                "no JSON document follows </think>",
            ),
        ],
    )
    def test_malformed_reasoning_envelope_is_rejected(
        self,
        payload: str,
        message: str,
    ) -> None:
        with pytest.raises(ValueError, match=message):
            criteria_scaffold._parse_response(payload)


class TestNormalizeCriterionIds:
    """Model-generated IDs are normalized without dropping any condition."""

    def test_trims_ids_reserves_suffixes_and_preserves_invalid_entries(self) -> None:
        criteria = [
            {"criterion_id": "dup", "kind": "predicate"},
            {"criterion_id": "dup", "kind": "predicate"},
            {"criterion_id": "dup_2", "kind": "predicate"},
            {"criterion_id": "  spaced  ", "kind": "predicate"},
            {"kind": "predicate"},
        ]

        normalized = criteria_scaffold._normalize_criterion_ids(criteria)

        assert [criterion.get("criterion_id") for criterion in normalized] == [
            "dup",
            "dup_3",
            "dup_2",
            "spaced",
            None,
        ]
        assert [criterion.get("criterion_id") for criterion in criteria] == [
            "dup",
            "dup",
            "dup_2",
            "  spaced  ",
            None,
        ]
        assert normalized[0] is criteria[0]
        assert normalized[4] is criteria[4]
        assert normalized[1] is not criteria[1]
        assert normalized[3] is not criteria[3]

        with pytest.raises(mission_validation.MissionValidationError) as exc_info:
            mission_validation.validate_criteria([normalized[4]])
        assert exc_info.value.details["reason"] == "criterion_id_missing_or_invalid"


#: The ``search_inference_docs`` predicate ``global.openai.gpt-6.2-sol``
#: returned in both fixture captures: it pins ``find_docs`` and then scans that
#: one result's fields with ``r.items()``.
_GPT_6_2_SOL_DOCS_PREDICATE = (
    "any(r.get('_status') == 'ok' and r.get('tool_name') == 'find_docs' and "
    "any(k not in ('_status', 'tool_name', 'query', 'search_query', 'args', "
    "'arguments', 'parameters', 'error', 'message') and 'inference' in "
    "str(v).lower() and 'endpoint' in str(v).lower() for k, v in r.items()) "
    "for r in obs['tool_results'])"
)


class TestPredicateToolReferences:
    """Static tool-name proof accepts only complete literal comparisons."""

    def test_pinned_result_scan_passes_the_sampled_context_gate(self) -> None:
        criterion = self._validated(_GPT_6_2_SOL_DOCS_PREDICATE)

        criteria_scaffold._validate_sampled_criteria_context(
            [criterion],
            directive="Find documentation about inference endpoints.",
            allowlist=["find_examples", "find_docs"],
        )

    def test_pinned_result_scan_still_checks_the_allowlist(self) -> None:
        criterion = self._validated(_GPT_6_2_SOL_DOCS_PREDICATE)

        with pytest.raises(mission_validation.MissionValidationError) as exc_info:
            criteria_scaffold._validate_sampled_criteria_context(
                [criterion],
                directive="Find documentation about inference endpoints.",
                allowlist=["find_examples"],
            )
        assert exc_info.value.details["reason"] == "tool_name_not_allowlisted"
        assert exc_info.value.details["tool_names"] == ["find_docs"]

    def test_direct_receiver_name_ignores_non_accessors(self) -> None:
        assert criteria_scaffold._direct_receiver_name(ast.Constant("tool_name")) is None

    def test_a_read_outside_its_binding_comprehension_is_unanalyzable(self) -> None:
        """Only reached by a hand-built tree; the sandbox rejects free names."""
        expression = (
            "any(r.get('tool_name') == 'find_docs' for r in obs['tool_results'])"
            " and len(r.items()) > 0"
        )
        criterion = {"expression": expression, "_parsed_ast": ast.parse(expression, mode="eval")}

        assert criteria_scaffold._predicate_tool_references(criterion) == ({"find_docs"}, True)

    @staticmethod
    def _validated(expression: str) -> dict[str, Any]:
        return mission_validation.validate_criteria(
            [
                {
                    "criterion_id": "tool-proof",
                    "kind": "predicate",
                    "required": True,
                    "expression": expression,
                }
            ]
        )[0]

    @pytest.mark.parametrize(
        ("criterion", "expected_names", "expected_unanalyzable"),
        [
            ({"expression": None}, set(), False),
            ({"expression": "True"}, set(), False),
            ({"expression": "tool_name +"}, set(), True),
        ],
    )
    def test_defensive_uncached_inputs(
        self,
        criterion: dict[str, Any],
        expected_names: set[str],
        expected_unanalyzable: bool,
    ) -> None:
        assert criteria_scaffold._predicate_tool_references(criterion) == (
            expected_names,
            expected_unanalyzable,
        )

    @pytest.mark.parametrize(
        ("expression", "expected_names", "expected_unanalyzable"),
        [
            (
                "any(r.get('tool_name') in () for r in obs['tool_results'])",
                set(),
                True,
            ),
            (
                "any(r.get('tool_name') in ('find_docs', 1) for r in obs['tool_results'])",
                set(),
                True,
            ),
            (
                "any(r.get('tool_name') == r.get('expected_tool') for r in obs['tool_results'])",
                set(),
                True,
            ),
            (
                "any(r.get('expected_tool') == r.get('tool_name') for r in obs['tool_results'])",
                set(),
                True,
            ),
            (
                "any(k == 'tool_name' for k, v in obs['tool_results'][0].items())",
                set(),
                True,
            ),
            (
                "any('find_docs' == r.get('tool_name') == 'other' for r in obs['tool_results'])",
                set(),
                True,
            ),
            (
                "any('find_docs' == r.get('tool_name') for r in obs['tool_results'])",
                {"find_docs"},
                False,
            ),
            # != and not in select every other tool, so they name none.
            (
                "any(r.get('tool_name') != 'find_docs' for r in obs['tool_results'])",
                set(),
                True,
            ),
            (
                "any(r.get('tool_name') not in ('find_docs',) for r in obs['tool_results'])",
                set(),
                True,
            ),
            # A substring test also holds for other tool names ('find', 'docs'),
            # a list is never equal to a name, and ordering names no tool.
            (
                "any(r.get('tool_name') in 'find_docs' and r.get('_status') == 'ok'"
                " for r in obs['tool_results'])",
                set(),
                True,
            ),
            (
                "any('find' in r.get('tool_name') for r in obs['tool_results'])",
                set(),
                True,
            ),
            (
                "any(r.get('tool_name') == ['find_docs'] for r in obs['tool_results'])",
                set(),
                True,
            ),
            (
                "any(r.get('tool_name') < 'find_docs' for r in obs['tool_results'])",
                set(),
                True,
            ),
            # Reads of one result after a literal tool-name pin on it. The
            # first is global.openai.gpt-6.2-sol's rejected capture verbatim.
            (
                _GPT_6_2_SOL_DOCS_PREDICATE,
                {"find_docs"},
                False,
            ),
            (
                "any(any('inference' in str(v) for k, v in r.items())"
                " for r in obs['tool_results'] if r.get('tool_name') == 'find_docs')",
                {"find_docs"},
                False,
            ),
            (
                "any(r.get('tool_name') == 'find_docs'"
                " and any(v for k, v in r.get('payload', {}).items())"
                " for r in obs['tool_results'])",
                {"find_docs"},
                False,
            ),
            (
                "any(len(r.items()) > 0 for r in obs['tool_results']"
                " if r.get('_status') == 'ok' and r['tool_name'] in ['find_docs'])",
                {"find_docs"},
                False,
            ),
            (
                "any(r.get('tool_name') == 'find_docs' and any(r[k] for k in r.keys())"
                " for r in obs['tool_results'])",
                {"find_docs"},
                False,
            ),
            (
                "any(bool(r) and 'find_docs' == r.get('tool_name') and r.get(k)"
                " for r in obs['tool_results'] for k in ('a',))",
                {"find_docs"},
                False,
            ),
            # Reads the pin does not guard stay unanalyzable.
            (
                "any(r.get('tool_name') == 'find_docs' or any(v for k, v in r.items())"
                " for r in obs['tool_results'])",
                {"find_docs"},
                True,
            ),
            (
                "any(any(v for k, v in r.items()) and r.get('tool_name') == 'find_docs'"
                " for r in obs['tool_results'])",
                {"find_docs"},
                True,
            ),
            (
                "any(r.get('tool_name') != 'find_docs' and any(v for k, v in r.items())"
                " for r in obs['tool_results'])",
                set(),
                True,
            ),
            # A pin holds only over the observation's own tool_results: over a
            # list the predicate builds, a dict can claim an allowlisted name
            # and carry another tool's result.
            (
                "any(r.get('tool_name') == 'find_docs' and r[k][j] == 'forbidden'"
                " for r in [{'tool_name': 'find_docs', 'inner': obs['tool_results'][1]}]"
                " for k in ['inner'] for j in ['tool_' + 'name'])",
                {"find_docs"},
                True,
            ),
            (
                "any(r[k][j] == 'forbidden'"
                " for r in [{'tool_name': 'find_docs', 'inner': obs['tool_results'][1]}]"
                " if r.get('tool_name') == 'find_docs'"
                " for k in ['inner'] for j in ['tool_' + 'name'])",
                {"find_docs"},
                True,
            ),
            (
                "any(r.get('tool_name') == 'find_docs' and any(v for k, v in r.items())"
                " for r in obs.get('tool_results', [{'tool_name': 'find_docs'}]))",
                {"find_docs"},
                True,
            ),
            (
                "any(r.get('tool_name') == 'find_docs' and any(v for k, v in r.items())"
                " for (r) in obs['tool_results'] + [])",
                {"find_docs"},
                True,
            ),
            # The observation's list, however it is read, is accepted.
            (
                "any(r.get('tool_name') == 'find_docs' and any(v for k, v in r.items())"
                " for r in obs.get('tool_results'))",
                {"find_docs"},
                False,
            ),
            (
                "any(r.get('tool_name') == 'find_docs' and any(v for k, v in r.items())"
                " for r in obs.get('tool_results', []))",
                {"find_docs"},
                False,
            ),
            # A bound pair is not a bare name, and obs.get needs its key first.
            (
                "any(r.get('tool_name') == 'find_docs' and any(v for k, v in r.items())"
                " for r, s in obs['tool_results'])",
                {"find_docs"},
                True,
            ),
            (
                "any(r.get('tool_name') == 'find_docs' and any(v for k, v in r.items())"
                " for r in obs.get(default=[]))",
                {"find_docs"},
                True,
            ),
            # Scanning field values never reads a field by a computed name.
            (
                "any(r.get('_status') == 'ok' and any('inference' in v.lower()"
                " for v in r.values()) for r in obs['tool_results'])",
                set(),
                False,
            ),
            (
                "any(r.get('tool_name') in 'find_docs' and any(v for k, v in r.items())"
                " for r in obs['tool_results'])",
                set(),
                True,
            ),
            (
                "any(r.get('tool_name') == r.get('expected') and any(v for k, v in r.items())"
                " for r in obs['tool_results'])",
                set(),
                True,
            ),
            (
                "any('a' == r.get('tool_name') == 'find_docs' and any(v for k, v in r.items())"
                " for r in obs['tool_results'])",
                set(),
                True,
            ),
            (
                "any(r['meta'].get('tool_name') == 'find_docs' and any(v for k, v in r.items())"
                " for r in obs['tool_results'])",
                {"find_docs"},
                True,
            ),
            (
                "any(r.get('tool_name') == 'find_docs' and any(any(v for k, v in r.items())"
                " for r in obs['tool_results']) for r in obs['tool_results'])",
                {"find_docs"},
                True,
            ),
            (
                "any(q.get('tool_name') == 'find_docs' and any(v for k, v in r.items())"
                " for q in obs['tool_results'] for r in obs['tool_results'])",
                {"find_docs"},
                True,
            ),
            (
                "any(True for r in obs['tool_results'] if r.get('tool_name') == 'find_docs'"
                " if any(v for k, v in r.items()))",
                {"find_docs"},
                True,
            ),
            (
                "len(obs['tool_results']) > 0 and any(v for k, v in {'a': 1}.items())",
                set(),
                True,
            ),
        ],
    )
    def test_structurally_valid_reference_shapes(
        self,
        expression: str,
        expected_names: set[str],
        expected_unanalyzable: bool,
    ) -> None:
        criterion = self._validated(expression)
        assert criteria_scaffold._predicate_tool_references(criterion) == (
            expected_names,
            expected_unanalyzable,
        )


class TestSampledCriteriaContext:
    """Sampled criteria retry when they cannot be satisfied in context."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("bad_criterion", "expected_reason", "expected_signal"),
        [
            (
                {
                    "criterion_id": "dynamic-tool",
                    "kind": "predicate",
                    "required": True,
                    "expression": (
                        "any(k == 'tool_name' for k, v in obs['tool_results'][0].items())"
                    ),
                },
                "tool_name_reference_not_statically_allowlisted",
                None,
            ),
            (
                {
                    "criterion_id": "wrong-tool",
                    "kind": "tool_call_succeeded",
                    "required": True,
                    "tool_name": "find_examples",
                },
                "tool_name_not_allowlisted",
                None,
            ),
            (
                {
                    "criterion_id": "copied-loss-metric",
                    "kind": "metric_threshold",
                    "required": True,
                    "metric": "metrics.val_loss",
                    "op": "<",
                    "target": 0.1,
                },
                "criterion_not_relevant_to_directive",
                "val_loss",
            ),
            (
                {
                    "criterion_id": "copied-loss-predicate",
                    "kind": "predicate",
                    "required": True,
                    "expression": "obs['metrics']['val_loss'] < 0.1",
                },
                "criterion_not_relevant_to_directive",
                "val_loss",
            ),
            (
                {
                    "criterion_id": "copied-goal-event",
                    "kind": "event",
                    "required": True,
                    "event_name": "goal_reached",
                },
                "criterion_not_relevant_to_directive",
                "goal_reached",
            ),
            (
                {
                    "criterion_id": "copied-goal-predicate",
                    "kind": "predicate",
                    "required": True,
                    "expression": ("any(e['event_name'] == 'goal_reached' for e in obs['events'])"),
                },
                "criterion_not_relevant_to_directive",
                "goal_reached",
            ),
        ],
    )
    async def test_context_rejection_is_returned_as_retry_feedback(
        self,
        bad_criterion: dict[str, Any],
        expected_reason: str,
        expected_signal: str | None,
    ) -> None:
        good_criterion = {
            "criterion_id": "accepted",
            "kind": "predicate",
            "required": True,
            "expression": "True",
        }
        backend = _FakeBackend([json.dumps([bad_criterion]), json.dumps([good_criterion])])

        result = await criteria_scaffold.generate_sampled_criteria(
            backend,  # type: ignore[arg-type]
            "Summarize documentation.",
            allowlist=["find_docs"],
            retries=1,
        )

        assert result[0]["criterion_id"] == "accepted"
        assert expected_reason in backend.calls[1]
        if expected_signal is not None:
            assert expected_signal in backend.calls[1]

    def test_non_string_tool_name_is_left_for_structural_validation(self) -> None:
        malformed = {
            "criterion_id": "bad-tool",
            "kind": "tool_call_succeeded",
            "required": True,
            "tool_name": 7,
        }

        criteria_scaffold._validate_sampled_criteria_context(
            [malformed],
            directive="Summarize documentation.",
            allowlist=["find_docs"],
        )
        with pytest.raises(mission_validation.MissionValidationError) as exc_info:
            mission_validation.validate_criteria([malformed])
        assert exc_info.value.details["reason"] == "tool_name_missing_or_invalid"


def test_goal_directive_prompt_does_not_forbid_its_goal_signal() -> None:
    prompt = criteria_scaffold.build_scaffold_prompt(
        "Wait for the training job to emit a goal_reached event."
    )

    assert "Do not emit or reference goal_reached." not in prompt
    assert "Do not emit or reference val_loss." in prompt


@pytest.mark.asyncio
async def test_anthropic_ftu_error_propagates_without_retry() -> None:
    error = criteria_scaffold.BedrockFTUFormNotAcceptedError("FTU required")
    backend = _FakeBackend([error])

    with pytest.raises(criteria_scaffold.BedrockFTUFormNotAcceptedError) as exc_info:
        await criteria_scaffold.generate_sampled_criteria(
            backend,  # type: ignore[arg-type]
            "Summarize documentation.",
        )

    assert exc_info.value is error
    assert len(backend.calls) == 1

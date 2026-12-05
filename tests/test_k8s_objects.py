"""``gco.k8s_objects`` narrows the Optional fields of kubernetes-client models.
`gco/k8s_objects.py`, the narrowing the services apply to kubernetes client
37's Optional-typed models: `present` returns a `metadata` / `spec` / `status`
field that is set and raises `ObjectShapeError` naming the field when it is
`None` (a `None` check, so an empty map or a zero count passes), `json_object`
returns the `dict` a custom-objects answer is and names the answer and the
offending type when it is anything else, the error stays a `ValueError` so the
services' generic `except Exception` handlers keep catching it, `list_pages`
reads a typed list call a page at a time (500 objects a page or the limit
given, every page with the caller's arguments, following each continue token,
ending at a page without one, a missing metadata or a token that is not a
non-empty string, and letting go of each page before it reads the next, so a
caller that keeps nothing of a page holds one at a time), and the module stays
standard-library only (every service image copies `gco/` wholesale).

kubernetes client 37 types ``metadata``, ``spec`` and ``status`` as Optional
on every model. On an object the API server returns they are never absent, so
the services narrow them with :func:`present` rather than branching on a
``None`` no real response carries; the ``object``-typed answers of the
custom-objects API are narrowed to the ``dict`` they are with
:func:`json_object`. A value that is not what the server gives raises
:class:`ObjectShapeError`, naming the field or the answer, so a hand-built
object in a test fails loudly instead of as an ``AttributeError`` later on.
"""

from __future__ import annotations

import gc
import re
import sys
import weakref
from pathlib import Path
from types import SimpleNamespace

import pytest
from kubernetes.client.models import V1Job, V1JobStatus, V1ObjectMeta

from gco import k8s_objects
from gco.k8s_objects import LIST_PAGE_SIZE, ObjectShapeError, json_object, list_pages, present


class TestPresent:
    def test_returns_the_field_itself_when_set(self) -> None:
        metadata = V1ObjectMeta(name="train-1", namespace="gco-jobs")
        job = V1Job(metadata=metadata, status=V1JobStatus(active=1))

        assert present(job.metadata, "job.metadata") is metadata
        assert present(job.status, "job.status").active == 1

    def test_names_the_missing_field(self) -> None:
        job = V1Job(metadata=V1ObjectMeta(name="train-1"))

        with pytest.raises(ObjectShapeError, match=r"^job\.status is missing") as excinfo:
            present(job.status, "job.status")
        assert "always carries it" in str(excinfo.value)

    def test_the_error_is_a_value_error(self) -> None:
        # Callers that catch the generic failure of a Kubernetes read
        # (``except Exception``) keep catching this; nothing narrower than
        # ValueError is expected to.
        assert issubclass(ObjectShapeError, ValueError)

    def test_falsy_values_other_than_none_are_present(self) -> None:
        # ``present`` is a None check, not a truthiness check: an empty
        # annotations map or a zero count is a value the server sent.
        assert present({}, "metadata.annotations") == {}
        assert present(0, "status.active") == 0
        assert present("", "metadata.namespace") == ""


class TestJsonObject:
    def test_returns_the_dict_it_was_given(self) -> None:
        answer: object = {"items": [{"metadata": {"name": "gpu-pool"}}]}

        narrowed = json_object(answer, "the NodePool list")

        assert narrowed is answer
        assert narrowed["items"][0]["metadata"]["name"] == "gpu-pool"

    @pytest.mark.parametrize(
        ("answer", "type_name"),
        [(["not", "an", "object"], "list"), ("text", "str"), (None, "NoneType"), (3, "int")],
    )
    def test_rejects_anything_that_is_not_a_json_object(
        self, answer: object, type_name: str
    ) -> None:
        with pytest.raises(ObjectShapeError) as excinfo:
            json_object(answer, "the pod metrics")

        message = str(excinfo.value)
        assert message.startswith("the pod metrics is not a JSON object")
        assert message.endswith(f"answered with {type_name}")


def _page(items: list[str], token: object = None, *, metadata: bool = True) -> SimpleNamespace:
    if not metadata:
        return SimpleNamespace(items=items)
    return SimpleNamespace(items=items, metadata=SimpleNamespace(_continue=token))


class TestListPages:
    def test_follows_each_continue_token_with_the_callers_arguments(self) -> None:
        pages = [_page(["a", "b"], "t1"), _page(["c"], "t2"), _page(["d"], None)]
        calls: list[dict[str, object]] = []

        def list_call(**kwargs: object) -> SimpleNamespace:
            calls.append(kwargs)
            return pages[len(calls) - 1]

        listed = [
            item for page in list_pages(list_call, namespace="gco-jobs") for item in page.items
        ]

        assert listed == ["a", "b", "c", "d"]
        assert calls == [
            {"namespace": "gco-jobs", "limit": LIST_PAGE_SIZE},
            {"namespace": "gco-jobs", "limit": LIST_PAGE_SIZE, "_continue": "t1"},
            {"namespace": "gco-jobs", "limit": LIST_PAGE_SIZE, "_continue": "t2"},
        ]
        assert LIST_PAGE_SIZE == 500

    def test_a_limit_of_the_callers_own(self) -> None:
        calls: list[dict[str, object]] = []

        def list_call(**kwargs: object) -> SimpleNamespace:
            calls.append(kwargs)
            return _page([])

        assert len(list(list_pages(list_call, limit=7))) == 1
        assert calls == [{"limit": 7}]

    @pytest.mark.parametrize(
        "page",
        [_page(["a"], ""), _page(["a"], 42), _page(["a"], metadata=False), _page(["a"], None)],
        ids=["empty-token", "not-a-string", "no-metadata", "no-token"],
    )
    def test_a_page_without_a_usable_token_is_the_last(self, page: SimpleNamespace) -> None:
        calls: list[dict[str, object]] = []

        def list_call(**kwargs: object) -> SimpleNamespace:
            calls.append(kwargs)
            return page

        assert list(list_pages(list_call)) == [page]
        assert len(calls) == 1

    def test_a_failed_page_fails_the_list(self) -> None:
        def list_call(**kwargs: object) -> SimpleNamespace:
            if "_continue" in kwargs:
                raise RuntimeError("410 Gone: the continue token expired")
            return _page(["a"], "t1")

        pages = list_pages(list_call)
        assert next(pages).items == ["a"]
        with pytest.raises(RuntimeError, match="410 Gone"):
            next(pages)

    def test_a_page_is_let_go_before_the_next_is_read(self) -> None:
        """A caller that keeps nothing of a page holds one page at a time, not two."""

        class Page:  # a SimpleNamespace cannot be weakly referenced
            def __init__(self, token: str | None) -> None:
                self.items = ["a"]
                self.metadata = SimpleNamespace(_continue=token)

        served: list[weakref.ref[Page]] = []
        alive_when_asked: list[int] = []

        def list_call(**kwargs: object) -> Page:
            gc.collect()
            alive_when_asked.append(sum(ref() is not None for ref in served))
            page = Page(f"t{len(served) + 1}" if len(served) < 2 else None)
            served.append(weakref.ref(page))
            return page

        for page in list_pages(list_call):
            assert page.items == ["a"]
            del page

        assert alive_when_asked == [0, 0, 0]


def test_module_is_standard_library_only() -> None:
    # Every service image copies gco/ wholesale, so this module must not pull
    # the kubernetes client (or anything else) into the import graph of a
    # service that does not already have it.
    source = Path(k8s_objects.__file__).read_text(encoding="utf-8")
    imports = re.findall(r"^(?:import|from)\s+(\S+)", source, flags=re.MULTILINE)
    assert imports == ["__future__", "collections.abc", "typing"]
    assert all(name.split(".")[0] in sys.stdlib_module_names for name in imports)

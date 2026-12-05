"""Narrowing for the optional fields of kubernetes-client model objects.

Since kubernetes client 37.0 the models are generated from the OpenAPI spec
with Pydantic, and ``metadata``, ``spec`` and ``status`` are ``Optional``:
true to the wire format, where a request body may omit them. On an object the
API server has *returned* they are never absent. The server fills metadata on
every object, defaults the spec, and attaches a status (``{}`` at the least)
to every kind that has one. GCO reads these fields on returned objects, and on
bodies it built itself a few lines up with the field set, so it narrows them
with :func:`present` instead of guarding each access with a branch no real
object takes. A ``None`` there means the object is not what the code was
written for (a hand-built one in a test, a double) and raises
:class:`ObjectShapeError`, which names the field.

The same applies to the ``object``-typed results of the custom-objects API
and of a response decoded without a model: the server answers with a JSON
object, and :func:`json_object` narrows it to the ``dict`` it is.

A service that lists every object of a kind reads the list in pages
(:func:`list_pages`), so no one response holds them all: a Job carries its
records in its annotations (``gco.aws/pod-terminations``, up to 64 KiB), and
an unpaged list of thousands of such Jobs is hundreds of megabytes.

Standard library only: every service image copies ``gco/`` wholesale, so
anything imported here is imported by every service.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

#: Objects per page of :func:`list_pages`.
LIST_PAGE_SIZE = 500


class ObjectShapeError(ValueError):
    """A Kubernetes API object did not have the shape the API server gives it."""


def present[T](value: T | None, field: str) -> T:
    """Return ``value``, a field the object always carries.


    Set by the API server on every object it returns, or by the construction
    that built the object. ``field`` names it for the error, as the caller
    reads it (``"pod.status"``).
    """
    if value is None:
        raise ObjectShapeError(
            f"{field} is missing from a Kubernetes object that always carries it"
        )
    return value


def json_object(value: object, what: str) -> dict[str, Any]:
    """Return ``value``, a decoded JSON object the API server answered with, as a ``dict``.

    ``what`` names the answer for the error (``"the Job create response"``).
    """
    if not isinstance(value, dict):
        raise ObjectShapeError(
            f"{what} is not a JSON object: the Kubernetes API answered with {type(value).__name__}"
        )
    return value


def list_pages(
    list_call: Callable[..., Any], /, *, limit: int | None = None, **kwargs: Any
) -> Iterator[Any]:
    """Every page of a typed list call (``list_namespaced_job`` ...), in order.

    Asks for ``limit`` objects a page (:data:`LIST_PAGE_SIZE` by default) and
    follows each page's ``metadata._continue`` token; a page without one is the
    last. ``kwargs`` go to every call. The API server serves all the pages
    from the first page's snapshot, so the first page's
    ``metadata.resource_version`` is the list's, for a watch that follows it.
    A continue token that expired before its page was read fails that call
    (410 Gone); the caller lists again from the start.

    The generator lets go of each page before it asks for the next one, so a
    caller that keeps nothing of a page past its turn holds one page at a time.
    """
    page_size = LIST_PAGE_SIZE if limit is None else limit
    token: str | None = None
    while True:
        if token:
            page = list_call(**kwargs, limit=page_size, _continue=token)
        else:
            page = list_call(**kwargs, limit=page_size)
        yield page
        following = getattr(getattr(page, "metadata", None), "_continue", None)
        # Otherwise this frame would still hold the page while the next one is
        # read and decoded: two pages in memory instead of one.
        del page
        if not isinstance(following, str) or not following:
            return
        token = following

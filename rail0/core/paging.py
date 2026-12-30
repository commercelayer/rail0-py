"""Walking a whole collection by cursor."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, Any, TypeVar

from .error import UnexpectedResponseError

if TYPE_CHECKING:
    from ..resources.requests import PaginatedResponse

T = TypeVar("T")


def refuse_page(filters: Mapping[str, Any]) -> None:
    if "page" in filters:
        raise ValueError("list_all reads by cursor: it takes no page")


def walk(
    route: str, fetch: Callable[[str | None], PaginatedResponse[T]], after: str | None
) -> Iterator[T]:
    """Every row from ``after`` on, a page at a time. The next page is read when it is needed.

    A cursor that comes back a second time would make the walk endless, and is an error.
    """
    seen = {after}
    while True:
        page = fetch(after)
        yield from page["data"]
        after = page["meta"].get("next_cursor")
        if after is None:
            return
        if after in seen:
            raise UnexpectedResponseError(200, "GET", route, "the same cursor came back twice")
        seen.add(after)

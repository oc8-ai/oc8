"""What this process knows of capas, for tests that put something of their own there."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from oc8.capas import contributions, loader


@contextmanager
def as_it_was() -> Iterator[None]:
    """Afterwards all is as before. What a capa offers and that it was loaded go together:
    with only the first gone it is never loaded again, and offers nothing to the tests
    that follow."""
    kept = [(one, dict(one)) for one in (contributions._catalogue, loader._outcomes)]
    try:
        yield
    finally:
        for one, before in kept:
            one.clear()
            one.update(before)

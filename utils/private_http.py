"""Suppress transport logging of sensitive query strings only inside a private request."""

import logging
from contextlib import contextmanager
from contextvars import ContextVar

_private = ContextVar("private_http", default=False)


def _public(record):
    return not _private.get()


# urllib3 includes request paths and parameters even in some warning messages.
for _name in ("urllib3.connection", "urllib3.connectionpool", "urllib3.util.retry"):
    logging.getLogger(_name).addFilter(_public)


@contextmanager
def private_http():
    token = _private.set(True)
    try:
        yield
    finally:
        _private.reset(token)

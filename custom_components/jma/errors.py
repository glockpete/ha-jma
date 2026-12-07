"""Errors shared by the parsers and the HTTP layer."""

from __future__ import annotations


class JmaError(Exception):
    """Base error."""


class JmaParseError(JmaError):
    """A JMA payload did not have the shape the parser relies on."""


class JmaFetchError(JmaError):
    """An HTTP fetch failed (network, status, timeout)."""


class JmaUnreachableError(JmaFetchError):
    """The server could not be reached or is down: a timeout, no connection, HTTP 5xx or 429. Not a 403/404/410, a
    redirect, a certificate error or an oversize body, which say a URL moved or something changed: those stay
    JmaFetchError and are logged as errors."""

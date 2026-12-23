"""Where an OAuth client may send a member after login, and how to describe it."""

from __future__ import annotations

from pydantic import AnyUrl

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}
_UNSAFE_SCHEMES = {"about", "blob", "data", "file", "javascript", "vbscript"}


def is_allowed(uri: AnyUrl) -> bool:
    """HTTPS anywhere, plain HTTP on loopback only, and native-app schemes."""
    if uri.scheme == "http":
        return uri.host in _LOOPBACK_HOSTS
    return uri.scheme not in _UNSAFE_SCHEMES


def describe(uri: AnyUrl) -> str:
    """Where the member is sent after login: the one thing a client cannot make up."""
    if uri.host in _LOOPBACK_HOSTS:
        return "an app on this device"
    if uri.scheme == "https":
        return uri.host or str(uri)
    return f"the app that opens {uri.scheme}: links"

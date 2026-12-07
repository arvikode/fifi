"""Desktop application and browser action tools for Fifi."""

from fifi.tools.apps import close_desktop_app, open_desktop_app, resolve_app_target
from fifi.tools.browser import BrowserController

__all__ = [
    "BrowserController",
    "close_desktop_app",
    "open_desktop_app",
    "resolve_app_target",
]

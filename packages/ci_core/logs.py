"""Which libraries' routine lines reach Application Insights."""

from __future__ import annotations

import logging

# One line per HTTP request and per token, hundreds of thousands a day for the Teams
# timers: about two thirds of the log bill on 2026-12-22, and nothing reads them.
# Their warnings and errors still arrive; so do all of this system's own lines.
CHATTY = ("httpx", "httpcore", "azure.identity", "azure.core")


def quiet() -> None:
    for name in CHATTY:
        logging.getLogger(name).setLevel(logging.WARNING)

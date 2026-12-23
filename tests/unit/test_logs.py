import logging

from ci_core.logs import CHATTY, quiet


def test_routine_request_lines_are_dropped_and_warnings_kept() -> None:
    before = {name: logging.getLogger(name).level for name in CHATTY}
    root = logging.getLogger().level
    try:
        logging.getLogger().setLevel(logging.INFO)
        quiet()
        for name in (*CHATTY, "azure.identity._internal.decorators"):
            assert not logging.getLogger(name).isEnabledFor(logging.INFO), name
            assert logging.getLogger(name).isEnabledFor(logging.WARNING), name
        # The system's own lines, e.g. "mcp tool ... ok in N ms", still arrive.
        assert logging.getLogger("ci_retrieval.mcp_server").isEnabledFor(logging.INFO)
    finally:
        logging.getLogger().setLevel(root)
        for name, level in before.items():
            logging.getLogger(name).setLevel(level)

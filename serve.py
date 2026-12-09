"""PLE WebSocket entrypoint.

The evaluator opens one WebSocket per task and sends the ``task`` message;
``taskbridge.py`` (vendored from the official PLE starter kit, Apache-2.0)
implements the wire protocol, request concurrency, cancellation, and the MCP
client. All task work happens in ``harness.solve``.
"""

import taskbridge

from harness import solve

if __name__ == "__main__":
    taskbridge.run(solve)

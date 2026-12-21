# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 RealBusinessCat
"""Positronic — a lightweight, auditable harness for local OpenAI-compatible LLMs.

Built with Python 3.11+ standard library only (zero third-party runtime dependencies).
Core components:
  - harness:      Core runtime, append-only FTS5 memory, sandboxed tools, token budgeting,
                  and constrained tool-call repair.
  - core_server:  Localhost-only HTTP API decoupling the runtime from web UIs.
  - ui_server:    Privilege-dropped runner for pluggable web UI modules.
  - loop_breaker: Deterministic stuck-state and repetition detectors.
"""

__version__ = "0.1.0"
__all__ = ["__version__"]

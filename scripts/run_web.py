"""
Thin CLI launcher for the local FastAPI District Profile Platform web server.

Examples:
    python scripts/run_web.py
    python scripts/run_web.py --host 127.0.0.1 --port 8000 --reload
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional, Sequence

# Ensure project root is importable when invoked directly before editable install
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))


def build_parser() -> argparse.ArgumentParser:
    """
    Construct CLI argument parser for launching the Uvicorn ASGI server.

    Params:
        None
    Returns:
        Configured argparse.ArgumentParser instance
    Raises:
        None
    """
    parser = argparse.ArgumentParser(
        description="Launch the local District Profile Platform FastAPI web application."
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host address (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8000, help="Bind port number (default: 8000).")
    parser.add_argument("--reload", action="store_true", help="Enable Uvicorn auto-reload for development.")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """
    Launch Uvicorn serving src.web.server:app.

    Params:
        argv: Optional list of CLI argument strings
    Returns:
        Process exit code (0 on clean shutdown, 2 if web dependencies are missing)
    Raises:
        None
    """
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        import uvicorn
    except ImportError:
        print(
            'ERROR: Web dependencies are not installed. Run: pip install -e ".[web]"',
            file=sys.stderr,
        )
        return 2

    uvicorn.run(
        "src.web.server:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Launch the unified RAG web application on the checkpoint demo port (8765)."""

from __future__ import annotations

import argparse
import sys

from backend.__main__ import main as run_app
from backend.services.rag import read_api_key
from demo.answer import COARENA_FREE_MODELS


__all__ = ["main", "read_api_key"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--model",
        choices=COARENA_FREE_MODELS,
        default=COARENA_FREE_MODELS[0],
        help="free Coarena model ID",
    )
    args = parser.parse_args()
    run_app(["--port", str(args.port), "--model", args.model])


if __name__ == "__main__":
    main()

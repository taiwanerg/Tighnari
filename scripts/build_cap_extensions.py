"""Build independent QSEIS sensitivity stores without touching the live Green stores."""

import argparse
from pathlib import Path
from tighnari_seisloc.acquisition.cmt_greens import DEEP_MODELS, OFFSHORE_MODELS, build_stores

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("runtime/focal-extension/greens"))
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--diagnostic", action="store_true")
    options = parser.parse_args()
    for models in (DEEP_MODELS, OFFSHORE_MODELS):
        build_stores(
            options.root / ("coarse" if options.diagnostic else "fine"),
            workers=options.workers,
            diagnostic_grid=options.diagnostic,
            models=models,
        )

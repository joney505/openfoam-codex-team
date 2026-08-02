from __future__ import annotations

import argparse
import json
from pathlib import Path

from .timestep import verify_timestep


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", required=True, type=Path)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--review-id", required=True)
    parser.add_argument("--verify-steps", required=True, type=int)
    parser.add_argument("--verify-timeout", required=True, type=int)
    parser.add_argument("--window-steps", required=True, type=int)
    parser.add_argument("--min-max-co", required=True, type=float)
    parser.add_argument("--max-max-co", required=True, type=float)
    parser.add_argument("--max-increase-factor", required=True, type=float)
    parser.add_argument("--model")
    parser.add_argument("--auto-rollback", action="store_true")
    parser.add_argument("--force-coeffs-options")
    args = parser.parse_args()
    result = verify_timestep(
        args.case,
        args.run_id,
        args.review_id,
        verify_steps=args.verify_steps,
        verify_timeout=args.verify_timeout,
        window_steps=args.window_steps,
        min_max_co=args.min_max_co,
        max_max_co=args.max_max_co,
        max_increase_factor=args.max_increase_factor,
        model=args.model,
        auto_rollback=args.auto_rollback,
        force_coeffs_options=(
            json.loads(args.force_coeffs_options)
            if args.force_coeffs_options
            else None
        ),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

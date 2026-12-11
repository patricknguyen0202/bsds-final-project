"""S8: set the Directory Lambda's PLACEMENT_STRATEGY (best_fit, worst_fit, round_robin).

    python tools/set_placement_strategy.py worst_fit [--dry-run]

Reads the function's environment, sets PLACEMENT_STRATEGY, and writes the whole map
back (update_function_configuration replaces it), then waits until the update is done
and prints the old and new value. The function name is ``aws.directory_function`` in
config/aws.yaml.

Any later ``terraform apply`` on infra/directory (``aws_deploy.sh`` included) resets the
environment, and best_fit comes back: set the strategy right before each S8 run.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # testkit without install

from testkit.loadgen import PLACEMENT_STRATEGIES  # noqa: E402
from testkit.settings import load_settings  # noqa: E402

VARIABLE = "PLACEMENT_STRATEGY"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("strategy", choices=PLACEMENT_STRATEGIES)
    parser.add_argument("--dry-run", action="store_true", help="print the AWS calls only")
    args = parser.parse_args(argv)

    aws = load_settings("aws").aws
    if aws is None:
        parser.error("config/aws.yaml has no aws section")
    name = aws.directory_function
    if args.dry_run:
        print(f"lambda.get_function_configuration(FunctionName={name!r})  # region {aws.region}")
        new = f"{{<current variables>, {VARIABLE!r}: {args.strategy!r}}}"
        print(
            f"lambda.update_function_configuration(FunctionName={name!r}, "
            f"Environment={{'Variables': {new}}})"
        )
        return 0

    import boto3  # only needed for a real call

    client = boto3.client("lambda", region_name=aws.region)
    current = client.get_function_configuration(FunctionName=name)
    variables = dict(current.get("Environment", {}).get("Variables", {}))
    old = variables.get(VARIABLE, "(not set: best_fit)")
    variables[VARIABLE] = args.strategy
    client.update_function_configuration(FunctionName=name, Environment={"Variables": variables})
    client.get_waiter("function_updated").wait(FunctionName=name)
    print(f"{name}: {VARIABLE} {old} -> {args.strategy}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

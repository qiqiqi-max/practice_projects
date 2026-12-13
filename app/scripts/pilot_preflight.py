"""Offline preflight and recovery rehearsal for the SDQA regional pilot."""

import argparse
import asyncio
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
DRILL = (
    "tests/test_enterprise_pilot.py::test_pilot_backup_restore_and_rollback_rehearsal"
)
CONTRACT_TESTS = "tests/test_pilot_metric_contract.py"
MAX_CATALOG_BYTES = 2 * 1024 * 1024


def validate(policy: Path, catalog: Path) -> int:
    import yaml

    from app.conf.pilot_auth import parse_access_policy, read_policy_file
    from app.services.pilot_metric_contract import (
        CONTRACT_VERSION,
        reconcile_pilot_catalog,
    )

    try:
        access = parse_access_policy(read_policy_file(policy))
    except OSError, ValueError, yaml.YAMLError:
        print(
            "FAIL: Cannot read or validate the supplied access policy.", file=sys.stderr
        )
        return 1
    if not access.members:
        print("FAIL: No member would be authorized by this policy.", file=sys.stderr)
        return 1
    try:
        with catalog.open("rb") as stream:
            raw = stream.read(MAX_CATALOG_BYTES + 1)
        if len(raw) > MAX_CATALOG_BYTES:
            raise ValueError("catalog size limit")
        document = yaml.safe_load(raw)
        if not isinstance(document, dict) or not isinstance(
            document.get("metrics"), list
        ):
            raise ValueError("catalog format")
        asyncio.run(reconcile_pilot_catalog(document["metrics"]))
    except OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError:
        print(
            "FAIL: Candidate catalog did not pass the offline pilot contract.",
            file=sys.stderr,
        )
        return 1
    analysts = sum(member.role == "analyst" for member in access.members.values())
    admins = sum(member.role == "admin" for member in access.members.values())
    departments = {
        member.department
        for member in access.members.values()
        if member.role == "analyst"
    }
    print(
        f"PASS: Policy schema; analysts={analysts}, admins={admins}, analyst departments={len(departments)}."
    )
    if len(departments) < 2 or admins == 0:
        print(
            "NOTE: A two-department rehearsal and an administrator require those separate test roles."
        )
    print(f"PASS: {CONTRACT_VERSION} against isolated reconciliation fixtures.")
    print("NOT CHECKED: Live SSO, database grants, production metrics, or backups.")
    return 0


def isolated_environment(workspace: Path) -> dict[str, str]:
    prefixes = (
        "SDQA_AUTH_",
        "DB_META_",
        "DB_DW_",
        "LLM_",
        "PYTEST_",
        "SMART_DATA_QUERYING_AGENT_",
        "EMBEDDING_",
    )
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith(prefixes)
    }
    environment.update(
        SDQA_AUTH_MODE="local",
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        PYTHON_DOTENV_DISABLED="1",
        PYTHONPATH=str(ROOT),
        SMART_DATA_QUERYING_AGENT_LOCAL_DATA_DIR=str(workspace / "data"),
    )
    return environment


def rehearse(full: bool) -> int:
    tests = (
        [
            "tests/test_enterprise_pilot.py",
            CONTRACT_TESTS,
            "tests/test_knowledge_releases.py",
        ]
        if full
        else [DRILL, CONTRACT_TESTS]
    )
    with TemporaryDirectory(prefix="sdqa-pilot-") as directory:
        workspace = Path(directory)
        return subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "--basetemp",
                str(workspace / "fixtures"),
                "--rootdir",
                str(ROOT),
                *(str(ROOT / test) for test in tests),
            ],
            cwd=workspace,
            env=isolated_environment(workspace),
            check=False,
        ).returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    rehearsal = commands.add_parser(
        "rehearse", help="run the offline backup/restore drill"
    )
    rehearsal.add_argument(
        "--full",
        action="store_true",
        help="include the full pilot authorization and release matrix",
    )
    validation = commands.add_parser(
        "validate", help="read a local policy and test the local catalog offline"
    )
    validation.add_argument(
        "--policy",
        type=Path,
        required=True,
        help="policy YAML to validate; never changed",
    )
    validation.add_argument(
        "--catalog", type=Path, default=ROOT / "conf" / "meta_config.yaml"
    )
    options = parser.parse_args()
    if options.action == "rehearse":
        return rehearse(options.full)
    policy, catalog = options.policy.resolve(), options.catalog.resolve()
    cwd = Path.cwd()
    original_environment = os.environ.copy()
    with TemporaryDirectory(prefix="sdqa-pilot-config-") as directory:
        workspace = Path(directory)
        environment = isolated_environment(workspace)
        try:
            os.environ.clear()
            os.environ.update(environment)
            os.chdir(workspace)
            return validate(policy, catalog)
        finally:
            os.chdir(cwd)
            os.environ.clear()
            os.environ.update(original_environment)


if __name__ == "__main__":
    raise SystemExit(main())

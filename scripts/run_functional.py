"""Test the package from start to finish, without an AI key: python3 scripts/run_functional.py

It installs what the tests need in .venv, starts a test PostgreSQL with Docker, runs the tests and removes the database.
To use your own PostgreSQL server instead of Docker, set RAG_TEST_POSTGRES_URL. See docs/FUNCTIONAL_TESTS.md.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENV = ROOT / ".venv"
PYTHON = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
COMPOSE = ("docker", "compose", "-f", str(ROOT / "integration" / "compose.yaml"))
LOCAL = "postgresql://ragtest:ragtest@127.0.0.1:15432/ragtest"  # as in integration/compose.yaml


def install() -> str:
    if not PYTHON.exists():
        print("Creating .venv ...", flush=True)
        venv.create(VENV, with_pip=True)
    print("Installing ... The first time takes a few minutes.", flush=True)
    pip = [str(PYTHON), "-m", "pip", "install", "--quiet", "--disable-pip-version-check"]
    package = f"{ROOT}[dev,llm,files,sql,api]"
    subprocess.run([*pip, "-c", str(ROOT / "constraints-tested.txt"), "-e", package], check=True)
    return str(PYTHON)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--only", help="Run one test by its number, such as 04, or by words of its name")
    parser.add_argument("--no-install", action="store_true", help="Use the Python that runs this script")
    args = parser.parse_args()
    if not (3, 12) <= sys.version_info[:2] < (3, 14):
        sys.exit(f"This needs Python 3.12 or 3.13. You have {sys.version.split()[0]}.")
    own = os.environ.get("RAG_TEST_POSTGRES_URL")
    if not own and not shutil.which("docker"):
        sys.exit("Install and start Docker, or set RAG_TEST_POSTGRES_URL to a PostgreSQL server for tests.")
    started = False
    try:
        python = sys.executable if args.no_install else install()
        if not own:
            running = subprocess.run([*COMPOSE, "ps", "-q", "postgres"], capture_output=True, check=True)
            started = not running.stdout.strip()
            print("Starting the test database ...", flush=True)
            subprocess.run([*COMPOSE, "up", "-d", "--wait", "postgres"], check=True)
        command = [python, "-m", "pytest", "-v", "--tb=short", "tests/functional"]
        command += ["-k", args.only] if args.only else []
        env = {**os.environ, "RAG_TEST_POSTGRES_URL": own or LOCAL, "RAG_REQUIRE_INTEGRATION": "1"}
        return subprocess.run(command, cwd=ROOT, env=env).returncode
    except subprocess.CalledProcessError as error:
        print("This step failed. Its message is above.", file=sys.stderr)
        return error.returncode or 1
    finally:
        if started:  # one that was running before belongs to someone else
            subprocess.run([*COMPOSE, "rm", "--stop", "--force", "--volumes", "postgres"])


if __name__ == "__main__":
    raise SystemExit(main())

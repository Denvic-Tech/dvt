import subprocess
import sys


def main() -> int:
    if sys.platform == "win32":
        print(
            "Skipping host unit-tests hook on Windows: suite contains Linux-only tests. "
            "Run 'uv run --no-sync python -m scripts.docker.unit_tests' for the full Linux suite."
        )
        return 0

    return subprocess.call([sys.executable, "-m", "pytest", "tests/unit"])


if __name__ == "__main__":
    raise SystemExit(main())

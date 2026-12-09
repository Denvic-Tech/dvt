import argparse
import os
import subprocess
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[2]
os.chdir(PROJECT_DIR)

env = os.environ.copy()
env.update(
    {
        "DOCKER_BUILDKIT": "1",
    }
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--remove-orphans",
        action="store_true",
        help="Pass --remove-orphans to docker compose up.",
    )
    return parser.parse_args()


def ensure_docker_network(name: str) -> None:
    result = subprocess.run(
        ["docker", "network", "ls", "--format", "{{.Name}}"],
        capture_output=True,
        text=True,
        check=True,
    )

    networks = result.stdout.splitlines()

    if name not in networks:
        print(f"Creating docker network: {name}")
        subprocess.run(["docker", "network", "create", name], check=True)
    else:
        print(f"Docker network '{name}' already exists")


if __name__ == "__main__":
    args = parse_args()
    ensure_docker_network("dvt-net")

    compose_command = [
        "docker",
        "compose",
        "--project-directory",
        str(PROJECT_DIR),
        "-f",
        "docker/docker-compose.base.yaml",
        "-f",
        "docker/docker-compose.dev.yaml",
        "-f",
        "docker/docker-compose.prod.override.yaml",
    ]

    command = [
        *compose_command,
        "up",
        "-d",
        "--no-deps",
    ]
    if args.remove_orphans:
        command.append("--remove-orphans")
    command.extend(["--scale", f"task-worker={os.getenv('DVT_TASK_WORKERS_COUNT', '1')}"])

    result = subprocess.run(command, env=env, check=False)
    sys.exit(result.returncode)

"""Shared Docker isolation, evidence and resource checks for both integration jobs."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

if __package__:
    from .test_runner import PROJECT_DIR, build_testing_compose_command, run_command
else:
    from test_runner import PROJECT_DIR, build_testing_compose_command, run_command

SERVICES = ("orchestrator", "task-worker", "project-scheduler", "gateway")


def resolve_docker_config_dir(environment: dict[str, str]) -> Path:
    configured = environment.get("DOCKER_CONFIG", "").strip()
    return Path(configured) if configured else PROJECT_DIR / "tmp/docker-config"


def integration_environment():
    env = os.environ.copy()
    run_id = (
        env.get("CI_JOB_ID")
        or env.get("CI_PIPELINE_ID")
        or hashlib.sha256(str(PROJECT_DIR).encode()).hexdigest()[:12]
    )
    tag = f"integration-{run_id}"
    if not env.get("CI_JOB_ID"):
        tag = env.get("DVT_BUILD_TAG") or tag
    env["DVT_BUILD_TAG"] = tag
    env["COMPOSE_PROJECT_NAME"] = f"dvt-integration-{run_id}"
    env["DOCKER_BUILDKIT"] = "1"
    env["DOCKER_CONFIG"] = str(resolve_docker_config_dir(env))
    Path(env["DOCKER_CONFIG"]).mkdir(parents=True, exist_ok=True)
    if env.get("DVT_INTEGRATION_USE_CANDIDATES", "").lower() != "true":
        env.update(DVT_INTEGRATION_IMAGE_TAG=tag, DVT_INTEGRATION_IMAGE_PREFIX="dvt")
    return env


def _package_inventory(env, directory: Path):
    """Compare only packages common to the role and the tester before installation."""
    prefix = env["DVT_INTEGRATION_IMAGE_PREFIX"].rstrip("/")
    tag = env["DVT_INTEGRATION_IMAGE_TAG"]
    images = {role: f"{prefix}/{role}:{tag}" for role in SERVICES}
    images["tester"] = f"dvt/tester:{env['DVT_BUILD_TAG']}"
    packages = {}
    for role, image in images.items():
        result = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--pull",
                "never",
                "--entrypoint",
                "python",
                image,
                "-c",
                "import importlib.metadata as m,json,re; "
                "print(json.dumps({re.sub('[-_.]+','-',p.name.lower()):p.version "
                "for p in m.distributions()}))",
            ],
            env=env,
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        )
        packages[role] = json.loads(result.stdout)
    (directory / "packages.json").write_text(json.dumps(packages, indent=2, sort_keys=True))
    tester = packages["tester"]
    drift = [
        f"{role}: {key} {version} vs {tester[key]}"
        for role in SERVICES
        for key, version in packages[role].items()
        if key in tester and tester[key] != version
    ]
    if drift:
        raise RuntimeError("Image dependencies differ from tester: " + ", ".join(drift))


def _sample_space(stop, directory, paths):
    lowest = {}
    while True:
        for path in paths:
            free = shutil.disk_usage(path).free
            lowest[str(path)] = min(free, lowest.get(str(path), free))
        (directory / "minimum-free-bytes.json").write_text(json.dumps(lowest))
        if stop.wait(5):
            return


def _check_session(directory, env):
    path = directory / "session-id"
    if not path.is_file():
        return False
    session = path.read_text().strip()
    if not re.fullmatch(r"[a-f0-9-]{36}", session):
        raise RuntimeError("Invalid Testcontainers session identifier")
    leftovers = {}
    for resource in ("container", "network", "volume"):
        result = subprocess.run(
            [
                "docker",
                resource,
                "ls",
                "-aq" if resource == "container" else "-q",
                "--filter",
                f"label=org.testcontainers.session-id={session}",
            ],
            env=env,
            text=True,
            check=True,
            stdout=subprocess.PIPE,
        )
        if result.stdout.strip():
            leftovers[resource] = result.stdout.splitlines()
    (directory / "leftovers.json").write_text(json.dumps(leftovers))
    if leftovers:
        print(f"Testcontainers resources left behind: {leftovers}")
    return not leftovers


def run_integration(env, command, pytest_args, *, postdeploy=False):
    group = env.get("DVT_TEST_GROUP", "all")
    if group not in {"oracle", "main", "all"}:
        raise ValueError(f"Invalid DVT_TEST_GROUP: {group}")
    job = "postdeploy" if postdeploy else "dev"
    root = Path(env.get("DVT_CI_ROOT") or PROJECT_DIR)
    directory = (root / "tmp/integration" / f"{job}-{group}").resolve()
    directory.mkdir(parents=True, exist_ok=True)
    for name in (
        "session-id",
        "selected.json",
        "junit.xml",
        "results.jsonl",
        "warnings.json",
        "packages.json",
        "leftovers.json",
        "minimum-free-bytes.json",
    ):
        (directory / name).unlink(missing_ok=True)
    paths = [directory]
    docker_root = subprocess.check_output(
        ["docker", "info", "--format", "{{.DockerRootDir}}"],
        text=True,
        env=env,
    ).strip()
    if docker_root and Path(docker_root).is_dir():
        paths.append(Path(docker_root))
    stop = threading.Event()
    sampler = threading.Thread(target=_sample_space, args=(stop, directory, paths), daemon=True)
    sampler.start()
    try:
        _package_inventory(env, directory)
        rc = run_command(
            build_testing_compose_command(
                PROJECT_DIR,
                "run",
                "--rm",
                "--no-deps",
                "--pull",
                "never",
                "-v",
                f"{directory}:/ci-results",
                "-e",
                "DVT_TEST_ARTIFACTS=/ci-results",
                "-e",
                f"DVT_TEST_GROUP={group}",
                "tester_integration",
                *command,
                "-p",
                "scripts.docker.integration_report",
                "--junitxml=/ci-results/junit.xml",
                "-s",
                "-vv",
                "-ra",
                "--durations=10",
                *pytest_args,
            ),
            env=env,
        )
        clean = _check_session(directory, env)
        return rc or int(not clean)
    finally:
        stop.set()
        sampler.join()

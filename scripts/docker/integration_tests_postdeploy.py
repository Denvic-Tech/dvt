import os
import sys

if __package__:
    from .integration_runner import integration_environment, run_integration
    from .test_runner import (
        PROJECT_DIR,
        build_testing_compose_command,
        ensure_external_docker_network,
        parse_test_script_args,
        resolve_test_target,
        run_command,
    )
else:
    from integration_runner import integration_environment, run_integration
    from test_runner import (
        PROJECT_DIR,
        build_testing_compose_command,
        ensure_external_docker_network,
        parse_test_script_args,
        resolve_test_target,
        run_command,
    )


def main() -> int:
    os.chdir(PROJECT_DIR)
    env = integration_environment()
    test_path, pytest_args, extension_name = parse_test_script_args()
    if extension_name:
        selection = ["--extension", extension_name]
    elif test_path or env.get("DVT_INCLUDE_EXTENSION_TESTS", "false").lower() != "true":
        selection = [
            "--core-target",
            resolve_test_target(
                project_dir=PROJECT_DIR,
                tests_dir="tests/integration",
                test_path=test_path,
            ),
        ]
    else:
        selection = ["--core-with-extensions"]
    result = run_command(
        build_testing_compose_command(PROJECT_DIR, "build", "tester_integration"),
        env=env,
    )
    if result:
        return result
    ensure_external_docker_network("dvt-net", env=env)
    return run_integration(
        env,
        [
            "python",
            "scripts/docker/run_tests_with_extensions.py",
            "--tests-type",
            "integration",
            *selection,
            "--",
        ],
        pytest_args,
        postdeploy=True,
    )


if __name__ == "__main__":
    sys.exit(main())

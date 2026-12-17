import argparse
import os
import sys

if __package__:
    from .integration_runner import SERVICES, integration_environment, run_integration
    from .test_runner import (
        PROJECT_DIR,
        build_prod_compose_command,
        build_testing_compose_command,
        ensure_external_docker_network,
        resolve_test_target,
        run_command,
    )
else:
    from integration_runner import SERVICES, integration_environment, run_integration
    from test_runner import (
        PROJECT_DIR,
        build_prod_compose_command,
        build_testing_compose_command,
        ensure_external_docker_network,
        resolve_test_target,
        run_command,
    )

if __name__ == "__main__":
    os.chdir(PROJECT_DIR)
    env = integration_environment()
    parser = argparse.ArgumentParser(description="Run dockerized DVT integration tests.")
    parser.add_argument(
        "test_path",
        nargs="?",
        default=None,
        help="Optional test file/directory path (or pytest node id with ::) inside "
        "tests/integration.",
    )
    args, pytest_args = parser.parse_known_args()

    try:
        test_target = resolve_test_target(
            project_dir=PROJECT_DIR,
            tests_dir="tests/integration",
            test_path=args.test_path,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)

    use_candidates = env.get("DVT_INTEGRATION_USE_CANDIDATES", "false").lower() == "true"
    require_candidate_digests = (
        env.get("DVT_INTEGRATION_REQUIRE_DIGESTS", "false").lower() == "true"
    )
    if use_candidates:
        image_prefix = env.get("DVT_INTEGRATION_IMAGE_PREFIX", "").strip().rstrip("/")
        image_tag = env.get("DVT_INTEGRATION_IMAGE_TAG", "").strip()
        if not image_prefix or not image_tag:
            print(
                "DVT_INTEGRATION_USE_CANDIDATES=true requires "
                "DVT_INTEGRATION_IMAGE_PREFIX and DVT_INTEGRATION_IMAGE_TAG.",
                file=sys.stderr,
            )
            sys.exit(2)

        for service_name in SERVICES:
            candidate_ref = f"{image_prefix}/{service_name}:{image_tag}"
            source_ref = candidate_ref
            if require_candidate_digests:
                digest_key = f"DVT_CANDIDATE_DIGEST_{service_name.upper().replace('-', '_')}"
                candidate_digest = env.get(digest_key, "").strip()
                if not candidate_digest.startswith("sha256:"):
                    print(
                        f"{digest_key} must contain a sha256 digest when "
                        "DVT_INTEGRATION_REQUIRE_DIGESTS=true.",
                        file=sys.stderr,
                    )
                    sys.exit(2)
                source_ref = f"{image_prefix}/{service_name}@{candidate_digest}"

            pull_exit_code = run_command(["docker", "pull", source_ref], env=env)
            if pull_exit_code != 0:
                sys.exit(pull_exit_code)

            if source_ref != candidate_ref:
                tag_exit_code = run_command(
                    ["docker", "image", "tag", source_ref, candidate_ref],
                    env=env,
                )
                if tag_exit_code != 0:
                    sys.exit(tag_exit_code)
    else:
        app_build_exit_code = run_command(
            build_prod_compose_command(
                PROJECT_DIR,
                "build",
                *SERVICES,
            ),
            env=env,
        )
        if app_build_exit_code != 0:
            sys.exit(app_build_exit_code)

    tester_build_exit_code = run_command(
        build_testing_compose_command(
            PROJECT_DIR,
            "build",
            "tester_integration",
        ),
        env=env,
    )
    if tester_build_exit_code != 0:
        sys.exit(tester_build_exit_code)

    ensure_external_docker_network("dvt-net", env=env)

    sys.exit(run_integration(env, ["python", "-m", "pytest", test_target], pytest_args))

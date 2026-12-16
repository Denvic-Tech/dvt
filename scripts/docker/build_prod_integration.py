import os
import sys

if __package__:
    from .integration_runner import SERVICES, integration_environment
    from .test_runner import PROJECT_DIR, build_prod_compose_command, run_command
else:
    from integration_runner import SERVICES, integration_environment
    from test_runner import PROJECT_DIR, build_prod_compose_command, run_command


if __name__ == "__main__":
    os.chdir(PROJECT_DIR)
    sys.exit(
        run_command(
            build_prod_compose_command(PROJECT_DIR, "build", *SERVICES),
            env=integration_environment(),
        )
    )

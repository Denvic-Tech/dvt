import sys
from pathlib import Path

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "installer-info":
        # A newer or older installer reads this; it must need no data, network or settings.
        import json

        from .kernel import JOURNAL_FORMATS, KERNEL, OFFLINE_STEP, installer_version

        sys.stdout.write(json.dumps(
            {
                "format": 1,
                "version": installer_version(),
                "kernels": [KERNEL],
                "journal_formats": list(JOURNAL_FORMATS),
                "offline_steps": [OFFLINE_STEP],
            },
            separators=(",", ":"),
        ) + "\n")
    elif len(sys.argv) > 1 and sys.argv[1].startswith(("candidate-", "installer-")):
        from .candidate_main import run

        run(sys.argv[1], Path(sys.argv[2]), *sys.argv[3:])
    else:
        from .main import main

        main()

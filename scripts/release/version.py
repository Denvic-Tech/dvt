"""Compatibility entry point for checkouts without the installed bump command."""

if __package__:
    from .cli.dvt_bump import main
else:
    from cli.dvt_bump import main

if __name__ == "__main__":
    raise SystemExit(main())

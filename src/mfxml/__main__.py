"""Allow running the package with `python -m mfxml`."""

from mfxml.cli import main

if __name__ == "__main__":
    raise SystemExit(main())

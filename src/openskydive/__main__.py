"""Allows ``python -m openskydive``."""

from openskydive.cli import main

# The guard process imports this module again under another name; only the real start may run the app.
if __name__ == "__main__":
    raise SystemExit(main())

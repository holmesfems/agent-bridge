"""Allow `python -m agent_bridge` invocation."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())

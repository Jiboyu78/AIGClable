"""允许 ``python -m aigclabel`` 调用。"""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())

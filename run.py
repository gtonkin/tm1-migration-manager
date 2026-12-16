"""Start TM1 Migration Manager without installing the package:  python run.py   (or  python run.py --browser)"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from tm1_migration.app import main  # noqa: E402

if __name__ in {"__main__", "__mp_main__"}:
    main(sys.argv[1:])

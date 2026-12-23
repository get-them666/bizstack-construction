"""Print the Zoho Books gap report. Read-only.

    python scripts/zoho_books_gap_report.py

On the server:  docker exec bizstack-construction-1 python scripts/zoho_books_gap_report.py
Exit status is 0 when nothing needs a look, 1 when something does, 2 on setup errors.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import zoho_books_gap  # noqa: E402

if __name__ == "__main__":
    sys.exit(zoho_books_gap.main())

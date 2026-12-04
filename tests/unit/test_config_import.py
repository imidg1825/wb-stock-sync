import os
import subprocess
import sys
from pathlib import Path


def test_import_does_not_load_dotenv(tmp_path):
    (tmp_path / ".env").write_text("SYNC_INTERVAL_SECONDS=not-a-number\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-c", "import wb_stock_sync.config"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
            "SYNC_INTERVAL_SECONDS": "not-a-number",
        },
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")

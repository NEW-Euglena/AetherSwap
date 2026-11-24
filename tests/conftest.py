import tempfile
from pathlib import Path

from app.services import buff_checkout_guard


buff_checkout_guard._GUARD_PATH = (
    Path(tempfile.mkdtemp(prefix="aetherswap-pytest-guard-"))
    / "buff_checkout_guard.json"
)

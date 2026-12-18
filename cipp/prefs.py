import json
import os
from pathlib import Path

# Persisted UI prefs, e.g. {"sort": {"Apps": ["cpu", true]}}. Tab names as keys
# (indices shift when optional tabs are hidden).
PATH = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "cipp/prefs.json"


def load() -> dict:
	try:
		data = json.loads(PATH.read_text())
		return data if isinstance(data, dict) else {}
	except (OSError, ValueError):
		return {}


def save(data: dict) -> None:
	try:
		PATH.parent.mkdir(parents=True, exist_ok=True)
		tmp = PATH.with_suffix(".tmp")
		tmp.write_text(json.dumps(data, indent=1))
		os.replace(tmp, PATH)
	except OSError:
		pass  # prefs are best-effort

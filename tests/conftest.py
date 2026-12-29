import os
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(Path(__file__).parent))

# Importing server/main.py builds the AuthKit provider, which needs these (sign-in is OAuth only).
os.environ["LIFEDB_ENV"] = "prod"  # whatever the developer's shell has
os.environ.setdefault("AUTHKIT_DOMAIN", "https://test-123.authkit.app")
os.environ.setdefault("MCP_BASE_URL", "https://life-db.example.com")

import os
from pathlib import Path

# Credentials are the only thing kept on disk; browser sessions are never saved.
CREDS_FILE = Path(
    os.getenv("TECHNION_CREDS_FILE", "~/.technion-agent/credentials.json")
).expanduser()
# Moodle gets a new host every academic year (see Technion++'s manifest).
MOODLE_URL = os.getenv("MOODLE_URL", "https://moodle26.technion.ac.il").rstrip("/")
SAP_URL = os.getenv("SAP_URL", "https://portalex.technion.ac.il/irj/portal/external")

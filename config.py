import os
from cryptography.fernet import Fernet

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
INSTANCE_DIR = os.path.join(BASE_DIR, "instance")
os.makedirs(INSTANCE_DIR, exist_ok=True)

KEY_FILE = os.path.join(INSTANCE_DIR, "secret.key")


def _load_or_create_fernet_key():
    """Creates a persistent encryption key on first run (stored locally,
    outside version control). This key encrypts server passwords at rest."""
    if os.path.exists(KEY_FILE):
        with open(KEY_FILE, "rb") as f:
            return f.read()
    key = Fernet.generate_key()
    with open(KEY_FILE, "wb") as f:
        f.write(key)
    return key


class Config:
    SECRET_KEY = os.environ.get("FLASK_SECRET_KEY", "change-this-in-production-please")
    SQLALCHEMY_DATABASE_URI = "sqlite:///" + os.path.join(INSTANCE_DIR, "arya_devops.db")
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    FERNET_KEY = _load_or_create_fernet_key()

    # Shows a red "development only" banner on every page. Defaults to on, so
    # any copy of this app shows it unless explicitly told it's the real one -
    # the production server (172.16.4.16) sets SHOW_DEV_BANNER=false.
    SHOW_DEV_BANNER = os.environ.get("SHOW_DEV_BANNER", "true").strip().lower() != "false"
    PRODUCTION_URL = os.environ.get("PRODUCTION_URL", "http://172.16.4.16:5000")

    # Where the daily NIC (rx/tx drop) reports are generated on the production
    # server. Doesn't exist on local/dev copies of the app - the NIC Daily
    # page just shows an empty list in that case.
    NIC_DROPS_DIR = os.environ.get("NIC_DROPS_DIR", "/var/reports/nic_drops_daily")

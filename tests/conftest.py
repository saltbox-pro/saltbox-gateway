import os
from pathlib import Path

os.environ.setdefault('SALTBOX_ENV_FILE', str(Path(__file__).with_name('test.env')))

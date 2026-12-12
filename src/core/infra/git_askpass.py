#!/usr/bin/env python3
"""Only this application-owned helper may supply a registered Git credential."""

import json
import os
import sys
from pathlib import Path

value = json.loads(Path(os.environ["ITO_GIT_CREDENTIAL_FILE"]).read_text())
key = "username" if "username" in sys.argv[1].lower() else "password"
print(value[key])

"""PythonAnywhere entry point for verified, versioned web releases."""

import sys

# Keep startup imports from exhausting the shared application disk quota.
sys.dont_write_bytecode = True

from scripts.hosted_release import application as load_application

application = load_application()

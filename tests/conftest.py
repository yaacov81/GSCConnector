import sys
from pathlib import Path

# Let test files import shared helpers from each other (e.g. test_cli -> test_client).
sys.path.insert(0, str(Path(__file__).parent))

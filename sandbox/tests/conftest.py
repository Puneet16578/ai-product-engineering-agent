import os
import sys

# Make `collections_app` importable whether tests run from the sandbox or a workspace copy.
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

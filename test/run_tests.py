"""
The test suite's entry point under `emerson run`, which runs it in a throwaway
container from the server's own image (where the `emerson` bindings, pytest
and pytest-xdist live). Use run_tests.sh rather than calling this directly.
"""

import os
import sys

import pytest

here = os.path.dirname(os.path.abspath(__file__))
sys.exit(pytest.main([here, "-p", "no:cacheprovider", "-v", "-ra", *sys.argv[1:]]))

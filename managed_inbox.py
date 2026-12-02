"""Compatibility import for the shared managed delivery inbox."""

import sys

from inkbox import managed_inbox as _implementation

sys.modules[__name__] = _implementation

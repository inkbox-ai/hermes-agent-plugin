import importlib
import sys
from unittest.mock import patch


def test_inkbox_api_error_fallback_when_inkbox_unavailable():
    """Verify fallback InkboxAPIError accepts status_code/detail and is not Exception."""
    with patch.dict(sys.modules, {"inkbox": None, "inkbox.exceptions": None}):
        import adapter as adapter_mod

        reloaded = importlib.reload(adapter_mod)
        try:
            assert reloaded.INKBOX_AVAILABLE is False
            assert reloaded.InkboxAPIError is not Exception
            assert issubclass(reloaded.InkboxAPIError, Exception)

            err = reloaded.InkboxAPIError(status_code=409, detail="conflict")
            assert err.status_code == 409
            assert err.detail == "conflict"

            # Unrelated exceptions must not be caught by `except InkboxAPIError:`
            try:
                raise RuntimeError("unrelated")
            except reloaded.InkboxAPIError:
                raise AssertionError("Fallback InkboxAPIError must not catch RuntimeError")
            except RuntimeError:
                pass
        finally:
            importlib.reload(adapter_mod)

"""Test setup for the service package.

The tests cover logic that needs neither a bus connection nor the ML stack.
service.py imports dbus-fast at module scope, so when it is not installed a
minimal stand-in is registered, letting contributors run the tests without the
service's dependencies. CI installs the real dbus-fast, which also enables the
interface test that is skipped against the stand-in.
"""

import pathlib
import sys
import types

# Make the package importable without installing it.
SRC = pathlib.Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _install_dbus_fast_stub() -> None:
    """Register a stand-in dbus_fast with just what service.py touches at import."""
    root = types.ModuleType("dbus_fast")
    root.IS_TEST_STUB = True

    aio = types.ModuleType("dbus_fast.aio")

    class MessageBus:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("dbus-fast is not installed; this stand-in cannot connect")

    aio.MessageBus = MessageBus

    service = types.ModuleType("dbus_fast.service")

    class ServiceInterface:
        def __init__(self, name=None):
            self.name = name

    def _passthrough_decorator(*args, **kwargs):
        def decorate(fn):
            return fn

        return decorate

    service.ServiceInterface = ServiceInterface
    service.method = _passthrough_decorator
    service.signal = _passthrough_decorator

    root.aio = aio
    root.service = service
    sys.modules.setdefault("dbus_fast", root)
    sys.modules.setdefault("dbus_fast.aio", aio)
    sys.modules.setdefault("dbus_fast.service", service)


try:
    import dbus_fast  # noqa: F401
except ImportError:
    _install_dbus_fast_stub()

try:
    from ._version import __version__
except ImportError:
    __version__ = "unknown"

from .builder import EventLoopBuilder, event_loop
from lan_mesh._vendor.yomk.msgs.event_loop import EventOpts

__all__ = [
    "__version__",
    "event_loop", "EventLoopBuilder",
    "EventOpts",
]

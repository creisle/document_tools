from importlib import import_module
from importlib.metadata import PackageNotFoundError, version

__all__ = ["SapBERTMapper", "cache_dir"]

try:
    __version__ = version("document-tools")
except PackageNotFoundError:
    __version__ = "0.1.0"


def __getattr__(name):
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name = "mapper" if name == "SapBERTMapper" else "config"
    value = getattr(import_module(f".{module_name}", __name__), name)
    globals()[name] = value
    return value

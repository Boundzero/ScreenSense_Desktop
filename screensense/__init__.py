"""ScreenSense — portable screen analysis assistant."""
__version__ = "0.1.0"

try:
    from ._build import BUILD   # written by ScreenSense.spec while building
except ImportError:
    BUILD = "dev"               # running from source

VERSION_TEXT = f"{__version__} (build {BUILD})"

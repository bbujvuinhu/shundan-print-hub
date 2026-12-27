"""The desktop app uses installed fonts only. See CVE-2026-124650."""
from PySide6.QtGui import QFontDatabase


def _reject_external_font(*args, **kwargs):
    # Qt reports a failed registration with -1. Never forward the file or bytes.
    return -1


QFontDatabase.addApplicationFont = staticmethod(_reject_external_font)
QFontDatabase.addApplicationFontFromData = staticmethod(_reject_external_font)

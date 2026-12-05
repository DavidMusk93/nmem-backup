"""nmem -> ostore incremental backup.

Record-level, atomic, and cheap: a run that changes nothing transfers zero bytes
and never asks nmem for an export.
"""

__version__ = "4.0.0"

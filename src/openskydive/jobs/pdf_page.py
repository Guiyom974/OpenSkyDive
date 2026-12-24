"""Turns a page of simple HTML into a PDF; run as a process of its own by :mod:`openskydive.jobs.minutes`.

Input on stdin: one JSON object with ``html`` and ``target``. The HTML is made by this app, and Qt's text layout runs no
scripts and loads nothing from the network.
"""

from __future__ import annotations

import json
import sys


def main() -> int:
    """Write the PDF and return 0, or 1 if it could not be written."""
    from PySide6.QtCore import QMarginsF, QSizeF  # noqa: PLC0415 - loaded only in the child process
    from PySide6.QtGui import QFont, QGuiApplication, QPageLayout, QPageSize, QPdfWriter, QTextDocument  # noqa: PLC0415

    order = json.loads(sys.stdin.buffer.read())
    app = QGuiApplication(["openskydive-pdf"])
    writer = QPdfWriter(order["target"])
    writer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
    writer.setPageMargins(QMarginsF(20, 20, 20, 20), QPageLayout.Unit.Millimeter)
    writer.setTitle("Minutes")
    document = QTextDocument()
    document.setDefaultFont(QFont("Segoe UI", 10))
    document.setHtml(order["html"])
    document.documentLayout().setPaintDevice(writer)
    document.setPageSize(QSizeF(writer.width(), writer.height()))
    document.print_(writer)
    del writer  # closes the file
    app.quit()
    return 0


if __name__ == "__main__":
    sys.exit(main())

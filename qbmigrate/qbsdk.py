"""Connection to QuickBooks Desktop through the QuickBooks SDK request processor (qbXML).

Runs only on the Windows machine where QuickBooks Desktop Enterprise is installed.
It needs the `pywin32` package, and the QuickBooks SDK request processor
(QBXMLRP2), which is installed along with QuickBooks Desktop.
"""
from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from typing import Callable, Iterator

APP_NAME = "DB Pro Accounting Migration"

# BeginSession file-open modes
OPEN_SINGLE_USER, OPEN_MULTI_USER, OPEN_DO_NOT_CARE = 0, 1, 2
LOCAL_QBD = 1  # OpenConnection2 connection type

PREFERRED_VERSIONS = ["16.0", "15.0", "14.0", "13.0", "12.0", "11.0", "10.0", "8.0"]


class SDKError(Exception):
    pass


def _envelope(version: str, body: str) -> str:
    return (f'<?xml version="1.0" encoding="utf-8"?><?qbxml version="{version}"?>'
            f'<QBXML><QBXMLMsgsRq onError="stopOnError">{body}</QBXMLMsgsRq></QBXML>')


class QuickBooksDesktop:
    """Opens a session with QuickBooks Desktop and sends qbXML requests.

    `processor_factory` exists so the parsing logic can be tested without
    QuickBooks; by default it creates the QBXMLRP2 COM object.
    """

    def __init__(self, company_file: str = "", mode: int = OPEN_DO_NOT_CARE,
                 qbxml_version: str | None = None,
                 processor_factory: Callable[[], object] | None = None):
        self.company_file = company_file
        self.mode = mode
        self.version = qbxml_version
        self._factory = processor_factory or _com_processor
        self.rp = None
        self.ticket = None

    def __enter__(self) -> "QuickBooksDesktop":
        self.rp = self._factory()
        try:
            self.rp.OpenConnection2("", APP_NAME, LOCAL_QBD)
            self.ticket = self.rp.BeginSession(self.company_file, self.mode)
        except Exception as e:  # COM errors carry the useful text in their args
            self._close()
            raise SDKError(_explain(e)) from e
        if not self.version:
            self.version = self._negotiate_version()
        return self

    def __exit__(self, *exc) -> None:
        self._close()

    def _close(self) -> None:
        if self.rp is None:
            return
        try:
            if self.ticket:
                self.rp.EndSession(self.ticket)
        finally:
            try:
                self.rp.CloseConnection()
            except Exception:
                pass
            self.rp, self.ticket = None, None

    def _negotiate_version(self) -> str:
        resp = self._send(_envelope("1.0", "<HostQueryRq/>"))
        supported = {v.text.strip() for v in resp.iter("SupportedQBXMLVersion") if v.text}
        for v in PREFERRED_VERSIONS:
            if v in supported:
                return v
        raise SDKError(f"This QuickBooks only supports qbXML {sorted(supported)}; "
                       "version 8.0 or newer is required.")

    def _send(self, xml: str) -> ET.Element:
        try:
            raw = self.rp.ProcessRequest(self.ticket, xml)
        except Exception as e:
            raise SDKError(_explain(e)) from e
        return ET.fromstring(raw)

    def query(self, request: str, body: str = "", page_size: int = 500) -> Iterator[ET.Element]:
        """Yield every *Ret element for a query, paging with qbXML iterators.

        `request` is the element name without the Rq suffix, e.g. "CustomerQuery".
        """
        iterator_attr = 'iterator="Start"'
        while True:
            xml = _envelope(self.version, f'<{request}Rq requestID="1" {iterator_attr}>'
                                          f'<MaxReturned>{page_size}</MaxReturned>{body}'
                                          f'</{request}Rq>')
            rs = self._send(xml).find(f".//{request}Rs")
            if rs is None:
                raise SDKError(f"No {request}Rs in QuickBooks response")
            code = rs.get("statusCode", "0")
            if code == "1":       # "no matching objects" is not an error
                return
            if code != "0" and rs.get("statusSeverity") == "Error":
                raise SDKError(f"{request} failed [{code}]: {rs.get('statusMessage')}")
            yield from list(rs)
            remaining = int(rs.get("iteratorRemainingCount", "0") or 0)
            if remaining <= 0:
                return
            iterator_attr = f'iterator="Continue" iteratorID="{rs.get("iteratorID")}"'


def _com_processor():
    if sys.platform != "win32":
        raise SDKError("Extracting from QuickBooks Desktop must run on the Windows computer "
                       "where QuickBooks Desktop is installed.")
    try:
        import win32com.client  # type: ignore
    except ImportError as e:
        raise SDKError("The pywin32 package is missing. Run: pip install -r requirements.txt") from e
    try:
        return win32com.client.Dispatch("QBXMLRP2.RequestProcessor")
    except Exception as e:
        raise SDKError(_explain(e)) from e


def _explain(e: Exception) -> str:
    text = " ".join(str(a) for a in getattr(e, "args", [])) or str(e)
    low = text.lower()
    if "class not registered" in low or "invalid class string" in low:
        return ("The QuickBooks SDK request processor isn't available to this Python. QuickBooks "
                "Desktop's SDK component is 32-bit on many versions; install 32-bit Python, or "
                "install the QuickBooks SDK, and try again. (" + text + ")")
    if "could not start quickbooks" in low or "not running" in low:
        return ("Could not reach QuickBooks. Open QuickBooks Desktop with the company file, "
                "log in, and try again. (" + text + ")")
    if "application" in low and ("access" in low or "permission" in low or "not allowed" in low):
        return ("QuickBooks refused access for this application. Log in to QuickBooks as Admin "
                "in single-user mode, run the extract again and choose 'Yes, always' in the "
                "Application Certificate dialog. (" + text + ")")
    if "different" in low and "company" in low:
        return ("A different company file is open in QuickBooks than the one requested. "
                "(" + text + ")")
    return text

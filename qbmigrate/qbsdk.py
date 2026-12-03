"""Connection to QuickBooks Desktop through the QuickBooks SDK request processor (qbXML).

Runs only on the Windows machine where QuickBooks Desktop Enterprise is installed.
It needs the `pywin32` package, and the QuickBooks SDK request processor
(QBXMLRP2), which is installed along with QuickBooks Desktop.
"""
from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from typing import Callable, Iterator

APP_NAME = "DB Pro Accounting Migration"

# BeginSession file-open modes
OPEN_SINGLE_USER, OPEN_MULTI_USER, OPEN_DO_NOT_CARE = 0, 1, 2
LOCAL_QBD = 1  # OpenConnection2 connection type

PREFERRED_VERSIONS = ["16.0", "15.0", "14.0", "13.0", "12.0", "11.0", "10.0", "8.0"]
# Versions to try for the HostQuery fallback, newest first.
PROBE_VERSIONS = ["13.0", "12.0", "11.0", "10.0", "8.0", "6.0", "4.0", "2.0", "1.0"]
PARSE_ERROR = -2147220480  # 0x80040400: QuickBooks could not parse the request XML


class SDKError(Exception):
    parse_error = False       # QuickBooks could not parse our request
    request_rejected = False  # QuickBooks refused the request (vs. a problem with its reply)


# XML 1.0 allows tab, LF, CR and most printable characters. QuickBooks data can
# contain other control characters (often pasted in from Excel or email), which
# QuickBooks sends as character references such as &#11; that no XML parser accepts.
_CHAR_REF = re.compile(r"&#(x[0-9A-Fa-f]+|[0-9]+);")
_RAW_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_AS_SPACE = {0x0B, 0x0C}  # vertical tab / form feed: used as line breaks, keep words apart


def _xml_char_ok(cp: int) -> bool:
    return (cp in (0x9, 0xA, 0xD) or 0x20 <= cp <= 0xD7FF or 0xE000 <= cp <= 0xFFFD
            or 0x10000 <= cp <= 0x10FFFF)


def clean_xml(raw: str) -> tuple[str, int]:
    """Remove characters that are illegal in XML 1.0. Returns (text, number removed)."""
    count = 0

    def ref(m: re.Match) -> str:
        nonlocal count
        token = m.group(1)
        try:
            cp = int(token[1:], 16) if token[0] in "xX" else int(token)
        except ValueError:
            cp = -1
        if _xml_char_ok(cp):
            return m.group(0)
        count += 1
        return " " if cp in _AS_SPACE else ""

    def raw_char(m: re.Match) -> str:
        nonlocal count
        count += 1
        return " " if ord(m.group(0)) in _AS_SPACE else ""

    text = _CHAR_REF.sub(ref, raw)
    text = _RAW_BAD.sub(raw_char, text)
    return text, count


def _version_of(xml: str) -> str:
    start = xml.find('qbxml version="')
    return xml[start + 15: xml.find('"', start + 15)] if start >= 0 else "?"


def _is_parse_error(e: Exception) -> bool:
    text = " ".join(str(a) for a in getattr(e, "args", []))
    return str(PARSE_ERROR) in text or "error when parsing" in text.lower()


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
        self.last_request = ""        # most recent qbXML sent, for diagnostics
        self.last_request_name = ""
        self.invalid_chars_removed = 0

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
        supported = self._supported_versions()
        for v in PREFERRED_VERSIONS:
            if v in supported:
                return v
        raise SDKError(f"This QuickBooks only supports qbXML {sorted(supported)}; "
                       "version 8.0 or newer is required.")

    def _supported_versions(self) -> set[str]:
        # 1) Ask the request processor directly; no XML involved.
        try:
            found = self.rp.QBXMLVersionsForSession(self.ticket)
            versions = {str(v).strip() for v in (found or []) if str(v).strip()}
            if versions:
                return versions
        except Exception:
            pass
        # 2) Fall back to a HostQuery, stepping down until QuickBooks accepts the version.
        last: SDKError | None = None
        for v in PROBE_VERSIONS:
            try:
                resp = self._send(_envelope(v, '<HostQueryRq requestID="0"/>'), "HostQuery")
            except SDKError as e:
                last = e
                if e.parse_error:
                    continue
                raise
            versions = {x.text.strip() for x in resp.iter("SupportedQBXMLVersion") if x.text}
            if versions:
                return versions
        raise SDKError("Could not determine which qbXML versions this QuickBooks supports. "
                       "Re-run with --qbxml-version 13.0 (or the version from the QuickBooks "
                       f"SDK documentation for your release). Last error: {last}")

    def _send(self, xml: str, name: str) -> ET.Element:
        self.last_request, self.last_request_name = xml, name
        try:
            raw = self.rp.ProcessRequest(self.ticket, xml)
        except Exception as e:
            err = SDKError(f"{name} request (qbXML {_version_of(xml)}): {_explain(e)}")
            err.parse_error = _is_parse_error(e)
            err.request_rejected = True
            raise err from e
        raw, removed = clean_xml(raw)
        self.invalid_chars_removed += removed
        try:
            return ET.fromstring(raw)
        except ET.ParseError as e:
            raise SDKError(f"{name}: QuickBooks returned a response that isn't valid XML ({e}). "
                           "This comes from the company data, not the request.") from e

    def query(self, request: str, body: str = "", page_size: int | None = 500) -> Iterator[ET.Element]:
        """Yield every *Ret element for a query, paging with qbXML iterators.

        `request` is the element name without the Rq suffix, e.g. "CustomerQuery".
        `page_size=None` sends one request without an iterator, for queries that
        don't support iterators (AccountQuery); QuickBooks then returns everything.
        """
        iterator_attr = 'iterator="Start"' if page_size else ""
        while True:
            paging = f"<MaxReturned>{page_size}</MaxReturned>" if page_size else ""
            xml = _envelope(self.version, f'<{request}Rq requestID="1" {iterator_attr}>'
                                          f'{paging}{body}'
                                          f'</{request}Rq>')
            rs = self._send(xml, request).find(f".//{request}Rs")
            if rs is None:
                raise SDKError(f"No {request}Rs in QuickBooks response")
            code = rs.get("statusCode", "0")
            if code == "1":       # "no matching objects" is not an error
                return
            if code != "0" and rs.get("statusSeverity") == "Error":
                raise SDKError(f"{request} failed [{code}]: {rs.get('statusMessage')}")
            yield from list(rs)
            if not page_size:
                return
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
    if _is_parse_error(e):
        return ("QuickBooks could not parse the request. This usually means the qbXML version "
                "or an element in the request isn't supported by this QuickBooks release. "
                "(" + text + ")")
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

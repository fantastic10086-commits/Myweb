"""Fit generated PI photos for the ONLYOFFICE PDF renderer."""
from io import BytesIO
import re
from xml.etree import ElementTree as ET
from openpyxl.utils import range_boundaries
from xml.dom import Node, minidom
from xml.parsers.expat import ExpatError
from zipfile import ZipFile

from document_export import pi2_top_margins


_DRAWING_NS = 'http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing'
_DRAWING_FILE = re.compile(r'xl/drawings/drawing\d+\.xml')
_PHOTO_NAME = re.compile(r'Image \d+')


def _child(element, name):
    return next((child for child in element.childNodes
                 if child.nodeType == Node.ELEMENT_NODE
                 and child.namespaceURI == _DRAWING_NS and child.localName == name), None)


def _fit_photo(anchor):
    photo = _child(anchor, 'pic')
    properties = _child(photo, 'nvPicPr') if photo else None
    description = _child(properties, 'cNvPr') if properties else None
    if (not description or description.getAttribute('descr') != 'Picture'
            or not _PHOTO_NAME.fullmatch(description.getAttribute('name'))):
        return False

    start, end = _child(anchor, 'from'), _child(anchor, 'to')
    if start is None or end is None:
        return False
    start_nodes = [_child(start, key) for key in ('col', 'row', 'colOff', 'rowOff')]
    end_nodes = [_child(end, key) for key in ('col', 'row', 'colOff', 'rowOff')]
    try:
        col, row, left, top = (int(node.firstChild.data) for node in start_nodes)
        right_col, bottom_row, right, bottom = (int(node.firstChild.data) for node in end_nodes)
    except (AttributeError, ValueError):
        return False
    if col != right_col or row != bottom_row or not (0 < left < right and 0 < top < bottom):
        return False

    # Generated photos are centered in their cell so the paired offsets sum
    # to its intended size. ONLYOFFICE may print narrower columns than Excel.
    cell_width, cell_height = left + right, top + bottom
    width, height = right - left, bottom - top
    scale = min(0.80 * cell_width / width, 0.84 * cell_height / height, 1)
    if scale == 1:
        return False
    new_width, new_height = round(width * scale), round(height * scale)
    left = round((0.94 * cell_width - new_width) / 2)
    top = round((cell_height - new_height) / 2)
    for node, offset in zip(start_nodes[2:] + end_nodes[2:],
                            (left, top, left + new_width, top + new_height)):
        node.firstChild.data = str(offset)
    return True


def _trim_pi_area(source):
    """Shorten a generated single-sheet PI range without re-saving edited cells."""
    names = source.namelist()
    sheet = 'xl/worksheets/sheet1.xml'
    if sheet not in names or any('vmlDrawing' in name for name in names):
        return None

    def read_xml(name):
        if source.getinfo(name).file_size > 4 * 1024 * 1024:
            raise ValueError
        data = source.read(name)
        if b'<!DOCTYPE' in data:
            raise ValueError
        return data

    try:
        book = read_xml('xl/workbook.xml')
        with minidom.parseString(book) as doc:
            if len(doc.getElementsByTagNameNS('*', 'sheet')) != 1:
                return None
            areas = [n for n in doc.getElementsByTagNameNS('*', 'definedName')
                     if n.getAttribute('name') == '_xlnm.Print_Area']
            if len(areas) != 1 or not areas[0].firstChild:
                return None
            area = areas[0].firstChild
            match = re.fullmatch(r"([^!]+!\$A\$1:\$[A-Z]+\$)(\d+)", area.data)
            if not match:
                return None
            root = ET.fromstring(read_xml(sheet))
            last = 0
            for row in root.findall('{*}sheetData/{*}row'):
                # A formula counts even when its cached value is blank.
                if any(c.find('{*}f') is not None or c.findtext('{*}v')
                       or any(t.text for t in c.iterfind('.//{*}t'))
                       for c in row.findall('{*}c')):
                    last = max(last, int(row.attrib['r']))
            for name in names:
                if not _DRAWING_FILE.fullmatch(name):
                    continue
                for anchor in ET.fromstring(read_xml(name)):
                    # Unbounded drawings may extend past the last text row.
                    end = anchor.findtext('{*}to/{*}row')
                    if end is None:
                        return None
                    last = max(last, int(end) + 1)
            for merge in root.findall('{*}mergeCells/{*}mergeCell'):
                start, end = range_boundaries(merge.attrib['ref'])[1::2]
                if start <= last < end:
                    last = end
            if 0 < last < int(match[2]):
                area.data = match[1] + str(last)
                return doc.toxml(encoding='utf-8')
    except (ValueError, KeyError, ExpatError, ET.ParseError):
        return None


def _center_pi2_sheet(source, changes):
    """Apply print alignment to existing copies without changing saved Excel data."""
    name = 'xl/worksheets/sheet1.xml'
    if name not in source.namelist() or source.getinfo(name).file_size > 4 * 1024 * 1024:
        return
    data = source.read(name)
    if b'<!DOCTYPE' in data:
        return
    try:
        doc = minidom.parseString(data)
    except ExpatError:
        return
    with doc:
        root = doc.documentElement
        options = root.getElementsByTagNameNS(root.namespaceURI, 'printOptions')
        if options:
            node = options[0]
        else:
            # SpreadsheetML places printOptions immediately before pageMargins.
            margins = root.getElementsByTagNameNS(root.namespaceURI, 'pageMargins')
            if not margins:
                return
            prefix = root.prefix + ':' if root.prefix else ''
            node = doc.createElementNS(root.namespaceURI, prefix + 'printOptions')
            root.insertBefore(node, margins[0])
        node.setAttribute('horizontalCentered', '1')
        node.setAttribute('verticalCentered', '0')
        margins = root.getElementsByTagNameNS(root.namespaceURI, 'pageMargins')
        if margins:
            margin = margins[0]
            try:
                top = float(margin.getAttribute('top'))
                header = float(margin.getAttribute('header') or 0)
            except ValueError:
                pass
            else:
                new_top, new_header = pi2_top_margins(top, header)
                if new_top != top:
                    margin.setAttribute('top', str(new_top))
                if new_header != header:
                    margin.setAttribute('header', str(new_header))
        changes[name] = doc.toxml(encoding='utf-8')


def prepare_pdf_workbook(blob, *, pi_layout=False, center_pi2=False):
    """Adjust drawing geometry and optional PI print bounds in the copy sent for PDF conversion."""
    with ZipFile(BytesIO(blob)) as source:
        entries = source.infolist()
        # Uploaded workbooks are bounded on ingress. Also bound the amount we
        # expand here, since the normal converter fetch needs no decompression.
        if sum(entry.file_size for entry in entries) > 96 * 1024 * 1024:
            return blob
        changes = {}
        if center_pi2:
            _center_pi2_sheet(source, changes)
        if pi_layout:
            book = _trim_pi_area(source)
            if book:
                changes['xl/workbook.xml'] = book
        for entry in entries:
            if not _DRAWING_FILE.fullmatch(entry.filename) or entry.file_size > 4 * 1024 * 1024:
                continue
            data = source.read(entry)
            if b'<!DOCTYPE' in data:
                continue
            try:
                document = minidom.parseString(data)
            except ExpatError:
                continue
            with document:
                if document.doctype:
                    continue
                changed = False
                for anchor in document.getElementsByTagNameNS(_DRAWING_NS, 'twoCellAnchor'):
                    if _fit_photo(anchor):
                        changed = True
                if changed:
                    changes[entry.filename] = document.toxml(encoding='utf-8')
        if not changes:
            return blob
        output = BytesIO()
        with ZipFile(output, 'w') as target:
            for entry in entries:
                content = changes.get(entry.filename)
                target.writestr(entry, source.read(entry) if content is None else content)
        return output.getvalue()

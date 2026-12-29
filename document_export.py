from currency_utils import currency_symbol
from customer_adjustments import adjustment_rows, adjustment_description
"""Safe Excel-template rendering and PDF conversion for PI exports."""

from country_names import english_country
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
import math
import unicodedata
from datetime import date, datetime
from itertools import chain

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.drawing.image import Image as ExcelImage
from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, TwoCellAnchor
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.utils.units import pixels_to_EMU, points_to_pixels
from openpyxl.worksheet.page import PageMargins


class TemplateError(ValueError):
    pass


PLACEHOLDER_GROUPS = {
    'PI 信息': [
        ('pi_number', 'PI 编号'),
        ('issue_date', '开单日期'),
        ('salesperson', '业务员'),
        ('salesperson_phone', '业务员电话'),
        ('salesperson_wechat', '业务员微信（同电话）'),
        ('salesperson_whatsapp', '业务员 WhatsApp（同电话）'),
        ('salesperson_email', '业务员邮箱'),
        ('currency', '币种代码（来自币种管理）'),
        ('currency_symbol', '币种符号（$/¥）'),
        ('payment_terms', '付款条款'),
        ('price_terms', '贸易条款'),
        ('delivery_time', '交货期'),
        ('contract_loading_port', '合同装运口岸'),
        ('contract_destination_port', '合同目的口岸'),
        ('bank_info', '银行信息'),
        ('bank_beneficiary_name', '收款人名称'),
        ('bank_account_no', '收款账号'),
        ('bank_country_region', '收款人国家/地区'),
        ('bank_beneficiary_address', '收款人地址'),
        ('bank_name', '银行名称'),
        ('bank_address', '银行地址'),
        ('bank_swift_code', 'SWIFT 代码'),
        ('bank_code', 'Bank Code'),
        ('bank_branch_code', 'Branch Code'),
        ('bank_currency', '收款账户币种'),
        ('shipping_address', '收货地址'),
        ('notes', 'PI 备注'),
    ],
    '公司与客户': [
        ('company_name', '公司名称'),
        ('company_address', '公司地址'),
        ('customer_name', '客户名称'),
        ('customer_contact', '联系人'),
        ('customer_country', '国家'),
        ('customer_email', '客户邮箱'),
        ('customer_phone', '客户电话'),
        ('customer_address', '客户地址'),
        ('customer_notes', '客户备注'),
    ],
    '金额': [
        ('product_subtotal', '产品总金额（数值）'),
        ('other_charges', '其他费用/折扣（数值）'),
        ('shipping_note', '客户费用/折扣英文名称（兼容字段）'),
        ('shipping_note_zh', '客户费用/折扣中文名称'),
        ('shipping_note_en', '客户费用/折扣英文名称'),
        ('grand_total', '订单总金额（数值）'),
        ('total_quantity', '产品总数量（数值）'),
        ('hs_code', '海关编码（固定）'),
        ('packing', '包装方式（固定）'),
        ('place_of_loading', '装货地（固定）'),
        ('origin', '原产地（固定）'),
    ],
    '产品明细行': [
        ('item.no', '序号'),
        ('item.image', '产品图片'),
        ('item.code', '产品编码'),
        ('item.name', '产品名称'),
        ('item.specification', '规格'),
        ('item.quantity', '数量（数值）'),
        ('item.unit_price', '单价（数值）'),
        ('item.amount', '金额（数值）'),
    ],
}

SUPPORTED_PLACEHOLDERS = {
    key for pairs in PLACEHOLDER_GROUPS.values() for key, _label in pairs
}
_TOKEN_RE = re.compile(r'\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}')
_EXACT_TOKEN_RE = re.compile(r'^\s*\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}\s*$')


def _company_name(pi):
    override = getattr(pi, '_company_name_override', '')
    if override:
        return override
    if (getattr(pi, 'company', '') or '').lower() == 'qisuo':
        return 'Changzhou Qisuo welding and cutting Equipment Co., LTD'
    return 'CHANGZHOU KLISTA INTERNATIONAL TRADE CO., LTD.'


def _company_address(pi):
    override = getattr(pi, '_company_addr_override', '')
    if override:
        return override
    if (getattr(pi, 'company', '') or '').lower() == 'qisuo':
        return (
            'No. 158, Jingchuang Road, Yaoguan Town, Changzhou District, '
            'Jiangsu Province'
        )
    return 'No. 158 Jinchuang Road, Yaoguan Town, Changzhou City, China'


def _bank_snapshot_value(pi, attribute, labels=()):
    """Read a structured bank snapshot with a legacy bank-info fallback."""
    value = (getattr(pi, attribute, '') or '').strip()
    if value:
        return value
    bank_info = getattr(pi, 'bank_info', '') or ''
    for line in bank_info.splitlines():
        left, separator, right = line.partition(':')
        if separator and left.strip().casefold() in {
            label.casefold() for label in labels
        }:
            return right.strip()
    return ''


def _set_safe_excel_text(cell, value):
    """Write user text as an explicit string, never as an Excel formula."""
    text = '' if value is None else str(value)
    cell.value = text
    if text.startswith(('=', '+', '-', '@')):
        # openpyxl interprets a leading equals sign as a formula by default.
        # Marking the OOXML cell as a string prevents execution without adding
        # a visible apostrophe to the PDF produced by LibreOffice.
        cell.data_type = 's'


def pi_export_address(pi):
    address = (getattr(pi, 'shipping_address', '') or '').strip()
    return address or getattr(getattr(pi, 'customer', None), 'address', '') or ''


def _fixed_values(pi, salesperson_info):
    customer = getattr(pi, 'customer', None)
    contact = getattr(pi, 'contact_info', None)
    if contact is None:
        contact = {'name': getattr(customer, 'contact_person', ''), 'email': getattr(customer, 'email', ''), 'phone': getattr(customer, 'phone', '')}
    currency = (getattr(pi, 'currency', 'USD') or 'USD').upper()
    subtotal = round(float(getattr(pi, 'total_amount', 0) or 0), 2)
    adjustment = round(float(getattr(pi, 'shipping_cost', 0) or 0), 2)
    salesperson_phone = (salesperson_info or {}).get('phone', '')
    items = list(getattr(pi, 'items', []) or [])
    return {
        'pi_number': getattr(pi, 'pi_number', '') or '',
        'issue_date': getattr(pi, 'issue_date', None) or '',
        'salesperson': getattr(pi, 'salesperson', '') or '',
        'salesperson_phone': salesperson_phone,
        'salesperson_wechat': salesperson_phone,
        'salesperson_whatsapp': salesperson_phone,
        'salesperson_email': (salesperson_info or {}).get('email', ''),
        'currency': currency,
        'currency_symbol': currency_symbol(currency),
        'company_name': _company_name(pi),
        'company_address': _company_address(pi),
        'customer_name': getattr(customer, 'name', '') or '',
        'customer_contact': contact.get('name', '') or '',
        'customer_country': english_country(getattr(customer, 'country', '')),
        'customer_email': contact.get('email', '') or '',
        'customer_phone': contact.get('phone', '') or '',
        'customer_address': getattr(customer, 'address', '') or '',
        'customer_notes': getattr(customer, 'notes', '') or '',
        'payment_terms': getattr(pi, 'payment_terms', '') or '',
        'price_terms': getattr(pi, 'price_terms', '') or '',
        'delivery_time': getattr(pi, 'delivery_time', '') or '',
        'contract_loading_port': getattr(pi, 'contract_loading_port', '') or '',
        'contract_destination_port': getattr(pi, 'contract_destination_port', '') or '',
        'bank_info': getattr(pi, 'bank_info', '') or '',
        'bank_beneficiary_name': _bank_snapshot_value(
            pi, 'bank_beneficiary_name', ('Beneficiary', 'Company')
        ),
        'bank_account_no': _bank_snapshot_value(
            pi, 'bank_account_no', ('A/C', 'Account', 'Account No')
        ),
        'bank_country_region': _bank_snapshot_value(
            pi, 'bank_country_region', ('Country/Region', 'Country')
        ),
        'bank_beneficiary_address': _bank_snapshot_value(
            pi, 'bank_beneficiary_address', ('Beneficiary Address',)
        ),
        'bank_name': _bank_snapshot_value(pi, 'bank_name', ('Bank Name', 'Bank')),
        'bank_address': _bank_snapshot_value(pi, 'bank_address', ('Bank Address',)),
        'bank_swift_code': _bank_snapshot_value(
            pi, 'bank_swift_code', ('SWIFT', 'SWIFT Code')
        ),
        'bank_code': _bank_snapshot_value(pi, 'bank_code', ('Bank Code',)),
        'bank_branch_code': _bank_snapshot_value(
            pi, 'bank_branch_code', ('Branch Code',)
        ),
        'bank_currency': _bank_snapshot_value(pi, 'bank_currency', ('Currency',)),
        'shipping_address': getattr(pi, 'shipping_address', '') or '',
        'notes': getattr(pi, 'notes', '') or '',
        'product_subtotal': subtotal,
        'other_charges': adjustment,
        'shipping_note': (
            getattr(pi, 'shipping_note_en', '')
            or getattr(pi, 'shipping_note', '') or ''
        ),
        'shipping_note_zh': getattr(pi, 'shipping_note', '') or '',
        'shipping_note_en': (
            getattr(pi, 'shipping_note_en', '')
            or getattr(pi, 'shipping_note', '') or ''
        ),
        'grand_total': round(subtotal + adjustment, 2),
        'total_quantity': sum(int(getattr(item, 'quantity', 0) or 0) for item in items),
        'hs_code': '8518900090',
        'packing': 'CARTON',
        'place_of_loading': 'Changzhou',
        'origin': 'China',
    }


def _item_values(item, index):
    product = getattr(item, 'product', None)
    return {
        'item.no': index,
        'item.image': getattr(item, 'display_image', getattr(product, 'image', '')) or '',
        'item.code': getattr(item, 'display_code', getattr(product, 'product_code', '')) or '',
        'item.name': getattr(item, 'display_name', getattr(product, 'name', '')) or '',
        'item.specification': getattr(item, 'display_specification', getattr(product, 'specification', '')) or '',
        'item.quantity': int(getattr(item, 'quantity', 0) or 0),
        'item.unit_price': float(getattr(item, 'unit_price', 0) or 0),
        'item.amount': round(float(getattr(item, 'amount', 0) or 0), 2),
    }


def scan_template(path):
    """Return placeholders and the sheets/rows containing item placeholders."""
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            expanded_size = sum(member.file_size for member in members)
            if len(members) > 2000 or expanded_size > 100 * 1024 * 1024:
                raise TemplateError('模板解压后的内容过大，已为安全起见拒绝上传。')
    except TemplateError:
        raise
    except (OSError, zipfile.BadZipFile) as exc:
        raise TemplateError('文件不是有效的 .xlsx 模板。') from exc
    try:
        workbook = load_workbook(path, data_only=False, read_only=False, keep_links=False)
    except Exception as exc:
        raise TemplateError('Excel 模板无法读取，请确认文件未损坏且为 .xlsx 格式。') from exc

    placeholders = set()
    item_rows = []
    try:
        if len(workbook.worksheets) > 20:
            raise TemplateError('模板工作表不能超过 20 个。')
        for sheet in workbook.worksheets:
            if sheet.max_row * sheet.max_column > 100000:
                raise TemplateError(f'工作表“{sheet.title}”范围过大，请删除多余空白行列。')
            sheet_item_rows = set()
            for row in sheet.iter_rows():
                for cell in row:
                    value = cell.value
                    if not isinstance(value, str):
                        continue
                    found = set(_TOKEN_RE.findall(value))
                    placeholders.update(found)
                    if any(token.startswith('item.') for token in found):
                        sheet_item_rows.add(cell.row)
            for row_number in sorted(sheet_item_rows):
                item_rows.append((sheet.title, row_number))
    finally:
        workbook.close()
    return placeholders, item_rows


def validate_template(path):
    placeholders, item_rows = scan_template(path)
    unknown = sorted(placeholders - SUPPORTED_PLACEHOLDERS)
    if unknown:
        raise TemplateError('模板含有不支持的占位符：' + '、'.join('{{' + key + '}}' for key in unknown))
    if 'pi_number' not in placeholders:
        raise TemplateError('模板至少需要包含 {{pi_number}}。')
    if not any(token.startswith('item.') for token in placeholders):
        raise TemplateError('模板至少需要一行产品明细占位符，例如 {{item.name}}。')
    per_sheet = {}
    for sheet_name, row_number in item_rows:
        per_sheet.setdefault(sheet_name, []).append(row_number)
    duplicated = [name for name, rows in per_sheet.items() if len(rows) > 1]
    if duplicated:
        raise TemplateError('每个工作表只能设置一行产品明细模板行：' + '、'.join(duplicated))
    return placeholders


def create_placeholder_template(output_path):
    """Create an administrator-editable starter workbook with placeholders."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'PI Template'
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.orientation = 'landscape'
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.page_margins = PageMargins(left=0.3, right=0.3, top=0.4, bottom=0.4)

    dark_fill = PatternFill('solid', fgColor='1A3A5C')
    light_fill = PatternFill('solid', fgColor='EAF0F6')
    white_bold = Font(name='Arial', bold=True, color='FFFFFF', size=9)
    bold = Font(name='Arial', bold=True, size=9)
    normal = Font(name='Arial', size=9)
    centered = Alignment(horizontal='center', vertical='center', wrap_text=True)
    wrapped = Alignment(vertical='top', wrap_text=True)
    thin = Side(style='thin', color='B9C3CC')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    widths = [12, 13, 18, 22, 14, 9, 14, 15]
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width

    sheet.merge_cells('A1:H1')
    sheet['A1'] = '{{company_name}}'
    sheet['A1'].font = Font(name='Arial', bold=True, color='FFFFFF', size=16)
    sheet['A1'].fill = dark_fill
    sheet['A1'].alignment = centered
    sheet.row_dimensions[1].height = 28
    sheet.merge_cells('A2:H2')
    sheet['A2'] = '{{company_address}}'
    sheet['A2'].font = Font(name='Arial', color='FFFFFF', size=8)
    sheet['A2'].fill = dark_fill
    sheet['A2'].alignment = centered
    sheet.merge_cells('A4:H4')
    sheet['A4'] = 'PROFORMA INVOICE'
    sheet['A4'].font = Font(name='Arial', bold=True, color='1A3A5C', size=16)
    sheet['A4'].alignment = centered

    info_rows = [
        ('A6', 'PI Number:', 'B6', '{{pi_number}}', 'E6', 'To / Buyer:', 'F6', '{{customer_name}}'),
        ('A7', 'Date:', 'B7', '{{issue_date}}', 'E7', 'Contact:', 'F7', '{{customer_contact}}'),
        ('A8', 'Salesperson:', 'B8', '{{salesperson}}', 'E8', 'Country:', 'F8', '{{customer_country}}'),
        ('A9', 'Email:', 'B9', '{{salesperson_email}}', 'E9', 'Email:', 'F9', '{{customer_email}}'),
    ]
    for left_label, left_value, left_data, left_placeholder, right_label, right_value, right_data, right_placeholder in info_rows:
        sheet[left_label] = left_value
        sheet[left_label].font = bold
        sheet[left_data] = left_placeholder
        sheet[left_data].font = normal
        sheet[left_data].alignment = Alignment(horizontal='left', vertical='center')
        sheet.merge_cells(start_row=sheet[left_data].row, start_column=sheet[left_data].column,
                          end_row=sheet[left_data].row, end_column=4)
        sheet[right_label] = right_value
        sheet[right_label].font = bold
        sheet[right_data] = right_placeholder
        sheet[right_data].font = normal
        sheet[right_data].alignment = Alignment(horizontal='left', vertical='center')
        sheet.merge_cells(start_row=sheet[right_data].row, start_column=sheet[right_data].column,
                          end_row=sheet[right_data].row, end_column=8)

    headers = ['No.', 'Image', 'Product Code', 'Description', 'Specification', 'Qty', 'Unit Price', 'Amount']
    for column, label in enumerate(headers, 1):
        cell = sheet.cell(11, column, label)
        cell.font = white_bold
        cell.fill = dark_fill
        cell.alignment = centered
        cell.border = border
    item_tokens = [
        '{{item.no}}', '{{item.image}}', '{{item.code}}', '{{item.name}}',
        '{{item.specification}}', '{{item.quantity}}', '{{item.unit_price}}', '{{item.amount}}',
    ]
    for column, token in enumerate(item_tokens, 1):
        cell = sheet.cell(12, column, token)
        cell.font = normal
        cell.alignment = centered if column != 4 else wrapped
        cell.border = border
        if column in (7, 8):
            cell.number_format = '#,##0.000' if column == 7 else '#,##0.00'
    sheet.row_dimensions[12].height = 48

    totals = [
        (14, 'PRODUCT SUBTOTAL:', '{{product_subtotal}}'),
        (15, 'OTHER CHARGES:', '{{other_charges}}'),
        (16, 'TOTAL AMOUNT:', '{{grand_total}}'),
    ]
    for row_number, label, token in totals:
        sheet.merge_cells(start_row=row_number, start_column=5, end_row=row_number, end_column=7)
        sheet.cell(row_number, 5, label).font = bold
        sheet.cell(row_number, 5).alignment = Alignment(horizontal='right')
        sheet.cell(row_number, 8, token).font = bold if row_number == 16 else normal
        sheet.cell(row_number, 8).number_format = '#,##0.00'
        if row_number == 16:
            for column in range(5, 9):
                sheet.cell(row_number, column).fill = light_fill

    detail_rows = [
        (18, 'Payment Terms:', '{{payment_terms}}'),
        (19, 'Bank Info:', '{{bank_info}}'),
        (20, 'Shipping Address:', '{{shipping_address}}'),
        (21, 'Customer Notes:', '{{customer_notes}}'),
        (22, 'PI Notes:', '{{notes}}'),
    ]
    for row_number, label, token in detail_rows:
        sheet.cell(row_number, 1, label).font = bold
        sheet.cell(row_number, 1).alignment = wrapped
        sheet.merge_cells(start_row=row_number, start_column=1, end_row=row_number, end_column=2)
        sheet.merge_cells(start_row=row_number, start_column=3, end_row=row_number, end_column=8)
        sheet.cell(row_number, 3, token).font = normal
        sheet.cell(row_number, 3).alignment = wrapped
    sheet.row_dimensions[19].height = 42
    sheet.row_dimensions[20].height = 30
    sheet.row_dimensions[21].height = 30
    sheet.row_dimensions[22].height = 30
    sheet.print_area = 'A1:H22'
    sheet.freeze_panes = 'A11'
    workbook.save(output_path)
    workbook.close()
    return output_path


def _copy_row(sheet, source_row, destination_row):
    for column in range(1, sheet.max_column + 1):
        source = sheet.cell(source_row, column)
        target = sheet.cell(destination_row, column)
        target.value = source.value
        if source.has_style:
            target._style = copy.copy(source._style)
        if source.number_format:
            target.number_format = source.number_format
        target.font = copy.copy(source.font)
        target.fill = copy.copy(source.fill)
        target.border = copy.copy(source.border)
        target.alignment = copy.copy(source.alignment)
        target.protection = copy.copy(source.protection)
    source_dimension = sheet.row_dimensions[source_row]
    target_dimension = sheet.row_dimensions[destination_row]
    target_dimension.height = source_dimension.height
    target_dimension.hidden = source_dimension.hidden


def _expand_item_row(sheet, row_number, item_count, last_row=None):
    count = max(1, item_count)
    last_row = row_number if last_row is None else last_row
    block_height = last_row - row_number + 1
    insert_at = last_row + 1
    shift = (count - 1) * block_height
    merged_on_row = [
        copy.copy(cell_range) for cell_range in sheet.merged_cells.ranges
        if cell_range.min_row >= row_number and cell_range.max_row <= last_row
    ]
    if shift > 0:
        # openpyxl moves cell values when inserting rows, but not the related
        # merged ranges, row heights, or print area. Move those structures too.
        shifted_merges = []
        for cell_range in list(sheet.merged_cells.ranges):
            if cell_range.max_row < insert_at:
                continue
            sheet.unmerge_cells(str(cell_range))
            min_row = cell_range.min_row + shift if cell_range.min_row >= insert_at else cell_range.min_row
            max_row = cell_range.max_row + shift
            shifted_merges.append((cell_range.min_col, min_row, cell_range.max_col, max_row))

        shifted_dimensions = {
            index: copy.copy(dimension)
            for index, dimension in list(sheet.row_dimensions.items())
            if index >= insert_at
        }
        for index in shifted_dimensions:
            del sheet.row_dimensions[index]

        original_print_area = sheet.print_area
        sheet.insert_rows(insert_at, shift)

        for index, dimension in shifted_dimensions.items():
            new_index = index + shift
            dimension.index = new_index
            sheet.row_dimensions[new_index] = dimension
        for min_col, min_row, max_col, max_row in shifted_merges:
            start = f'{get_column_letter(min_col)}{min_row}'
            end = f'{get_column_letter(max_col)}{max_row}'
            sheet.merge_cells(f'{start}:{end}')

        if original_print_area:
            sheet.print_area = re.sub(
                r'(\$?[A-Z]{1,3}\$?)(\d+)',
                lambda match: match.group(1) + str(
                    int(match.group(2)) + shift
                    if int(match.group(2)) >= insert_at else int(match.group(2))
                ),
                str(original_print_area),
            )

        for index in range(1, count):
            offset = index * block_height
            for source_row in range(row_number, last_row + 1):
                _copy_row(sheet, source_row, source_row + offset)
            for cell_range in merged_on_row:
                start = f'{get_column_letter(cell_range.min_col)}{cell_range.min_row + offset}'
                end = f'{get_column_letter(cell_range.max_col)}{cell_range.max_row + offset}'
                sheet.merge_cells(f'{start}:{end}')
    return [row_number + index * block_height for index in range(count)]


def _fit_image_size(width, height, max_width, max_height, allow_upscale=False):
    """Fit an image inside a box without changing its aspect ratio."""
    width = float(width or 0)
    height = float(height or 0)
    max_width = max(float(max_width or 0), 1.0)
    max_height = max(float(max_height or 0), 1.0)
    if width <= 0 or height <= 0:
        return max_width, max_height
    scale = min(max_width / width, max_height / height)
    if not allow_upscale:
        scale = min(scale, 1.0)
    return max(width * scale, 1.0), max(height * scale, 1.0)


def _column_width_to_pixels(width):
    """Approximate Excel column width in pixels using Excel's own scale."""
    width = float(width or 0)
    if width < 1:
        return int(width * 12 + 0.5)
    return int(width * 7 + 5)


def _image_cell_bounds(sheet, cell):
    """Return the anchor and pixel bounds for a cell or its merged range."""
    min_col = max_col = cell.column
    min_row = max_row = cell.row
    for merged_range in sheet.merged_cells.ranges:
        if cell.coordinate in merged_range:
            min_col = merged_range.min_col
            max_col = merged_range.max_col
            min_row = merged_range.min_row
            max_row = merged_range.max_row
            break

    default_column_width = sheet.sheet_format.defaultColWidth or 8.43
    width = 0
    for column in range(min_col, max_col + 1):
        column_letter = get_column_letter(column)
        configured_width = sheet.column_dimensions[column_letter].width
        width += _column_width_to_pixels(configured_width or default_column_width)

    default_row_height = sheet.sheet_format.defaultRowHeight or 15
    height = 0
    for row in range(min_row, max_row + 1):
        configured_height = sheet.row_dimensions[row].height
        height += points_to_pixels(configured_height or default_row_height)

    return min_col, min_row, max(float(width), 1.0), max(float(height), 1.0)


def _put_image(sheet, cell, image_name, upload_dir):
    cell.value = ''
    if not image_name or not upload_dir:
        return
    image_path = os.path.join(upload_dir, os.path.basename(str(image_name)))
    if not os.path.isfile(image_path):
        return
    try:
        image = ExcelImage(image_path)
        anchor_col, anchor_row, cell_width, cell_height = _image_cell_bounds(
            sheet, cell
        )
        padding = 4.0
        max_width = max(cell_width - padding * 2, 1.0)
        max_height = max(cell_height - padding * 2, 1.0)
        image.width, image.height = _fit_image_size(
            image.width,
            image.height,
            max_width,
            max_height,
            allow_upscale=False,
        )
        offset_x = max((cell_width - image.width) / 2, 0)
        offset_y = max((cell_height - image.height) / 2, 0)
        marker = AnchorMarker(
            col=anchor_col - 1,
            colOff=pixels_to_EMU(offset_x),
            row=anchor_row - 1,
            rowOff=pixels_to_EMU(offset_y),
        )
        # Bind both corners to the product cell. LibreOffice can shift
        # one-cell drawings when preceding template rows are hidden/resized.
        image.anchor = TwoCellAnchor(
            editAs='twoCell',
            _from=marker,
            to=AnchorMarker(
                col=anchor_col - 1,
                colOff=pixels_to_EMU(offset_x + image.width),
                row=anchor_row - 1,
                rowOff=pixels_to_EMU(offset_y + image.height),
            ),
        )
        sheet.add_image(image)
    except Exception:
        return


def _cell_text(cell):
    value = cell.value
    return str(value) if isinstance(value, (str, CellRichText)) else ''


def _apply_inline_number_font(cell, runs, position):
    """An Excel number, date or formula uses the cell font."""
    for run in runs:
        size = len(str(run))
        if position < size:
            if isinstance(run, TextBlock):
                font = copy.copy(cell.font)
                for name in Font.__elements__:
                    value = getattr(run.font, 'rFont' if name == 'name' else name)
                    if value is not None:
                        setattr(font, name, value)
                cell.font = font
            return
        position -= size


def _replace_rich_text(runs, matches, replacement):
    parts = []

    def append(text, run):
        if text:
            parts.append(TextBlock(run.font, text) if isinstance(run, TextBlock) else text)

    remaining = iter(matches)
    match = next(remaining, None)
    offset = cursor = 0
    for run in runs:
        text = str(run)
        end = offset + len(text)
        while match is not None and match.start() < end:
            append(text[max(0, cursor - offset):match.start() - offset], run)
            append(replacement(match), run)
            cursor = match.end()
            match = next(remaining, None)
        append(text[max(0, cursor - offset):], run)
        offset = end
    return CellRichText(parts)


def _replace_cell(sheet, cell, values, upload_dir, pi_layout=False):
    if isinstance(cell, MergedCell):
        return
    original = _cell_text(cell)
    matches = list(_TOKEN_RE.finditer(original))
    if not matches:
        return
    if cell.data_type == 'f':
        raise TemplateError(f'{sheet.title}!{cell.coordinate} 的公式中不能使用占位符。')

    runs = cell.value if isinstance(cell.value, CellRichText) else None
    exact = _EXACT_TOKEN_RE.match(original)
    if exact:
        key = exact.group(1)
        if key == 'item.image':
            _put_image(sheet, cell, values.get(key, ''), upload_dir)
            return
        value = values.get(key, '')
        if runs is not None and isinstance(value, (date, int, float)):
            _apply_inline_number_font(cell, runs, matches[0].start())
        if isinstance(value, datetime):
            cell.value = value
        elif isinstance(value, date):
            cell.value = value
            if cell.number_format == 'General':
                cell.number_format = 'yyyy-mm-dd'
        elif isinstance(value, (int, float)):
            cell.value = value
            if pi_layout and key in ('item.unit_price', 'item.amount'):
                # Keep prices numeric so the editor can recalculate line amounts.
                symbol = values['currency_symbol'].replace('"', '""')
                decimals = '000' if key == 'item.unit_price' else '00'
                cell.number_format = f'"{symbol}"#,##0.{decimals}'
            elif key == 'item.unit_price':
                cell.number_format = '#,##0.000'
        elif runs is None:
            _set_safe_excel_text(cell, value)
        if runs is None or isinstance(value, (date, int, float)):
            return

    def replacement(match):
        key = match.group(1)
        if key == 'item.image':
            return ''
        value = values.get(key, '')
        if key == 'item.unit_price' and isinstance(value, (int, float)):
            return format(value, '.3f')
        if isinstance(value, date):
            return value.strftime('%Y-%m-%d')
        return '' if value is None else str(value)

    if runs is None:
        _set_safe_excel_text(cell, _TOKEN_RE.sub(replacement, original))
    else:
        cell.value = _replace_rich_text(runs, matches, replacement)


def _fit_contract_text(sheet, cells=None):
    """Grow wrapped contract rows to accommodate PI text and merged paragraphs."""
    merges = list(sheet.merged_cells.ranges)
    for row in sheet:
        for cell in row:
            if cells is not None and cell.coordinate not in cells:
                continue
            text = _cell_text(cell)
            if not text:
                continue
            merged = next((area for area in merges if cell.coordinate in area), None)
            first_col, last_col = (merged.min_col, merged.max_col) if merged else (cell.column, cell.column)
            first_row, last_row = (merged.min_row, merged.max_row) if merged else (cell.row, cell.row)
            width = sum(_column_width_to_pixels(sheet.column_dimensions[get_column_letter(col)].width or 8.43)
                        for col in range(first_col, last_col + 1)) - 12
            size = float(cell.font.sz or 11)
            capacity = max(1, width / (size * 0.78))
            lines = sum(max(1, math.ceil(sum(2 if unicodedata.east_asian_width(ch) in 'WF' else 1
                                           for ch in part) / capacity))
                        for part in text.split('\n'))
            needed = lines * size * 1.35 + 8
            current = sum(sheet.row_dimensions[index].height or sheet.sheet_format.defaultRowHeight or 15
                          for index in range(first_row, last_row + 1))
            if needed > current:
                height = sheet.row_dimensions[last_row].height or sheet.sheet_format.defaultRowHeight or 15
                sheet.row_dimensions[last_row].height = min(409, height + needed - current)
            alignment = copy.copy(cell.alignment)
            alignment.wrap_text = True
            cell.alignment = alignment


def _exact_token_cells(cells, tokens):
    result = {}
    for cell in cells:
        match = _EXACT_TOKEN_RE.match(_cell_text(cell))
        if match and match[1] in tokens:
            result.setdefault(match[1], []).append(cell)
    return result


def _live_amount_formulas(sheet, item_rows, adjustment):
    """Use formulas where the template exposes plain numeric input cells."""
    row_cells = _exact_token_cells(sheet[item_rows[0]], {'item.quantity', 'item.unit_price', 'item.amount'})
    totals = _exact_token_cells(chain.from_iterable(sheet.iter_rows()), {
        'product_subtotal', 'other_charges', 'grand_total', 'total_quantity',
    })
    formulas = {}
    qty_columns = row_cells.get('item.quantity', [])
    if qty_columns:
        qty = qty_columns[0].column_letter
        for cell in totals.get('total_quantity', []):
            formulas[cell.coordinate] = f'=SUM({qty}{item_rows[0]}:{qty}{item_rows[-1]})'

    price_columns = row_cells.get('item.unit_price', [])
    amount_columns = row_cells.get('item.amount', [])
    if not (qty_columns and price_columns and amount_columns):
        return formulas

    price = price_columns[0].column_letter
    for cell in amount_columns:
        col = cell.column_letter
        for row in item_rows:
            formulas[f'{col}{row}'] = f'=ROUND({qty}{row}*{price}{row},2)'

    amount = amount_columns[0].column_letter
    item_sum = f'SUM({amount}{item_rows[0]}:{amount}{item_rows[-1]})'
    subtotal_cells = totals.get('product_subtotal', [])
    for cell in subtotal_cells:
        formulas[cell.coordinate] = f'=ROUND({item_sum},2)'
    subtotal = subtotal_cells[0].coordinate if subtotal_cells else item_sum
    fees = totals.get('other_charges', [])
    fee_value = fees[0].coordinate if fees else f'({adjustment:.2f})'
    for cell in totals.get('grand_total', []):
        formulas[cell.coordinate] = f'=ROUND({subtotal}+{fee_value},2)'
    return formulas


def pdf_render_key(pi, template, template_path, salesperson_info, upload_dir):
    """Include all printable values, even changes that don't bump PI.version."""
    def digest(path):
        h = hashlib.sha256()
        with open(path, 'rb') as stream:
            for chunk in iter(lambda: stream.read(262144), b''):
                h.update(chunk)
        return h.hexdigest()

    items = [_item_values(item, i) for i, item in enumerate(pi.items, 1)]
    names = {os.path.basename(str(item['item.image'])) for item in items if item['item.image']}
    images = {}
    for name in names:
        path = os.path.join(upload_dir, name)
        images[name] = digest(path) if os.path.isfile(path) else None
    inputs = ['pi-print-v6', pi.id, template.id, template.code, digest(template_path),
              _fixed_values(pi, salesperson_info), adjustment_rows(pi), items, images]
    return ('pi', hashlib.sha256(json.dumps(inputs, sort_keys=True, default=str).encode()).digest())


def render_excel_template(template_path, pi, output_path, salesperson_info=None, upload_dir='',
                          fit_contract_text=False, live_calculations=False, system_layout=False,
                          pi_layout=False):
    """Fill a trusted .xlsx layout without modifying the source workbook."""
    placeholders = validate_template(template_path)
    workbook = load_workbook(template_path, data_only=False, read_only=False, keep_links=False, rich_text=True)
    fixed_values = _fixed_values(pi, salesperson_info or {})
    if pi_layout:
        # Older PI layouts use customer_address as their sole destination field.
        fixed_values['shipping_address'] = pi_export_address(pi)
        if 'shipping_address' not in placeholders:
            fixed_values['customer_address'] = fixed_values['shipping_address']
    details = adjustment_rows(pi)
    if len(details) > 1:
        fixed_values['shipping_note'] = adjustment_description(pi)
        fixed_values['shipping_note_en'] = adjustment_description(pi)
        fixed_values['shipping_note_zh'] = '\n'.join('%s: %s %+.2f' % (row['name'], getattr(pi, 'currency', 'USD'), row['amount']) for row in details)
    items = list(getattr(pi, 'items', []) or [])

    try:
        for sheet in workbook.worksheets:
            # Existing templates use a note row under the adjustment total.
            # Expand that row so each customer charge/discount has its own line.
            if len(details) > 1:
                note_cell = next((cell for row in sheet.iter_rows() for cell in row
                                  if re.fullmatch(r'{{\s*shipping_note(?:_en|_zh)?\s*}}', _cell_text(cell).strip())), None)
                if note_cell:
                    column = note_cell.column
                    expanded = _expand_item_row(sheet, note_cell.row, len(details))
                    for number, detail in zip(expanded, details):
                        cell = sheet.cell(number, column)
                        _replace_cell(sheet, cell, {'shipping_note': '%s: %s %+.2f' % (detail['english'], getattr(pi, 'currency', 'USD'), detail['amount']),
                                                   'shipping_note_en': '%s: %s %+.2f' % (detail['english'], getattr(pi, 'currency', 'USD'), detail['amount']),
                                                   'shipping_note_zh': '%s: %s %+.2f' % (detail['name'], getattr(pi, 'currency', 'USD'), detail['amount'])}, upload_dir)
                        cell.alignment = copy.copy(cell.alignment)
                        cell.alignment = Alignment(horizontal='right', vertical='center', wrap_text=True)
                        sheet.row_dimensions[number].height = max(30, sheet.row_dimensions[number].height or 0)
            item_rows = set()
            for row in sheet.iter_rows():
                for cell in row:
                    if any(key.startswith('item.') for key in _TOKEN_RE.findall(_cell_text(cell))):
                        item_rows.add(cell.row)
            if len(item_rows) > 1:
                raise TemplateError(f'工作表“{sheet.title}”只能有一行产品明细模板行。')

            expanded_rows = []
            if item_rows:
                template_row = next(iter(item_rows))
                expanded_rows = _expand_item_row(sheet, template_row, len(items))
            live_formulas = (_live_amount_formulas(sheet, expanded_rows, fixed_values['other_charges'])
                             if live_calculations and expanded_rows and items else {})

            for item_index, row_number in enumerate(expanded_rows, 1):
                values = dict(fixed_values)
                if items:
                    values.update(_item_values(items[item_index - 1], item_index))
                else:
                    values.update(_item_values(None, item_index))
                for cell in sheet[row_number]:
                    _replace_cell(sheet, cell, values, upload_dir, pi_layout=pi_layout)

            text_cells = set()
            expanded_set = set(expanded_rows)
            for row in sheet.iter_rows():
                if row and row[0].row in expanded_set:
                    continue
                for cell in row:
                    if re.search(r'{{\s*(customer_\w+|bank_\w+|shipping_address|payment_terms|price_terms|delivery_time|notes)\s*}}', _cell_text(cell)):
                        text_cells.add(cell.coordinate)
                    _replace_cell(sheet, cell, fixed_values, upload_dir)

            if fit_contract_text:
                _fit_contract_text(sheet)
            elif text_cells:
                _fit_contract_text(sheet, cells=text_cells)
            for coordinate, formula in live_formulas.items():
                sheet[coordinate] = formula

            # Some workbooks created by WPS store print metadata that is lost
            # when openpyxl saves the populated copy.  Re-apply a stable print
            # area here so the generated Excel and its PDF conversion always
            # stay one page wide while allowing long item lists to flow down.
            sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
            sheet.page_setup.orientation = (
                sheet.page_setup.orientation or sheet.ORIENTATION_PORTRAIT
            )
            sheet.page_setup.fitToWidth = 1
            sheet.page_setup.fitToHeight = 0
            sheet.sheet_properties.pageSetUpPr.fitToPage = True
            if pi_layout and not system_layout:
                sheet.print_options.horizontalCentered = True
                sheet.print_options.verticalCentered = False
                margins = sheet.page_margins
                margins.top, margins.header = pi2_top_margins(margins.top, margins.header)
            sheet.print_area = _pi_print_area(sheet) if pi_layout and not system_layout else (
                f'$A$1:${get_column_letter(max(1, sheet.max_column))}'
                f'${max(1, sheet.max_row)}'
            )

        if workbook.calculation is not None:
            workbook.calculation.fullCalcOnLoad = True
            workbook.calculation.forceFullCalc = True
            workbook.calculation.calcMode = 'auto'
        if system_layout:
            _system_page_setup(workbook)
        workbook.save(output_path)
    finally:
        workbook.close()
    return output_path


def pi2_top_margins(top, header):
    """Replace the legacy 19.1 mm preset only, keeping custom layout settings."""
    if top is not None and math.isclose(top * 25.4, 19.1, abs_tol=0.001):
        return 8 / 25.4, min(header, 4 / 25.4) if header is not None else None
    return top, header


def _pi_print_area(sheet):
    last = max((c.row for c in sheet._cells.values()
                if c.value is not None and str(c.value).strip()), default=1)
    for drawing in chain(sheet._images, sheet._charts):
        end = getattr(drawing.anchor, 'to', None)
        last = max(last, end.row + 1 if end else sheet.max_row)
    for merged in sheet.merged_cells.ranges:
        if merged.min_row <= last < merged.max_row:
            last = merged.max_row
    return f'A1:{get_column_letter(sheet.max_column)}{last}'


def _system_page_setup(workbook):
    for sheet in workbook.worksheets:
        sheet.sheet_view.showGridLines = False
        sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
        sheet.page_setup.orientation = sheet.ORIENTATION_PORTRAIT
        sheet.page_setup.fitToWidth = 1
        sheet.page_setup.fitToHeight = 0
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_margins = PageMargins(
            left=0.28, right=0.28, top=0.30, bottom=0.38,
            header=0.12, footer=0.18,
        )
        sheet.print_options.horizontalCentered = True
        sheet.print_area = _pi_print_area(sheet)
        sheet.oddFooter.center.text = 'Page &P of &N'
        sheet.oddFooter.center.size = 8
        sheet.oddFooter.center.color = '6B7280'


def apply_system_default_page_setup(excel_path):
    """Apply stable A4 print settings to the built-in editable workbook.

    The source template remains an ordinary, unlocked Excel file.  Print
    settings are applied to each generated copy so both the downloaded Excel
    file and the PDF converted from it share the same page geometry.
    """
    workbook = load_workbook(excel_path, data_only=False, read_only=False, keep_links=False, rich_text=True)
    try:
        _system_page_setup(workbook)
        workbook.save(excel_path)
    finally:
        workbook.close()
    return excel_path


def find_soffice():
    for command in ('libreoffice', 'soffice'):
        found = shutil.which(command)
        if found:
            return found
    mac_path = '/Applications/LibreOffice.app/Contents/MacOS/soffice'
    return mac_path if os.path.isfile(mac_path) else ''


def convert_excel_to_pdf(excel_path, output_path):
    soffice = find_soffice()
    if not soffice:
        raise TemplateError('服务器尚未安装 Excel 转 PDF 组件，请联系管理员。')
    output_dir = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(output_dir, exist_ok=True)
    profile_dir = tempfile.mkdtemp(prefix='pi-lo-profile-', dir=output_dir)
    try:
        result = subprocess.run(
            [
                soffice,
                '--headless',
                f'-env:UserInstallation=file://{profile_dir}',
                '--convert-to', 'pdf',
                '--outdir', output_dir,
                os.path.abspath(excel_path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=90,
            check=False,
        )
        generated = os.path.join(
            output_dir, os.path.splitext(os.path.basename(excel_path))[0] + '.pdf'
        )
        if result.returncode != 0 or not os.path.isfile(generated):
            raise TemplateError('模板转换为 PDF 失败，请检查模板打印区域和页面设置。')
        if os.path.abspath(generated) != os.path.abspath(output_path):
            os.replace(generated, output_path)
    except subprocess.TimeoutExpired as exc:
        raise TemplateError('模板转换为 PDF 超时，请简化模板后重试。') from exc
    finally:
        shutil.rmtree(profile_dir, ignore_errors=True)
    return output_path

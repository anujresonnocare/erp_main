# -*- coding: utf-8 -*-

from odoo import models, fields, api, _
from odoo.exceptions import ValidationError
from datetime import date
from dateutil.relativedelta import relativedelta
import io
import base64
import xlsxwriter
import logging

_logger = logging.getLogger(__name__)


class SaleHaAccDiagReportWizard(models.TransientModel):
    _name = 'sale.ha.acc.diag.report.wizard'
    _description = 'Sale HA/Accessories/Diagnostic Report Wizard'

    date_from = fields.Date(string='Date From', required=True)
    date_to = fields.Date(string='Date To', required=True)
    report_type = fields.Selection([
        ('ytd', 'Year to Date'),
        ('mtd', 'Month to Date'),
        ('wtd', 'Week to Date'),
        ('yday', 'Yesterday'),
        ('custom', 'Custom Range'),
    ], string='Report Type', default='ytd', required=True)
    area_manager_id = fields.Many2one('res.users', string='Area Manager')
    region = fields.Char(string='Region')
    clinic_ids = fields.Many2many('resonnocare.clinic', string='Clinics')
    report_format = fields.Selection([
        ('excel', 'Excel'),
        ('pdf', 'PDF'),
        ('both', 'Both'),
    ], string='Report Format', default='excel', required=True)
    file_name = fields.Char(
        string='File Name',
        default='Sale_HA_Accessories_Diagnostic_Report',
    )

    # ------------------------------------------------------------------ #
    #  ONCHANGE                                                          #
    # ------------------------------------------------------------------ #
    @api.onchange('report_type')
    def _onchange_report_type(self):
        today = fields.Date.today()
        if self.report_type == 'ytd':
            self.date_from = date(today.year, 1, 1)
            self.date_to = today
        elif self.report_type == 'mtd':
            self.date_from = date(today.year, today.month, 1)
            self.date_to = today
        elif self.report_type == 'wtd':
            monday = today - relativedelta(days=today.weekday())
            self.date_from = monday
            self.date_to = today
        elif self.report_type == 'yday':
            yesterday = today - relativedelta(days=1)
            self.date_from = yesterday
            self.date_to = yesterday
        else:
            self.date_from = False
            self.date_to = False

    # ------------------------------------------------------------------ #
    #  ENTRY POINT (EXISTING)                                            #
    # ------------------------------------------------------------------ #
    def generate_report(self):
        self.ensure_one()
        if not self.date_from or not self.date_to:
            raise ValidationError(_('Please select valid date range.'))
        if self.date_from > self.date_to:
            raise ValidationError(_('Date From cannot be greater than Date To.'))

        if self.report_format in ['excel', 'both']:
            return self._generate_excel_report()
        elif self.report_format == 'pdf':
            return self._generate_pdf_report()
        return False

    # ------------------------------------------------------------------ #
    #  DATE RANGE HELPER FOR ALL REPORT TYPES                            #
    # ------------------------------------------------------------------ #
    def _compute_date_range_for_type(self, rtype):
        today = fields.Date.today()
        if rtype == 'ytd':
            return date(today.year, 1, 1), today
        elif rtype == 'mtd':
            return date(today.year, today.month, 1), today
        elif rtype == 'wtd':
            monday = today - relativedelta(days=today.weekday())
            return monday, today
        elif rtype == 'yday':
            yesterday = today - relativedelta(days=1)
            return yesterday, yesterday
        return self.date_from, self.date_to

    # ------------------------------------------------------------------ #
    #  FILTERS + HELPERS                                                 #
    # ------------------------------------------------------------------ #
    def _get_appointment_type(self, keyword, required=True):
        ApptType = self.env['resonnocare.appointment.type']
        rec = ApptType.search([('name', '=ilike', keyword)], limit=1)
        if rec:
            return rec
        rec = ApptType.search([('name', 'ilike', keyword)], limit=1)
        if rec:
            return rec
        if required:
            raise ValidationError(_(
                'Appointment type "%s" not found. '
                'Please configure it in Masters before running this report.'
            ) % keyword)
        return ApptType.browse()

    def _common_domain(self):
        domain = []
        if self.area_manager_id:
            domain.append(('clinic_id.area_manager_id', '=', self.area_manager_id.id))
        if self.region:
            domain.append(('clinic_id.region', '=', self.region))
        if self.clinic_ids:
            domain.append(('clinic_id', 'in', self.clinic_ids.ids))
        return domain

    def _get_item_type(self, product):
        if not product:
            return ''
        return (getattr(product, 'item_type', False)
                or getattr(product.product_tmpl_id, 'item_type', False)
                or '')

    def _product_category(self, line):
        if not line.product_id:
            return 'Other'
        item_type = self._get_item_type(line.product_id)
        if item_type == 'ha':
            return 'HA'
        if item_type == 'diagnostic':
            return 'Diagnostic'
        if line.product_id.type == 'service':
            return 'Diagnostic'
        return 'Accessory'

    def _is_service_or_diagnostic(self, line):
        if not line.product_id:
            return True
        if line.product_id.type == 'service':
            return True
        return self._get_item_type(line.product_id) == 'diagnostic'

    def _calculate_discount(self, line):
        list_price = line.product_id.lst_price or line.price_unit
        unit_price = line.price_unit
        quantity = line.product_uom_qty
        gross_mrp = quantity * list_price

        if hasattr(line, 'discount_type'):
            if line.discount_type == 'percent':
                discount_percent = line.discount or 0.0
                return discount_percent, (gross_mrp * discount_percent) / 100
            if line.discount_type == 'fixed':
                discount_fixed = getattr(line, 'discount_fixed', 0.0) or 0.0
                discount_percent = (discount_fixed / gross_mrp * 100) if gross_mrp else 0.0
                return discount_percent, discount_fixed
        if list_price > 0 and unit_price < list_price:
            discount_percent = ((list_price - unit_price) / list_price) * 100
            discount_amount = gross_mrp - (quantity * unit_price)
            return discount_percent, discount_amount
        return 0.0, 0.0

    def _calculate_gst(self, line):
        gst_amount = 0.0
        if hasattr(line, 'price_tax') and line.price_tax:
            gst_amount = line.price_tax or 0.0
        elif hasattr(line, 'tax_ids') and line.tax_ids:
            try:
                gst_amount = (line.price_unit * line.product_uom_qty) - (line.price_subtotal or 0)
            except Exception:
                gst_amount = 0.0
        return gst_amount

    def _get_invoice_details(self, sale_order):
        invoice_names, invoice_dates = [], []
        if not sale_order:
            return '', ''
        invoices = sale_order.invoice_ids.filtered(
            lambda inv: inv.move_type == 'out_invoice' and inv.state != 'cancel'
        )
        if not invoices:
            invoices = self.env['account.move'].search([
                ('move_type', '=', 'out_invoice'),
                ('state', '!=', 'cancel'),
                ('invoice_line_ids.sale_line_ids.order_id', '=', sale_order.id),
            ])
        invoices = invoices.sorted(
            key=lambda inv: inv.invoice_date or inv.date or inv.create_date
        )
        for invoice in invoices:
            if invoice.name:
                invoice_names.append(invoice.name)
            dt = invoice.invoice_date or invoice.date
            if dt:
                invoice_dates.append(dt.strftime('%d-%b-%Y'))
        return ', '.join(invoice_names), ', '.join(invoice_dates)

    def _get_final_invoice(self, sale_order):
        if not sale_order:
            return ''
        rec = self.env['resonnocare.final.invoice'].sudo().search(
            [('sale_order_id', '=', sale_order.id)], limit=1)
        return (rec.name or '') if rec else ''

    def _get_serial_numbers_for_sale_order(self, sale_order):
        serials_by_product = {}
        if not sale_order:
            return serials_by_product
        pickings = sale_order.picking_ids.filtered(
            lambda p: p.state == 'done' and p.picking_type_code == 'outgoing'
        )
        for picking in pickings:
            for move_line in picking.move_line_ids:
                pid = move_line.product_id.id
                if move_line.product_id.type == 'service':
                    continue
                serials_by_product.setdefault(pid, [])
                serial = ''
                if move_line.lot_id:
                    serial = move_line.lot_id.name
                elif getattr(move_line, 'lot_name', False):
                    serial = move_line.lot_name
                if serial:
                    serials_by_product[pid].append(serial)
        return serials_by_product

    # ------------------------------------------------------------------ #
    #  ROW BUILDER                                                       #
    # ------------------------------------------------------------------ #
    def _build_rows_for_order(self, sale_order, entry_type, base_data, allowed_categories=None):
        if not sale_order:
            return []

        invoice_names, invoice_dates = self._get_invoice_details(sale_order)
        final_invoice = self._get_final_invoice(sale_order)
        serials_by_product = self._get_serial_numbers_for_sale_order(sale_order)
        used_serials = {}

        rows = []
        for line in sale_order.order_line:
            if not line.product_id or getattr(line, 'display_type', False):
                continue

            category = self._product_category(line)
            if category not in ('HA', 'Accessory', 'Diagnostic'):
                continue
            if allowed_categories is not None and category not in allowed_categories:
                continue

            pid = line.product_id.id
            used_serials.setdefault(pid, [])
            available = [s for s in serials_by_product.get(pid, [])
                         if s not in used_serials[pid]]
            qty_needed = int(line.product_uom_qty or 0)
            assigned = available[:qty_needed]
            used_serials[pid].extend(assigned)

            serial_text = ''
            if not self._is_service_or_diagnostic(line):
                serial_text = ', '.join(assigned)

            if line.product_id and line.product_id.product_tmpl_id and line.product_id.product_tmpl_id.is_binaural:
                list_price = line.product_id.product_tmpl_id.list_price
                gross_mrp = list_price
            else:
                list_price = line.product_id.product_tmpl_id.list_price   
                gross_mrp = line.product_uom_qty * list_price
            disc_pct, disc_amt = self._calculate_discount(line)
            gst_amount = self._calculate_gst(line)
            item_type = (self._get_item_type(line.product_id) or '').lower()

            row = dict(base_data)
            row.update({
                'entry_type': entry_type,
                'product_category': category,
                'item_type': item_type,
                'description': line.product_id.name,
                'quantity': line.product_uom_qty,
                'unit_price': line.price_unit,
                'gross_mrp': gross_mrp,
                'discount_pct': disc_pct,
                'discount_amt': disc_amt,
                'sale': line.price_subtotal,
                'gst': gst_amount,
                'invoice_name': invoice_names,
                'invoice_date': invoice_dates,
                'final_invoice': final_invoice,
                'serial_numbers': serial_text,
                'sale_order_id': sale_order.id,
            })
            rows.append(row)
        return rows

    # ------------------------------------------------------------------ #
    #  DATA COLLECTORS                                                   #
    # ------------------------------------------------------------------ #
    def _get_fitting_data(self):
        fitting_type = self._get_appointment_type('Fitting')
        domain = [
            ('appointment_type_id', '=', fitting_type.id),
            ('appointment_date', '>=', self.date_from),
            ('appointment_date', '<=', self.date_to),
        ] + self._common_domain()

        appointments = self.env['resonnocare.appointment'].search(domain)
        rows = []
        for appt in appointments:
            sale_order = appt.sale_order_id or appt.parent_appointment_id.sale_order_id
            if sale_order:
                try:
                    sale_order.action_print_final_invoice()
                except Exception as exc:
                    _logger.warning('action_print_final_invoice failed on SO %s: %s', sale_order.id, exc)
            if not sale_order:
                continue
            base = {
                'date': appt.appointment_date,
                'clinic': appt.clinic_id,
                'patient_code': appt.patient_id.patient_id or '',
                'patient_name': appt.patient_id.name or '',
                'audiologist': appt.audiologist_id.name or '',
                'status': f"Fitting ({appt.status.title()})",
            }
            rows.extend(self._build_rows_for_order(
                sale_order, 'Fitting', base, allowed_categories={'HA', 'Accessory'}
            ))
        return rows

    def _get_device_sale_data(self):
        device_type = self._get_appointment_type('Device Sale')
        domain = [
            ('appointment_type_id', '=', device_type.id),
            ('appointment_date', '>=', self.date_from),
            ('appointment_date', '<=', self.date_to),
        ] + self._common_domain()

        appointments = self.env['resonnocare.appointment'].search(domain)
        rows = []
        for appt in appointments:
            sale_order = appt.sale_order_id or appt.parent_appointment_id.sale_order_id
            if not sale_order:
                continue

            if appt.fitting_appointment_ids:
                completed_fittings = appt.fitting_appointment_ids.filtered(
                    lambda f: f.status == 'completed'
                )
                if completed_fittings:
                    continue

            status_text = f"Device Sale ({appt.status.title()})"
            if appt.scm_order_id:
                status_text = 'Fitting Pending'

            base = {
                'date': appt.appointment_date,
                'clinic': appt.clinic_id,
                'patient_code': appt.patient_id.patient_id or '',
                'patient_name': appt.patient_id.name or '',
                'audiologist': appt.audiologist_id.name or '',
                'status': status_text,
            }
            rows.extend(self._build_rows_for_order(
                sale_order, 'Device Sale', base, allowed_categories={'HA', 'Accessory'}
            ))
        return rows

    def _get_diagnostic_data(self):
        diagnostic_type = self._get_appointment_type('Diagnostics')
        domain = [
            ('appointment_type_id', '=', diagnostic_type.id),
            ('appointment_date', '>=', self.date_from),
            ('appointment_date', '<=', self.date_to),
        ] + self._common_domain()

        appointments = self.env['resonnocare.appointment'].search(domain)
        rows = []
        for appt in appointments:
            sale_order = appt.sale_order_id or appt.parent_appointment_id.sale_order_id
            if not sale_order:
                continue
            base = {
                'date': appt.appointment_date,
                'clinic': appt.clinic_id,
                'patient_code': appt.patient_id.patient_id or '',
                'patient_name': appt.patient_id.name or '',
                'audiologist': appt.audiologist_id.name or '',
                'status': f"Diagnostics ({appt.status.title()})",
            }
            rows.extend(self._build_rows_for_order(
                sale_order, 'Diagnostics', base, allowed_categories={'Diagnostic'}
            ))
        return rows

    def _get_order_cancellation_data(self):
        cancel_type = self._get_appointment_type('Order Cancel')
        domain = [
            ('appointment_type_id', '=', cancel_type.id),
            ('status', 'not in', ['no_show', 'cancelled']),
            ('appointment_date', '>=', self.date_from),
            ('appointment_date', '<=', self.date_to),
        ] + self._common_domain()

        appointments = self.env['resonnocare.appointment'].search(domain)
        rows = []
        for appt in appointments:
            target_order = (getattr(appt, 'return_order_id', False)
                            or appt.sale_order_id
                            or appt.parent_appointment_id.sale_order_id)
            if not target_order:
                continue
            base = {
                'date': appt.appointment_date,
                'clinic': appt.clinic_id,
                'patient_code': appt.patient_id.patient_id or '',
                'patient_name': appt.patient_id.name or '',
                'audiologist': appt.audiologist_id.name or '',
                'status': f"Cancel ({appt.status.title()})",
            }
            rows.extend(self._build_rows_for_order(
                target_order, 'Order Cancellation', base,
                allowed_categories={'HA', 'Accessory', 'Diagnostic'}
            ))
        return rows

    # ------------------------------------------------------------------ #
    #  GROUPING                                                          #
    # ------------------------------------------------------------------ #
    def _group_entries(self, rows):
        grouped = {}
        for r in rows:
            clinic = r['clinic']
            region = (clinic.region if clinic and clinic.region else 'Unassigned Region')
            asm = (clinic.area_manager_id.name
                   if clinic and clinic.area_manager_id else 'Unassigned ASM')
            key_clinic = clinic.id if clinic else 0

            grouped.setdefault(region, {})
            grouped[region].setdefault(asm, {})
            grouped[region][asm].setdefault(key_clinic, {'clinic': clinic, 'rows': []})
            grouped[region][asm][key_clinic]['rows'].append(r)

        ordered = {}
        for region in sorted(grouped.keys()):
            ordered[region] = {}
            for asm in sorted(grouped[region].keys()):
                clinics = grouped[region][asm]
                ordered[region][asm] = dict(sorted(
                    clinics.items(),
                    key=lambda kv: (kv[1]['clinic'].name if kv[1]['clinic'] else ''),
                ))
        return ordered

    # ------------------------------------------------------------------ #
    #  FORMAT BUILDER                                                    #
    # ------------------------------------------------------------------ #
    def _build_excel_formats(self, workbook):
        return {
            'header': workbook.add_format({
                'bold': True, 'text_wrap': True, 'valign': 'vcenter',
                'align': 'center', 'fg_color': '#D9E1F2', 'border': 1, 'font_size': 10,
            }),
            'text': workbook.add_format({'border': 1, 'font_size': 10, 'text_wrap': True}),
            'date': workbook.add_format({'border': 1, 'font_size': 10, 'num_format': 'dd-mmm-yyyy'}),
            'number': workbook.add_format({'num_format': '#,##0', 'border': 1, 'font_size': 10}),
            'currency': workbook.add_format({'num_format': '#,##0.00', 'border': 1, 'font_size': 10}),
            'percent': workbook.add_format({'num_format': '0.00%', 'border': 1, 'font_size': 10}),
            'cancel': workbook.add_format({'border': 1, 'font_size': 10, 'fg_color': '#FFC0C0'}),
            'region': workbook.add_format({
                'bold': True, 'font_size': 12, 'bg_color': '#4472C4',
                'font_color': 'white', 'border': 1, 'align': 'left',
            }),
            'asm': workbook.add_format({
                'bold': True, 'font_size': 11, 'bg_color': '#8EA9DB',
                'border': 1, 'align': 'left',
            }),
            'clinic': workbook.add_format({
                'bold': True, 'font_size': 10, 'bg_color': '#D9E1F2',
                'border': 1, 'align': 'left',
            }),
            'clinic_total': workbook.add_format({
                'bold': True, 'bg_color': '#FFF2CC', 'border': 1,
                'num_format': '#,##0.00', 'font_size': 10,
            }),
            'summary': workbook.add_format({
                'bold': True, 'bg_color': '#E2EFDA', 'border': 1,
                'num_format': '#,##0.00', 'font_size': 10,
            }),
            'asm_total': workbook.add_format({
                'bold': True, 'bg_color': '#FFD966', 'border': 1,
                'num_format': '#,##0.00', 'font_size': 10,
            }),
            'region_total': workbook.add_format({
                'bold': True, 'bg_color': '#ED7D31', 'font_color': 'white',
                'border': 1, 'num_format': '#,##0.00', 'font_size': 11,
            }),
            'grand_total': workbook.add_format({
                'bold': True, 'bg_color': '#000000', 'font_color': 'white',
                'border': 1, 'num_format': '#,##0.00', 'font_size': 12,
            }),
            'report_summary_title': workbook.add_format({
                'bold': True, 'font_size': 12, 'bg_color': '#4472C4',
                'font_color': 'white', 'border': 1, 'align': 'left',
            }),
            'report_summary_header': workbook.add_format({
                'bold': True, 'bg_color': '#D9E1F2', 'border': 1,
                'font_size': 10, 'align': 'center', 'text_wrap': True,
            }),
            'report_summary_asm': workbook.add_format({
                'bold': True, 'bg_color': '#FFD966', 'border': 1,
                'num_format': '#,##0.00', 'font_size': 10,
            }),
            'report_summary_region': workbook.add_format({
                'bold': True, 'bg_color': '#ED7D31', 'font_color': 'white',
                'border': 1, 'num_format': '#,##0.00', 'font_size': 10,
            }),
            'report_summary_india': workbook.add_format({
                'bold': True, 'bg_color': '#000000', 'font_color': 'white',
                'border': 1, 'num_format': '#,##0.00', 'font_size': 11,
            }),
            'report_summary_text_asm': workbook.add_format({
                'bold': True, 'bg_color': '#FFD966', 'border': 1, 'font_size': 10,
            }),
            'report_summary_text_region': workbook.add_format({
                'bold': True, 'bg_color': '#ED7D31', 'font_color': 'white',
                'border': 1, 'font_size': 10,
            }),
            'report_summary_text_india': workbook.add_format({
                'bold': True, 'bg_color': '#000000', 'font_color': 'white',
                'border': 1, 'font_size': 11,
            }),
            'title': workbook.add_format({
                'bold': True, 'font_size': 14, 'align': 'center', 'valign': 'vcenter',
            }),
        }

    # ------------------------------------------------------------------ #
    #  WRITE ONE SHEET TO WORKBOOK (REUSED)                              #
    # ------------------------------------------------------------------ #
    def _write_sheet_to_workbook(self, workbook, sheet_name, all_rows, grouped, formats):
        worksheet = workbook.add_worksheet(sheet_name)

        header_format = formats['header']
        text_format = formats['text']
        date_format = formats['date']
        number_format = formats['number']
        currency_format = formats['currency']
        percent_format = formats['percent']
        cancel_format = formats['cancel']
        region_format = formats['region']
        asm_format = formats['asm']
        clinic_format = formats['clinic']
        clinic_total_format = formats['clinic_total']
        summary_format = formats['summary']
        asm_total_format = formats['asm_total']
        region_total_format = formats['region_total']
        grand_total_format = formats['grand_total']
        report_summary_title_format = formats['report_summary_title']
        report_summary_header_format = formats['report_summary_header']
        report_summary_asm_format = formats['report_summary_asm']
        report_summary_region_format = formats['report_summary_region']
        report_summary_india_format = formats['report_summary_india']
        report_summary_text_asm = formats['report_summary_text_asm']
        report_summary_text_region = formats['report_summary_text_region']
        report_summary_text_india = formats['report_summary_text_india']
        title_format = formats['title']

        headers = [
            'Store Name', 'StoreCode', 'City', 'State', 'Area Manager', 'Region',
            'Clinic Type', 'Opening Date',
            'Entry Type', 'Product Category',
            'Date', 'Audiologist', 'Patient Code', 'Patient Name',
            'Description Of Item', 'Qty', 'MRP (Unit)', 'Gross MRP (Rs.)',
            'Discount (%)', 'Discount Amt (Rs.)', 'Gross Sale (Rs.)',
            'Invoice Name', 'Invoice Date', 'Final Invoice',
            'Serial Numbers', 'Status',
        ]
        widths = [
            25, 15, 15, 15, 20, 15, 15, 15,
            18, 16,
            14, 20, 14, 25, 35, 8, 14, 16, 12, 16, 18,
            28, 20, 20, 25, 16,
        ]

        title = (f'Sale HA / Accessories / Diagnostic Report  '
                 f'{self.date_from:%d %b %Y} - {self.date_to:%d %b %Y}')
        if self.area_manager_id:
            title += f' - AM: {self.area_manager_id.name}'
        if self.region:
            title += f' - Region: {self.region}'
        worksheet.merge_range(0, 0, 0, len(headers) - 1, title, title_format)

        for c, (h, w) in enumerate(zip(headers, widths)):
            worksheet.write(1, c, h, header_format)
            worksheet.set_column(c, c, w)

        summary_widths = [22, 26, 10, 16, 14, 16, 18, 20, 12, 18]
        for c, w in enumerate(summary_widths):
            cur = widths[c] if c < len(widths) else 0
            worksheet.set_column(c, c, max(cur, w))

        row = 2

        def write_entry(entry):
            nonlocal row
            entry_type = entry['entry_type']
            row_fmt = cancel_format if entry_type == 'Order Cancellation' else text_format
            clinic = entry['clinic']

            store_name = clinic.name if clinic else ''
            store_code = getattr(clinic, 'code', getattr(clinic, 'store_code', '')) if clinic else ''
            city = getattr(clinic, 'city', '') if clinic else ''
            state = clinic.state_id.name if clinic and getattr(clinic, 'state_id', False) and clinic.state_id else ''
            area_manager = clinic.area_manager_id.name if clinic and clinic.area_manager_id else ''
            region = clinic.region if clinic else ''
            clinic_type = getattr(clinic, 'clinic_type', '') if clinic else ''
            opening_date = getattr(clinic, 'opening_date', getattr(clinic, 'date_open', '')) if clinic else ''

            values = [
                store_name, store_code, city, state, area_manager, region, clinic_type, opening_date,
                entry_type,
                entry.get('product_category', ''),
                entry['date'],
                entry['audiologist'],
                entry['patient_code'],
                entry['patient_name'],
                entry['description'],
                entry['quantity'],
                entry['unit_price'],
                entry['gross_mrp'],
                (entry['discount_pct'] / 100) if entry['discount_pct'] else 0,
                entry['discount_amt'],
                entry['sale'],
                entry['invoice_name'],
                entry['invoice_date'],
                entry['final_invoice'],
                entry['serial_numbers'],
                entry['status'],
            ]

            for c, v in enumerate(values):
                if c in (7, 10):
                    worksheet.write(row, c, v or '', date_format)
                elif c == 15:
                    worksheet.write(row, c, v or 0, number_format)
                elif c in (16, 17, 19, 20):
                    worksheet.write(row, c, v or 0, currency_format)
                elif c == 18:
                    worksheet.write(row, c, v or 0, percent_format)
                else:
                    worksheet.write(row, c, v if v is not None else '', row_fmt)
            row += 1

        def write_total(label, entries, fmt):
            nonlocal row
            qty = sum(e['quantity'] or 0 for e in entries)
            gross = sum(e['gross_mrp'] or 0 for e in entries)
            disc = sum(e['discount_amt'] or 0 for e in entries)
            sale = sum(e['sale'] or 0 for e in entries)
            worksheet.merge_range(row, 0, row, 13, label, fmt)
            worksheet.write(row, 14, 'TOTAL', fmt)
            worksheet.write(row, 15, qty, fmt)
            worksheet.write(row, 16, '', fmt)
            worksheet.write(row, 17, gross, fmt)
            worksheet.write(row, 18, '', fmt)
            worksheet.write(row, 19, disc, fmt)
            worksheet.write(row, 20, sale, fmt)
            for c in range(21, len(headers)):
                worksheet.write_blank(row, c, None, fmt)
            row += 1

        def write_summary(entries):
            nonlocal row
            pending_entries = [e for e in entries if e['entry_type'] == 'Device Sale'
                               and e.get('status') == 'Fitting Pending']
            fitting_entries = [e for e in entries if e['entry_type'] == 'Fitting']
            cancel_entries = [e for e in entries if e['entry_type'] == 'Order Cancellation']

            summary_items = [
                ('PENDING FITTING', pending_entries),
                ('FITTING', fitting_entries),
                ('ORDER CANCEL', cancel_entries),
            ]
            for label, ents in summary_items:
                qty = sum(e['quantity'] or 0 for e in ents)
                gross = sum(e['gross_mrp'] or 0 for e in ents)
                disc = sum(e['discount_amt'] or 0 for e in ents)
                sale = sum(e['sale'] or 0 for e in ents)
                worksheet.merge_range(row, 0, row, 13, label, summary_format)
                worksheet.write(row, 14, 'TOTAL', summary_format)
                worksheet.write(row, 15, qty, summary_format)
                worksheet.write(row, 16, '', summary_format)
                worksheet.write(row, 17, gross, summary_format)
                worksheet.write(row, 18, '', summary_format)
                worksheet.write(row, 19, disc, summary_format)
                worksheet.write(row, 20, sale, summary_format)
                for c in range(21, len(headers)):
                    worksheet.write_blank(row, c, None, summary_format)
                row += 1

        def write_end_summary_table(entries):
            nonlocal row
            SUM_HEADERS = [
                'Region', 'ABM', 'Quantity', 'Order MRP (Rs.)',
                'Discount (Rs.)', 'Value (Rs.)', 'Gross Sale Value (Rs.)',
                'Net HA Revenue (Rs.)', 'GST (Rs.)', 'Total Amount (Rs.)',
            ]

            def _calc(ents):
                qty = sum(e['quantity'] or 0 for e in ents)
                mrp = sum(e['gross_mrp'] or 0 for e in ents)
                disc = sum(e['discount_amt'] or 0 for e in ents)
                value = sum(e['sale'] or 0 for e in ents)
                gst = sum(e.get('gst') or 0 for e in ents)
                gross_sale_value = value + gst
                net_ha = sum(e['sale'] or 0 for e in ents
                             if (e.get('item_type') or '').lower() == 'ha')
                total_amount = gross_sale_value
                return [qty, mrp, disc, value, gross_sale_value,
                        net_ha, gst, total_amount]

            def _write_row(label_region, label_asm, vals,
                           region_fmt, asm_fmt, num_fmt):
                nonlocal row
                worksheet.write(row, 0, label_region or '', region_fmt)
                worksheet.write(row, 1, label_asm or '', asm_fmt)
                for i, v in enumerate(vals):
                    worksheet.write(row, 2 + i, v, num_fmt)
                row += 1

            worksheet.merge_range(row, 0, row, 9, 'SUMMARY',
                                  report_summary_title_format)
            row += 1
            for c, h in enumerate(SUM_HEADERS):
                worksheet.write(row, c, h, report_summary_header_format)
            row += 1

            region_abm = {}
            for r in entries:
                clinic = r.get('clinic')
                region = (clinic.region if clinic and clinic.region
                          else 'Unassigned Region')
                abm = (clinic.area_manager_id.name
                       if clinic and clinic.area_manager_id else 'Unassigned ABM')
                region_abm.setdefault(region, {}).setdefault(abm, []).append(r)

            for region in sorted(region_abm.keys()):
                region_entries = []
                for abm_entries in region_abm[region].values():
                    region_entries.extend(abm_entries)

                region_vals = _calc(region_entries)
                _write_row(
                    f'REGION: {region}', '',
                    region_vals,
                    report_summary_text_region,
                    report_summary_text_region,
                    report_summary_region_format,
                )

                for abm in sorted(region_abm[region].keys()):
                    abm_entries = region_abm[region][abm]
                    vals = _calc(abm_entries)
                    _write_row(
                        '', f'    ABM: {abm}',
                        vals,
                        report_summary_text_asm,
                        report_summary_text_asm,
                        report_summary_asm_format,
                    )

            india_vals = _calc(entries)
            _write_row(
                'INDIA TOTAL', '',
                india_vals,
                report_summary_text_india,
                report_summary_text_india,
                report_summary_india_format,
            )

            row += 1

        type_order = {
            'Fitting': 0,
            'Device Sale': 1,
            'Diagnostics': 2,
            'Order Cancellation': 3,
        }

        for region_name, asms in grouped.items():
            region_rows_all = []
            worksheet.merge_range(row, 0, row, len(headers) - 1,
                                  f'REGION : {region_name}', region_format)
            row += 1

            for asm, clinics in asms.items():
                asm_rows_all = []

                for clinic_key, cdata in clinics.items():
                    clinic = cdata['clinic']
                    entries = cdata['rows']
                    clinic_name = clinic.name if clinic else 'No Clinic'

                    entries.sort(key=lambda e: (type_order.get(e['entry_type'], 9),
                                                e['date'] or self.date_from))
                    for e in entries:
                        write_entry(e)

                    write_summary(entries)
                    write_total(f'CLINIC TOTAL - {clinic_name}', entries, clinic_total_format)
                    asm_rows_all.extend(entries)
                    region_rows_all.extend(entries)

                write_total(f'ASM TOTAL - {asm}', asm_rows_all, asm_total_format)

            write_total(f'REGION TOTAL - {region_name}', region_rows_all, region_total_format)

        write_total('GRAND TOTAL', all_rows, grand_total_format)
        write_end_summary_table(all_rows)

    # ------------------------------------------------------------------ #
    #  EXISTING SINGLE REPORT GENERATION                                 #
    # ------------------------------------------------------------------ #
    def _generate_excel_report(self):
        fitting_rows = self._get_fitting_data()
        device_rows = self._get_device_sale_data()
        diagnostic_rows = self._get_diagnostic_data()
        cancel_rows = self._get_order_cancellation_data()

        all_rows = fitting_rows + device_rows + diagnostic_rows + cancel_rows
        if not all_rows:
            raise ValidationError(_('No data found for the selected criteria.'))

        grouped = self._group_entries(all_rows)

        output = io.BytesIO()
        workbook = xlsxwriter.Workbook(output)
        formats = self._build_excel_formats(workbook)

        self._write_sheet_to_workbook(
            workbook, self.report_type.upper(), all_rows, grouped, formats
        )
        workbook.close()

        file_data = output.getvalue()
        file_name = (f"{self.file_name}_{self.report_type}_"
                     f"{self.date_from:%Y%m%d}_{self.date_to:%Y%m%d}.xlsx")
        attachment = self.env['ir.attachment'].create({
            'name': file_name,
            'type': 'binary',
            'datas': base64.b64encode(file_data),
            'mimetype': ('application/vnd.openxmlformats-officedocument'
                         '.spreadsheetml.sheet'),
            'res_model': self._name,
            'res_id': self.id,
        })
        return {
            'type': 'ir.actions.act_url',
            'url': f'/web/content/{attachment.id}?download=true',
            'target': 'new',
        }

    # ------------------------------------------------------------------ #
    #  NEW: ALL REPORT TYPES IN ONE WORKBOOK + EMAIL (NO CUSTOM)         #
    # ------------------------------------------------------------------ #
    def action_generate_all_reports_and_email(self):
        if not self:
            today = fields.Date.today()
            self = self.create({
                'date_from': date(today.year, 4, 1),
                'date_to': today,
                'report_type': 'ytd',
                'file_name': 'Sale_HA_Accessories_Diagnostic_Report',
            })
        self.ensure_one()

        all_types = [
            ('mtd', 'MTD'),
            ('wtd', 'WTD'),
            ('yday', 'YDAY'),
        ]

        output = io.BytesIO()
        workbook = xlsxwriter.Workbook(output)
        formats = self._build_excel_formats(workbook)

        original_from, original_to = self.date_from, self.date_to
        sheets_written = 0

        for rtype, sheet_name in all_types:
            d_from, d_to = self._compute_date_range_for_type(rtype)
            if not d_from or not d_to or d_from > d_to:
                continue

            self.date_from, self.date_to = d_from, d_to

            fitting_rows = self._get_fitting_data()
            device_rows = self._get_device_sale_data()
            diagnostic_rows = self._get_diagnostic_data()
            cancel_rows = self._get_order_cancellation_data()

            all_rows = fitting_rows + device_rows + diagnostic_rows + cancel_rows
            if not all_rows:
                continue

            grouped = self._group_entries(all_rows)
            self._write_sheet_to_workbook(
                workbook, sheet_name, all_rows, grouped, formats
            )
            sheets_written += 1

        self.date_from, self.date_to = original_from, original_to

        if not sheets_written:
            raise ValidationError(_('No data found for any of the report periods.'))

        workbook.close()

        file_data = output.getvalue()
        today = fields.Date.today()
        file_name = f"{self.file_name}_ALL_REPORTS_{today.strftime('%Y%m%d')}.xlsx"
        file_data_base64 = base64.b64encode(file_data)

        attachment = self.env['ir.attachment'].create({
            'name': file_name,
            'type': 'binary',
            'datas': file_data_base64,
            'mimetype': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            'res_model': self._name,
            'res_id': self.id,
        })

        self._send_report_email(attachment, file_name)

        return {
            'type': 'ir.actions.act_url',
            'url': f'/web/content/{attachment.id}?download=true',
            'target': 'new',
        }

    def _send_report_email(self, attachment, file_name):
        emails = [
            'Samit Verma <Samit.verma@resonnocare.com>',
            'Subhash Jha <subhash.jha@resonnocare.com>', 
            'Nisheta Malhotra <Nisheta.Malhotra@resonnocare.com>',
            'Akhil Darbari <Akhil.Darbari@resonnocare.com>', 
            'Vikas Jha <Vikas.jha@resonnocare.com>', 
            'Gaurav Kuthiala <Gaurav.kuthiala@resonnocare.com>'
            'Prachi Srivastava <Prachi.srivastava@resonnocare.com>'
        ]
        company = self.env.company
        email_from = company.email_formatted or company.email or company.partner_id.email or ''
        if not email_from:
            email_from = self.env.user.email_formatted or 'no-reply@yourcompany.com'
        subject = f"Sale HA/Accessories/Diagnostic Report - {file_name}"
        body = (
            "<p>Hello,</p>"
            "<p>Please find attached the consolidated Sale HA/Accessories/Diagnostic "
            "Report containing all report types (YTD, MTD, WTD, Yesterday).</p>"
            "<p>Regards,<br/>IT Team</p>"
        )
        mail = self.env['mail.mail'].create({
            'subject': subject,
            'body_html': body,
            'email_from': email_from,
            'email_to': ','.join(emails),
            'attachment_ids': [(4, attachment.id)],
        })
        mail.send()

    def _generate_pdf_report(self):
        raise ValidationError(_('PDF report generation is not yet implemented. '
                                'Please use Excel format.'))
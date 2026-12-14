# -*- coding: utf-8 -*-

from odoo import models, fields, api, _
from odoo.exceptions import ValidationError
from datetime import date
from dateutil.relativedelta import relativedelta
import io, base64, xlsxwriter
import logging

_logger = logging.getLogger(__name__)


class CdtFittingReportWizard(models.TransientModel):
    _name = 'cdt.fitting.report.wizard'
    _description = 'CDT Fitting Report Wizard'

    date_from = fields.Date(string='Date From', required=True)
    date_to = fields.Date(string='Date To', required=True)
    report_type = fields.Selection([
        ('ytd', 'Year to Date'),
        ('mtd', 'Month to Date'),
        ('wtd', 'Week to Date'),
        ('yday', 'Yesterday'),
        ('custom', 'Custom Range')
    ], string='Report Type', default='ytd', required=True)
    area_manager_id = fields.Many2one('res.users', string='Area Manager')
    region = fields.Char(string='Region')
    clinic_ids = fields.Many2many('resonnocare.clinic', string='Clinics')
    report_format = fields.Selection([
        ('excel', 'Excel'),
        ('pdf', 'PDF'),
        ('both', 'Both')
    ], string='Report Format', default='excel', required=True)
    file_name = fields.Char(string='File Name', default='CDT_Fitting_Report')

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
    #  ENTRY POINT                                                       #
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
    #  SHARED HELPERS                                                    #
    # ------------------------------------------------------------------ #
    def _common_domain(self):
        """Common clinic / region / AM filters for appointment search."""
        domain = []
        if self.area_manager_id:
            domain.append(('clinic_id.area_manager_id', '=', self.area_manager_id.id))
        if self.region:
            domain.append(('clinic_id.region', '=', self.region))
        if self.clinic_ids:
            domain.append(('clinic_id', 'in', self.clinic_ids.ids))
        return domain

    def _is_binaural(self, line):
        """Return True if the product template is flagged as binaural."""
        return bool(
            line.product_id
            and line.product_id.product_tmpl_id.is_binaural
        )

    def _calculate_discount(self, line, gross_mrp):
        """Calculate discount percentage and amount from sale order line."""
        discount_percent = 0.0
        discount_amount = 0.0

        list_price = line.product_id.lst_price or line.price_unit
        unit_price = line.price_unit
        quantity = line.product_uom_qty

        if hasattr(line, 'discount_type'):
            if line.discount_type == 'percent':
                discount_percent = line.discount or 0.0
                discount_amount = (gross_mrp * discount_percent) / 100
            elif line.discount_type == 'fixed':
                discount_fixed = line.discount_fixed or 0.0
                discount_amount = discount_fixed
                discount_percent = (discount_amount / gross_mrp * 100) if gross_mrp > 0 else 0.0
        else:
            if list_price > 0 and unit_price < list_price:
                discount_percent = ((list_price - unit_price) / list_price) * 100
                discount_amount = gross_mrp - (quantity * unit_price)

        return discount_percent, discount_amount

    def _get_invoice_details(self, sale_order):
        """Get all invoice names and dates from sale order."""
        invoice_names = []
        invoice_dates = []

        if sale_order:
            invoices = sale_order.invoice_ids.filtered(
                lambda inv: inv.move_type == 'out_invoice' and inv.state != 'cancel'
            )
            if not invoices:
                invoices = self.env['account.move'].search([
                    ('move_type', '=', 'out_invoice'),
                    ('state', '!=', 'cancel'),
                    ('invoice_line_ids.sale_line_ids.order_id', '=', sale_order.id)
                ])
            if invoices:
                invoices = invoices.sorted(
                    key=lambda inv: inv.invoice_date or inv.date or inv.create_date
                )
                for invoice in invoices:
                    if invoice.name:
                        invoice_names.append(invoice.name)
                    if invoice.invoice_date:
                        invoice_dates.append(invoice.invoice_date.strftime('%d-%b-%Y'))
                    elif invoice.date:
                        invoice_dates.append(invoice.date.strftime('%d-%b-%Y'))

        return (', '.join(invoice_names) if invoice_names else '',
                ', '.join(invoice_dates) if invoice_dates else '')

    def _get_final_invoice(self, sale_order):
        """Get final invoice name from resonnocare.final.invoice model."""
        if not sale_order:
            return ''
        final_invoice = self.env['resonnocare.final.invoice'].sudo().search([
            ('sale_order_id', '=', sale_order.id)
        ], limit=1)
        return final_invoice.name or '' if final_invoice else ''

    def _get_serial_numbers_for_sale_order(self, sale_order):
        """Get all serial numbers from deliveries grouped by product."""
        serials_by_product = {}
        if not sale_order:
            return serials_by_product

        pickings = sale_order.picking_ids.filtered(
            lambda p: p.state == 'done' and p.picking_type_code == 'outgoing'
        )

        for picking in pickings:
            for move_line in picking.move_line_ids:
                product_id = move_line.product_id.id
                serials_by_product.setdefault(product_id, [])
                serial = ''
                if move_line.lot_id:
                    serial = move_line.lot_id.name
                elif move_line.lot_name:
                    serial = move_line.lot_name
                if serial:
                    serials_by_product[product_id].append(serial)
        return serials_by_product

    def _is_ha_product(self, line):
        """Return True if the sale-order line's product is item_type='ha'."""
        if not line.product_id:
            return False
        item_type = getattr(line.product_id, 'item_type', False) or \
                    getattr(line.product_id.product_tmpl_id, 'item_type', False)
        return item_type == 'ha'

    def _build_rows_for_order(self, sale_order, entry_type, base_data):
        """
        Given a sale order and some base info, build a flat list of row dicts
        (one per HA sale-order line), distributing serial numbers correctly.
        """
        if not sale_order:
            return []

        invoice_names, invoice_dates = self._get_invoice_details(sale_order)
        final_invoice = self._get_final_invoice(sale_order)
        serials_by_product = self._get_serial_numbers_for_sale_order(sale_order)
        used_serials = {}

        rows = []
        for line in sale_order.order_line:
            if not self._is_ha_product(line):
                continue

            pid = line.product_id.id
            used_serials.setdefault(pid, [])
            available = [s for s in serials_by_product.get(pid, [])
                         if s not in used_serials[pid]]
            qty_needed = int(line.product_uom_qty or 0)
            assigned = available[:qty_needed]
            used_serials[pid].extend(assigned)

            list_price = line.product_id.lst_price or line.price_unit
            is_binaural = self._is_binaural(line)

            # Gross MRP: binaural -> list_price once; normal -> qty * list_price
            if is_binaural:
                gross_mrp = list_price
            else:
                gross_mrp = line.product_uom_qty * list_price

            disc_pct, disc_amt = self._calculate_discount(line, gross_mrp)

            # Gross Sale = Gross MRP - Discount Amount
            gross_sale = gross_mrp - disc_amt

            row = dict(base_data)
            row.update({
                'entry_type': entry_type,
                'description': line.product_id.name,
                'quantity': line.product_uom_qty,
                'unit_price': line.price_unit,
                'gross_mrp': gross_mrp,
                'discount_pct': disc_pct,
                'discount_amt': disc_amt,
                'sale': gross_sale,
                'invoice_name': invoice_names,
                'invoice_date': invoice_dates,
                'final_invoice': final_invoice,
                'serial_numbers': ', '.join(assigned),
                'sale_order_id': sale_order.id,
            })
            rows.append(row)
        return rows

    # ------------------------------------------------------------------ #
    #  DATA COLLECTORS                                                   #
    # ------------------------------------------------------------------ #
    def _get_fitting_data(self):
        """Completed fitting appointments -> flat list of dicts."""
        fitting_type = self.env['resonnocare.appointment.type'].search(
            [('name', 'ilike', 'fitting')], limit=1
        )
        if not fitting_type:
            raise ValidationError(_('Fitting appointment type not found. Please configure it in Masters.'))

        domain = [
            ('appointment_type_id', '=', fitting_type.id),
            ('status', '=', 'completed'),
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
                'status': 'Completed',
            }
            rows.extend(self._build_rows_for_order(sale_order, 'Fitting', base))
        return rows

    def _get_device_sale_data(self):
        """Non-fitting completed appointments that resulted in a product sale."""
        fitting_type = self.env['resonnocare.appointment.type'].search(
            [('name', 'ilike', 'fitting')], limit=1
        )
        domain = [
            ('status', '=', 'completed'),
            ('appointment_date', '>=', self.date_from),
            ('appointment_date', '<=', self.date_to),
        ]
        if fitting_type:
            domain.append(('appointment_type_id', '!=', fitting_type.id))
        domain += self._common_domain()

        appointments = self.env['resonnocare.appointment'].search(domain)
        rows = []
        for appt in appointments:
            sale_order = appt.sale_order_id or appt.parent_appointment_id.sale_order_id
            if not sale_order:
                continue

            # 1. EXCLUSION RULE: Check if the device sale appointment has a completed fitting appointment
            if appt.fitting_appointment_ids:
                completed_fittings = appt.fitting_appointment_ids.filtered(
                    lambda f: f.status == 'completed'
                )
                if completed_fittings:
                    _logger.info("Excluding Device Sale Appointment %s because it has a completed Fitting.", appt.id)
                    continue  # Skip this device sale entirely

            # 2. STATUS LOGIC: Check if SCM Order is present
            if appt.scm_order_id:
                status_text = 'Fitting Pending'
            else:
                status_text = 'Completed'

            base = {
                'date': appt.appointment_date,
                'clinic': appt.clinic_id,
                'patient_code': appt.patient_id.patient_id or '',
                'patient_name': appt.patient_id.name or '',
                'audiologist': appt.audiologist_id.name or '',
                'status': status_text,
            }
            rows.extend(self._build_rows_for_order(sale_order, 'Device Sale', base))
        return rows

    def _get_order_cancellation_data(self):
        """
        Fetch 'Order Cancel' appointments.
        Includes all statuses EXCEPT 'no_show' and 'cancelled'.
        """
        cancel_type = self.env['resonnocare.appointment.type'].search(
            [('name', 'ilike', 'Order Cancel')], limit=1
        )

        domain = [
            ('status', 'not in', ['no_show', 'cancelled']),
            ('appointment_date', '>=', self.date_from),
            ('appointment_date', '<=', self.date_to),
        ]

        if cancel_type:
            domain.append(('appointment_type_id', '=', cancel_type.id))
        else:
            domain.append(('appointment_type_id.name', 'ilike', 'Order Cancel'))

        domain += self._common_domain()

        appointments = self.env['resonnocare.appointment'].search(domain)
        rows = []
        for appt in appointments:
            target_order = getattr(appt, 'return_order_id', False) or appt.sale_order_id or appt.parent_appointment_id.sale_order_id
            if not target_order:
                continue

            base = {
                'date': appt.appointment_date,
                'clinic': appt.clinic_id,
                'patient_code': appt.patient_id.patient_id or '',
                'patient_name': appt.patient_id.name or '',
                'audiologist': appt.audiologist_id.name or '',
                'status': 'Order Cancel',
            }

            order_rows = self._build_rows_for_order(target_order, 'Order Cancellation', base)
            rows.extend(order_rows)
        return rows

    # ------------------------------------------------------------------ #
    #  GROUPING                                                          #
    # ------------------------------------------------------------------ #
    def _group_entries(self, rows):
        """
        Returns nested dict sorted by region -> asm -> clinic:
          { region: { asm: { clinic_id: {'clinic': clinic, 'rows': [...] } } } }
        """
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
                    key=lambda kv: (kv[1]['clinic'].name if kv[1]['clinic'] else '')
                ))
        return ordered

    # ------------------------------------------------------------------ #
    #  BUCKET BUILDER (for top summaries)                                #
    # ------------------------------------------------------------------ #
    def _build_summary_buckets(self, rows):
        """
        Build type-wise buckets keyed by ASM / Region / India.

        Returns:
          asm_summary    : { asm_name   : {entry_type: [rows]} }
          region_summary : { region_name: {entry_type: [rows]} }
          india_bucket   : {entry_type: [rows]}
        """
        asm_summary = {}
        region_summary = {}
        india_bucket = {}

        for r in rows:
            clinic = r['clinic']
            region = (clinic.region if clinic and clinic.region else 'Unassigned Region')
            asm = (clinic.area_manager_id.name
                   if clinic and clinic.area_manager_id else 'Unassigned ASM')
            etype = r['entry_type']

            asm_summary.setdefault(asm, {}).setdefault(etype, []).append(r)
            region_summary.setdefault(region, {}).setdefault(etype, []).append(r)
            india_bucket.setdefault(etype, []).append(r)

        return asm_summary, region_summary, india_bucket

    # ------------------------------------------------------------------ #
    #  EXCEL REPORT                                                      #
    # ------------------------------------------------------------------ #
    def _generate_excel_report(self):
        fitting_rows = self._get_fitting_data()
        device_rows = self._get_device_sale_data()
        cancel_rows = self._get_order_cancellation_data()

        all_rows = fitting_rows + device_rows + cancel_rows
        if not all_rows:
            raise ValidationError(_('No data found for the selected criteria.'))

        grouped = self._group_entries(all_rows)
        asm_summary, region_summary, india_bucket = self._build_summary_buckets(all_rows)

        output = io.BytesIO()
        workbook = xlsxwriter.Workbook(output)
        worksheet = workbook.add_worksheet(self.report_type.upper())

        # ---------------- Formats ----------------
        header_format = workbook.add_format({
            'bold': True, 'text_wrap': True, 'valign': 'vcenter',
            'align': 'center', 'fg_color': '#D9E1F2', 'border': 1, 'font_size': 10
        })
        text_format = workbook.add_format({'border': 1, 'font_size': 10, 'text_wrap': True})
        date_format = workbook.add_format({'border': 1, 'font_size': 10, 'num_format': 'dd-mmm-yyyy'})
        number_format = workbook.add_format({'num_format': '#,##0', 'border': 1, 'font_size': 10})
        currency_format = workbook.add_format({'num_format': '#,##0.00', 'border': 1, 'font_size': 10})
        percent_format = workbook.add_format({'num_format': '0.00%', 'border': 1, 'font_size': 10})

        cancel_format = workbook.add_format({'border': 1, 'font_size': 10, 'fg_color': '#FFC0C0'})

        region_format = workbook.add_format({
            'bold': True, 'font_size': 12, 'bg_color': '#4472C4',
            'font_color': 'white', 'border': 1, 'align': 'left'
        })
        asm_format = workbook.add_format({
            'bold': True, 'font_size': 11, 'bg_color': '#8EA9DB',
            'border': 1, 'align': 'left'
        })
        clinic_format = workbook.add_format({
            'bold': True, 'font_size': 10, 'bg_color': '#D9E1F2',
            'border': 1, 'align': 'left'
        })
        clinic_total_format = workbook.add_format({
            'bold': True, 'bg_color': '#FFF2CC', 'border': 1,
            'num_format': '#,##0.00', 'font_size': 10
        })
        asm_total_format = workbook.add_format({
            'bold': True, 'bg_color': '#FFD966', 'border': 1,
            'num_format': '#,##0.00', 'font_size': 10
        })
        region_total_format = workbook.add_format({
            'bold': True, 'bg_color': '#ED7D31', 'font_color': 'white',
            'border': 1, 'num_format': '#,##0.00', 'font_size': 11
        })
        grand_total_format = workbook.add_format({
            'bold': True, 'bg_color': '#000000', 'font_color': 'white',
            'border': 1, 'num_format': '#,##0.00', 'font_size': 12
        })
        title_format = workbook.add_format({
            'bold': True, 'font_size': 14, 'align': 'center', 'valign': 'vcenter'
        })

        # Summary row formats (three pre-clinic rows)
        summary_fitting_fmt = workbook.add_format({
            'bold': True, 'bg_color': '#C6EFCE', 'border': 1,
            'font_size': 10, 'num_format': '#,##0.00'
        })
        summary_pending_fmt = workbook.add_format({
            'bold': True, 'bg_color': '#FFEB9C', 'border': 1,
            'font_size': 10, 'num_format': '#,##0.00'
        })
        summary_cancel_fmt = workbook.add_format({
            'bold': True, 'bg_color': '#FFC7CE', 'border': 1,
            'font_size': 10, 'num_format': '#,##0.00'
        })

        headers = [
            'Store Name', 'StoreCode', 'City', 'State', 'Area Manager', 'Region', 'Clinic Type', 'Opening Date',
            'Entry Type', 'Date', 'Audiologist', 'Patient Code', 'Patient Name',
            'Description Of Item', 'Qty', 'MRP (Unit)', 'Gross MRP (Rs.)',
            'Discount (%)', 'Discount Amt (Rs.)', 'Gross Sale (Rs.)',
            'Invoice Name', 'Invoice Date', 'Final Invoice',
            'Serial Numbers', 'Status'
        ]

        widths = [
            25, 15, 15, 15, 20, 15, 15, 15,
            18, 14, 20, 14, 25, 35, 8, 14, 16, 12, 16, 18,
            28, 20, 20, 25, 16
        ]

        # Title
        title = (f'Fitting / Device Sale / Cancellation Report  '
                 f'{self.date_from:%d %b %Y} - {self.date_to:%d %b %Y}')
        if self.area_manager_id:
            title += f' - AM: {self.area_manager_id.name}'
        if self.region:
            title += f' - Region: {self.region}'
        worksheet.merge_range(0, 0, 0, len(headers) - 1, title, title_format)

        for c, (h, w) in enumerate(zip(headers, widths)):
            worksheet.write(1, c, h, header_format)
            worksheet.set_column(c, c, w)

        row = 2

        # ---------------- Row writers ----------------
        def write_entry(entry):
            nonlocal row
            entry_type = entry['entry_type']
            row_fmt = cancel_format if entry_type == 'Order Cancellation' else text_format
            clinic = entry['clinic']

            store_name = clinic.name if clinic else ''
            store_code = getattr(clinic, 'code', getattr(clinic, 'store_code', '')) if clinic else ''
            city = getattr(clinic, 'city', '') if clinic else ''
            state = clinic.state_id.name if clinic and hasattr(clinic, 'state_id') and clinic.state_id else ''
            area_manager = clinic.area_manager_id.name if clinic and clinic.area_manager_id else ''
            region = clinic.region if clinic else ''
            clinic_type = getattr(clinic, 'clinic_type', '') if clinic else ''
            opening_date = getattr(clinic, 'opening_date', getattr(clinic, 'date_open', '')) if clinic else ''

            values = [
                store_name, store_code, city, state, area_manager, region, clinic_type, opening_date,
                entry_type,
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
                if c == 7:  # Opening Date
                    worksheet.write(row, c, v or '', date_format)
                elif c == 9:  # Appointment Date
                    worksheet.write(row, c, v or '', date_format)
                elif c == 14:  # Qty
                    worksheet.write(row, c, v or 0, number_format)
                elif c in (15, 16, 18, 19):  # Monetary values
                    worksheet.write(row, c, v or 0, currency_format)
                elif c == 17:  # Discount %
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

            worksheet.merge_range(row, 0, row, 12, label, fmt)
            worksheet.write(row, 13, 'TOTAL', fmt)
            worksheet.write(row, 14, qty, fmt)
            worksheet.write(row, 15, '', fmt)
            worksheet.write(row, 16, gross, fmt)
            worksheet.write(row, 17, '', fmt)
            worksheet.write(row, 18, disc, fmt)
            worksheet.write(row, 19, sale, fmt)
            for c in range(20, len(headers)):
                worksheet.write_blank(row, c, None, fmt)
            row += 1

        def write_clinic_summary_row(label, entries, fmt):
            """Compact summary row (Completed Fitting / Pending Fitting / Total Order Cancel)."""
            nonlocal row
            qty = sum(e['quantity'] or 0 for e in entries)
            gross = sum(e['gross_mrp'] or 0 for e in entries)
            disc = sum(e['discount_amt'] or 0 for e in entries)
            sale = sum(e['sale'] or 0 for e in entries)
            count = len(entries)

            worksheet.merge_range(row, 0, row, 12, label, fmt)
            worksheet.write(row, 13, f'{count} Order(s)', fmt)
            worksheet.write(row, 14, qty, fmt)
            worksheet.write(row, 15, '', fmt)
            worksheet.write(row, 16, gross, fmt)
            worksheet.write(row, 17, '', fmt)
            worksheet.write(row, 18, disc, fmt)
            worksheet.write(row, 19, sale, fmt)
            for c in range(20, len(headers)):
                worksheet.write_blank(row, c, None, fmt)
            row += 1

        def write_summary_block(block_title, bucket, header_fmt):
            """
            Prints a header + 3 summary rows (Completed Fitting / Pending Fitting / Total Order Cancel).
            bucket = {'Fitting': [...], 'Device Sale': [...], 'Order Cancellation': [...]}
            """
            nonlocal row
            worksheet.merge_range(row, 0, row, len(headers) - 1, block_title, header_fmt)
            row += 1
            write_clinic_summary_row('COMPLETED FITTING',
                                     bucket.get('Fitting', []), summary_fitting_fmt)
            write_clinic_summary_row('PENDING FITTING',
                                     bucket.get('Device Sale', []), summary_pending_fmt)
            write_clinic_summary_row('TOTAL ORDER CANCEL',
                                     bucket.get('Order Cancellation', []), summary_cancel_fmt)

        # ---------------- TOP SUMMARY: ASM / Region / India ----------------
        worksheet.merge_range(row, 0, row, len(headers) - 1,
                              'SUMMARY BY AREA SALES MANAGER', asm_format)
        row += 1
        for asm_name in sorted(asm_summary.keys()):
            write_summary_block(f'ASM SUMMARY - {asm_name}',
                                asm_summary[asm_name], clinic_format)

        worksheet.merge_range(row, 0, row, len(headers) - 1,
                              'SUMMARY BY REGION', region_format)
        row += 1
        for region_name in sorted(region_summary.keys()):
            write_summary_block(f'REGION SUMMARY - {region_name}',
                                region_summary[region_name], clinic_format)

        worksheet.merge_range(row, 0, row, len(headers) - 1,
                              'INDIA TOTAL', grand_total_format)
        row += 1
        write_clinic_summary_row('COMPLETED FITTING',
                                 india_bucket.get('Fitting', []), summary_fitting_fmt)
        write_clinic_summary_row('PENDING FITTING',
                                 india_bucket.get('Device Sale', []), summary_pending_fmt)
        write_clinic_summary_row('TOTAL ORDER CANCEL',
                                 india_bucket.get('Order Cancellation', []), summary_cancel_fmt)

        row += 1  # blank spacer before the detail body

        # ---------------- Hierarchical detail output ----------------
        type_order = {'Fitting': 0, 'Device Sale': 1, 'Order Cancellation': 2}

        for region_name, asms in grouped.items():
            region_rows_all = []

            worksheet.merge_range(row, 0, row, len(headers) - 1,
                                  f'REGION : {region_name}', region_format)
            row += 1

            for asm, clinics in asms.items():
                asm_rows_all = []

                worksheet.merge_range(row, 0, row, len(headers) - 1,
                                      f'AREA SALES MANAGER : {asm}', asm_format)
                row += 1

                for clinic_key, cdata in clinics.items():
                    clinic = cdata['clinic']
                    entries = cdata['rows']
                    clinic_name = clinic.name if clinic else 'No Clinic'

                    fitting_entries = [e for e in entries if e['entry_type'] == 'Fitting']
                    pending_entries = [e for e in entries if e['entry_type'] == 'Device Sale']
                    cancel_entries = [e for e in entries if e['entry_type'] == 'Order Cancellation']

                    worksheet.merge_range(row, 0, row, len(headers) - 1,
                                          f'CLINIC : {clinic_name}', clinic_format)
                    row += 1

                    entries.sort(key=lambda e: (type_order.get(e['entry_type'], 9),
                                                e['date'] or self.date_from))

                    for e in entries:
                        write_entry(e)

                    # 3 summary rows FIRST
                    write_clinic_summary_row(
                        f'COMPLETED FITTING - {clinic_name}',
                        fitting_entries, summary_fitting_fmt)
                    write_clinic_summary_row(
                        f'PENDING FITTING - {clinic_name}',
                        pending_entries, summary_pending_fmt)
                    write_clinic_summary_row(
                        f'TOTAL ORDER CANCEL - {clinic_name}',
                        cancel_entries, summary_cancel_fmt)

                    # CLINIC TOTAL LAST
                    write_total(f'CLINIC TOTAL - {clinic_name}', entries, clinic_total_format)

                    asm_rows_all.extend(entries)
                    region_rows_all.extend(entries)

                write_total(f'ASM TOTAL - {asm}', asm_rows_all, asm_total_format)

            write_total(f'REGION TOTAL - {region_name}', region_rows_all, region_total_format)

        # Grand total (all rows)
        write_total('GRAND TOTAL', all_rows, grand_total_format)

        workbook.close()

        # ---------------- Save attachment ----------------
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
    #  PDF (placeholder)                                                 #
    # ------------------------------------------------------------------ #
    def _generate_pdf_report(self):
        raise ValidationError(_('PDF report generation is not yet implemented. '
                                'Please use Excel format.'))
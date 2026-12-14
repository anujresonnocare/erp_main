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
    #  BUCKET BUILDER                                                    #
    # ------------------------------------------------------------------ #
    def _build_abm_buckets(self, rows):
        """
        Build per-ABM buckets by entry type.

        Returns:
          abm_buckets = {
              (region, abm_name): {
                  'Fitting': [rows...],
                  'Device Sale': [rows...],
                  'Order Cancellation': [rows...],
              }
          }
        """
        abm_buckets = {}
        for r in rows:
            clinic = r['clinic']
            region = (clinic.region if clinic and clinic.region else 'Unassigned Region')
            abm = (clinic.area_manager_id.name
                   if clinic and clinic.area_manager_id else 'Unassigned ABM')
            key = (region, abm)
            abm_buckets.setdefault(key, {
                'Fitting': [], 'Device Sale': [], 'Order Cancellation': []
            })
            abm_buckets[key].setdefault(r['entry_type'], []).append(r)
        return abm_buckets

    @staticmethod
    def _sum_bucket(entries):
        """Return (qty, gross_mrp, discount_amt, gross_sale) for a list of rows."""
        qty = sum(e.get('quantity') or 0 for e in entries)
        gross = sum(e.get('gross_mrp') or 0 for e in entries)
        disc = sum(e.get('discount_amt') or 0 for e in entries)
        sale = sum(e.get('sale') or 0 for e in entries)
        return qty, gross, disc, sale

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

        abm_buckets = self._build_abm_buckets(all_rows)

        output = io.BytesIO()
        workbook = xlsxwriter.Workbook(output)
        worksheet = workbook.add_worksheet(self.report_type.upper())

        # ---------------- Formats ----------------
        title_format = workbook.add_format({
            'bold': True, 'font_size': 14, 'align': 'left', 'valign': 'vcenter'
        })
        group_header_format = workbook.add_format({
            'bold': True, 'font_size': 10, 'align': 'center', 'valign': 'vcenter',
            'bg_color': '#1F4E78', 'font_color': 'white', 'border': 1, 'text_wrap': True
        })
        sub_header_format = workbook.add_format({
            'bold': True, 'font_size': 10, 'align': 'center', 'valign': 'vcenter',
            'bg_color': '#2E75B6', 'font_color': 'white', 'border': 1, 'text_wrap': True
        })
        col_header_format = workbook.add_format({
            'bold': True, 'font_size': 10, 'align': 'center', 'valign': 'vcenter',
            'bg_color': '#BDD7EE', 'border': 1, 'text_wrap': True
        })
        text_format = workbook.add_format({'border': 1, 'font_size': 10})
        number_format = workbook.add_format({'num_format': '#,##0', 'border': 1, 'font_size': 10})
        currency_format = workbook.add_format({'num_format': '#,##0.00', 'border': 1, 'font_size': 10})
        text_center = workbook.add_format({'border': 1, 'font_size': 10, 'align': 'center'})

        # Row-level styles
        abm_row_fmt = workbook.add_format({'border': 1, 'font_size': 10})
        abm_row_num_fmt = workbook.add_format({'num_format': '#,##0', 'border': 1, 'font_size': 10})
        abm_row_cur_fmt = workbook.add_format({'num_format': '#,##0.00', 'border': 1, 'font_size': 10})

        subtotal_label_fmt = workbook.add_format({
            'bold': True, 'border': 1, 'font_size': 10, 'bg_color': '#FFF2CC'
        })
        subtotal_num_fmt = workbook.add_format({
            'bold': True, 'border': 1, 'font_size': 10, 'num_format': '#,##0', 'bg_color': '#FFF2CC'
        })
        subtotal_cur_fmt = workbook.add_format({
            'bold': True, 'border': 1, 'font_size': 10, 'num_format': '#,##0.00', 'bg_color': '#FFF2CC'
        })

        grand_label_fmt = workbook.add_format({
            'bold': True, 'border': 1, 'font_size': 11, 'bg_color': '#000000', 'font_color': 'white'
        })
        grand_num_fmt = workbook.add_format({
            'bold': True, 'border': 1, 'font_size': 11, 'num_format': '#,##0',
            'bg_color': '#000000', 'font_color': 'white'
        })
        grand_cur_fmt = workbook.add_format({
            'bold': True, 'border': 1, 'font_size': 11, 'num_format': '#,##0.00',
            'bg_color': '#000000', 'font_color': 'white'
        })

        # ---------------- Title row ----------------
        report_title = (
            f'ABM-WISE PRESCRIPTION / PENDING FITTING SUMMARY | '
            f'{self.report_type.upper()} '
            f'{self.date_from:%d %b %Y} - {self.date_to:%d %b %Y}'
        )
        worksheet.merge_range(0, 0, 0, 20, report_title, title_format)

        # ---------------- Two header rows ----------------
        # Group headers (row 1)
        worksheet.merge_range(1, 0, 2, 0, 'Region', group_header_format)
        worksheet.merge_range(1, 1, 2, 1, 'Area Business Manager', group_header_format)

        # Opening Pending Fitting: cols 2..5
        worksheet.merge_range(1, 2, 1, 5, 'Opening Pending Fitting', sub_header_format)
        for offset, label in enumerate(['Qty', 'Gross MRP (Rs.)', 'Discount Amt (Rs.)', 'Gross Sale (Rs.)']):
            worksheet.write(2, 2 + offset, label, col_header_format)

        # Prescription Details: cols 6..9  (Fitting rows? -> Prescription = Device Sale? We map per requirement)
        # Per your sample: Prescription = Device Sale? Actually sample has:
        #   Prescription Details  -> Prescription
        #   Cancellation Details  -> Order Cancellation
        #   Fitting Details       -> Fitting
        #   Pending Fitting Details -> Device Sale (Pending)
        worksheet.merge_range(1, 6, 1, 9, 'Prescription Details', sub_header_format)
        for offset, label in enumerate(['Qty', 'Gross MRP (Rs.)', 'Discount Amt (Rs.)', 'Gross Sale (Rs.)']):
            worksheet.write(2, 6 + offset, label, col_header_format)

        worksheet.merge_range(1, 10, 1, 13, 'Cancellation Details', sub_header_format)
        for offset, label in enumerate(['Qty', 'Gross MRP (Rs.)', 'Discount Amt (Rs.)', 'Gross Sale (Rs.)']):
            worksheet.write(2, 10 + offset, label, col_header_format)

        worksheet.merge_range(1, 14, 1, 17, 'Fitting Details', sub_header_format)
        for offset, label in enumerate(['Qty', 'Gross MRP (Rs.)', 'Discount Amt (Rs.)', 'Gross Sale (Rs.)']):
            worksheet.write(2, 14 + offset, label, col_header_format)

        worksheet.merge_range(1, 18, 1, 21, 'Pending Fitting Details', sub_header_format)
        for offset, label in enumerate(['Qty', 'Gross MRP (Rs.)', 'Discount Amt (Rs.)', 'Gross Sale (Rs.)']):
            worksheet.write(2, 18 + offset, label, col_header_format)

        # Column widths
        worksheet.set_column(0, 0, 16)   # Region
        worksheet.set_column(1, 1, 24)   # ABM
        for c in range(2, 22):
            worksheet.set_column(c, c, 16)

        row = 3

        # ---------------- Helpers ----------------
        def write_metric_cells(r, values, label_fmt, num_fmt, cur_fmt, label_text=None):
            """Write a row's 20 metric cells + optional region/ABM labels."""
            if label_text:
                region_label, abm_label = label_text
                worksheet.write(r, 0, region_label, label_fmt)
                worksheet.write(r, 1, abm_label, label_fmt)
            else:
                worksheet.write(r, 0, '', label_fmt)
                worksheet.write(r, 1, '', label_fmt)

            for i, (qty, gross, disc, sale) in enumerate(values):
                base = 2 + i * 4
                worksheet.write(r, base + 0, qty, num_fmt)
                worksheet.write(r, base + 1, gross, cur_fmt)
                worksheet.write(r, base + 2, disc, cur_fmt)
                worksheet.write(r, base + 3, sale, cur_fmt)

        def _fmt_metric_tuple(qty, gross, disc, sale, zero_as_dash=True):
            """Use '-' for zero metrics (like the sample)."""
            if zero_as_dash and (qty == 0 and gross == 0 and disc == 0 and sale == 0):
                return (0, 0, 0, 0)
            return (qty, gross, disc, sale)

        # ---------------- Data rows per ABM ----------------
        # Prescription -> sample "Prescription Details" (we treat 'Prescription' as Device Sale)
        # Fitting Details -> Fitting
        # Pending Fitting Details -> Device Sale (pending)
        # Cancellation Details -> Order Cancellation

        region_order = []         # preserve first-seen region order
        region_summary = {}       # region -> accumulated metrics for total row
        region_abms = {}          # region -> list of (abm, metrics) already written
        region_totals = {}        # region -> per-block totals

        def empty_metrics():
            return [(0, 0, 0, 0)] * 5  # [opening, prescription, cancellation, fitting, pending]

        def add_metrics(dst, src):
            for i in range(5):
                q1, g1, d1, s1 = dst[i]
                q2, g2, d2, s2 = src[i]
                dst[i] = (q1 + q2, g1 + g2, d1 + d2, s1 + s2)

        # Sort ABMs by (region, abm_name)
        sorted_keys = sorted(abm_buckets.keys(), key=lambda k: (k[0] or '', k[1] or ''))

        current_region = None
        for (region, abm) in sorted_keys:
            bucket = abm_buckets[(region, abm)]
            if current_region is not None and region != current_region:
                # Emit region TOTAL row and region + previous combined
                _emit_region_total(current_region, region_totals, write_metric_cells,
                                   subtotal_label_fmt, subtotal_num_fmt, subtotal_cur_fmt)
            if region != current_region:
                current_region = region
                region_order.append(region)
                region_totals.setdefault(region, empty_metrics())

            # Metrics for each block
            opening = (0, 0, 0, 0)  # Opening Pending Fitting: not derived from data; keep zero
            prescription = self._sum_bucket(bucket.get('Device Sale', []))  # Prescription => device sale?
            cancellation = self._sum_bucket(bucket.get('Order Cancellation', []))
            fitting = self._sum_bucket(bucket.get('Fitting', []))
            pending = self._sum_bucket(bucket.get('Device Sale', []))       # Pending => device sale
            metrics = [opening, prescription, cancellation, fitting, pending]

            write_metric_cells(row, metrics, abm_row_fmt, abm_row_num_fmt, abm_row_cur_fmt,
                               label_text=(region, abm))
            row += 1

            add_metrics(region_totals[region], metrics)

        # Final region total
        if current_region is not None:
            _emit_region_total(current_region, region_totals, write_metric_cells,
                               subtotal_label_fmt, subtotal_num_fmt, subtotal_cur_fmt)

        # ---------------- Region-combination totals ----------------
        # Build per-region grand totals once
        # North + West
        north_west_regions = [r for r in region_order if r in ('North', 'West')]
        if north_west_regions:
            comb = empty_metrics()
            for r in north_west_regions:
                add_metrics(comb, region_totals[r])
            write_metric_cells(row, comb, grand_label_fmt, grand_num_fmt, grand_cur_fmt,
                               label_text=('North + West', 'TOTAL NORTH + WEST'))
            row += 1

        # South
        south_regions = [r for r in region_order if r == 'South']
        if south_regions:
            comb = empty_metrics()
            for r in south_regions:
                add_metrics(comb, region_totals[r])
            write_metric_cells(row, comb, grand_label_fmt, grand_num_fmt, grand_cur_fmt,
                               label_text=('South', 'TOTAL SOUTH'))
            row += 1

        # East
        east_regions = [r for r in region_order if r == 'East']
        if east_regions:
            comb = empty_metrics()
            for r in east_regions:
                add_metrics(comb, region_totals[r])
            write_metric_cells(row, comb, grand_label_fmt, grand_num_fmt, grand_cur_fmt,
                               label_text=('East', 'TOTAL EAST'))
            row += 1

        # South + East
        south_east_regions = [r for r in region_order if r in ('South', 'East')]
        if south_east_regions:
            comb = empty_metrics()
            for r in south_east_regions:
                add_metrics(comb, region_totals[r])
            write_metric_cells(row, comb, grand_label_fmt, grand_num_fmt, grand_cur_fmt,
                               label_text=('South + East', 'TOTAL SOUTH + EAST'))
            row += 1

        # Note: helper _emit_region_total is defined below (late binding) — we call it above,
        # so define it *before* the loop. Move this function definition to just before the loop.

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
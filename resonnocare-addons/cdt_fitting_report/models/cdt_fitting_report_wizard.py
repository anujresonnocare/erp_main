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
        return bool(
            line.product_id
            and line.product_id.product_tmpl_id.is_binaural
        )

    def _calculate_discount(self, line, gross_mrp):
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

    def _is_ha_product(self, line):
        if not line.product_id:
            return False
        item_type = getattr(line.product_id, 'item_type', False) or \
                    getattr(line.product_id.product_tmpl_id, 'item_type', False)
        return item_type == 'ha'

    # ------------------------------------------------------------------ #
    #  BUCKET CALCULATION FOR A SINGLE SALE ORDER LINE                   #
    # ------------------------------------------------------------------ #
    def _line_metrics(self, line):
        """Return dict of qty / gross_mrp / discount_pct / discount_amt / sale
        for a single sale-order line."""
        list_price = line.product_id.lst_price or line.price_unit
        is_binaural = self._is_binaural(line)

        if is_binaural:
            gross_mrp = list_price
        else:
            gross_mrp = line.product_uom_qty * list_price

        disc_pct, disc_amt = self._calculate_discount(line, gross_mrp)
        gross_sale = gross_mrp - disc_amt

        return {
            'qty': line.product_uom_qty,
            'gross_mrp': gross_mrp,
            'discount_pct': disc_pct,
            'discount_amt': disc_amt,
            'sale': gross_sale,
        }

    def _sum_metrics(self, metrics_list):
        """Aggregate a list of metric dicts."""
        return {
            'qty': sum(m['qty'] or 0 for m in metrics_list),
            'gross_mrp': sum(m['gross_mrp'] or 0 for m in metrics_list),
            'discount_pct': 0.0,  # blended % is misleading; leave blank
            'discount_amt': sum(m['discount_amt'] or 0 for m in metrics_list),
            'sale': sum(m['sale'] or 0 for m in metrics_list),
        }

    # ------------------------------------------------------------------ #
    #  APPOINTMENT COLLECTION                                            #
    # ------------------------------------------------------------------ #
    def _get_all_appointments(self):
        """Collect every relevant appointment with its bucket classification."""
        fitting_type = self.env['resonnocare.appointment.type'].search(
            [('name', 'ilike', 'fitting')], limit=1
        )
        cancel_type = self.env['resonnocare.appointment.type'].search(
            [('name', 'ilike', 'Order Cancel')], limit=1
        )

        # All appointments in date range, with clinic filter
        domain = [
            ('appointment_date', '>=', self.date_from),
            ('appointment_date', '<=', self.date_to),
        ] + self._common_domain()

        appointments = self.env['resonnocare.appointment'].search(domain)

        result = []
        for appt in appointments:
            sale_order = (appt.sale_order_id
                          or appt.parent_appointment_id.sale_order_id)
            if not sale_order:
                continue

            # ---- Classify appointment ----
            is_fitting = (fitting_type and appt.appointment_type_id.id == fitting_type.id)
            is_cancel = (cancel_type and appt.appointment_type_id.id == cancel_type.id)

            # Cancelled appointments (no_show / cancelled) are excluded entirely
            if appt.status in ('no_show', 'cancelled'):
                continue

            # Determine bucket
            bucket_cancel = []
            bucket_fitting = []
            bucket_pending = []
            bucket_opening_pending = []

            ha_lines = [l for l in sale_order.order_line if self._is_ha_product(l)]
            if not ha_lines:
                continue

            if is_cancel:
                # Order Cancel -> Cancellation Details
                for line in ha_lines:
                    bucket_cancel.append(self._line_metrics(line))
            elif is_fitting and appt.status == 'completed':
                # Completed Fitting -> Fitting Details
                for line in ha_lines:
                    bucket_fitting.append(self._line_metrics(line))
            else:
                # Non-fitting completed appointment
                # If it has a completed fitting child -> it's a Device Sale
                # that already got fitted; treat as Pending Fitting? No:
                # per spec, Device Sale appointments that are still pending
                # fitting go to Pending Fitting Details.
                has_completed_fitting = False
                if appt.fitting_appointment_ids:
                    has_completed_fitting = bool(
                        appt.fitting_appointment_ids.filtered(
                            lambda f: f.status == 'completed'
                        )
                    )

                if has_completed_fitting:
                    # Already fitted via child -> skip from pending buckets
                    # (its Fitting child will carry the Fitting Details)
                    pass
                elif appt.scm_order_id:
                    # Fitting Pending -> Pending Fitting Details
                    for line in ha_lines:
                        bucket_pending.append(self._line_metrics(line))
                    # Also appears in Opening Pending Fitting if it's still open
                    for line in ha_lines:
                        bucket_opening_pending.append(self._line_metrics(line))
                else:
                    # Completed device sale with no SCM and no fitting child
                    # Treat as Pending Fitting Details (still needs fitting)
                    for line in ha_lines:
                        bucket_pending.append(self._line_metrics(line))

            # Prescription Details always gets every HA line on every
            # included appointment
            prescription_metrics = [self._line_metrics(l) for l in ha_lines]

            result.append({
                'appointment': appt,
                'sale_order': sale_order,
                'clinic': appt.clinic_id,
                'date': appt.appointment_date,
                'audiologist': appt.audiologist_id.name or '',
                'patient_code': appt.patient_id.patient_id or '',
                'patient_name': appt.patient_id.name or '',
                'patient_source': self._get_patient_source(appt),
                'description': ', '.join(l.product_id.name for l in ha_lines),
                'prescription': self._sum_metrics(prescription_metrics),
                'cancellation': self._sum_metrics(bucket_cancel),
                'fitting': self._sum_metrics(bucket_fitting),
                'pending_fitting': self._sum_metrics(bucket_pending),
                'opening_pending': self._sum_metrics(bucket_opening_pending),
            })

        # Sort by region -> ASM -> clinic -> date
        result.sort(key=lambda r: (
            (r['clinic'].region if r['clinic'] else '') or '',
            (r['clinic'].area_manager_id.name
             if r['clinic'] and r['clinic'].area_manager_id else '') or '',
            (r['clinic'].name if r['clinic'] else '') or '',
            r['date'] or self.date_from,
        ))
        return result

    def _get_patient_source(self, appt):
        """Best-effort patient source / referral field."""
        for fname in ('patient_source', 'source', 'referral_source'):
            if hasattr(appt.patient_id, fname):
                val = getattr(appt.patient_id, fname)
                if val:
                    return val.display_name if hasattr(val, 'display_name') else str(val)
        return ''

    # ------------------------------------------------------------------ #
    #  EXCEL REPORT                                                      #
    # ------------------------------------------------------------------ #
    def _generate_excel_report(self):
        rows = self._get_all_appointments()
        if not rows:
            raise ValidationError(_('No data found for the selected criteria.'))

        output = io.BytesIO()
        workbook = xlsxwriter.Workbook(output)
        worksheet = workbook.add_worksheet(self.report_type.upper())

        # ---------------- Formats ----------------
        header_top = workbook.add_format({
            'bold': True, 'text_wrap': True, 'valign': 'vcenter',
            'align': 'center', 'fg_color': '#4472C4',
            'font_color': 'white', 'border': 1, 'font_size': 11
        })
        header_sub = workbook.add_format({
            'bold': True, 'text_wrap': True, 'valign': 'vcenter',
            'align': 'center', 'fg_color': '#D9E1F2', 'border': 1,
            'font_size': 10
        })
        text_format = workbook.add_format({'border': 1, 'font_size': 10, 'text_wrap': True})
        date_format = workbook.add_format({'border': 1, 'font_size': 10, 'num_format': 'dd-mmm-yyyy'})
        number_format = workbook.add_format({'num_format': '#,##0', 'border': 1, 'font_size': 10})
        currency_format = workbook.add_format({'num_format': '#,##0.00', 'border': 1, 'font_size': 10})
        percent_format = workbook.add_format({'num_format': '0.00%', 'border': 1, 'font_size': 10})
        title_format = workbook.add_format({
            'bold': True, 'font_size': 14, 'align': 'center', 'valign': 'vcenter'
        })
        total_format = workbook.add_format({
            'bold': True, 'bg_color': '#FFF2CC', 'border': 1,
            'num_format': '#,##0.00', 'font_size': 10
        })

        # Base columns (13)
        base_headers = [
            'Store Name', 'StoreCode', 'City', 'State',
            'Area Business Manager', 'Cluster', 'Region',
            'Date', 'Audiologist', 'Patient Code', 'Patient Name',
            'Patient Source', 'Description Of Item',
        ]
        # 5 metric groups × 5 sub-columns
        metric_groups = [
            ('Opening Pending Fitting', 'opening_pending'),
            ('Prescription Details', 'prescription'),
            ('Cancellation Details', 'cancellation'),
            ('Fitting Details', 'fitting'),
            ('Pending Fitting Details', 'pending_fitting'),
        ]
        metric_headers = ['Qty', 'Gross MRP (Rs.)', 'Discount (%)',
                          'Discount Amt (Rs.)', 'Gross Sale (Rs.)']

        # ---- Header row 1 (merged group titles) ----
        total_cols = len(base_headers) + len(metric_groups) * len(metric_headers)
        title = (f'Fitting / Device Sale / Cancellation Report  '
                 f'{self.date_from:%d %b %Y} - {self.date_to:%d %b %Y}')
        if self.area_manager_id:
            title += f' - AM: {self.area_manager_id.name}'
        if self.region:
            title += f' - Region: {self.region}'
        worksheet.merge_range(0, 0, 0, total_cols - 1, title, title_format)

        for c, h in enumerate(base_headers):
            worksheet.merge_range(1, c, 2, c, h, header_sub)
            worksheet.set_column(c, c, 18 if c != 12 else 35)

        col = len(base_headers)
        for group_title, _key in metric_groups:
            worksheet.merge_range(1, col, 1, col + len(metric_headers) - 1,
                                  group_title, header_top)
            for i, mh in enumerate(metric_headers):
                worksheet.write(2, col + i, mh, header_sub)
                width = 10 if mh == 'Qty' else (
                    9 if 'Discount (%)' == mh else 15)
                worksheet.set_column(col + i, col + i, width)
            col += len(metric_headers)

        row = 3

        # ---- Data rows ----
        for r in rows:
            clinic = r['clinic']
            values = [
                clinic.name if clinic else '',
                getattr(clinic, 'code', getattr(clinic, 'store_code', '')) if clinic else '',
                getattr(clinic, 'city', '') if clinic else '',
                clinic.state_id.name if clinic and hasattr(clinic, 'state_id') and clinic.state_id else '',
                clinic.area_manager_id.name if clinic and clinic.area_manager_id else '',
                getattr(clinic, 'cluster', getattr(clinic, 'cluster_name', '')) if clinic else '',
                clinic.region if clinic else '',
                r['date'],
                r['audiologist'],
                r['patient_code'],
                r['patient_name'],
                r['patient_source'],
                r['description'],
            ]
            for c, v in enumerate(values):
                if c == 7:
                    worksheet.write(row, c, v or '', date_format)
                else:
                    worksheet.write(row, c, v if v is not None else '', text_format)

            col = len(base_headers)
            for _group_title, key in metric_groups:
                m = r[key]
                # Qty
                worksheet.write(row, col, m['qty'] or 0, number_format)
                # Gross MRP
                worksheet.write(row, col + 1, m['gross_mrp'] or 0, currency_format)
                # Discount %
                worksheet.write(row, col + 2, (m['discount_pct'] / 100) if m['discount_pct'] else 0, percent_format)
                # Discount Amt
                worksheet.write(row, col + 3, m['discount_amt'] or 0, currency_format)
                # Gross Sale
                worksheet.write(row, col + 4, m['sale'] or 0, currency_format)
                col += len(metric_headers)

            row += 1

        # ---- Grand totals row ----
        worksheet.merge_range(row, 0, row, 12, 'GRAND TOTAL', total_format)
        col = len(base_headers)
        for _group_title, key in metric_groups:
            qty = sum(r[key]['qty'] or 0 for r in rows)
            gross = sum(r[key]['gross_mrp'] or 0 for r in rows)
            disc = sum(r[key]['discount_amt'] or 0 for r in rows)
            sale = sum(r[key]['sale'] or 0 for r in rows)
            worksheet.write(row, col, qty, total_format)
            worksheet.write(row, col + 1, gross, total_format)
            worksheet.write(row, col + 2, '', total_format)
            worksheet.write(row, col + 3, disc, total_format)
            worksheet.write(row, col + 4, sale, total_format)
            col += len(metric_headers)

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
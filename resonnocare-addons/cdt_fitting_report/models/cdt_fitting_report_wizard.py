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
    file_name = fields.Char(string='File Name', default='Fitting / Pending Fitting report')

    # ------------------------------------------------------------------ #
    #  ONCHANGE                                                          #
    # ------------------------------------------------------------------ #
    @api.onchange('report_type')
    def _onchange_report_type(self):
        today = fields.Date.today()
        if self.report_type == 'ytd':
            self.date_from = date(today.year, 4, 1)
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
    #  DATE RANGE HELPER FOR ALL REPORT TYPES                            #
    # ------------------------------------------------------------------ #
    def _compute_date_range_for_type(self, rtype):
        today = fields.Date.today()
        if rtype == 'ytd':
            return date(today.year, 4, 1), today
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
    #  SHARED HELPERS                                                    #
    # ------------------------------------------------------------------ #
    def _common_domain(self):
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
        """
        Use the `discount` field (Discount (%) from sale.order.line) directly.
        """
        discount_percent = line.discount or 0.0
        discount_amount = (gross_mrp * discount_percent) / 100.0
        return discount_percent, discount_amount

    def _is_ha_product(self, line):
        if not line.product_id:
            return False
        item_type = getattr(line.product_id, 'item_type', False) or \
                    getattr(line.product_id.product_tmpl_id, 'item_type', False)
        return item_type == 'ha'

    # ------------------------------------------------------------------ #
    #  BUCKET CALCULATION                                                #
    # ------------------------------------------------------------------ #

    # list_price = line.product_id.lst_price or line.price_unit
    # if line.product_id and line.product_id.product_tmpl_id and line.product_id.product_tmpl_id.is_binaural:
    #     list_price = line.product_id.product_tmpl_id.list_price
    #     gross_mrp = list_price
    # else:
    #     list_price = line.product_id.product_tmpl_id.list_price   
    #     gross_mrp = line.product_uom_qty * list_price

        
    def _line_metrics(self, line):
        list_price = line.product_id.product_tmpl_id.list_price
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
        return {
            'qty': sum(m['qty'] or 0 for m in metrics_list),
            'gross_mrp': sum(m['gross_mrp'] or 0 for m in metrics_list),
            'discount_pct': metrics_list[0]['discount_pct'] if metrics_list else 0.0,
            'discount_amt': sum(m['discount_amt'] or 0 for m in metrics_list),
            'sale': sum(m['sale'] or 0 for m in metrics_list),
        }

    def _negate_metrics(self, metrics):
        return {
            'qty': -(metrics['qty'] or 0),
            'gross_mrp': -(metrics['gross_mrp'] or 0),
            'discount_pct': -(metrics['discount_pct'] or 0),
            'discount_amt': -(metrics['discount_amt'] or 0),
            'sale': -(metrics['sale'] or 0),
        }

    def _empty_metrics(self):
        return {'qty': 0.0, 'gross_mrp': 0.0, 'discount_pct': 0.0,
                'discount_amt': 0.0, 'sale': 0.0}

    # ------------------------------------------------------------------ #
    #  APPOINTMENT COLLECTION                                            #
    # ------------------------------------------------------------------ #
    def _get_all_appointments(self):
        fitting_type = self.env['resonnocare.appointment.type'].search(
            [('name', 'ilike', 'fitting')], limit=1
        )
        cancel_type = self.env['resonnocare.appointment.type'].search(
            [('name', 'ilike', 'Order Cancel')], limit=1
        )

        domain = [
            ('appointment_date', '>=', self.date_from),
            ('appointment_date', '<=', self.date_to),
        ] + self._common_domain()

        appointments = self.env['resonnocare.appointment'].search(domain)

        # Filter out cancelled appointments completely
        appointments = appointments.filtered(lambda a: a.status != 'cancelled')

        # Identify appointments that have a linked COMPLETED fitting appointment.
        # Only if the linked fitting is completed do we skip the parent Device Sale row,
        # so that only the Fitting row shows up under Fitting Details.
        appt_ids_with_completed_fitting = set()
        for appt in appointments:
            if appt.fitting_appointment_ids:
                completed_fittings = appt.fitting_appointment_ids.filtered(
                    lambda f: f.status == 'completed' and f.status != 'cancelled'
                )
                if completed_fittings:
                    appt_ids_with_completed_fitting.add(appt.id)

            if hasattr(appt, 'original_appointment_id') and appt.original_appointment_id:
                if appt.status == 'completed' and (fitting_type and appt.appointment_type_id.id == fitting_type.id):
                    appt_ids_with_completed_fitting.add(appt.original_appointment_id.id)

        result = []
        for appt in appointments:
            if appt.status == 'cancelled':
                continue

            is_fitting = (fitting_type and appt.appointment_type_id.id == fitting_type.id)
            is_cancel = (cancel_type and appt.appointment_type_id.id == cancel_type.id)

            # Skip non-fitting (e.g., Device Sale) appointment ONLY if it has a
            # linked COMPLETED fitting appointment.
            # If the linked fitting is NOT completed, do NOT skip it -> it will go
            # into Pending Fitting Details (and NOT Fitting Details).
            if not is_fitting and not is_cancel and appt.id in appt_ids_with_completed_fitting:
                continue

            if is_cancel:
                sale_order = getattr(appt, 'return_order_id', False)
                if not sale_order:
                    sale_order = (appt.sale_order_id
                                  or appt.parent_appointment_id.sale_order_id)
            else:
                sale_order = (appt.sale_order_id
                              or appt.parent_appointment_id.sale_order_id)

            if not sale_order:
                continue

            ha_lines = [l for l in sale_order.order_line if self._is_ha_product(l)]
            if not ha_lines:
                continue

            bucket_cancel = []
            bucket_fitting = []
            bucket_pending = []

            # Determine Fitting Date
            fitting_date = False
            fitting_appt = False
            if is_fitting and appt.status == 'completed':
                fitting_appt = appt
            elif appt.fitting_appointment_ids:
                completed_fittings = appt.fitting_appointment_ids.filtered(
                    lambda f: f.status == 'completed' and f.status != 'cancelled'
                )
                if completed_fittings:
                    fitting_appt = completed_fittings[0]

            if fitting_appt:
                fitting_date = getattr(fitting_appt, 'appointment_date', False) or \
                               getattr(fitting_appt, 'date', False)

            fitting_month = fitting_date.strftime('%B %Y') if fitting_date else ''

            if is_cancel:
                for line in ha_lines:
                    m = self._line_metrics(line)
                    bucket_cancel.append(self._negate_metrics(m))
            elif is_fitting and appt.status == 'completed':
                # Fitting is completed -> goes into Fitting Details
                for line in ha_lines:
                    bucket_fitting.append(self._line_metrics(line))
            else:
                # If this is a Device Sale (or other non-fitting) appointment whose
                # fitting is NOT completed (or no fitting yet), it goes to Pending Fitting
                # and NOT into Fitting Details.
                has_completed_fitting = False
                if appt.fitting_appointment_ids:
                    has_completed_fitting = bool(
                        appt.fitting_appointment_ids.filtered(
                            lambda f: f.status == 'completed' and f.status != 'cancelled'
                        )
                    )
                if not has_completed_fitting:
                    for line in ha_lines:
                        bucket_pending.append(self._line_metrics(line))

            prescription_metrics = [self._line_metrics(l) for l in ha_lines]
            if is_cancel:
                prescription_metrics = [self._negate_metrics(m)
                                        for m in prescription_metrics]

            result.append({
                'appointment': appt,
                'sale_order': sale_order,
                'clinic': appt.clinic_id,
                'date': appt.appointment_date,
                'fitting_date': fitting_date,
                'fitting_month': fitting_month,
                'audiologist': appt.audiologist_id.name or '',
                'patient_code': appt.patient_id.patient_id or '',
                'patient_name': appt.patient_id.name or '',
                'patient_source': self._get_patient_source(appt),
                'description': ', '.join(l.product_id.name for l in ha_lines),
                'prescription': self._sum_metrics(prescription_metrics),
                'cancellation': self._sum_metrics(bucket_cancel),
                'fitting': self._sum_metrics(bucket_fitting),
                'pending_fitting': self._sum_metrics(bucket_pending),
                'opening_pending': self._empty_metrics(),
            })

        result.sort(key=lambda r: (
            (r['clinic'].region if r['clinic'] else '') or '',
            (r['clinic'].area_manager_id.name
             if r['clinic'] and r['clinic'].area_manager_id else '') or '',
            (r['clinic'].name if r['clinic'] else '') or '',
            r['date'] or self.date_from,
        ))
        return result

    def _get_patient_source(self, appt):
        for fname in ('patient_source', 'source', 'referral_source'):
            if hasattr(appt.patient_id, fname):
                val = getattr(appt.patient_id, fname)
                if val:
                    return val.display_name if hasattr(val, 'display_name') else str(val)
        return ''

    # ------------------------------------------------------------------ #
    #  FORMAT BUILDER                                                    #
    # ------------------------------------------------------------------ #
    def _build_excel_formats(self, workbook):
        return {
            'header_top': workbook.add_format({
                'bold': True, 'text_wrap': True, 'valign': 'vcenter',
                'align': 'center', 'fg_color': '#4472C4',
                'font_color': 'white', 'border': 1, 'font_size': 11
            }),
            'header_sub': workbook.add_format({
                'bold': True, 'text_wrap': True, 'valign': 'vcenter',
                'align': 'center', 'fg_color': '#D9E1F2', 'border': 1,
                'font_size': 10
            }),
            'text': workbook.add_format({'border': 1, 'font_size': 10, 'text_wrap': True}),
            'date': workbook.add_format({'border': 1, 'font_size': 10, 'num_format': 'dd-mmm-yyyy'}),
            'number': workbook.add_format({'num_format': '#,##0', 'border': 1, 'font_size': 10}),
            'currency': workbook.add_format({'num_format': '#,##0.00', 'border': 1, 'font_size': 10}),
            'percent': workbook.add_format({'num_format': '0.00%', 'border': 1, 'font_size': 10}),
            'title': workbook.add_format({
                'bold': True, 'font_size': 14, 'align': 'center', 'valign': 'vcenter'
            }),
            'clinic_total': workbook.add_format({
                'bold': True, 'bg_color': '#FFF2CC', 'border': 1,
                'num_format': '#,##0.00', 'font_size': 10
            }),
            'asm_total': workbook.add_format({
                'bold': True, 'bg_color': '#FFD966', 'border': 1,
                'num_format': '#,##0.00', 'font_size': 11
            }),
            'region_total': workbook.add_format({
                'bold': True, 'bg_color': '#ED7D31', 'font_color': 'white',
                'border': 1, 'num_format': '#,##0.00', 'font_size': 11
            }),
            'grand_total': workbook.add_format({
                'bold': True, 'bg_color': '#000000', 'font_color': 'white',
                'border': 1, 'num_format': '#,##0.00', 'font_size': 12
            }),
            'clinic_hdr': workbook.add_format({
                'bold': True, 'font_size': 10, 'bg_color': '#D9E1F2',
                'border': 1, 'align': 'left'
            }),
            'asm_hdr': workbook.add_format({
                'bold': True, 'font_size': 11, 'bg_color': '#8EA9DB',
                'border': 1, 'align': 'left'
            }),
            'region_hdr': workbook.add_format({
                'bold': True, 'font_size': 12, 'bg_color': '#4472C4',
                'font_color': 'white', 'border': 1, 'align': 'left'
            }),

            # ---------------------------------------------------------- #
            #  PER-METRIC-GROUP HEADER FORMATS (distinct color each)     #
            # ---------------------------------------------------------- #
            'metric_header': {
                'opening_pending': workbook.add_format({
                    'bold': True, 'text_wrap': True, 'valign': 'vcenter',
                    'align': 'center', 'fg_color': '#A9D08E',
                    'font_color': 'black', 'border': 1, 'font_size': 11
                }),
                'prescription': workbook.add_format({
                    'bold': True, 'text_wrap': True, 'valign': 'vcenter',
                    'align': 'center', 'fg_color': '#9BC2E6',
                    'font_color': 'black', 'border': 1, 'font_size': 11
                }),
                'cancellation': workbook.add_format({
                    'bold': True, 'text_wrap': True, 'valign': 'vcenter',
                    'align': 'center', 'fg_color': '#F4B084',
                    'font_color': 'black', 'border': 1, 'font_size': 11
                }),
                'fitting': workbook.add_format({
                    'bold': True, 'text_wrap': True, 'valign': 'vcenter',
                    'align': 'center', 'fg_color': '#C6E0B4',
                    'font_color': 'black', 'border': 1, 'font_size': 11
                }),
                'pending_fitting': workbook.add_format({
                    'bold': True, 'text_wrap': True, 'valign': 'vcenter',
                    'align': 'center', 'fg_color': '#FFD966',
                    'font_color': 'black', 'border': 1, 'font_size': 11
                }),
            },
        }

    # ------------------------------------------------------------------ #
    #  WRITE ONE SHEET TO WORKBOOK (REUSED BY BOTH)                      #
    # ------------------------------------------------------------------ #
    def _write_sheet_to_workbook(self, workbook, sheet_name, rows, formats):
        worksheet = workbook.add_worksheet(sheet_name)

        header_top = formats['header_top']
        header_sub = formats['header_sub']
        text_format = formats['text']
        date_format = formats['date']
        number_format = formats['number']
        currency_format = formats['currency']
        percent_format = formats['percent']
        title_format = formats['title']
        clinic_total_fmt = formats['clinic_total']
        asm_total_fmt = formats['asm_total']
        region_total_fmt = formats['region_total']
        grand_total_fmt = formats['grand_total']
        clinic_hdr_fmt = formats['clinic_hdr']
        asm_hdr_fmt = formats['asm_hdr']
        region_hdr_fmt = formats['region_hdr']
        metric_header_fmts = formats.get('metric_header', {})

        base_headers = [
            'Store Name', 'StoreCode', 'City', 'State',
            'Area Business Manager', 'Cluster', 'Region',
            'Prescription Date', 'Audiologist', 'Patient Code', 'Patient Name',
            'Patient Source', 'Description Of Item',
        ]
        metric_groups = [
            ('Opening Pending Fitting', 'opening_pending'),
            ('Prescription Details', 'prescription'),
            ('Cancellation Details', 'cancellation'),
            ('Fitting Details', 'fitting'),
            ('Pending Fitting Details', 'pending_fitting'),
        ]
        metric_headers = ['Qty', 'Gross MRP (Rs.)', 'Discount (%)',
                          'Discount Amt (Rs.)', 'Gross Sale (Rs.)']

        fitting_extra_headers = ['Fitting Date', 'Fitting Month']
        fitting_extra_count = len(fitting_extra_headers)

        total_cols = (
            len(base_headers)
            + len(metric_groups) * len(metric_headers)
            + fitting_extra_count
        )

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
        for group_title, key in metric_groups:
            grp_fmt = metric_header_fmts.get(key, header_top)
            group_col_count = len(metric_headers)
            if key == 'fitting':
                group_col_count += fitting_extra_count

            worksheet.merge_range(1, col, 1, col + group_col_count - 1,
                                  group_title, grp_fmt)

            for i, mh in enumerate(metric_headers):
                worksheet.write(2, col + i, mh, header_sub)
                w = 10 if mh in ('Qty', 'Discount (%)') else 15
                worksheet.set_column(col + i, col + i, w)

            if key == 'fitting':
                for j, eh in enumerate(fitting_extra_headers):
                    worksheet.write(2, col + len(metric_headers) + j, eh, header_sub)
                    worksheet.set_column(
                        col + len(metric_headers) + j,
                        col + len(metric_headers) + j,
                        14 if eh == 'Fitting Date' else 13
                    )

            col += group_col_count

        row = 3

        def write_data_row(r):
            nonlocal row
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

            col_i = len(base_headers)
            for _g, key in metric_groups:
                m = r[key]
                worksheet.write(row, col_i, m['qty'] or 0, number_format)
                worksheet.write(row, col_i + 1, m['gross_mrp'] or 0, currency_format)
                worksheet.write(row, col_i + 2,
                                (m['discount_pct'] or 0) / 100.0,
                                percent_format)
                worksheet.write(row, col_i + 3, m['discount_amt'] or 0, currency_format)
                worksheet.write(row, col_i + 4, m['sale'] or 0, currency_format)

                if key == 'fitting':
                    worksheet.write(row, col_i + 5,
                                    r.get('fitting_date') or '', date_format)
                    worksheet.write(row, col_i + 6,
                                    r.get('fitting_month') or '', text_format)
                    col_i += len(metric_headers) + fitting_extra_count
                else:
                    col_i += len(metric_headers)
            row += 1

        def write_total_row(label, entries, fmt):
            nonlocal row
            worksheet.merge_range(row, 0, row, 12, label, fmt)
            col_i = len(base_headers)
            for _g, key in metric_groups:
                qty = sum(e[key]['qty'] or 0 for e in entries)
                gross = sum(e[key]['gross_mrp'] or 0 for e in entries)
                disc = sum(e[key]['discount_amt'] or 0 for e in entries)
                sale = sum(e[key]['sale'] or 0 for e in entries)
                worksheet.write(row, col_i, qty, fmt)
                worksheet.write(row, col_i + 1, gross, fmt)
                worksheet.write(row, col_i + 2, '', fmt)
                worksheet.write(row, col_i + 3, disc, fmt)
                worksheet.write(row, col_i + 4, sale, fmt)

                if key == 'fitting':
                    worksheet.write(row, col_i + 5, '', fmt)
                    worksheet.write(row, col_i + 6, '', fmt)
                    col_i += len(metric_headers) + fitting_extra_count
                else:
                    col_i += len(metric_headers)
            row += 1

        def write_section_hdr(label, fmt):
            nonlocal row
            worksheet.merge_range(row, 0, row, total_cols - 1, label, fmt)
            row += 1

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

        for region_name in sorted(grouped.keys()):
            region_rows = []
            write_section_hdr(f'REGION : {region_name}', region_hdr_fmt)

            for asm in sorted(grouped[region_name].keys()):
                asm_rows = []
                write_section_hdr(f'AREA BUSINESS MANAGER : {asm}', asm_hdr_fmt)

                clinics = grouped[region_name][asm]
                for clinic_key, cdata in sorted(
                        clinics.items(),
                        key=lambda kv: (kv[1]['clinic'].name if kv[1]['clinic'] else '')):
                    clinic = cdata['clinic']
                    crows = cdata['rows']
                    clinic_name = clinic.name if clinic else 'No Clinic'

                    write_section_hdr(f'CLINIC : {clinic_name}', clinic_hdr_fmt)
                    for r in crows:
                        write_data_row(r)
                    write_total_row(f'CLINIC TOTAL - {clinic_name}', crows, clinic_total_fmt)

                    asm_rows.extend(crows)
                    region_rows.extend(crows)

                write_total_row(f'ASM TOTAL - {asm}', asm_rows, asm_total_fmt)

            write_total_row(f'REGION TOTAL - {region_name}', region_rows, region_total_fmt)

        write_total_row('GRAND TOTAL', rows, grand_total_fmt)

        # -------------------------------------------------------------- #
        #  SUMMARY TABLE                                                  #
        # -------------------------------------------------------------- #
        row += 2

        sum_metric_groups = [
            ('Opening Pending Fitting', 'opening_pending'),
            ('Prescription Details', 'prescription'),
            ('Cancellation Details', 'cancellation'),
            ('Fitting Details', 'fitting'),
            ('Pending Fitting Details', 'pending_fitting'),
        ]
        sum_metric_headers = ['Qty', 'Gross MRP (Rs.)',
                              'Discount Amt (Rs.)', 'Gross Sale (Rs.)']
        sum_cols = 2 + len(sum_metric_groups) * len(sum_metric_headers)

        worksheet.merge_range(row, 0, row, sum_cols - 1,
                              'SUMMARY - REGION / AREA BUSINESS MANAGER',
                              title_format)
        row += 1

        worksheet.merge_range(row, 0, row + 1, 0, 'Region', header_sub)
        worksheet.merge_range(row, 1, row + 1, 1, 'Area Business Manager', header_sub)

        col = 2
        for group_title, key in sum_metric_groups:
            grp_fmt = metric_header_fmts.get(key, header_top)
            worksheet.merge_range(row, col, row,
                                  col + len(sum_metric_headers) - 1,
                                  group_title, grp_fmt)
            col += len(sum_metric_headers)
        row += 1

        col = 2
        for _gt, _key in sum_metric_groups:
            for i, sh in enumerate(sum_metric_headers):
                worksheet.write(row, col + i, sh, header_sub)
                worksheet.set_column(col + i, col + i, 15)
            col += len(sum_metric_headers)
        row += 1

        def write_summary_total(label_cols, entries, fmt,
                                region_label='', asm_label=''):
            nonlocal row
            if label_cols == 2:
                worksheet.write(row, 0, region_label, fmt)
                worksheet.write(row, 1, asm_label, fmt)
            else:
                worksheet.merge_range(row, 0, row, 1, region_label, fmt)

            col_i = 2
            for _g, key in sum_metric_groups:
                qty = sum(e[key]['qty'] or 0 for e in entries)
                gross = sum(e[key]['gross_mrp'] or 0 for e in entries)
                disc = sum(e[key]['discount_amt'] or 0 for e in entries)
                sale = sum(e[key]['sale'] or 0 for e in entries)
                worksheet.write(row, col_i, qty, fmt)
                worksheet.write(row, col_i + 1, gross, fmt)
                worksheet.write(row, col_i + 2, disc, fmt)
                worksheet.write(row, col_i + 3, sale, fmt)
                col_i += len(sum_metric_headers)
            row += 1

        india_rows = []
        for region_name in sorted(grouped.keys()):
            region_rows = []
            asm_list = sorted(grouped[region_name].keys())
            for asm in asm_list:
                asm_rows = []
                for clinic_key, cdata in grouped[region_name][asm].items():
                    asm_rows.extend(cdata['rows'])
                region_rows.extend(asm_rows)
                india_rows.extend(asm_rows)
                write_summary_total(2, asm_rows, clinic_total_fmt,
                                    region_label=region_name, asm_label=asm)
            write_summary_total(1, region_rows, region_total_fmt,
                                region_label=f'REGION TOTAL - {region_name}')

        write_summary_total(1, india_rows, grand_total_fmt,
                            region_label='INDIA TOTAL')

    # ------------------------------------------------------------------ #
    #  EXISTING SINGLE REPORT GENERATION                                 #
    # ------------------------------------------------------------------ #
    def _generate_excel_report(self):
        rows = self._get_all_appointments()
        if not rows:
            raise ValidationError(_('No data found for the selected criteria.'))

        output = io.BytesIO()
        workbook = xlsxwriter.Workbook(output)
        formats = self._build_excel_formats(workbook)

        self._write_sheet_to_workbook(
            workbook, self.report_type.upper(), rows, formats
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
    #  ALL REPORT TYPES IN ONE WORKBOOK + EMAIL (NO CUSTOM)              #
    # ------------------------------------------------------------------ #
    def action_generate_all_reports_and_email(self):
        if not self:
            today = fields.Date.today()
            self = self.create({
                'date_from': date(today.year, 4, 1),
                'date_to': today,
                'report_type': 'ytd',
                'file_name': 'Fitting / Pending Fitting report',
            })
        self.ensure_one()

        all_types = [
            ('ytd', 'YTD'),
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
            rows = self._get_all_appointments()

            if not rows:
                continue

            self._write_sheet_to_workbook(workbook, sheet_name, rows, formats)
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
            'Gaurav Kuthiala <Gaurav.kuthiala@resonnocare.com>',
            'Prachi Srivastava <Prachi.srivastava@resonnocare.com>'
        ]

        company = self.env.company
        email_from = company.email_formatted or company.email or company.partner_id.email or ''
        if not email_from:
            email_from = self.env.user.email_formatted or 'no-reply@yourcompany.com'
        subject = f"Fitting Report - {file_name}"
        body = (
            "<p>Hello,</p>"
            "<p>Please find attached the consolidated Fitting Report "
            "containing all report types (YTD, MTD, WTD, Yesterday).</p>"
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

    # ------------------------------------------------------------------ #
    #  PDF (placeholder)                                                 #
    # ------------------------------------------------------------------ #
    def _generate_pdf_report(self):
        raise ValidationError(_('PDF report generation is not yet implemented. '
                                'Please use Excel format.'))

    


























    # ------------------------------------------------------------------ #
    #  COMPLETED FITTING (HA ONLY) — SEPARATE REPORT                     #
    # ------------------------------------------------------------------ #
    def action_completed_fitting_ha_report(self):
        """Button entry point: generates completed fitting HA-only Excel."""
        self.ensure_one()
        if not self.date_from or not self.date_to:
            raise ValidationError(_('Please select valid date range.'))
        if self.date_from > self.date_to:
            raise ValidationError(_('Date From cannot be greater than Date To.'))
        return self._generate_completed_fitting_ha_report()

    def _cf_get_serial_numbers(self, sale_order):
        serials_by_product = {}
        if not sale_order:
            return serials_by_product
        pickings = sale_order.picking_ids.filtered(
            lambda p: p.state == 'done' and p.picking_type_code == 'outgoing'
        )
        for picking in pickings:
            for ml in picking.move_line_ids:
                pid = ml.product_id.id
                s = ml.lot_id.name if ml.lot_id else (getattr(ml, 'lot_name', '') or '')
                if s:
                    serials_by_product.setdefault(pid, []).append(s)
        return serials_by_product

    def _cf_get_invoice_numbers(self, sale_order):
        if not sale_order:
            return ''
        # 1) Prefer Final Invoice number linked to the sale order
        final_inv = self.env['resonnocare.final.invoice'].sudo().search(
            [('sale_order_id', '=', sale_order.id)], limit=1
        )
        if final_inv and getattr(final_inv, 'name', False):
            return final_inv.name

        # 2) Fallback: linked customer invoices
        invoices = sale_order.invoice_ids.filtered(
            lambda inv: inv.move_type == 'out_invoice' and inv.state != 'cancel'
        )
        if not invoices:
            invoices = self.env['account.move'].search([
                ('move_type', '=', 'out_invoice'),
                ('state', '!=', 'cancel'),
                ('invoice_line_ids.sale_line_ids.order_id', '=', sale_order.id),
            ])
        return ', '.join(inv.name for inv in invoices if inv.name)

    def _cf_get_credit_note_numbers(self, sale_order):
        if not sale_order:
            return ''
        cns = self.env['account.move'].search([
            ('move_type', '=', 'out_refund'),
            ('state', '!=', 'cancel'),
            ('invoice_line_ids.sale_line_ids.order_id', '=', sale_order.id),
        ])
        return ', '.join(cn.name for cn in cns if cn.name)

    def _cf_is_cancelled(self, sale_order):
        if not sale_order:
            return False
        if sale_order.state == 'cancel':
            return True
        return bool(self._cf_get_credit_note_numbers(sale_order))

    def _cf_get_patient_source_info(self, partner):
        """
        Returns (patient_source_name, source_category_name)
        pulled from partner.ref_source (custom.source) hierarchy.
        """
        if not partner:
            return '', ''
        ref_source = getattr(partner, 'ref_source', False)
        if not ref_source:
            return '', ''
        source_name = ref_source.name or ''
        parent = getattr(ref_source, 'parent_id', False)
        category_name = parent.name if parent else ''
        return source_name, category_name
    
    def _cf_gst_rate(self, line):
        # taxes = line.tax_ids or (line.product_id.taxes_id if line.product_id else [])
        # return sum(t.amount for t in taxes) if taxes else 0.0
        return 0.0

    def _cf_gst_amount(self, line):
        # if getattr(line, 'price_tax', False):
        #     return line.price_tax or 0.0
        # base = line.price_subtotal or 0.0
        # rate = self._cf_gst_rate(line)
        # return base * rate / 100.0
        return 0.0

    def _cf_b2b_flag(self, partner):
        if not partner:
            return 'B2C'
        if getattr(partner, 'is_company', False):
            return 'B2B'
        if getattr(partner, 'gstin', False) or getattr(partner, 'vat', False):
            return 'B2B'
        return 'B2C'

    def _cf_hsn_code(self, product):
        if not product:
            return ''
        tmpl = product.product_tmpl_id
        if tmpl and 'l10n_in_hsn_code' in tmpl._fields and tmpl.l10n_in_hsn_code:
            return tmpl.l10n_in_hsn_code
        # fallback if ever placed on product variant
        if 'l10n_in_hsn_code' in product._fields and product.l10n_in_hsn_code:
            return product.l10n_in_hsn_code
        return ''

    def _cf_brand(self, product):
        if not product:
            return ''
        for rec in (product, product.product_tmpl_id):
            if not rec:
                continue
            for fname in ('brand_id', 'brand'):
                if fname in rec._fields and rec[fname]:
                    val = rec[fname]
                    return val.name if hasattr(val, 'name') else str(val)
        return ''

    def _cf_weekly_target(self, clinic):
        if not clinic:
            return 0.0
        for fname in ('weekly_target', 'target', 'week_target'):
            if fname in clinic._fields:
                return clinic[fname] or 0.0
        return 0.0

    def _cf_place_of_supply(self, sale_order):
        if not sale_order:
            return ''
        if 'place_of_supply' in sale_order._fields and sale_order.place_of_supply:
            return sale_order.place_of_supply
        if sale_order.partner_shipping_id and sale_order.partner_shipping_id.state_id:
            return sale_order.partner_shipping_id.state_id.name
        return ''

    def _cf_collect_rows(self):
        fitting_type = self.env['resonnocare.appointment.type'].search(
            [('name', 'ilike', 'fitting')], limit=1
        )
        domain = [
            ('appointment_date', '>=', self.date_from),
            ('appointment_date', '<=', self.date_to),
            ('status', '=', 'completed'),
        ] + self._common_domain()
        if fitting_type:
            domain.append(('appointment_type_id', '=', fitting_type.id))

        appointments = self.env['resonnocare.appointment'].search(domain)
        rows = []

        for appt in appointments:
            sale_order = appt.sale_order_id or (
                appt.parent_appointment_id.sale_order_id
                if appt.parent_appointment_id else False
            )
            if not sale_order:
                continue

            ha_lines = [l for l in sale_order.order_line
                        if l.product_id and not getattr(l, 'display_type', False)
                        and self._is_ha_product(l)]
            if not ha_lines:
                continue

            invoice_no = self._cf_get_invoice_numbers(sale_order)
            credit_no = self._cf_get_credit_note_numbers(sale_order)
            cancelled = 'Yes' if self._cf_is_cancelled(sale_order) else 'No'
            serials_by_product = self._cf_get_serial_numbers(sale_order)
            used_serials = {}

            clinic = appt.clinic_id
            place_of_supply = self._cf_place_of_supply(sale_order)
            b2b_flag = self._cf_b2b_flag(appt.patient_id)
            weekly_target = self._cf_weekly_target(clinic)

            for line in ha_lines:
                pid = line.product_id.id
                used_serials.setdefault(pid, [])
                available = [s for s in serials_by_product.get(pid, [])
                             if s not in used_serials[pid]]
                qty_needed = int(line.product_uom_qty or 0)
                assigned = available[:qty_needed]
                used_serials[pid].extend(assigned)

                # list_price = line.product_id.lst_price or line.price_unit
                if line.product_id and line.product_id.product_tmpl_id and line.product_id.product_tmpl_id.is_binaural:
                    list_price = line.product_id.product_tmpl_id.list_price
                    gross_mrp = list_price
                else:
                    list_price = line.product_id.product_tmpl_id.list_price   
                    gross_mrp = line.product_uom_qty * list_price
                value = line.price_subtotal or 0.0
                discount_amt = gross_mrp - value
                gst_rate = self._cf_gst_rate(line)
                gst_amt = self._cf_gst_amount(line)
                gross_sale_value = value + gst_amt

                rows.append({
                    'sale_date': appt.appointment_date,
                    'audiologist_name': appt.audiologist_id.name or '',
                    'patient_id': appt.patient_id.patient_id or '',
                    'patient_name': appt.patient_id.name or '',
                    'patient_type': getattr(appt.patient_id, 'patient_type', '') or '',
                    'patient_source':appt.patient_id.ref_source.name if getattr(appt.patient_id, 'ref_source', False) else '',
                    'source_category': getattr(appt.patient_id, 'source_category', '') or '',
                    'item_category': getattr(line.product_id.product_tmpl_id, 'item_type', '') or '',
                    'hsn_code': self._cf_hsn_code(line.product_id),
                    'item_name': line.product_id.name,
                    'brand': self._cf_brand(line.product_id),
                    'serial': ', '.join(assigned),
                    'qty': line.product_uom_qty,
                    'rate': line.price_unit,
                    'mrp': gross_mrp,
                    'discount': line.discount_fixed or 0.0,
                    'value': value,
                    'clinic_name': clinic.name if clinic else '',
                    'place_of_supply': place_of_supply,
                    'gross_sale_value': gross_sale_value,
                    'cost_centre': getattr(clinic, 'cost_centre', '') or '',
                    'b2b_b2c': b2b_flag,
                    'b2b_share': 'Yes' if b2b_flag == 'B2B' else 'No',
                    'net_ha_revenue': value,
                    'gst_pct': gst_rate,
                    'gst': gst_amt,
                    'total_amt': gross_sale_value,
                    'weekly_target': weekly_target,
                    'region': clinic.region if clinic else '',
                    'sales_person': sale_order.user_id.name if sale_order.user_id else '',
                    'clinic_type': getattr(clinic, 'clinic_type', '') or '',
                    'invoice_number': invoice_no,
                    'cancelled': cancelled,
                    'credit_note_no': credit_no,
                })

        rows.sort(key=lambda r: (
            (r['region'] or ''),
            (r['clinic_name'] or ''),
            r['sale_date'] or self.date_from,
        ))
        return rows

    def _cf_build_formats(self, wb):
        return {
            'title': wb.add_format({
                'bold': True, 'font_size': 13, 'align': 'center',
                'valign': 'vcenter', 'bg_color': '#1F4E79',
                'font_color': 'white', 'border': 1
            }),
            'header': wb.add_format({
                'bold': True, 'bg_color': '#D9E1F2', 'border': 1,
                'align': 'center', 'valign': 'vcenter', 'text_wrap': True
            }),
            'text': wb.add_format({'border': 1, 'valign': 'vcenter', 'text_wrap': True}),
            'date': wb.add_format({'border': 1, 'valign': 'vcenter', 'num_format': 'dd-mmm-yyyy'}),
            'num': wb.add_format({'border': 1, 'valign': 'vcenter', 'num_format': '#,##0.00'}),
            'int': wb.add_format({'border': 1, 'valign': 'vcenter', 'num_format': '#,##0'}),
            'pct': wb.add_format({'border': 1, 'valign': 'vcenter', 'num_format': '0.00"%"'}),
            'total': wb.add_format({
                'bold': True, 'bg_color': '#E2EFDA', 'border': 1,
                'num_format': '#,##0.00', 'valign': 'vcenter'
            }),
            'total_text': wb.add_format({
                'bold': True, 'bg_color': '#E2EFDA', 'border': 1, 'valign': 'vcenter'
            }),
        }

    def _cf_write_sheet(self, wb, sheet_name, rows, formats):
        ws = wb.add_worksheet(sheet_name)
        ws.set_zoom(80)

        columns = [
            ('Sale date', 12, 'sale_date', 'date'),
            ('Audiologist Name', 20, 'audiologist_name', 'text'),
            ('Patient ID', 14, 'patient_id', 'text'),
            ('Patient Name', 24, 'patient_name', 'text'),
            ('Patient Type', 12, 'patient_type', 'text'),
            ('Patient Source', 16, 'patient_source', 'text'),
            ('Source Category', 16, 'source_category', 'text'),
            ('Item Category', 14, 'item_category', 'text'),
            ('HSN Code', 12, 'hsn_code', 'text'),
            ('Item Name', 32, 'item_name', 'text'),
            ('Brand', 14, 'brand', 'text'),
            ('Item Serial No.', 24, 'serial', 'text'),
            ('Quantity.', 10, 'qty', 'int'),
            ('Rate', 12, 'rate', 'num'),
            ('Order MRP (Rs)', 14, 'mrp', 'num'),
            ('Discount', 12, 'discount', 'num'),
            ('Value', 14, 'value', 'num'),
            ('Clinic Name', 22, 'clinic_name', 'text'),
            ('Place of Supply', 14, 'place_of_supply', 'text'),
            ('Gross Sale Value', 16, 'gross_sale_value', 'num'),
            ('Cost Centre', 14, 'cost_centre', 'text'),
            ('B2B/B2C', 10, 'b2b_b2c', 'text'),
            ('B2B Share', 10, 'b2b_share', 'text'),
            ('Net HA Revenue', 16, 'net_ha_revenue', 'num'),
            ('GST%', 8, 'gst_pct', 'pct'),
            ('GST', 12, 'gst', 'num'),
            ('Total Amt', 14, 'total_amt', 'num'),
            ('Weekly Tgt', 14, 'weekly_target', 'num'),
            ('Region', 12, 'region', 'text'),
            ('Sales Person', 18, 'sales_person', 'text'),
            ('Type of Clinic', 14, 'clinic_type', 'text'),
            ('Invoice Number', 18, 'invoice_number', 'text'),
            ('Cancelled (Yes / NO)', 14, 'cancelled', 'text'),
            ('Credit Note No', 16, 'credit_note_no', 'text'),
        ]

        for c, (_h, w, _k, _t) in enumerate(columns):
            ws.set_column(c, c, w)

        last_col = len(columns) - 1
        ws.merge_range(0, 0, 0, last_col,
                       f'Completed Fitting HA Products Report ({self.date_from} to {self.date_to})',
                       formats['title'])
        for c, (h, _w, _k, _t) in enumerate(columns):
            ws.write(1, c, h, formats['header'])
        ws.freeze_panes(2, 0)

        row = 2
        NUM_KEYS = {'rate', 'mrp', 'discount', 'value', 'gross_sale_value',
                    'net_ha_revenue', 'gst', 'total_amt', 'weekly_target'}

        for r in rows:
            for c, (_h, _w, key, _t) in enumerate(columns):
                val = r.get(key)
                if key == 'sale_date':
                    if val:
                        ws.write_datetime(row, c, val, formats['date'])
                    else:
                        ws.write_blank(row, c, None, formats['date'])
                elif key == 'qty':
                    ws.write_number(row, c, val or 0, formats['int'])
                elif key == 'gst_pct':
                    ws.write_number(row, c, val or 0.0, formats['pct'])
                elif key in NUM_KEYS:
                    ws.write_number(row, c, val or 0.0, formats['num'])
                else:
                    ws.write(row, c, val if val is not None else '', formats['text'])
            row += 1

        # Grand total row
        ws.merge_range(row, 0, row, 11, 'GRAND TOTAL', formats['total_text'])
        totals = {
            'qty': sum(r.get('qty') or 0 for r in rows),
            'mrp': sum(r.get('mrp') or 0 for r in rows),
            'discount': sum(r.get('discount') or 0 for r in rows),
            'value': sum(r.get('value') or 0 for r in rows),
            'gross_sale_value': sum(r.get('gross_sale_value') or 0 for r in rows),
            'net_ha_revenue': sum(r.get('net_ha_revenue') or 0 for r in rows),
            'gst': sum(r.get('gst') or 0 for r in rows),
            'total_amt': sum(r.get('total_amt') or 0 for r in rows),
            'weekly_target': sum(r.get('weekly_target') or 0 for r in rows),
        }
        for c, (_h, _w, key, _t) in enumerate(columns):
            if c <= 11:
                continue
            if key in totals:
                ws.write_number(row, c, totals[key], formats['total'])
            else:
                ws.write_blank(row, c, None, formats['total'])

    def _generate_completed_fitting_ha_report(self):
        rows = self._cf_collect_rows()
        if not rows:
            raise ValidationError(
                _('No completed fitting HA product lines found for the selected criteria.')
            )

        output = io.BytesIO()
        wb = xlsxwriter.Workbook(output)
        formats = self._cf_build_formats(wb)
        self._cf_write_sheet(wb, self.report_type.upper(), rows, formats)
        wb.close()

        today = fields.Date.today()
        file_name = (f"Completed_Fitting_HA_{self.report_type}_"
                     f"{today.strftime('%Y%m%d')}.xlsx")
        attachment = self.env['ir.attachment'].create({
            'name': file_name,
            'type': 'binary',
            'datas': base64.b64encode(output.getvalue()),
            'mimetype': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            'res_model': self._name,
            'res_id': self.id,
        })
        return {
            'type': 'ir.actions.act_url',
            'url': f'/web/content/{attachment.id}?download=true',
            'target': 'new',
        }
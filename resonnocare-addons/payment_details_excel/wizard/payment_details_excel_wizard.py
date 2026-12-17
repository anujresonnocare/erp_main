# -*- coding: utf-8 -*-

from odoo import models, fields, api, _
from odoo.exceptions import ValidationError
from datetime import date, datetime, time
from dateutil.relativedelta import relativedelta
import base64
import io
import logging

_logger = logging.getLogger(__name__)

try:
    import xlsxwriter
except ImportError:
    xlsxwriter = None


class PaymentDetailsExcelWizard(models.TransientModel):
    _name = 'payment.details.excel.wizard'
    _description = 'Payment Details Excel Export Wizard'

    date_from = fields.Date(string='Receipt Date From', required=True)
    date_to = fields.Date(string='Receipt Date To', required=True)
    report_type = fields.Selection([
        ('ytd', 'Year to Date'),
        ('mtd', 'Month to Date'),
        ('wtd', 'Week to Date'),
        ('yday', 'Yesterday'),
        ('custom', 'Custom Range'),
    ], string='Report Type', default='ytd', required=True)

    payment_mode_filter = fields.Selection([
        ('all', 'All'),
        ('cash', 'Cash'),
        ('POS', 'POS'),
        ('Online', 'Online'),
        ('Cheque', 'Cheque'),
        ('EMI', 'EMI'),
    ], string='Payment Mode', default='all')

    clinic_ids = fields.Many2many(
        'resonnocare.clinic', string='Clinics',
        help='Leave empty for all clinics.'
    )
    region_filter = fields.Char(string='Region')
    file_name = fields.Char(
        string='File Name',
        default='Payment_Details_Report',
    )

    # ------------------------------------------------------------------
    # DEFAULTS & ONCHANGE
    # ------------------------------------------------------------------
    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        today = fields.Date.today()
        res.setdefault('date_from', date(today.year, 1, 1))
        res.setdefault('date_to', today)
        res.setdefault('report_type', 'ytd')
        res.setdefault('payment_mode_filter', 'all')
        return res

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

    # ------------------------------------------------------------------
    # EXISTING EXPORT (SINGLE)
    # ------------------------------------------------------------------
    def action_export_excel(self):
        self.ensure_one()
        if not xlsxwriter:
            raise ValidationError(_('xlsxwriter library is not installed.'))
        if not self.date_from or not self.date_to:
            raise ValidationError(_('Please select valid date range.'))
        if self.date_from > self.date_to:
            raise ValidationError(_('Date From cannot be greater than Date To.'))

        tree = self._collect_data()
        if not tree:
            raise ValidationError(_('No payment records found for the selected criteria.'))

        output = io.BytesIO()
        wb = xlsxwriter.Workbook(output, {'in_memory': True})
        formats = self._build_excel_formats(wb)
        self._write_sheet_to_workbook(wb, self.report_type.upper(), tree, formats)
        wb.close()

        filename = 'Payment_Details_%s_%s.xlsx' % (
            self.date_from.strftime('%Y%m%d'),
            self.date_to.strftime('%Y%m%d'),
        )
        attachment = self.env['ir.attachment'].create({
            'name': filename,
            'type': 'binary',
            'datas': base64.b64encode(output.getvalue()),
            'mimetype': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        })
        return {
            'type': 'ir.actions.act_url',
            'url': '/web/content/%s?download=true' % attachment.id,
            'target': 'self',
        }

    # ------------------------------------------------------------------
    # DATE RANGE HELPER
    # ------------------------------------------------------------------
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

    # ------------------------------------------------------------------
    # DATA COLLECTION
    # ------------------------------------------------------------------
    def _collect_data(self):
        payments = self._get_payments()
        if not payments:
            return {}

        tree = {}
        for pay in payments:
            row = self._build_row(pay)
            region = row.get('region') or 'Unassigned Region'
            am = row.get('area_manager_name') or 'Unassigned AM'
            clinic = row.get('clinic_name') or 'Unassigned Clinic'
            tree.setdefault(region, {}).setdefault(am, {}).setdefault(clinic, []).append(row)

        sorted_tree = {}
        for region in sorted(tree.keys()):
            sorted_tree[region] = {}
            for am in sorted(tree[region].keys()):
                sorted_tree[region][am] = {}
                for clinic in sorted(tree[region][am].keys()):
                    rows = sorted(
                        tree[region][am][clinic],
                        key=lambda r: (r.get('receipt_date') or date.min,
                                       r.get('patient_name') or ''),
                    )
                    sorted_tree[region][am][clinic] = rows
        return sorted_tree

    def _get_payments(self):
        domain = [
            ('payment_type', '=', 'inbound'),
            ('partner_type', '=', 'customer'),
            ('state', 'not in', ['draft', 'canceled', 'rejected']),
        ]
        date_field = 'payment_date' if 'payment_date' in self.env['account.payment']._fields else 'date'
        domain += [
            (date_field, '>=', self.date_from),
            (date_field, '<=', self.date_to),
        ]
        if self.payment_mode_filter != 'all':
            domain.append(('payment_mode', '=', self.payment_mode_filter))
        if self.region_filter:
            domain.append(('partner_id.clinic_id.region', '=', self.region_filter))
        if self.clinic_ids:
            domain.append(('partner_id.clinic_id', 'in', self.clinic_ids.ids))
        return self.env['account.payment'].search(domain)

    # ------------------------------------------------------------------
    # HELPERS
    # ------------------------------------------------------------------
    def _label(self, rec, field):
        if field not in rec._fields:
            return ''
        raw = rec[field]
        if not raw:
            return ''
        field_obj = rec._fields[field]
        if field_obj.type == 'selection':
            sel = field_obj.selection
            if callable(sel):
                sel = sel(rec)
            if isinstance(sel, list):
                for key, label in sel:
                    if key == raw:
                        return label
        if field_obj.type == 'many2one':
            return raw.name or ''
        return raw

    def _safe(self, rec, field, default=''):
        if rec and field in rec._fields:
            val = rec[field]
            return val if val is not None else default
        return default

    def _pick_clinic(self, pay):
        if hasattr(pay, '_get_receipt_clinic'):
            return pay._get_receipt_clinic()
        return pay.partner_id.clinic_id if 'clinic_id' in pay.partner_id._fields else False

    def _pick_receipt_category(self, pay):
        if hasattr(pay, '_get_receipt_paid_for_label'):
            try:
                return pay._get_receipt_paid_for_label()
            except Exception:
                return ''
        return ''

    def _get_related_sale_orders(self, pay):
        if not pay.reconciled_invoice_ids:
            return self.env['sale.order']
        return pay.reconciled_invoice_ids.mapped(
            'invoice_line_ids.sale_line_ids.order_id'
        ).filtered(lambda s: s)

    def _get_invoice_numbers(self, pay):
        return ', '.join(
            inv.name for inv in pay.reconciled_invoice_ids if inv.name
        )

    # ------------------------------------------------------------------
    # ROW BUILDER
    # ------------------------------------------------------------------
    def _build_row(self, pay):
        partner = pay.partner_id

        patient_id = partner.ref if partner and 'ref' in partner._fields else ''
        patient_name = partner.name if partner else ''
        patient_type = ''
        if partner:
            raw = self._safe(partner, 'patient_type')
            if raw:
                f = partner._fields.get('patient_type')
                if f and f.type == 'selection' and isinstance(f.selection, list):
                    for k, lbl in f.selection:
                        if k == raw:
                            patient_type = lbl
                            break
                else:
                    patient_type = raw
        patient_source = ''
        if partner and 'patient_source_id' in partner._fields and partner.patient_source_id:
            patient_source = partner.patient_source_id.name
        source_category = self._safe(partner, 'source_category')

        audiologist_name = ''
        sale_orders = self._get_related_sale_orders(pay)
        for so in sale_orders:
            if 'audiologist_id' in so._fields and so.audiologist_id:
                audiologist_name = so.audiologist_id.name
                break

        receipt_category = self._pick_receipt_category(pay)

        mode = self._safe(pay, 'payment_mode')
        payment_mode_label = self._label(pay, 'payment_mode')

        sub_mode = ''
        if mode == 'POS':
            sub_mode = self._label(pay, 'sub_mode_pos')
        elif mode == 'Online':
            sub_mode = self._label(pay, 'sub_mode_online')
        elif mode == 'EMI':
            sub_mode = self._label(pay, 'sub_mode_emi')

        pay_type = ''
        sm_pos = self._safe(pay, 'sub_mode_pos')
        if sm_pos == 'UPI':
            pay_type = self._label(pay, 'pay_type_upi')
        elif sm_pos in ('Credit_Card', 'Debit_Card'):
            pay_type = self._label(pay, 'pay_type_card')
        elif sm_pos == 'Pay_by_Link':
            pay_type = self._label(pay, 'pay_type_link')

        clinic = self._pick_clinic(pay)
        clinic_name = clinic.name if clinic else ''
        cost_centre = (self._safe(clinic, 'cost_centre') or clinic_name) if clinic else ''
        region = (self._safe(clinic, 'region')) if clinic else ''
        clinic_type = ''
        if clinic and 'clinic_type' in clinic._fields:
            f = clinic._fields['clinic_type']
            raw = clinic.clinic_type or ''
            if f.type == 'selection' and isinstance(f.selection, list):
                for k, lbl in f.selection:
                    if k == raw:
                        clinic_type = lbl
                        break
            else:
                clinic_type = raw
        area_manager_name = ''
        if clinic and 'area_manager_id' in clinic._fields and clinic.area_manager_id:
            area_manager_name = clinic.area_manager_id.name

        sales_person = ''
        for so in sale_orders:
            if 'user_id' in so._fields and so.user_id:
                sales_person = so.user_id.name
                break
        if not sales_person and 'user_id' in pay._fields and pay.user_id:
            sales_person = pay.user_id.name

        receipt_date = None
        for f in ('payment_date', 'date'):
            if f in pay._fields and pay[f]:
                receipt_date = pay[f]
                break

        is_cash = bool(getattr(pay, 'is_cash_payment', False))
        deposit_state = getattr(pay, 'cash_deposit_state', 'unreconciled')

        pending_cash = 0.0
        if is_cash and deposit_state != 'reconciled':
            pending_cash = pay.amount or 0.0

        pending_digital = 0.0
        if (not is_cash) and pay.state != 'paid':
            pending_digital = pay.amount or 0.0

        return {
            'receipt_date': receipt_date,
            'audiologist_name': audiologist_name,
            'patient_id': patient_id,
            'patient_name': patient_name,
            'patient_type': patient_type,
            'patient_source': patient_source,
            'source_category': source_category,
            'receipt_category': receipt_category,
            'amount': pay.amount or 0.0,
            'payment_mode': payment_mode_label,
            'sub_mode': sub_mode,
            'pay_type': pay_type,
            'reference_no': self._safe(pay, 'reference_no'),
            'clinic_name': clinic_name,
            'cost_centre': cost_centre,
            'region': region,
            'sales_person': sales_person,
            'clinic_type': clinic_type,
            'invoice_number': self._get_invoice_numbers(pay),
            'area_manager_name': area_manager_name,
            'pending_cash_amount': pending_cash,
            'pending_digital_amount': pending_digital,
        }

    # ------------------------------------------------------------------
    # FORMAT BUILDER
    # ------------------------------------------------------------------
    def _build_excel_formats(self, wb):
        return {
            'title': wb.add_format({'bold': True, 'font_size': 14, 'align': 'center',
                                    'valign': 'vcenter', 'bg_color': '#1F4E78',
                                    'font_color': 'white', 'border': 1}),
            'header': wb.add_format({'bold': True, 'bg_color': '#D9E1F2', 'border': 1,
                                     'align': 'center', 'valign': 'vcenter', 'text_wrap': True}),
            'cell': wb.add_format({'border': 1, 'valign': 'vcenter', 'text_wrap': True}),
            'num': wb.add_format({'border': 1, 'num_format': '#,##0.00', 'valign': 'vcenter'}),
            'date': wb.add_format({'border': 1, 'num_format': 'yyyy-mm-dd', 'valign': 'vcenter'}),
            'clinic_hdr': wb.add_format({'bold': True, 'bg_color': '#FCE4D6', 'border': 1}),
            'clinic_total': wb.add_format({'bold': True, 'bg_color': '#FFF2CC',
                                           'border': 1, 'num_format': '#,##0.00'}),
            'am_total': wb.add_format({'bold': True, 'bg_color': '#E2EFDA',
                                       'border': 1, 'num_format': '#,##0.00'}),
            'region_total': wb.add_format({'bold': True, 'bg_color': '#9BC2E6',
                                           'border': 1, 'num_format': '#,##0.00'}),
            'grand': wb.add_format({'bold': True, 'bg_color': '#1F4E78',
                                    'font_color': 'white', 'border': 1,
                                    'num_format': '#,##0.00'}),
        }

    # ------------------------------------------------------------------
    # WRITE ONE SHEET TO WORKBOOK (REUSED)
    # ------------------------------------------------------------------
    def _write_sheet_to_workbook(self, wb, sheet_name, tree, formats):
        ws = wb.add_worksheet(sheet_name)

        fmt_title = formats['title']
        fmt_header = formats['header']
        fmt_cell = formats['cell']
        fmt_num = formats['num']
        fmt_date = formats['date']
        fmt_clinic_hdr = formats['clinic_hdr']
        fmt_clinic_total = formats['clinic_total']
        fmt_am_total = formats['am_total']
        fmt_region_total = formats['region_total']
        fmt_grand = formats['grand']

        columns = [
            ('Receipt Date',      12, 'receipt_date'),
            ('Audiologist Name',  22, 'audiologist_name'),
            ('Patient ID',        14, 'patient_id'),
            ('Patient Name',      24, 'patient_name'),
            ('Patient Type',      12, 'patient_type'),
            ('Patient Source',    16, 'patient_source'),
            ('Source Category',   16, 'source_category'),
            ('Receipt Category',  18, 'receipt_category'),
            ('Payment Mode',      12, 'payment_mode'),
            ('Sub Mode',          14, 'sub_mode'),
            ('Pay Type',          12, 'pay_type'),
            ('Reference No',      16, 'reference_no'),
            ('Clinic Name',       22, 'clinic_name'),
            ('Cost Centre',       18, 'cost_centre'),
            ('Region',            14, 'region'),
            ('Sales Person',      18, 'sales_person'),
            ('Type of Clinic',    14, 'clinic_type'),
            ('Invoice Number',    18, 'invoice_number'),
            ('Amount',            14, 'amount'),
            ('Pending Cash at Clinic (Rs.)',                20, 'pending_cash_amount'),
            ('Digital Payments Pending Verification (Rs.)', 28, 'pending_digital_amount'),
        ]
        for c, (_h, w, _k) in enumerate(columns):
            ws.set_column(c, c, w)
        ws.set_row(0, 24)

        last_col = len(columns) - 1

        ws.merge_range(0, 0, 0, last_col,
                       'Payment Details (%s to %s)' % (self.date_from, self.date_to),
                       fmt_title)
        for c, (h, _w, _k) in enumerate(columns):
            ws.write(1, c, h, fmt_header)
        ws.freeze_panes(2, 0)

        row = 2
        grand_total = grand_pc = grand_pd = 0.0
        NUM_KEYS = ('amount', 'pending_cash_amount', 'pending_digital_amount')

        def _write_total(total_label, fmt, t_amount, t_pc, t_pd):
            nonlocal row
            ws.write(row, 0, total_label, fmt)
            for c in range(1, last_col + 1):
                key = columns[c][2]
                if key == 'amount':
                    ws.write_number(row, c, t_amount, fmt)
                elif key == 'pending_cash_amount':
                    ws.write_number(row, c, t_pc, fmt)
                elif key == 'pending_digital_amount':
                    ws.write_number(row, c, t_pd, fmt)
                else:
                    ws.write_blank(row, c, None, fmt)
            row += 1

        for region, ams in tree.items():
            region_total = region_pc = region_pd = 0.0
            for am, clinics in ams.items():
                am_total = am_pc = am_pd = 0.0
                for clinic, rows in clinics.items():
                    clinic_total = clinic_pc = clinic_pd = 0.0
                    ws.merge_range(row, 0, row, last_col,
                                   'Clinic: %s  (AM: %s | Region: %s)' % (clinic, am, region),
                                   fmt_clinic_hdr)
                    row += 1
                    for r in rows:
                        for c, (_h, _w, key) in enumerate(columns):
                            val = r.get(key)
                            if key in NUM_KEYS:
                                ws.write_number(row, c, val or 0.0, fmt_num)
                            elif key == 'receipt_date':
                                if val:
                                    ws.write_datetime(row, c,
                                                      datetime.combine(val, time()),
                                                      fmt_date)
                                else:
                                    ws.write_blank(row, c, None, fmt_cell)
                            else:
                                ws.write(row, c, val or '', fmt_cell)
                        clinic_total += r.get('amount') or 0.0
                        clinic_pc += r.get('pending_cash_amount') or 0.0
                        clinic_pd += r.get('pending_digital_amount') or 0.0
                        row += 1

                    _write_total('Clinic Total', fmt_clinic_total,
                                 clinic_total, clinic_pc, clinic_pd)
                    am_total += clinic_total
                    am_pc += clinic_pc
                    am_pd += clinic_pd

                _write_total('AM Total: %s' % am, fmt_am_total,
                             am_total, am_pc, am_pd)
                region_total += am_total
                region_pc += am_pc
                region_pd += am_pd

            _write_total('Region Total: %s' % region, fmt_region_total,
                         region_total, region_pc, region_pd)
            grand_total += region_total
            grand_pc += region_pc
            grand_pd += region_pd

        _write_total('GRAND TOTAL', fmt_grand, grand_total, grand_pc, grand_pd)

    # ------------------------------------------------------------------
    # NEW: ALL REPORT TYPES IN ONE WORKBOOK + EMAIL (NO CUSTOM)
    # ------------------------------------------------------------------
    def action_generate_all_reports_and_email(self):
        if not self:
            today = fields.Date.today()
            self = self.create({
                'date_from': date(today.year, 1, 1),
                'date_to': today,
                'report_type': 'ytd',
                'file_name': 'CDT_Journey_Report',
            })
        self.ensure_one()
        if not xlsxwriter:
            raise ValidationError(_('xlsxwriter library is not installed.'))

        all_types = [
            ('ytd', 'YTD'),
            ('mtd', 'MTD'),
            ('wtd', 'WTD'),
            ('yday', 'YDAY'),
        ]

        output = io.BytesIO()
        wb = xlsxwriter.Workbook(output, {'in_memory': True})
        formats = self._build_excel_formats(wb)

        original_from, original_to = self.date_from, self.date_to
        sheets_written = 0

        for rtype, sheet_name in all_types:
            d_from, d_to = self._compute_date_range_for_type(rtype)
            if not d_from or not d_to or d_from > d_to:
                continue

            self.date_from, self.date_to = d_from, d_to
            tree = self._collect_data()
            if not tree:
                continue

            self._write_sheet_to_workbook(wb, sheet_name, tree, formats)
            sheets_written += 1

        self.date_from, self.date_to = original_from, original_to

        if not sheets_written:
            raise ValidationError(_('No payment records found for any of the report periods.'))

        wb.close()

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
            'Samit Verma <Samit.verma@resonnocare.com>','Subhash Jha <subhash.jha@resonnocare.com>', 
            'Nisheta Malhotra <Nisheta.Malhotra@resonnocare.com>',
            'Akhil Darbari <Akhil.Darbari@resonnocare.com>', 
            'Vikas Jha <Vikas.jha@resonnocare.com>', 
            'Gaurav Kuthiala <Gaurav.kuthiala@resonnocare.com>'
        ]
        company = self.env.company
        email_from = company.email_formatted or company.email or company.partner_id.email or ''
        if not email_from:
            email_from = self.env.user.email_formatted or 'no-reply@yourcompany.com'
        subject = f"Payment Details Report - {file_name}"
        body = (
            "<p>Hello,</p>"
            "<p>Please find attached the consolidated Payment Details Report "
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
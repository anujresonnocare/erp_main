# -*- coding: utf-8 -*-

from odoo import models, fields, api, _
from odoo.exceptions import ValidationError
from datetime import date, datetime, time
import base64
import io
import logging

_logger = logging.getLogger(__name__)

try:
    import xlsxwriter
except ImportError:
    xlsxwriter = None


# Mapping from the payment model's sub_mode / pay_type to a single display value
PAY_TYPE_LABEL = {
    'Mastercard': 'Mastercard', 'VISA': 'VISA', 'Rupay': 'Rupay',
    'Maestro': 'Maestro', 'Diners': 'Diners', 'Amex': 'Amex',
    'DQR': 'DQR', 'SQR': 'SQR', 'Card': 'Card',
}


class PaymentDetailsExcelWizard(models.TransientModel):
    _name = 'payment.details.excel.wizard'
    _description = 'Payment Details Excel Export Wizard'

    # ================================================================
    # FILTERS
    # ================================================================
    date_from = fields.Date(string='Receipt Date From', required=True)
    date_to = fields.Date(string='Receipt Date To', required=True)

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
        help='Leave empty to export all clinics.'
    )
    region_filter = fields.Char(
        string='Region', help='Leave empty for all regions.'
    )

    # ================================================================
    # DEFAULTS
    # ================================================================
    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        today = fields.Date.today()
        res.setdefault('date_from', date(today.year, 1, 1))
        res.setdefault('date_to', today)
        res.setdefault('payment_mode_filter', 'all')
        return res

    # ================================================================
    # EXPORT ACTION
    # ================================================================
    def action_export_excel(self):
        self.ensure_one()
        if not xlsxwriter:
            raise ValidationError(
                _('xlsxwriter library is not installed. Please install it.')
            )

        tree = self._collect_data()
        if not tree:
            raise ValidationError(
                _('No payment records found for the selected criteria.')
            )

        file_content = self._generate_excel(tree)
        filename = 'Payment_Details_%s_%s.xlsx' % (
            self.date_from.strftime('%Y%m%d'),
            self.date_to.strftime('%Y%m%d'),
        )

        attachment = self.env['ir.attachment'].create({
            'name': filename,
            'type': 'binary',
            'datas': base64.b64encode(file_content),
            'mimetype': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        })
        return {
            'type': 'ir.actions.act_url',
            'url': '/web/content/%s?download=true' % attachment.id,
            'target': 'self',
        }

    # ================================================================
    # DATA COLLECTION
    # ================================================================
    def _get_payment_domain(self):
        """Domain on the payment model (adjust model name if needed)."""
        domain = [
            ('payment_date', '>=', self.date_from),
            ('payment_date', '<=', self.date_to),
        ]
        if self.payment_mode_filter != 'all':
            domain.append(('payment_mode', '=', self.payment_mode_filter))
        if self.clinic_ids:
            domain.append(('clinic_id', 'in', self.clinic_ids.ids))
        if self.region_filter:
            domain.append(('region', 'ilike', self.region_filter))
        return domain

    def _collect_data(self):
        """
        Pull payment records and build a nested tree:
        region -> area_manager -> clinic -> [rows]

        The model is taken from `self._get_payment_model()`.
        """
        payment_model = self._get_payment_model()
        records = payment_model.search(self._get_payment_domain())
        if not records:
            return {}

        tree = {}
        for rec in records:
            row = self._build_row(rec)
            region = row.get('region') or 'Unassigned Region'
            am = row.get('area_manager_name') or 'Unassigned AM'
            clinic = row.get('clinic_name') or 'Unassigned Clinic'
            tree.setdefault(region, {}).setdefault(am, {}).setdefault(
                clinic, []
            ).append(row)

        # Sort
        sorted_tree = {}
        for region in sorted(tree.keys()):
            sorted_tree[region] = {}
            for am in sorted(tree[region].keys()):
                sorted_tree[region][am] = {}
                for clinic in sorted(tree[region][am].keys()):
                    rows = sorted(
                        tree[region][am][clinic],
                        key=lambda r: (
                            r.get('receipt_date') or date.min,
                            r.get('patient_name') or '',
                        ),
                    )
                    sorted_tree[region][am][clinic] = rows
        return sorted_tree

    def _get_payment_model(self):
        """
        The wizard works on the payment model you already have.
        Change the model name here if yours differs.
        Default assumption: 'payment.details.report'
        """
        return self.env['payment.details.report']

    # ================================================================
    # ROW BUILDER — matches the exact columns requested
    # ================================================================
    def _build_row(self, rec):
        """Map a payment record to the requested column set."""

        # ---------------- Patient info ----------------
        patient = rec.partner_id
        patient_id = patient.ref if patient else ''
        patient_name = patient.name if patient else ''

        # Patient type / source / source category — pulled from patient
        # or appointment if those fields exist; safe fallbacks otherwise.
        patient_type = ''
        patient_source = ''
        source_category = ''
        if patient:
            patient_type = getattr(patient, 'patient_type', '') or ''
            patient_source = getattr(patient, 'patient_source', '') or ''
            source_category = getattr(patient, 'source_category', '') or ''

        # ---------------- Audiologist ----------------
        audiologist_name = ''
        sale_order = rec.sale_order_id
        if sale_order and 'audiologist_id' in sale_order._fields and sale_order.audiologist_id:
            audiologist_name = sale_order.audiologist_id.name

        # ---------------- Receipt category ----------------
        receipt_category = ''
        if 'receipt_category' in rec._fields:
            raw = rec.receipt_category or ''
            if raw and hasattr(rec, '_fields') and 'receipt_category' in rec._fields:
                sel = rec._fields['receipt_category'].selection
                if isinstance(sel, list):
                    for key, label in sel:
                        if key == raw:
                            receipt_category = label
                            break
                else:
                    receipt_category = raw
            else:
                receipt_category = raw

        # ---------------- Sub mode (single display) ----------------
        sub_mode = ''
        if rec.payment_mode == 'POS':
            sub_mode = rec.sub_mode_pos or ''
        elif rec.payment_mode == 'Online':
            sub_mode = rec.sub_mode_online or ''
        elif rec.payment_mode == 'EMI':
            sub_mode = rec.sub_mode_emi or ''

        # ---------------- Pay type (single display) ----------------
        pay_type = ''
        if rec.sub_mode_pos == 'UPI' and rec.pay_type_upi:
            pay_type = rec.pay_type_upi
        elif rec.sub_mode_pos in ('Credit_Card', 'Debit_Card') and rec.pay_type_card:
            pay_type = rec.pay_type_card
        elif rec.sub_mode_pos == 'Pay_by_Link' and rec.pay_type_link:
            pay_type = rec.pay_type_link

        # ---------------- Invoice number ----------------
        invoice_number = ''
        if 'invoice_id' in rec._fields and rec.invoice_id:
            invoice_number = rec.invoice_id.name
        elif sale_order and 'invoice_ids' in sale_order._fields and sale_order.invoice_ids:
            invoice_number = sale_order.invoice_ids[0].name

        # ---------------- Sales person ----------------
        sales_person = ''
        if sale_order and sale_order.user_id:
            sales_person = sale_order.user_id.name
        elif 'user_id' in rec._fields and rec.user_id:
            sales_person = rec.user_id.name

        # ---------------- Payment mode display ----------------
        payment_mode_label = rec.payment_mode or ''
        if 'payment_mode' in rec._fields:
            sel = rec._fields['payment_mode'].selection
            if isinstance(sel, list):
                for key, label in sel:
                    if key == rec.payment_mode:
                        payment_mode_label = label
                        break

        # ---------------- Clinic info ----------------
        clinic = rec.clinic_id
        clinic_name = clinic.name if clinic else ''
        cost_centre = ''
        if clinic:
            cost_centre = getattr(clinic, 'cost_centre', '') or clinic.name or ''
        region = (clinic.region if clinic else '') or ''
        area_manager_name = ''
        if clinic and clinic.area_manager_id:
            area_manager_name = clinic.area_manager_id.name
        clinic_type = ''
        if clinic and 'clinic_type' in clinic._fields:
            ct = clinic.clinic_type or ''
            sel = clinic._fields['clinic_type'].selection
            if isinstance(sel, list):
                for key, label in sel:
                    if key == ct:
                        clinic_type = label
                        break
            else:
                clinic_type = ct

        return {
            'receipt_date': rec.payment_date,
            'audiologist_name': audiologist_name,
            'patient_id': patient_id,
            'patient_name': patient_name,
            'patient_type': patient_type,
            'patient_source': patient_source,
            'source_category': source_category,
            'receipt_category': receipt_category,
            'amount': rec.amount or 0.0,
            'payment_mode': payment_mode_label,
            'sub_mode': sub_mode,
            'pay_type': pay_type,
            'reference_no': rec.reference_no or '',
            'clinic_name': clinic_name,
            'cost_centre': cost_centre,
            'region': region,
            'sales_person': sales_person,
            'clinic_type': clinic_type,
            'invoice_number': invoice_number,
            # internal
            'area_manager_name': area_manager_name,
            'currency': rec.currency_id.name if rec.currency_id else '',
        }

    # ================================================================
    # EXCEL GENERATION
    # ================================================================
    def _generate_excel(self, tree):
        output = io.BytesIO()
        wb = xlsxwriter.Workbook(output, {'in_memory': True})
        ws = wb.add_worksheet('Payment Details')

        # -------------------- Formats --------------------
        fmt_title = wb.add_format({
            'bold': True, 'font_size': 14, 'align': 'center',
            'valign': 'vcenter', 'bg_color': '#1F4E78',
            'font_color': 'white', 'border': 1,
        })
        fmt_header = wb.add_format({
            'bold': True, 'bg_color': '#D9E1F2', 'border': 1,
            'align': 'center', 'valign': 'vcenter', 'text_wrap': True,
        })
        fmt_cell = wb.add_format({'border': 1, 'valign': 'vcenter', 'text_wrap': True})
        fmt_num = wb.add_format({'border': 1, 'num_format': '#,##0.00', 'valign': 'vcenter'})
        fmt_date = wb.add_format({'border': 1, 'num_format': 'yyyy-mm-dd', 'valign': 'vcenter'})

        fmt_clinic_hdr = wb.add_format({'bold': True, 'bg_color': '#FCE4D6', 'border': 1})
        fmt_clinic_total = wb.add_format({'bold': True, 'bg_color': '#FFF2CC',
                                          'border': 1, 'num_format': '#,##0.00'})
        fmt_am_hdr = wb.add_format({'bold': True, 'bg_color': '#C6E0B4', 'border': 1})
        fmt_am_total = wb.add_format({'bold': True, 'bg_color': '#E2EFDA',
                                      'border': 1, 'num_format': '#,##0.00'})
        fmt_region_hdr = wb.add_format({'bold': True, 'bg_color': '#BDD7EE', 'border': 1})
        fmt_region_total = wb.add_format({'bold': True, 'bg_color': '#9BC2E6',
                                          'border': 1, 'num_format': '#,##0.00'})
        fmt_grand = wb.add_format({'bold': True, 'bg_color': '#1F4E78',
                                   'font_color': 'white', 'border': 1,
                                   'num_format': '#,##0.00'})

        # -------------------- Columns (exactly as requested) --------------------
        columns = [
            ('Receipt Date',       12, 'receipt_date'),
            ('Audiologist Name',   22, 'audiologist_name'),
            ('Patient ID',         14, 'patient_id'),
            ('Patient Name',       24, 'patient_name'),
            ('Patient Type',       12, 'patient_type'),
            ('Patient Source',     16, 'patient_source'),
            ('Source Category',    16, 'source_category'),
            ('Receipt Category',   16, 'receipt_category'),
            ('Amount',             14, 'amount'),
            ('Payment Mode',       12, 'payment_mode'),
            ('Sub Mode',           14, 'sub_mode'),
            ('Pay Type',           12, 'pay_type'),
            ('Reference No',       16, 'reference_no'),
            ('Clinic Name',        22, 'clinic_name'),
            ('Cost Centre',        18, 'cost_centre'),
            ('Region',             14, 'region'),
            ('Sales Person',       18, 'sales_person'),
            ('Type of Clinic',     14, 'clinic_type'),
            ('Invoice Number',     16, 'invoice_number'),
        ]
        for c, (h, w, _k) in enumerate(columns):
            ws.set_column(c, c, w)
        ws.set_row(0, 24)

        last_col = len(columns) - 1
        amount_col = None
        for c, (_h, _w, k) in enumerate(columns):
            if k == 'amount':
                amount_col = c
                break

        # -------------------- Title & header --------------------
        ws.merge_range(
            0, 0, 0, last_col,
            'Payment Details (%s to %s)' % (self.date_from, self.date_to),
            fmt_title,
        )
        header_row = 1
        for c, (h, _w, _k) in enumerate(columns):
            ws.write(header_row, c, h, fmt_header)
        ws.freeze_panes(header_row + 1, 0)

        row = header_row + 1
        grand_total = 0.0

        # -------------------- Data --------------------
        for region, ams in tree.items():
            region_total = 0.0
            for am, clinics in ams.items():
                am_total = 0.0
                for clinic, rows in clinics.items():
                    clinic_total = 0.0

                    ws.merge_range(
                        row, 0, row, last_col,
                        'Clinic: %s  (AM: %s | Region: %s)' % (clinic, am, region),
                        fmt_clinic_hdr,
                    )
                    row += 1

                    for r in rows:
                        for c, (_h, _w, key) in enumerate(columns):
                            val = r.get(key)
                            if key == 'amount':
                                ws.write_number(row, c, val or 0.0, fmt_num)
                            elif key == 'receipt_date':
                                if val:
                                    ws.write_datetime(
                                        row, c,
                                        datetime.combine(val, time()),
                                        fmt_date,
                                    )
                                else:
                                    ws.write_blank(row, c, None, fmt_cell)
                            else:
                                ws.write(row, c, val or '', fmt_cell)
                        clinic_total += r.get('amount') or 0.0
                        row += 1

                    # Clinic total
                    ws.write(row, 0, 'Clinic Total', fmt_clinic_total)
                    for c in range(1, last_col + 1):
                        if c == amount_col:
                            ws.write_number(row, c, clinic_total, fmt_clinic_total)
                        else:
                            ws.write_blank(row, c, None, fmt_clinic_total)
                    row += 1
                    am_total += clinic_total

                # Area Manager total
                ws.write(row, 0, 'AM Total: %s' % am, fmt_am_total)
                for c in range(1, last_col + 1):
                    if c == amount_col:
                        ws.write_number(row, c, am_total, fmt_am_total)
                    else:
                        ws.write_blank(row, c, None, fmt_am_total)
                row += 1
                region_total += am_total

            # Region total
            ws.write(row, 0, 'Region Total: %s' % region, fmt_region_total)
            for c in range(1, last_col + 1):
                if c == amount_col:
                    ws.write_number(row, c, region_total, fmt_region_total)
                else:
                    ws.write_blank(row, c, None, fmt_region_total)
            row += 1
            grand_total += region_total

        # -------------------- Grand total --------------------
        ws.write(row, 0, 'GRAND TOTAL', fmt_grand)
        for c in range(1, last_col + 1):
            if c == amount_col:
                ws.write_number(row, c, grand_total, fmt_grand)
            else:
                ws.write_blank(row, c, None, fmt_grand)

        wb.close()
        return output.getvalue()
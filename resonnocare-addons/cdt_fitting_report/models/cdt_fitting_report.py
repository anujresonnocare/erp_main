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


class CdtFittingReportExcelWizard(models.TransientModel):
    _name = 'cdt.fitting.report.excel.wizard'
    _description = 'CDT Fitting Report Excel Export Wizard'

    date_from = fields.Date(string='Date From', required=True)
    date_to = fields.Date(string='Date To', required=True)
    report_type = fields.Selection([
        ('ytd', 'Year to Date'),
        ('mtd', 'Month to Date'),
        ('wtd', 'Week to Date'),
        ('yday', 'Yesterday'),
        ('custom', 'Custom Range'),
    ], string='Report Type', default='custom', required=True)

    # Device sales and cancellations are ON by default
    include_device_sale = fields.Boolean(
        string='Include Device Sales', default=True
    )
    include_cancellation = fields.Boolean(
        string='Include Order Cancellations', default=True
    )

    # ------------------------------------------------------------------
    # DEFAULTS
    # ------------------------------------------------------------------
    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        today = fields.Date.today()
        report_type = res.get('report_type') or 'ytd'
        if report_type == 'ytd':
            res.setdefault('date_from', date(today.year, 1, 1))
            res.setdefault('date_to', today)
        elif report_type == 'mtd':
            res.setdefault('date_from', date(today.year, today.month, 1))
            res.setdefault('date_to', today)
        elif report_type == 'wtd':
            monday = today - relativedelta(days=today.weekday())
            res.setdefault('date_from', monday)
            res.setdefault('date_to', today)
        elif report_type == 'yday':
            yesterday = today - relativedelta(days=1)
            res.setdefault('date_from', yesterday)
            res.setdefault('date_to', yesterday)
        res.setdefault('include_device_sale', True)
        res.setdefault('include_cancellation', True)
        return res

    # ------------------------------------------------------------------
    # EXPORT ENTRY POINT
    # ------------------------------------------------------------------
    def action_export_excel(self):
        self.ensure_one()
        if not xlsxwriter:
            raise ValidationError(
                _('xlsxwriter library is not installed. Please install it.')
            )

        data = self._collect_report_data()
        if not data:
            raise ValidationError(_('No data found for the selected criteria.'))

        file_content = self._generate_excel(data)
        filename = 'CDT_Fitting_Report_%s_%s.xlsx' % (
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

    # ------------------------------------------------------------------
    # DATA COLLECTION
    # ------------------------------------------------------------------
    def _collect_report_data(self):
        fitting_entries = self._get_fitting_entries()

        device_entries = []
        if self.include_device_sale:
            device_entries = self._get_device_sale_entries()

        cancellation_entries = []
        if self.include_cancellation:
            cancellation_entries = self._get_cancellation_entries()

        all_entries = fitting_entries + device_entries + cancellation_entries
        tree = self._build_grouped_tree(all_entries)
        return tree

    def _get_fitting_entries(self):
        report_model = self.env['cdt.fitting.report']
        fitting_type = self.env['resonnocare.appointment.type'].search(
            [('name', 'ilike', 'fitting')], limit=1
        )
        if not fitting_type:
            raise ValidationError(_('Fitting appointment type not found.'))

        appointments = self.env['resonnocare.appointment'].search([
            ('appointment_date', '>=', self.date_from),
            ('appointment_date', '<=', self.date_to),
            ('status', 'not in', ['cancelled', 'no_show']),
            ('appointment_type_id', '=', fitting_type.id),
        ])

        entries = []
        processed_so = set()
        for appt in appointments:
            so = appt.sale_order_id
            if not so or so.id in processed_so:
                continue
            processed_so.add(so.id)

            ha_lines = so.order_line.filtered(
                lambda l: l.product_id
                and l.product_id.type in ['consu', 'service', 'combo']
                and l.product_id.product_tmpl_id.item_type == 'ha'
            )
            if not ha_lines:
                continue

            serials = report_model._get_serial_numbers_from_sale_order(so)
            base_vals = report_model._compute_fitting_metrics(
                appt, so, '', ha_lines
            )

            if serials:
                for sn in serials:
                    row = dict(base_vals)
                    row['serial_numbers'] = sn
                    row['entry_type'] = 'Fitting'
                    entries.append(row)
            else:
                row = dict(base_vals)
                row['serial_numbers'] = ''
                row['entry_type'] = 'Fitting'
                entries.append(row)
        return entries

    def _get_device_sale_entries(self):
        report_model = self.env['cdt.fitting.report']
        fitting_type = self.env['resonnocare.appointment.type'].search(
            [('name', 'ilike', 'fitting')], limit=1
        )
        fitting_sos = self.env['resonnocare.appointment'].search([
            ('appointment_date', '>=', self.date_from),
            ('appointment_date', '<=', self.date_to),
            ('appointment_type_id', '=', fitting_type.id),
        ]).mapped('sale_order_id').ids

        sos = self.env['sale.order'].search([
            ('date_order', '>=', self.date_from),
            ('date_order', '<=', self.date_to),
            ('state', 'in', ['sale', 'done']),
            ('id', 'not in', fitting_sos),
        ])

        entries = []
        for so in sos:
            ha_lines = so.order_line.filtered(
                lambda l: l.product_id
                and l.product_id.type in ['consu', 'service', 'combo']
                and l.product_id.product_tmpl_id.item_type == 'ha'
            )
            if not ha_lines:
                continue
            clinic = self._get_so_clinic(so)
            if not clinic:
                continue
            serials = report_model._get_serial_numbers_from_sale_order(so)
            row = self._build_device_sale_row(so, clinic, ha_lines, serials)
            entries.append(row)
        return entries

    def _get_cancellation_entries(self):
        entries = []
        entries += self._get_cancelled_sale_orders()
        entries += self._get_cancelled_appointments()
        return entries

    def _get_cancelled_sale_orders(self):
        sos = self.env['sale.order'].search([
            ('date_order', '>=', self.date_from),
            ('date_order', '<=', self.date_to),
            ('state', '=', 'cancel'),
        ])

        entries = []
        for so in sos:
            clinic = self._get_so_clinic(so)
            if not clinic:
                continue
            ha_lines = so.order_line.filtered(
                lambda l: l.product_id
                and l.product_id.product_tmpl_id.item_type == 'ha'
            )
            if not ha_lines:
                continue
            row = self._build_device_sale_row(so, clinic, ha_lines, [])
            row['entry_type'] = 'Cancellation'
            row['status'] = 'cancelled'
            entries.append(row)
        return entries

    def _get_cancelled_appointments(self):
        report_model = self.env['cdt.fitting.report']
        fitting_type = self.env['resonnocare.appointment.type'].search(
            [('name', 'ilike', 'fitting')], limit=1
        )
        if not fitting_type:
            return []

        appts = self.env['resonnocare.appointment'].search([
            ('appointment_date', '>=', self.date_from),
            ('appointment_date', '<=', self.date_to),
            ('appointment_type_id', '=', fitting_type.id),
            ('status', 'in', ['cancelled', 'no_show']),
        ])

        entries = []
        processed_so = set()
        for appt in appts:
            so = appt.sale_order_id
            if not so or so.id in processed_so:
                continue
            processed_so.add(so.id)

            ha_lines = so.order_line.filtered(
                lambda l: l.product_id
                and l.product_id.product_tmpl_id.item_type == 'ha'
            )
            if not ha_lines:
                continue

            clinic = appt.clinic_id
            if not clinic:
                continue

            row = self._build_device_sale_row(so, clinic, ha_lines, [])
            row['entry_type'] = 'Appointment Cancelled'
            row['status'] = appt.status
            entries.append(row)
        return entries

    # ------------------------------------------------------------------
    # CLINIC RESOLUTION
    # ------------------------------------------------------------------
    def _get_so_clinic(self, so):
        """Return the clinic record linked to a sale order, or False."""
        for fname in ('clinic_id', 'x_clinic_id', 'clinic'):
            if fname in so._fields:
                val = so[fname]
                if val:
                    return val
        partner = so.partner_id
        if partner:
            for fname in ('clinic_id', 'x_clinic_id'):
                if fname in partner._fields:
                    val = partner[fname]
                    if val:
                        return val
        return False

    # ------------------------------------------------------------------
    # ROW BUILDER
    # ------------------------------------------------------------------
    def _build_device_sale_row(self, so, clinic, ha_lines, serials):
        product_names = []
        total_qty = 0
        total_unit = 0.0
        total_disc_pct = 0.0
        total_disc_amt = 0.0
        total_sub = 0.0
        total_gross = 0.0
        total_recv = 0.0
        for line in ha_lines:
            product_names.append(line.product_id.name or 'Hearing Aid')
            qty = int(line.product_uom_qty) if line.product_uom_qty else 1
            total_qty += qty
            unit = line.price_unit or line.product_id.lst_price or 0.0
            total_unit += unit * qty
            disc_pct = line.discount or 0.0
            sub = unit * qty
            disc_amt = sub * (disc_pct / 100)
            total_disc_pct += disc_pct
            total_disc_amt += disc_amt
            total_sub += sub - disc_amt
            total_gross += sub
            total_recv += sub - disc_amt

        n = max(len(ha_lines), 1)
        return {
            'clinic_id': clinic.id,
            'clinic_name': clinic.name,
            'region': clinic.region,
            'area_manager_id': clinic.area_manager_id.id if clinic.area_manager_id else False,
            'area_manager_name': clinic.area_manager_id.name if clinic.area_manager_id else '',
            'clinic_type': clinic.clinic_type,
            'cost_centre': clinic.name,
            'fitting_date': so.date_order.date() if so.date_order else False,
            'client_name': so.partner_id.name if so.partner_id else '',
            'client_code': so.partner_id.ref if so.partner_id else '',
            'client_type': '',
            'audiologist_name': '',
            'equipment_type': ', '.join(product_names) if product_names else 'Hearing Aid',
            'quantity': total_qty,
            'unit_price': total_unit / n,
            'discount': total_disc_pct / n,
            'discount_amount': total_disc_amt,
            'subtotal': total_sub,
            'gross': total_gross,
            'total_amt_receivable': total_recv,
            'weekly_target': self.env['cdt.fitting.report']._get_weekly_target(clinic),
            'serial_numbers': serials[0] if serials else '',
            'status': so.state,
            'entry_type': 'Device Sale',
        }

    # ------------------------------------------------------------------
    # GROUPING
    # ------------------------------------------------------------------
    def _build_grouped_tree(self, entries):
        tree = {}
        for e in entries:
            region = e.get('region') or 'Unassigned Region'
            am_name = e.get('area_manager_name') or 'Unassigned AM'
            clinic_name = e.get('clinic_name') or 'Unassigned Clinic'
            tree.setdefault(region, {}).setdefault(am_name, {}).setdefault(
                clinic_name, []
            ).append(e)

        sorted_tree = {}
        for region in sorted(tree.keys()):
            sorted_tree[region] = {}
            for am in sorted(tree[region].keys()):
                sorted_tree[region][am] = {}
                for clinic in sorted(tree[region][am].keys()):
                    rows = sorted(
                        tree[region][am][clinic],
                        key=lambda r: (
                            r.get('fitting_date') or date.min,
                            r.get('client_name') or ''
                        ),
                    )
                    sorted_tree[region][am][clinic] = rows
        return sorted_tree

    # ------------------------------------------------------------------
    # EXCEL GENERATION
    # ------------------------------------------------------------------
    def _generate_excel(self, tree):
        output = io.BytesIO()
        wb = xlsxwriter.Workbook(output, {'in_memory': True})
        ws = wb.add_worksheet('CDT Fitting Report')

        # Formats
        fmt_title = wb.add_format({
            'bold': True, 'font_size': 14, 'align': 'center', 'valign': 'vcenter',
            'bg_color': '#1F4E78', 'font_color': 'white', 'border': 1,
        })
        fmt_header = wb.add_format({
            'bold': True, 'bg_color': '#D9E1F2', 'border': 1,
            'align': 'center', 'valign': 'vcenter', 'text_wrap': True,
        })
        fmt_cell = wb.add_format({'border': 1, 'valign': 'vcenter', 'text_wrap': True})
        fmt_num = wb.add_format({'border': 1, 'num_format': '#,##0.00', 'valign': 'vcenter'})
        fmt_int = wb.add_format({'border': 1, 'num_format': '#,##0', 'valign': 'vcenter'})
        fmt_date = wb.add_format({'border': 1, 'num_format': 'yyyy-mm-dd', 'valign': 'vcenter'})

        fmt_clinic_hdr = wb.add_format({
            'bold': True, 'bg_color': '#FCE4D6', 'border': 1,
        })
        fmt_clinic_total = wb.add_format({
            'bold': True, 'bg_color': '#FFF2CC', 'border': 1, 'num_format': '#,##0.00',
        })
        fmt_clinic_total_int = wb.add_format({
            'bold': True, 'bg_color': '#FFF2CC', 'border': 1, 'num_format': '#,##0',
        })
        fmt_am_hdr = wb.add_format({
            'bold': True, 'bg_color': '#C6E0B4', 'border': 1,
        })
        fmt_am_total = wb.add_format({
            'bold': True, 'bg_color': '#E2EFDA', 'border': 1, 'num_format': '#,##0.00',
        })
        fmt_am_total_int = wb.add_format({
            'bold': True, 'bg_color': '#E2EFDA', 'border': 1, 'num_format': '#,##0',
        })
        fmt_region_hdr = wb.add_format({
            'bold': True, 'bg_color': '#BDD7EE', 'border': 1,
        })
        fmt_region_total = wb.add_format({
            'bold': True, 'bg_color': '#9BC2E6', 'border': 1, 'num_format': '#,##0.00',
        })
        fmt_region_total_int = wb.add_format({
            'bold': True, 'bg_color': '#9BC2E6', 'border': 1, 'num_format': '#,##0',
        })
        fmt_grand_total = wb.add_format({
            'bold': True, 'bg_color': '#1F4E78', 'font_color': 'white',
            'border': 1, 'num_format': '#,##0.00',
        })
        fmt_grand_total_int = wb.add_format({
            'bold': True, 'bg_color': '#1F4E78', 'font_color': 'white',
            'border': 1, 'num_format': '#,##0',
        })

        # Columns definition: (header, width, key)
        columns = [
            ('Region', 16, 'region'),
            ('Area Manager', 20, 'area_manager_name'),
            ('Clinic', 22, 'clinic_name'),
            ('Clinic Type', 12, 'clinic_type'),
            ('Date', 14, 'fitting_date'),
            ('Client Code', 14, 'client_code'),
            ('Client Name', 24, 'client_name'),
            ('Client Type', 12, 'client_type'),
            ('Audiologist', 20, 'audiologist_name'),
            ('Entry Type', 16, 'entry_type'),
            ('Equipment Type', 30, 'equipment_type'),
            ('Qty', 8, 'quantity'),
            ('Unit Price', 14, 'unit_price'),
            ('Discount %', 10, 'discount'),
            ('Discount Amt', 14, 'discount_amount'),
            ('Subtotal', 14, 'subtotal'),
            ('Gross', 14, 'gross'),
            ('Total Receivable', 16, 'total_amt_receivable'),
            ('Weekly Target', 14, 'weekly_target'),
            ('Serial No.', 18, 'serial_numbers'),
            ('Status', 14, 'status'),
        ]
        for c, (h, w, _k) in enumerate(columns):
            ws.set_column(c, c, w)
        ws.set_row(0, 24)

        last_col = len(columns) - 1

        # Title
        ws.merge_range(
            0, 0, 0, last_col,
            'CDT Fitting Report (%s to %s)' % (self.date_from, self.date_to),
            fmt_title,
        )
        # Header row
        header_row = 1
        for c, (h, _w, _k) in enumerate(columns):
            ws.write(header_row, c, h, fmt_header)
        ws.freeze_panes(header_row + 1, 0)

        row = header_row + 1
        grand = self._new_totals()

        for region_name, ams in tree.items():
            region_totals = self._new_totals()

            for am_name, clinics in ams.items():
                am_totals = self._new_totals()

                for clinic_name, entries in clinics.items():
                    clinic_totals = self._new_totals()

                    # Clinic header
                    ws.merge_range(
                        row, 0, row, last_col,
                        'Clinic: %s  (Region: %s | AM: %s)' % (
                            clinic_name, region_name, am_name
                        ),
                        fmt_clinic_hdr,
                    )
                    row += 1

                    # Detail rows
                    for e in entries:
                        for c, (_h, _w, key) in enumerate(columns):
                            val = e.get(key)
                            if key == 'quantity':
                                ws.write_number(row, c, val or 0, fmt_int)
                            elif key in (
                                'unit_price', 'discount', 'discount_amount',
                                'subtotal', 'gross', 'total_amt_receivable',
                                'weekly_target',
                            ):
                                ws.write_number(row, c, val or 0.0, fmt_num)
                            elif key == 'fitting_date':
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
                        self._accumulate(clinic_totals, e)
                        row += 1

                    # Clinic total
                    ws.merge_range(
                        row, 0, row, last_col,
                        'Clinic Total: %s' % clinic_name,
                        fmt_clinic_total,
                    )
                    row = self._write_totals_row(
                        ws, row + 1, clinic_totals, columns,
                        fmt_clinic_total, fmt_clinic_total_int,
                    )
                    self._add_totals(am_totals, clinic_totals)
                    row += 1  # spacer

                # Area Manager total
                ws.merge_range(
                    row, 0, row, last_col,
                    'Area Manager Total: %s' % am_name,
                    fmt_am_hdr,
                )
                row = self._write_totals_row(
                    ws, row + 1, am_totals, columns,
                    fmt_am_total, fmt_am_total_int,
                )
                self._add_totals(region_totals, am_totals)
                row += 1

            # Region total
            ws.merge_range(
                row, 0, row, last_col,
                'Region Total: %s' % region_name,
                fmt_region_hdr,
            )
            row = self._write_totals_row(
                ws, row + 1, region_totals, columns,
                fmt_region_total, fmt_region_total_int,
            )
            self._add_totals(grand, region_totals)
            row += 1

        # Grand total
        ws.merge_range(row, 0, row, last_col, 'GRAND TOTAL', fmt_grand_total)
        row = self._write_totals_row(
            ws, row + 1, grand, columns,
            fmt_grand_total, fmt_grand_total_int,
        )

        wb.close()
        return output.getvalue()

    # ------------------------------------------------------------------
    # TOTALS HELPERS
    # ------------------------------------------------------------------
    def _new_totals(self):
        return {
            'quantity': 0,
            'unit_price': 0.0,
            'discount_amount': 0.0,
            'subtotal': 0.0,
            'gross': 0.0,
            'total_amt_receivable': 0.0,
            'weekly_target': 0.0,
        }

    def _accumulate(self, totals, entry):
        totals['quantity'] += entry.get('quantity') or 0
        totals['unit_price'] += entry.get('unit_price') or 0.0
        totals['discount_amount'] += entry.get('discount_amount') or 0.0
        totals['subtotal'] += entry.get('subtotal') or 0.0
        totals['gross'] += entry.get('gross') or 0.0
        totals['total_amt_receivable'] += entry.get('total_amt_receivable') or 0.0
        totals['weekly_target'] += entry.get('weekly_target') or 0.0

    def _add_totals(self, target, src):
        for k, v in src.items():
            target[k] = target.get(k, 0) + v

    def _write_totals_row(self, ws, row, totals, columns,
                          fmt_float, fmt_int):
        ws.write(row, 0, 'TOTAL', fmt_float)
        for c, (_h, _w, key) in enumerate(columns):
            if c == 0:
                continue
            if key in totals:
                if key == 'quantity':
                    ws.write_number(row, c, totals[key], fmt_int)
                else:
                    ws.write_number(row, c, totals[key], fmt_float)
            else:
                ws.write_blank(row, c, None, fmt_float)
        return row + 1
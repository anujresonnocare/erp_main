# -*- coding: utf-8 -*-

from odoo import models, fields, api, _
from odoo.exceptions import ValidationError
from datetime import date, datetime, timedelta
import io
import base64
import xlsxwriter
import logging
from collections import OrderedDict

_logger = logging.getLogger(__name__)


class DailyPrescriptionReportWizard(models.TransientModel):
    _name = 'daily.prescription.report.wizard'
    _description = 'Daily Prescription Report Wizard'

    # ========================================
    # WIZARD FIELDS
    # ========================================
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
    file_name = fields.Char(string='File Name', default='Daily_Prescription_Report')

    @api.onchange('report_type')
    def _onchange_report_type(self):
        today = fields.Date.today()
        if self.report_type == 'ytd':
            if today.month >= 4:
                self.date_from = date(today.year, 4, 1)
            else:
                self.date_from = date(today.year - 1, 4, 1)
            self.date_to = today
        elif self.report_type == 'mtd':
            self.date_from = date(today.year, today.month, 1)
            self.date_to = today
        elif self.report_type == 'wtd':
            monday = today - timedelta(days=today.weekday())
            self.date_from = monday
            self.date_to = today
        elif self.report_type == 'yday':
            yesterday = today - timedelta(days=1)
            self.date_from = yesterday
            self.date_to = yesterday
        else:
            self.date_from = False
            self.date_to = False

    def print_report(self):
        """Generate and download the Excel report"""
        self.ensure_one()

        if not self.date_from or not self.date_to:
            raise ValidationError(_('Please select valid date range.'))

        if self.date_from > self.date_to:
            raise ValidationError(_('Date From cannot be greater than Date To.'))

        return self._generate_excel_report()

    def _get_appointments(self):
        """Fetch device appointments only (sale_type = 'device')"""
        device_appointment_types = self.env['resonnocare.appointment.type'].search([
            ('sale_type', '=', 'device')
        ])

        if not device_appointment_types:
            raise ValidationError(_(
                'No device appointment types found. '
                'Please configure appointment types with sale_type = Device.'
            ))

        domain = [
            ('appointment_date', '>=', self.date_from),
            ('appointment_date', '<=', self.date_to),
            ('status', 'not in', ['cancelled', 'no_show']),
            ('appointment_type_id', 'in', device_appointment_types.ids)
        ]

        if self.area_manager_id:
            domain.append(('clinic_id.area_manager_id', '=', self.area_manager_id.id))
        if self.region:
            domain.append(('clinic_id.region', '=', self.region))
        if self.clinic_ids:
            domain.append(('clinic_id', 'in', self.clinic_ids.ids))

        appointments = self.env['resonnocare.appointment'].search(domain)
        _logger.info("Found %s device appointments (excluding cancelled and no-show)", len(appointments))
        return appointments

    def _calculate_discount(self, line):
        """Calculate discount percentage and amount"""
        discount_percent = 0.0
        discount_amount = 0.0

        list_price = line.product_id.lst_price or line.price_unit
        quantity = line.product_uom_qty
        gross_mrp = quantity * list_price

        if hasattr(line, 'discount_type'):
            if line.discount_type == 'percent':
                discount_percent = line.discount or 0.0
                discount_amount = (gross_mrp * discount_percent) / 100
            elif line.discount_type == 'fixed':
                discount_fixed = line.discount_fixed or 0.0
                discount_amount = discount_fixed * quantity
                discount_percent = (discount_amount / gross_mrp * 100) if gross_mrp > 0 else 0.0
        else:
            if list_price > 0 and line.price_unit < list_price:
                discount_percent = ((list_price - line.price_unit) / list_price) * 100
                discount_amount = gross_mrp - (quantity * line.price_unit)

        return discount_percent, discount_amount

    def _get_item_style(self, product):
        """Get item style from product template"""
        if not product:
            return ''
        if hasattr(product, 'item_style'):
            return product.item_style or ''
        elif hasattr(product.product_tmpl_id, 'item_style'):
            return product.product_tmpl_id.item_style or ''
        return ''

    def _get_advance_received(self, sale_order, appointment):
        """Advance Received = Sale Order Total - Balance Due"""
        if not sale_order:
            return 0.0
        sale_total = sale_order.amount_total or 0.0
        balance_due = 0.0
        if appointment and hasattr(appointment, 'balance_due'):
            balance_due = appointment.balance_due or 0.0
        advance = sale_total - balance_due
        return advance if advance > 0 else 0.0

    def _get_patient_source(self, patient):
        """Get patient source from ref_source (Many2one)"""
        if not patient:
            return ''
        if hasattr(patient, 'ref_source') and patient.ref_source:
            return patient.ref_source.name or ''
        return ''

    def _collect_ha_lines(self, sale_order):
        """Return the de-duplicated list of HA order lines on a sale order."""
        ha_lines = []
        seen_keys = set()
        for line in sale_order.order_line:
            if not line.product_id:
                continue

            product_item_type = False
            if hasattr(line.product_id, 'item_type'):
                product_item_type = line.product_id.item_type
            elif hasattr(line.product_id.product_tmpl_id, 'item_type'):
                product_item_type = line.product_id.product_tmpl_id.item_type

            if product_item_type != 'ha':
                continue

            key = (
                line.product_id.id,
                round(line.price_unit or 0.0, 2),
                round(line.product_uom_qty or 0.0, 2),
            )
            if key in seen_keys:
                continue
            seen_keys.add(key)
            ha_lines.append(line)

        return ha_lines

    def _build_merged_product_rows(self, sale_order, ha_lines):
        """
        Group HA lines by product name and merge them into a single row per product
        for this specific sale order (which belongs to one patient).
        """
        product_groups = OrderedDict()
        for line in ha_lines:
            pname = line.product_id.name
            product_groups.setdefault(pname, []).append(line)

        merged_rows = []
        for pname, lines in product_groups.items():
            product_ids = [l.product_id.id for l in lines]
            
            # Find internal or outgoing moves linked to this sale order to get real qty
            moves = self.env['stock.move'].search([
                ('product_id', 'in', product_ids),
                ('picking_id.origin', '=', sale_order.name),
                ('state', '=', 'done')
            ])
            
            if moves:
                # Sum the real moved quantities (Odoo 18 uses 'quantity')
                actual_qty = int(sum(moves.mapped('quantity')))
            else:
                # Fallback to order line if no moves exist
                actual_qty = int(sum(l.product_uom_qty for l in lines))

            # If somehow actual qty is 0 but we have lines, fallback to lines qty
            if actual_qty == 0:
                actual_qty = sum(l.product_uom_qty for l in lines)

            # Merge all lines of this product into one row
            merged_rows.append({
                'product_name': pname,
                'quantity': actual_qty,
                'lines': lines,
            })

        return merged_rows

    # ------------------------------------------------------------------ #
    #  NEW SCM TRACKING STATUS LOGIC                                     #
    # ------------------------------------------------------------------ #
    def _get_scm_process_status(self, appointment, sale_order):
        """Traces the full SCM pipeline based on picking types, states, and linked POs."""
        if appointment.status == 'draft':
            return 'Order Process Pending'

        origins = [appointment.display_name, sale_order.name]
        if hasattr(appointment, 'appointment_id') and appointment.appointment_id:
            origins.append(appointment.appointment_id)

        internal_pickings = self.env['stock.picking'].search([
            ('origin', 'in', origins),
            ('picking_type_code', '=', 'internal'),
            ('state', '!=', 'cancel')
        ])

        if not internal_pickings:
            return 'Order Process Pending'

        internal_pickings = internal_pickings.sorted('id')

        for picking in internal_pickings:
            picking_type_name = picking.picking_type_id.name or ''

            # Check using ilike instead of exact match
            is_ho_to_transit = 'HO to Goods In Transit' in picking_type_name or 'Resonnocare HO' in picking_type_name
            is_transit_to_clinic = 'Goods In Transit To Clinic' in picking_type_name

            if is_ho_to_transit:
                if picking.state == 'draft':
                    return 'Order Process Pending'
                elif picking.state in ('confirmed', 'assigned', 'waiting'):
                    po = self.env['purchase.order'].search([('origin', '=', picking.name)], limit=1)
                    if po:
                        if po.state == 'purchase' and not po.picking_ids.filtered(lambda r: r.state == 'done'):
                            return 'Order Processed to Vendor'
                        
                        receipts = po.picking_ids.filtered(lambda r: r.picking_type_code == 'incoming')
                        if receipts:
                            done_receipts = receipts.filtered(lambda r: r.state == 'done')
                            if done_receipts:
                                return 'Order Receive from vendor'
                            else:
                                return 'Order Processed to Vendor'
                    else:
                        return 'Order Process Pending'
                
                elif picking.state == 'done':
                    return 'Process from Head Office'

            if is_transit_to_clinic:
                if picking.state == 'done':
                    return 'Acknowled GRN and Process from Clinic Stock'
                else:
                    return 'Process from Head Office'

        # Check final delivery to customer
        deliveries = sale_order.picking_ids.filtered(lambda p: p.picking_type_code == 'outgoing')
        if deliveries and deliveries.filtered(lambda p: p.state == 'done'):
            return 'Delivered to Customer'

        return 'Order Process Pending'

    def _generate_excel_report(self):
        """Generate Excel report with prescription data"""
        appointments = self._get_appointments()
        if not appointments:
            raise ValidationError(_('No device appointments found for the selected criteria.'))

        # ========================================
        # 1. COLLECT AND STRUCTURE DATA
        # ========================================
        all_report_data = []
        seen_sale_orders = set()
        
        for appointment in appointments:
            sale_order = appointment.sale_order_id or appointment.parent_appointment_id.sale_order_id
            if not sale_order or sale_order.id in seen_sale_orders:
                continue
            seen_sale_orders.add(sale_order.id)

            ha_lines = self._collect_ha_lines(sale_order)
            if not ha_lines:
                continue

            merged_rows = self._build_merged_product_rows(sale_order, ha_lines)
            if not merged_rows:
                continue

            advance_received = self._get_advance_received(sale_order, appointment)
            patient_source = self._get_patient_source(appointment.patient_id)
            status_label = self._get_scm_process_status(appointment, sale_order)

            clinic = appointment.clinic_id
            clinic_name = clinic.name if clinic else 'No Clinic'
            region = clinic.region if clinic and clinic.region else 'Unassigned Region'
            area_manager = clinic.area_manager_id.name if clinic and clinic.area_manager_id else 'Unassigned ASM'
            clinic_type_display = {'h': 'H', 'sis': 'SIS', 'coco': 'COCO'}.get(clinic.clinic_type, '') if clinic else ''
            clinic_subtype_display = {'b2b': 'B2B', 'b2c': 'B2C'}.get(clinic.clinic_subtype, '') if clinic else ''

            for row in merged_rows:
                lines = row['lines']
                quantity = row['quantity']
                product_name = row['product_name']

                # Use the first line for pricing reference
                ref_line = lines[0]
                item_style = self._get_item_style(ref_line.product_id)
                unit_price = ref_line.price_unit

                total_discount_amount = 0.0
                total_net_sale = 0.0

                # Sum up financials across all merged lines
                for l in lines:
                    dp, da = self._calculate_discount(l)
                    total_discount_amount += da
                    total_net_sale += (l.price_subtotal if hasattr(l, 'price_subtotal') else l.product_uom_qty * l.price_unit)

                # Calculate overall discount percentage for the merged row
                gross_for_pct = sum((l.product_uom_qty * (l.product_id.lst_price or l.price_unit)) for l in lines)
                total_discount_percent = (total_discount_amount / gross_for_pct * 100) if gross_for_pct > 0 else 0.0

                row_data = {
                    'region': region,
                    'area_manager': area_manager,
                    'clinic_name': clinic_name,
                    'date': appointment.appointment_date,
                    'clinic_type': clinic_type_display,
                    'clinic_subtype': clinic_subtype_display,
                    'audiologist': appointment.audiologist_id.name if appointment.audiologist_id else '',
                    'patient_code': appointment.patient_id.patient_id or appointment.patient_id.id or '',
                    'patient_name': appointment.patient_id.name if appointment.patient_id else '',
                    'patient_source': patient_source,
                    'left_ear_item': product_name, # Merged items go to the left ear column
                    'right_ear_item': '', 
                    'item_style': item_style,
                    'quantity': quantity,
                    'unit_price': unit_price,
                    'discount_percent': total_discount_percent,
                    'discount_amount': total_discount_amount,
                    'advance_received': advance_received,
                    'total_sale': total_net_sale,
                    'status': status_label,
                    'appointment_status': appointment.status,
                }
                all_report_data.append(row_data)

        if not all_report_data:
            raise ValidationError(_('No valid HA lines found for the selected criteria.'))

        # Group hierarchically: Region -> ASM -> Clinic -> Rows
        grouped_data = {}
        for data in all_report_data:
            r = data['region']
            a = data['area_manager']
            c = data['clinic_name']
            
            grouped_data.setdefault(r, {})
            grouped_data[r].setdefault(a, {})
            grouped_data[r][a].setdefault(c, [])
            grouped_data[r][a][c].append(data)

        # ========================================
        # 2. BUILD EXCEL
        # ========================================
        output = io.BytesIO()
        workbook = xlsxwriter.Workbook(output)
        worksheet = workbook.add_worksheet(self.report_type.upper())

        # ---------------- Formats ----------------
        header_format = workbook.add_format({'bold': True, 'text_wrap': True, 'valign': 'top', 'align': 'center', 'fg_color': '#D9E1F2', 'border': 1, 'font_size': 10})
        text_format = workbook.add_format({'border': 1, 'font_size': 10, 'text_wrap': True})
        date_format = workbook.add_format({'border': 1, 'font_size': 10, 'num_format': 'dd-mmm-yyyy'})
        number_format = workbook.add_format({'num_format': '#,##0', 'border': 1, 'font_size': 10})
        currency_format = workbook.add_format({'num_format': '#,##0.00', 'border': 1, 'font_size': 10})
        percent_format = workbook.add_format({'num_format': '0.00%', 'border': 1, 'font_size': 10})
        
        title_format = workbook.add_format({'bold': True, 'font_size': 14, 'align': 'center', 'valign': 'vcenter'})
        region_format = workbook.add_format({'bold': True, 'font_size': 12, 'bg_color': '#4472C4', 'font_color': 'white', 'border': 1, 'align': 'left'})
        asm_format = workbook.add_format({'bold': True, 'font_size': 11, 'bg_color': '#8EA9DB', 'border': 1, 'align': 'left'})
        clinic_format = workbook.add_format({'bold': True, 'font_size': 10, 'bg_color': '#D9E1F2', 'border': 1, 'align': 'left'})
        
        clinic_total_format = workbook.add_format({'bold': True, 'bg_color': '#FFF2CC', 'border': 1, 'num_format': '#,##0.00'})
        asm_total_format = workbook.add_format({'bold': True, 'bg_color': '#FFD966', 'border': 1, 'num_format': '#,##0.00'})
        region_total_format = workbook.add_format({'bold': True, 'bg_color': '#ED7D31', 'font_color': 'white', 'border': 1, 'num_format': '#,##0.00'})
        india_total_format = workbook.add_format({'bold': True, 'bg_color': '#000000', 'font_color': 'white', 'border': 1, 'num_format': '#,##0.00', 'font_size': 12})

        scm_status_format = workbook.add_format({'border': 1, 'font_size': 10, 'fg_color': '#B0E0E6'})

        headers = [
            'Date', 'Clinic Name', 'Region', 'ABM', 'Type of Clinic', 'Clinic Sub Type',
            'Audiologist Name', 'Patient Code', 'Name of Patient', 'Patient Source',
            'Description Of Item (Left Ear)', 'Description Of Item (Right Ear)', 'Item Style',
            'Quantity', 'Gross MRP (Unit Price)', 'Discount (%)', 'Discount Amount (Rs.)',
            'Advance Received', 'Net Sale (Rs.)', 'Status'
        ]
        widths = [12, 30, 12, 18, 12, 12, 20, 12, 22, 16, 30, 30, 18, 10, 16, 10, 16, 16, 16, 22]

        title_text = f'Daily Prescription Report: {self.date_from.strftime("%d %b %Y")} To {self.date_to.strftime("%d %b %Y")}'
        worksheet.merge_range(0, 0, 0, len(headers) - 1, title_text, title_format)

        for c, (h, w) in enumerate(zip(headers, widths)):
            worksheet.write(1, c, h, header_format)
            worksheet.set_column(c, c, w)

        row = 2

        # Helper to write a row
        def write_data_row(d):
            nonlocal row
            values = [
                d['date'], d['clinic_name'], d['region'], d['area_manager'], d['clinic_type'], d['clinic_subtype'],
                d['audiologist'], d['patient_code'], d['patient_name'], d['patient_source'],
                d['left_ear_item'], d['right_ear_item'], d['item_style'],
                d['quantity'], d['unit_price'], (d['discount_percent'] / 100) if d['discount_percent'] else 0,
                d['discount_amount'], d['advance_received'], d['total_sale'], d['status']
            ]
            for c, v in enumerate(values):
                if c == 0: worksheet.write(row, c, v or '', date_format)
                elif c == 13: worksheet.write(row, c, v or 0, number_format)
                elif c in (14, 16, 17, 18): worksheet.write(row, c, v or 0, currency_format)
                elif c == 15: worksheet.write(row, c, v or 0, percent_format)
                elif c == 19: worksheet.write(row, c, v or '', scm_status_format if 'Order Process' in str(v) or 'Process' in str(v) else text_format)
                else: worksheet.write(row, c, v or '', text_format)
            row += 1

        # Helper to write totals
        def write_subtotal(label, data_list, fmt):
            nonlocal row
            qty = sum(d['quantity'] for d in data_list)
            disc = sum(d['discount_amount'] for d in data_list)
            adv = sum(d['advance_received'] for d in data_list)
            sale = sum(d['total_sale'] for d in data_list)
            
            worksheet.merge_range(row, 0, row, 12, label, fmt)
            worksheet.write(row, 13, qty, fmt)
            worksheet.write(row, 14, '', fmt)
            worksheet.write(row, 15, '', fmt)
            worksheet.write(row, 16, disc, fmt)
            worksheet.write(row, 17, adv, fmt)
            worksheet.write(row, 18, sale, fmt)
            worksheet.write_blank(row, 19, None, fmt)
            row += 1

        # ---------------- Hierarchical Output ----------------
        india_total_data = []

        for region_name in sorted(grouped_data.keys()):
            asms = grouped_data[region_name]
            region_total_data = []

            # Region Header
            worksheet.merge_range(row, 0, row, len(headers) - 1, f'REGION : {region_name}', region_format)
            row += 1

            for asm in sorted(asms.keys()):
                clinics = asms[asm]
                asm_total_data = []

                # ASM Header
                worksheet.merge_range(row, 0, row, len(headers) - 1, f'AREA SALES MANAGER : {asm}', asm_format)
                row += 1

                for clinic_name in sorted(clinics.keys()):
                    clinic_data = clinics[clinic_name]

                    # Clinic Header
                    worksheet.merge_range(row, 0, row, len(headers) - 1, f'CLINIC : {clinic_name}', clinic_format)
                    row += 1

                    for d in clinic_data:
                        write_data_row(d)

                    # Clinic Total
                    write_subtotal(f'CLINIC TOTAL - {clinic_name}', clinic_data, clinic_total_format)
                    
                    asm_total_data.extend(clinic_data)
                    region_total_data.extend(clinic_data)
                    india_total_data.extend(clinic_data)

                # ASM Total
                write_subtotal(f'ASM TOTAL - {asm}', asm_total_data, asm_total_format)

            # Region Total
            write_subtotal(f'REGION TOTAL - {region_name}', region_total_data, region_total_format)

        # India Grand Total
        row += 1
        write_subtotal('INDIA TOTAL', india_total_data, india_total_format)

        workbook.close()

        # 3. Save and Return
        file_data = output.getvalue()
        today = fields.Date.today()
        file_name = f"{self.file_name}_{self.report_type}_{today.strftime('%Y%m%d')}.xlsx"
        
        attachment = self.env['ir.attachment'].create({
            'name': file_name,
            'type': 'binary',
            'datas': base64.b64encode(file_data),
            'mimetype': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            'res_model': 'daily.prescription.report.wizard',
            'res_id': self.id
        })

        return {
            'type': 'ir.actions.act_url',
            'url': f'/web/content/{attachment.id}?download=true',
            'target': 'new'
        }
    


















    # ------------------------------------------------------------------ #
    #  NEW: PENDING PAYMENTS / PAYMENT MODE REPORT (SEPARATE)            #
    # ------------------------------------------------------------------ #
    def action_payment_mode_pending_report(self):
        """Button entry point for the separate Payment Mode / Pending Payments report."""
        self.ensure_one()
        if not self.date_from or not self.date_to:
            raise ValidationError(_('Please select valid date range.'))
        if self.date_from > self.date_to:
            raise ValidationError(_('Date From cannot be greater than Date To.'))
        return self._generate_payment_mode_pending_report()

    def _pm_get_payments(self):
        """Fetch inbound customer payments in the selected date range + filters."""
        date_field = 'payment_date' if 'payment_date' in self.env['account.payment']._fields else 'date'
        domain = [
            ('payment_type', '=', 'inbound'),
            ('partner_type', '=', 'customer'),
            ('state', 'not in', ['draft', 'canceled', 'rejected']),
            (date_field, '>=', self.date_from),
            (date_field, '<=', self.date_to),
        ]
        if self.region:
            domain.append(('partner_id.clinic_id.region', '=', self.region))
        if self.clinic_ids:
            domain.append(('partner_id.clinic_id', 'in', self.clinic_ids.ids))
        if self.area_manager_id:
            domain.append(('partner_id.clinic_id.area_manager_id', '=', self.area_manager_id.id))
        return self.env['account.payment'].search(domain)

    def _pm_label(self, rec, field):
        if field not in rec._fields:
            return ''
        raw = rec[field]
        if not raw:
            return ''
        f = rec._fields[field]
        if f.type == 'selection':
            sel = f.selection
            if callable(sel):
                sel = sel(rec)
            if isinstance(sel, list):
                for k, lbl in sel:
                    if k == raw:
                        return lbl
        if f.type == 'many2one':
            return raw.name or ''
        return raw

    def _pm_safe(self, rec, field, default=''):
        if rec and field in rec._fields:
            val = rec[field]
            return val if val is not None else default
        return default

    def _pm_pick_clinic(self, pay):
        if hasattr(pay, '_get_receipt_clinic'):
            return pay._get_receipt_clinic()
        return pay.partner_id.clinic_id if 'clinic_id' in pay.partner_id._fields else False

    def _pm_pick_receipt_category(self, pay):
        if hasattr(pay, '_get_receipt_paid_for_label'):
            try:
                return pay._get_receipt_paid_for_label()
            except Exception:
                return ''
        return ''

    def _pm_get_invoice_numbers(self, pay):
        if not pay.reconciled_invoice_ids:
            return ''
        return ', '.join(inv.name for inv in pay.reconciled_invoice_ids if inv.name)

    def _pm_get_related_sale_orders(self, pay):
        if not pay.reconciled_invoice_ids:
            return self.env['sale.order']
        return pay.reconciled_invoice_ids.mapped(
            'invoice_line_ids.sale_line_ids.order_id'
        ).filtered(lambda s: s)

    def _pm_get_sales_person(self, pay):
        sale_orders = self._pm_get_related_sale_orders(pay)
        for so in sale_orders:
            if 'user_id' in so._fields and so.user_id:
                return so.user_id.name
        if 'user_id' in pay._fields and pay.user_id:
            return pay.user_id.name
        return ''

    def _pm_build_row(self, pay):
        partner = pay.partner_id
        clinic = self._pm_pick_clinic(pay)

        # ----- Receipt Date -----
        receipt_date = None
        for f in ('payment_date', 'date'):
            if f in pay._fields and pay[f]:
                receipt_date = pay[f]
                break

        # ----- Audiologist (via sale order) -----
        audiologist_name = ''
        sale_orders = self._pm_get_related_sale_orders(pay)
        for so in sale_orders:
            if 'audiologist_id' in so._fields and so.audiologist_id:
                audiologist_name = so.audiologist_id.name
                break

        # ----- Patient ID / Name / Type / Source / Source Category -----
        patient_id = partner.ref if partner and 'ref' in partner._fields else ''
        patient_name = partner.name if partner else ''

        patient_type = ''
        if partner:
            raw = self._pm_safe(partner, 'patient_type')
            if raw:
                f = partner._fields.get('patient_type')
                if f and f.type == 'selection':
                    sel = f.selection
                    if callable(sel):
                        sel = sel(partner)
                    if isinstance(sel, list):
                        for k, lbl in sel:
                            if k == raw:
                                patient_type = lbl
                                break
                else:
                    patient_type = raw

        patient_source = ''
        source_category = ''
        if partner and 'ref_source' in partner._fields and partner.ref_source:
            patient_source = partner.ref_source.name or ''
            parent_src = getattr(partner.ref_source, 'parent_id', False)
            source_category = parent_src.name if parent_src else ''
        elif partner:
            patient_source = self._pm_safe(partner, 'patient_source_id') and \
                (partner.patient_source_id.name if partner.patient_source_id else '')
            source_category = self._pm_safe(partner, 'source_category')

        # ----- Receipt Category -----
        receipt_category = self._pm_pick_receipt_category(pay)

        # ----- Payment Mode / Sub Mode / Pay Type -----
        mode = self._pm_safe(pay, 'payment_mode')
        payment_mode_label = self._pm_label(pay, 'payment_mode')

        sub_mode = ''
        if mode == 'POS':
            sub_mode = self._pm_label(pay, 'sub_mode_pos')
        elif mode == 'Online':
            sub_mode = self._pm_label(pay, 'sub_mode_online')
        elif mode == 'EMI':
            sub_mode = self._pm_label(pay, 'sub_mode_emi')

        pay_type = ''
        sm_pos = self._pm_safe(pay, 'sub_mode_pos')
        if sm_pos == 'UPI':
            pay_type = self._pm_label(pay, 'pay_type_upi')
        elif sm_pos in ('Credit_Card', 'Debit_Card'):
            pay_type = self._pm_label(pay, 'pay_type_card')
        elif sm_pos == 'Pay_by_Link':
            pay_type = self._pm_label(pay, 'pay_type_link')

        # ----- Clinic details -----
        clinic_name = clinic.name if clinic else ''
        cost_centre = (self._pm_safe(clinic, 'cost_centre') or clinic_name) if clinic else ''
        region = self._pm_safe(clinic, 'region') if clinic else ''

        clinic_type = ''
        if clinic and 'clinic_type' in clinic._fields:
            raw = clinic.clinic_type or ''
            f = clinic._fields['clinic_type']
            if f.type == 'selection' and isinstance(f.selection, list):
                for k, lbl in f.selection:
                    if k == raw:
                        clinic_type = lbl
                        break
            else:
                clinic_type = raw

        # ----- Sales Person & Invoice Number -----
        sales_person = self._pm_get_sales_person(pay)
        invoice_numbers = self._pm_get_invoice_numbers(pay)
        audiologist_name = sales_person

        # ----- Pending amounts -----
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
            'reference_no': self._pm_safe(pay, 'reference_no'),
            'clinic_name': clinic_name,
            'cost_centre': cost_centre,
            'region': region,
            'sales_person': sales_person,
            'clinic_type': clinic_type,
            'invoice_number': invoice_numbers,
            'pending_cash_amount': pending_cash,
            'pending_digital_amount': pending_digital,
        }

    def _pm_build_formats(self, wb):
        return {
            'title': wb.add_format({
                'bold': True, 'font_size': 14, 'align': 'center',
                'valign': 'vcenter', 'bg_color': '#1F4E78',
                'font_color': 'white', 'border': 1
            }),
            'header': wb.add_format({
                'bold': True, 'bg_color': '#D9E1F2', 'border': 1,
                'align': 'center', 'valign': 'vcenter', 'text_wrap': True
            }),
            'cell': wb.add_format({'border': 1, 'valign': 'vcenter', 'text_wrap': True}),
            'date': wb.add_format({'border': 1, 'num_format': 'dd-mmm-yyyy', 'valign': 'vcenter'}),
            'num': wb.add_format({'border': 1, 'num_format': '#,##0.00', 'valign': 'vcenter'}),
            'grand': wb.add_format({
                'bold': True, 'bg_color': '#1F4E78', 'font_color': 'white',
                'border': 1, 'num_format': '#,##0.00'
            }),
        }

    def _pm_write_sheet(self, wb, sheet_name, rows, formats):
        ws = wb.add_worksheet(sheet_name)
        ws.set_zoom(80)

        columns = [
            ('Receipt Date', 14, 'receipt_date'),
            ('Audiologist Name', 22, 'audiologist_name'),
            ('Patient ID', 14, 'patient_id'),
            ('Patient Name', 24, 'patient_name'),
            ('Patient Type', 12, 'patient_type'),
            ('Patient Source', 16, 'patient_source'),
            ('Source Category', 16, 'source_category'),
            ('Receipt Category', 18, 'receipt_category'),
            ('Amount', 14, 'amount'),
            ('Payment Mode', 14, 'payment_mode'),
            ('Sub Mode', 16, 'sub_mode'),
            ('Pay Type', 14, 'pay_type'),
            ('Reference No', 18, 'reference_no'),
            ('Clinic Name', 24, 'clinic_name'),
            ('Cost Centre', 20, 'cost_centre'),
            ('Region', 14, 'region'),
            ('Sales Person', 20, 'sales_person'),
            ('Type of Clinic', 14, 'clinic_type'),
            ('Invoice Number', 20, 'invoice_number'),
            ('Pending Cash at Clinic', 20, 'pending_cash_amount'),
            ('Other Digital Mode payments pending for verification', 34, 'pending_digital_amount'),
        ]
        for c, (_h, w, _k) in enumerate(columns):
            ws.set_column(c, c, w)

        last_col = len(columns) - 1
        ws.merge_range(0, 0, 0, last_col,
                       f'Payment Mode / Pending Payments Report ({self.date_from} to {self.date_to})',
                       formats['title'])
        for c, (h, _w, _k) in enumerate(columns):
            ws.write(1, c, h, formats['header'])
        ws.freeze_panes(2, 0)

        NUM_KEYS = ('amount', 'pending_cash_amount', 'pending_digital_amount')
        row = 2

        # ---- Flat data rows ----
        for r in rows:
            for c, (_h, _w, key) in enumerate(columns):
                val = r.get(key)
                if key == 'receipt_date':
                    if val:
                        ws.write_datetime(row, c, val, formats['date'])
                    else:
                        ws.write_blank(row, c, None, formats['date'])
                elif key in NUM_KEYS:
                    ws.write_number(row, c, val or 0.0, formats['num'])
                else:
                    ws.write(row, c, val if val is not None else '', formats['cell'])
            row += 1

        # ---- Grand total row only ----
        total_amt = sum(r.get('amount') or 0.0 for r in rows)
        pc = sum(r.get('pending_cash_amount') or 0.0 for r in rows)
        pd = sum(r.get('pending_digital_amount') or 0.0 for r in rows)

        ws.merge_range(row, 0, row, 7, 'GRAND TOTAL', formats['grand'])
        ws.write_number(row, 8, total_amt, formats['grand'])
        for c in range(9, 19):
            ws.write_blank(row, c, None, formats['grand'])
        ws.write_number(row, 19, pc, formats['grand'])
        ws.write_number(row, 20, pd, formats['grand'])

    def _generate_payment_mode_pending_report(self):
        payments = self._pm_get_payments()
        if not payments:
            raise ValidationError(_('No payment records found for the selected criteria.'))

        rows = [self._pm_build_row(pay) for pay in payments]

        output = io.BytesIO()
        wb = xlsxwriter.Workbook(output)
        formats = self._pm_build_formats(wb)
        self._pm_write_sheet(wb, self.report_type.upper(), rows, formats)
        wb.close()

        today = fields.Date.today()
        file_name = f"{self.file_name}_PAYMENT_MODE_{self.report_type}_{today.strftime('%Y%m%d')}.xlsx"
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
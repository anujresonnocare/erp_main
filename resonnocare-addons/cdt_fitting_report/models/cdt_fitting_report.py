# -*- coding: utf-8 -*-

from odoo import models, fields, api, _
from odoo.exceptions import ValidationError
from datetime import date
from dateutil.relativedelta import relativedelta
import logging

_logger = logging.getLogger(__name__)

class CdtFittingReport(models.Model):
    _name = 'cdt.fitting.report'
    _description = 'CDT Fitting Report'
    _order = 'fitting_date desc, clinic_name'
    _rec_name = 'display_name'

    # ========================================
    # BASIC INFO FIELDS
    # ========================================
    clinic_id = fields.Many2one('resonnocare.clinic', string='Clinic', index=True)
    clinic_name = fields.Char(string='Clinic Name', related='clinic_id.name', store=True)
    clinic_code = fields.Char(string='Clinic Code', related='clinic_id.clinic_code', store=True)
    region = fields.Char(string='Region', related='clinic_id.region', store=True)
    
    area_manager_id = fields.Many2one('res.users', string='Area Manager', related='clinic_id.area_manager_id', store=True)
    area_manager_name = fields.Char(string='Area Manager', related='clinic_id.area_manager_id.name', store=True)
    
    # Added CBO Fields based on your screenshot
        # Use Many2many to mirror the clinic's field
    cbo_ids = fields.Many2many('res.users', string='CBOs')
    cbo_name = fields.Char(string='Primary CBO Name', compute='_compute_cbo_name', store=True)

    @api.depends('cbo_ids')
    def _compute_cbo_name(self):
        for rec in self:
            rec.cbo_name = rec.cbo_ids[0].name if rec.cbo_ids else ''
            
    clinic_type = fields.Selection([('h', 'H'), ('sis', 'SIS'), ('coco', 'COCO')], string='Clinic Type', related='clinic_id.clinic_type', store=True)
    cost_centre = fields.Char(string='Cost Centre', related='clinic_id.name', store=True)
    
    # ========================================
    # REPORT DATE RANGE FIELDS
    # ========================================
    date_from = fields.Date(string='Date From')
    date_to = fields.Date(string='Date To')
    report_type = fields.Selection([
        ('ytd', 'Year to Date'), 
        ('mtd', 'Month to Date'), 
        ('wtd', 'Week to Date'), 
        ('yday', 'Yesterday'), 
        ('custom', 'Custom Range')
    ], string='Report Type', default='ytd')
    
    # ========================================
    # APPOINTMENT & FITTING DATA FIELDS
    # ========================================
    appointment_id = fields.Many2one('resonnocare.appointment', string='Appointment')
    fitting_date = fields.Date(string='Fitting Date')
    
    audiologist_id = fields.Many2one(
        'hr.employee',
        string='Audiologist',
        ondelete='set null',
        context={'active_test': False}
    )
    audiologist_name = fields.Char(
        string='Audiologist Name',
        related='audiologist_id.name',
        store=True,
        readonly=True
    )
    
    # ========================================
    # CLIENT INFORMATION
    # ========================================
    client_id = fields.Many2one('res.partner', string='Client')
    client_code = fields.Char(string='Client Code', related='client_id.ref', store=True)
    client_name = fields.Char(string='Name of Client', related='client_id.name', store=True)
    client_type = fields.Selection([
        ('new', 'New'),
        ('existing', 'Existing'),
        ('renew', 'Renew')
    ], string='Client Type', default='new')
    
    # ========================================
    # SALE ORDER INFORMATION
    # ========================================
    sale_order_id = fields.Many2one('sale.order', string='Sale Order')
    sale_order_line_id = fields.Many2one('sale.order.line', string='Sale Order Line')
    product_id = fields.Many2one('product.product', string='Product')
    
    # ========================================
    # EQUIPMENT DETAILS
    # ========================================
    equipment_type = fields.Char(string='Type of Hearing Equipment & Accessories')
    quantity = fields.Integer(string='Quantity', default=1)
    unit_price = fields.Float(string='Unit Price (MRP)', digits=(16, 2))
    discount = fields.Float(string='Discount (%)', digits=(16, 2))
    discount_amount = fields.Float(string='Discount Amount (Rs.)', digits=(16, 2))
    subtotal = fields.Float(string='Subtotal (Rs.)', digits=(16, 2))
    gross = fields.Float(string='Gross (Rs.)', digits=(16, 2))
    total_amt_receivable = fields.Float(string='Total Amt. Receivable (Rs.)', digits=(16, 2))
    weekly_target = fields.Float(string='Weekly Target', digits=(16, 2))
    
    # ========================================
    # APPOINTMENT STATUS (Updated)
    # ========================================
    status = fields.Selection([
        ('draft', 'Draft'),
        ('scheduled', 'Scheduled'),
        ('checked_in', 'Checked In'),
        ('in_consultation', 'In Consultation'),
        ('pending_fitting', 'Pending Fitting'),
        ('fitted', 'Fitted'),
        ('completed', 'Completed'),
        ('cancelled', 'Cancelled'),
        ('no_show', 'No Show')
    ], string='Status', default='pending_fitting')
    
    # ========================================
    # SERIAL NUMBERS
    # ========================================
    serial_numbers = fields.Char(string='Serial Numbers')
    
    # ========================================
    # DISPLAY & FLAGS
    # ========================================
    display_name = fields.Char(string='Display Name', compute='_compute_display_name', store=True)
    is_total_row = fields.Boolean(string='Is Total Row', default=False)
    is_area_manager_total = fields.Boolean(string='Is Area Manager Total', default=False)
    is_cbo_total = fields.Boolean(string='Is CBO Total', default=False)
    is_region_total = fields.Boolean(string='Is Region Total', default=False)
    is_all_india_total = fields.Boolean(string='Is All India Total', default=False)
    active = fields.Boolean(string='Active', default=True)

    @api.depends('client_name', 'fitting_date', 'product_id', 'is_cbo_total', 'is_all_india_total', 'is_area_manager_total', 'cbo_name')
    def _compute_display_name(self):
        for record in self:
            if record.is_all_india_total:
                record.display_name = 'All India Total'
            elif record.is_cbo_total:
                record.display_name = f'{record.cbo_name} Total'
            elif record.is_area_manager_total:
                record.display_name = f'{record.area_manager_name} Total'
            elif record.is_region_total:
                record.display_name = f'{record.region} Total'
            else:
                record.display_name = f'{record.client_name or ""} - {record.fitting_date or ""}'

    def generate_report(self):
        self.ensure_one()
        date_from = self.date_from
        date_to = self.date_to
        report_type = self.report_type or 'ytd'
        if not date_from or not date_to:
            today = fields.Date.today()
            if report_type == 'ytd':
                date_from = date(today.year, 1, 1)
                date_to = today
            elif report_type == 'mtd':
                date_from = date(today.year, today.month, 1)
                date_to = today
            elif report_type == 'wtd':
                monday = today - relativedelta(days=today.weekday())
                date_from = monday
                date_to = today
            elif report_type == 'yday':
                yesterday = today - relativedelta(days=1)
                date_from = yesterday
                date_to = yesterday
        return self._generate_report_data(date_from, date_to, report_type)
    
    def _generate_report_data(self, date_from, date_to, report_type):
        _logger.info("=== _generate_report_data called ===")
        _logger.info("Date From: %s, Date To: %s, Report Type: %s", date_from, date_to, report_type)
        
        # Archive existing records instead of deleting
        existing = self.search([
            ('date_from', '=', date_from),
            ('date_to', '=', date_to),
            ('report_type', '=', report_type)
        ])
        existing.write({'active': False})
        
        # 1. Fetch Appointment Types based on your screenshots
        fitting_type = self.env['resonnocare.appointment.type'].search([('name', '=', 'Fitting')], limit=1)
        if not fitting_type:
            fitting_type = self.env['resonnocare.appointment.type'].search([('name', 'ilike', 'fitting')], limit=1)
            
        device_sale_type = self.env['resonnocare.appointment.type'].search([('name', 'ilike', 'Device Sale')], limit=1)
        order_cancel_type = self.env['resonnocare.appointment.type'].search([('name', 'ilike', 'Order Cancel')], limit=1)
        
        if not fitting_type:
            raise ValidationError(_('Fitting appointment type not found.'))
        
        # 2. Fetch Data Sources
        # A. Fitted: Fitting appointments with status 'completed'
        fitted_appointments = self.env['resonnocare.appointment'].search([
            ('appointment_date', '>=', date_from),
            ('appointment_date', '<=', date_to),
            ('appointment_type_id', '=', fitting_type.id),
            ('status', '=', 'completed')
        ])
        
        # B. Pending Fitting: Fitting appointments not done/cancelled/no_show
        pending_fitting_appointments = self.env['resonnocare.appointment'].search([
            ('appointment_date', '>=', date_from),
            ('appointment_date', '<=', date_to),
            ('appointment_type_id', '=', fitting_type.id),
            ('status', 'not in', ['completed', 'cancelled', 'no_show'])
        ])
        
        # C. Pending Fitting: Device Sale appointments not cancelled/no_show
        pending_device_appointments = self.env['resonnocare.appointment'].browse()
        if device_sale_type:
            pending_device_appointments = self.env['resonnocare.appointment'].search([
                ('appointment_date', '>=', date_from),
                ('appointment_date', '<=', date_to),
                ('appointment_type_id', '=', device_sale_type.id),
                ('status', 'not in', ['cancelled', 'no_show'])
            ])
            
        # D. Cancelled: Any appt where sale order is cancelled OR appt type is 'Order Cancel'
        cancelled_domain = [
            ('appointment_date', '>=', date_from),
            ('appointment_date', '<=', date_to),
            ('status', '!=', 'no_show')
        ]
        if order_cancel_type:
            cancelled_appointments = self.env['resonnocare.appointment'].search(cancelled_domain + ['|', ('sale_order_id.state', '=', 'cancel'), ('appointment_type_id', '=', order_cancel_type.id)])
        else:
            cancelled_appointments = self.env['resonnocare.appointment'].search(cancelled_domain + [('sale_order_id.state', '=', 'cancel')])

        # Combine for all relevant source appointments
        all_source_appointments = fitted_appointments | pending_fitting_appointments | pending_device_appointments | cancelled_appointments

        if not all_source_appointments:
            raise ValidationError(_('No fitting, device sale, or cancelled appointments found for the selected date range.'))
        
        report_records = []
        processed_so_status = set() # Prevent double counting (sale_order_id, status)
        
        def _process_appointment(appt, status_label, negate=False):
            sale_order = appt.sale_order_id
            if not sale_order:
                return
            
            # Deduplicate: One row per sale order per status bucket
            dedup_key = (sale_order.id, status_label)
            if dedup_key in processed_so_status:
                return
            processed_so_status.add(dedup_key)
            
            sale_lines = sale_order.order_line.filtered(
                lambda l: l.product_id 
                and l.product_id.type in ['consu', 'service', 'combo']
                and l.product_id.product_tmpl_id.item_type == 'ha'
            )
            if not sale_lines:
                return
                
            serial_numbers = self._get_serial_numbers_from_sale_order(sale_order)
            
            def _emit_row(serial_no=''):
                vals = self._compute_fitting_metrics(appt, sale_order, serial_no, sale_lines)
                if not vals:
                    return
                vals.update({
                    'date_from': date_from, 'date_to': date_to, 'report_type': report_type,
                    'status': status_label,
                    'is_total_row': False, 'is_area_manager_total': False,
                    'is_cbo_total': False, 'is_region_total': False, 'is_all_india_total': False
                })
                # Negate amounts for cancelled rows
                if negate:
                    for f in ['unit_price', 'discount_amount', 'subtotal', 'gross', 'total_amt_receivable']:
                        if vals.get(f):
                            vals[f] = -abs(vals[f])
                report_records.append(vals)
                
            if serial_numbers:
                for sn in serial_numbers:
                    _emit_row(sn)
            else:
                _emit_row('')

        # Build detail rows (Clinic level)
        for appt in fitted_appointments:
            _process_appointment(appt, 'fitted', negate=False)
            
        for appt in pending_fitting_appointments:
            _process_appointment(appt, 'pending_fitting', negate=False)
            
        for appt in pending_device_appointments:
            _process_appointment(appt, 'pending_fitting', negate=False)
            
        for appt in cancelled_appointments:
            _process_appointment(appt, 'cancelled', negate=True)
            
        if not report_records:
            raise ValidationError(_('No fitting data with Hearing Aid products found for the selected date range.'))
            
        # ============================================================
        # AGGREGATIONS (Summing from processed records to capture negatives properly)
        # ============================================================
        def _create_total_row(records_subset, type_flag, entity_id=None, entity_name=None, extra_vals=None):
            if not records_subset:
                return
            
            agg = {}
            numeric = ['quantity', 'unit_price', 'discount_amount', 'subtotal', 'gross', 'total_amt_receivable', 'weekly_target']
            for r in records_subset:
                for k in numeric:
                    if r.get(k):
                        agg[k] = agg.get(k, 0) + r[k]
                        
            # Aggregate Equipment Types (Unique names)
            eq_types = set()
            for r in records_subset:
                if r.get('equipment_type'):
                    for item in r['equipment_type'].split(', '):
                        eq_types.add(item)
            
            agg['equipment_type'] = ', '.join(sorted(eq_types))
            agg['client_name'] = 'Total'
            
            base_vals = {
                'date_from': date_from, 'date_to': date_to, 'report_type': report_type,
                'is_total_row': True, 'is_area_manager_total': False,
                'is_cbo_total': False, 'is_region_total': False, 'is_all_india_total': False,
                'serial_numbers': ''
            }
            base_vals.update(agg)
            if extra_vals:
                base_vals.update(extra_vals)
            report_records.append(base_vals)

        # A. Area Manager Totals
        area_managers = all_source_appointments.mapped('clinic_id.area_manager_id')
        for am in area_managers:
            if not am: continue
            am_records = [r for r in report_records if not r.get('is_total_row') and r.get('area_manager_id') == am.id]
            if am_records:
                _create_total_row(
                    am_records, 
                    'am', 
                    extra_vals={
                        'area_manager_id': am.id, 'area_manager_name': am.name, 
                        'is_area_manager_total': True, 'clinic_id': False
                    }
                )

        # B. CBO Totals
        cbos = all_source_appointments.mapped('clinic_id.cbo_ids')
        for cbo in cbos:
            if not cbo: continue
            # Since cbo is Many2many on clinic, we need to check if CBO is in the clinic's cbo_ids
            cbo_records = [r for r in report_records if not r.get('is_total_row') and r.get('cbo_id') == cbo.id]
            if cbo_records:
                _create_total_row(
                    cbo_records, 
                    'cbo', 
                    extra_vals={
                        'cbo_id': cbo.id, 'cbo_name': cbo.name, 
                        'is_cbo_total': True, 'clinic_id': False, 'area_manager_id': False, 'area_manager_name': ''
                    }
                )

        # C. Region Totals (Keeping this as you had it in original code, though requirements mainly asked for CBO/All India)
        regions = all_source_appointments.mapped('clinic_id.region')
        for region in regions:
            if not region: continue
            region_records = [r for r in report_records if not r.get('is_total_row') and r.get('region') == region]
            if region_records:
                 _create_total_row(
                    region_records, 
                    'region', 
                    extra_vals={
                        'region': region, 'is_region_total': True, 
                        'clinic_id': False, 'area_manager_id': False, 'area_manager_name': '', 'cbo_id': False, 'cbo_name': ''
                    }
                )

        # D. All India Total
        detail_rows = [r for r in report_records if not r.get('is_total_row')]
        if detail_rows:
            _create_total_row(
                detail_rows, 
                'india', 
                extra_vals={
                    'region': 'All India', 'is_all_india_total': True,
                    'clinic_id': False, 'area_manager_id': False, 'area_manager_name': '', 'cbo_id': False, 'cbo_name': ''
                }
            )

        if report_records:
            self.create(report_records)
            _logger.info("Created %s report records", len(report_records))
        return {'type': 'ir.actions.client', 'tag': 'reload'}
    
    def _compute_fitting_metrics(self, appointment, sale_order, serial_no=None, sale_lines=None):
        """Compute fitting metrics for a sale order, only for Hearing Aid products"""
        vals = {}
        vals['clinic_id'] = appointment.clinic_id.id
        vals['clinic_name'] = appointment.clinic_id.name
        vals['region'] = appointment.clinic_id.region
        vals['area_manager_id'] = appointment.clinic_id.area_manager_id.id if appointment.clinic_id.area_manager_id else False
        vals['area_manager_name'] = appointment.clinic_id.area_manager_id.name if appointment.clinic_id.area_manager_id else ''
        # Use the first CBO if multiple exist, or adjust logic if you want a specific one
        vals['cbo_id'] = appointment.clinic_id.cbo_ids[0].id if appointment.clinic_id.cbo_ids else False
        vals['cbo_name'] = appointment.clinic_id.cbo_ids[0].name if appointment.clinic_id.cbo_ids else ''
        
        vals['clinic_type'] = appointment.clinic_id.clinic_type
        vals['cost_centre'] = appointment.clinic_id.name
        vals['appointment_id'] = appointment.id
        vals['fitting_date'] = appointment.appointment_date
        vals['audiologist_id'] = appointment.audiologist_id.id if appointment.audiologist_id else False
        vals['audiologist_name'] = appointment.audiologist_id.name if appointment.audiologist_id else ''
        vals['client_id'] = appointment.patient_id.id
        vals['client_code'] = appointment.patient_id.patient_id if appointment.patient_id else ''
        vals['client_name'] = appointment.patient_id.name
        vals['client_type'] = self._get_client_type(appointment)
        vals['sale_order_id'] = sale_order.id
        
        if sale_lines is None:
            sale_lines = sale_order.order_line.filtered(
                lambda l: l.product_id 
                and l.product_id.type in ['consu', 'service', 'combo']
                and l.product_id.product_tmpl_id.item_type == 'ha'
            )
        
        product_names = []
        total_quantity = 0
        total_unit_price = 0
        total_discount = 0
        total_discount_amount = 0
        total_subtotal = 0
        total_gross = 0
        total_receivable = 0
        
        for line in sale_lines:
            product_names.append(line.product_id.name or 'Hearing Aid')
            qty = int(line.product_uom_qty) if line.product_uom_qty else 1
            total_quantity += qty
            
            unit_price = line.price_unit or line.product_id.lst_price or 0.0
            total_unit_price += unit_price * qty
            
            discount_percentage = line.discount or 0.0
            subtotal = unit_price * qty
            discount_amount = subtotal * (discount_percentage / 100)
            
            total_discount += discount_percentage
            total_discount_amount += discount_amount
            total_subtotal += subtotal - discount_amount
            total_gross += subtotal
            total_receivable += subtotal - discount_amount
        
        vals['equipment_type'] = ', '.join(product_names) if product_names else 'Hearing Aid'
        vals['quantity'] = total_quantity
        vals['unit_price'] = total_unit_price / max(len(sale_lines), 1)
        vals['discount'] = total_discount / max(len(sale_lines), 1)
        vals['discount_amount'] = total_discount_amount
        vals['subtotal'] = total_subtotal
        vals['gross'] = total_gross
        vals['total_amt_receivable'] = total_receivable
        vals['weekly_target'] = self._get_weekly_target(appointment.clinic_id)
        
        vals['serial_numbers'] = serial_no or ''
        vals['sale_order_line_id'] = sale_lines[0].id if sale_lines else False
        vals['product_id'] = sale_lines[0].product_id.id if sale_lines else False
        
        return vals

    def _get_serial_numbers_from_sale_order(self, sale_order):
        serial_numbers = []
        if not sale_order:
            return serial_numbers
        for sale_line in sale_order.order_line:
            for move in sale_line.move_ids:
                if move.state in ['done', 'assigned']:
                    for move_line in move.move_line_ids:
                        if move_line.lot_id and move_line.lot_id.name:
                            serial_numbers.append(move_line.lot_id.name)
        return list(dict.fromkeys(serial_numbers))
    
    def _get_client_type(self, appointment):
        if not appointment.patient_id:
            return 'new'
        previous = self.env['resonnocare.appointment'].search([
            ('patient_id', '=', appointment.patient_id.id),
            ('appointment_date', '<', appointment.appointment_date),
            ('status', 'not in', ['cancelled', 'no_show'])
        ], limit=1)
        if previous:
            last = self.env['resonnocare.appointment'].search([
                ('patient_id', '=', appointment.patient_id.id),
                ('appointment_date', '<', appointment.appointment_date),
                ('status', 'not in', ['cancelled', 'no_show'])
            ], order='appointment_date desc', limit=1)
            if last and (appointment.appointment_date - last.appointment_date).days > 365:
                return 'renew'
            return 'existing'
        return 'new'
    
    def _get_weekly_target(self, clinic):
        if clinic.clinic_type == 'sis':
            return 50000.0
        elif clinic.clinic_type == 'coco':
            return 30000.0
        return 20000.0
    
    def action_view_appointment(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': 'Appointment',
            'res_model': 'resonnocare.appointment',
            'view_mode': 'form',
            'res_id': self.appointment_id.id,
            'target': 'current'
        }
    
    def action_archive(self):
        self.write({'active': False})
    
    def action_unarchive(self):
        self.write({'active': True})
# -*- coding: utf-8 -*-

from odoo import models, fields, api, _
from odoo.exceptions import ValidationError
from datetime import date, datetime, timedelta
import io
import base64
import xlsxwriter
import logging

_logger = logging.getLogger(__name__)


class CdtJourneyReportWizard(models.TransientModel):
    _name = 'cdt.journey.report.wizard'
    _description = 'CDT Journey Report Wizard'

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
    file_name = fields.Char(string='File Name', default='CDT_Journey_Report')

    # =====================================================================
    # CONSTANTS
    # =====================================================================
    APPT_TYPE_DIAGNOSTIC   = 'Diagnostics'
    APPT_TYPE_TINNITUS     = 'Tinnitus'
    APPT_TYPE_HEARING_TEST = 'Hearing Test & Trial'
    APPT_TYPE_SPEECH       = 'Speech'
    APPT_TYPE_VOICE        = 'Voice'
    APPT_TYPE_SWALLOWING   = 'Swallowing'
    APPT_TYPE_SLEEP        = 'Sleep'
    APPT_TYPE_DEVICE_SALE  = 'Device Sale'
    APPT_TYPE_FITTING      = 'Fitting'
    APPT_TYPE_ORDER_CANCEL = 'Order Cancel'

    HEARING_LOSS_OUTCOMES = ('HATS', 'RX', 'DEF', 'DRREF', 'USER')
    EXCLUDED_OUTCOMES     = ('ANSP', 'FTA')
    SPEECH_TYPES          = ('Speech', 'Voice', 'Swallowing')

    DIAG_HA_APPT_TYPES = (
        'Hearing Test & Trial',
        'Diagnostics',
        'Fine Tuning',
        'Service & Repair',
        'Tinnitus',
    )

    OUTCOME_NAME_MAP = {
        'FAILED TO ATTEND':                    'FTA',
        'HEARING AID TRIAL SUCCESSFUL':        'HATS',
        'PRESCRIBED':                          'RX',
        'PRESCRIPTION':                        'RX',
        'REFERRED TO DOCTOR':                  'DRREF',
        'REFERRED TO DOCTOR.':                 'DRREF',
        'CLIENT DEFERRED':                     'DEF',
        'APPOINTMENT SUCCESSFULLY COMPLETED':  'ASC',
        'APPOINTMENT SUCCESSFUL':              'ASC',
        'NORMAL HEARING':                      'NORM',
        'ATTENDED NO SERVICE PROVIDED':        'ANSP',
        'HA USER':                             'USER',
        'HEARING AID USER':                    'USER',
    }

    PARENT_BLOCK_ORDER = (
        ('DR',   'DOCTOR'),
        ('MKT',  'MARKETING'),
        ('OTR',  'OUTREACH'),
        ('FUPM', 'FOLLOW UP'),
    )

    # =====================================================================
    # METRIC PREFIXES
    # =====================================================================
    INT_PREFIXES = (
        'da', 'htb', 'hta', 'hl', 'cp', 'bin', 'ha',
        'sphb', 'spha', 'ther', 'slpb', 'slpa', 'pap',
    )
    FLOAT_PREFIXES = (
        'asp', 'na_pct', 'hl_pct', 'conv_pct', 'bin_pct',
        'mrp', 'disc', 'gr', 'fit',
        'mrpsp', 'discsp', 'sgr',
        'mrpsl', 'discsl', 'slgr',
        'mrpgh', 'discgh', 'dgha',
        'mrpgp', 'discgp', 'dgsp',
        'mrpgl', 'discgl', 'dgsl',
        'nr_dev', 'nr_diag', 'nr_all',
    )
    RATIO_PREFIXES = ('asp', 'na_pct', 'hl_pct', 'conv_pct', 'bin_pct')

    # Standalone single-column metrics (no source breakdown)
    SINGLE_COLUMN_PREFIXES = ('can_ha', 'can_pap')

    # =====================================================================
    # ONCHANGE / ACTIONS
    # =====================================================================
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
        self.ensure_one()
        if not self.date_from or not self.date_to:
            raise ValidationError(_('Please select valid date range.'))
        if self.date_from > self.date_to:
            raise ValidationError(_('Date From cannot be greater than Date To.'))
        return self._generate_excel_report()

    # =====================================================================
    # SOURCE HIERARCHY
    # =====================================================================
    def _get_source_hierarchy(self):
        CustomSource = self.env['custom.source'].sudo()

        order_map = {
            code.upper(): idx
            for idx, (code, _label) in enumerate(self.PARENT_BLOCK_ORDER)
        }
        label_map = {
            code.upper(): label
            for code, label in self.PARENT_BLOCK_ORDER
        }

        parents = CustomSource.search([
            ('parent_id', '=', False),
            ('active', '=', True),
        ])

        parents = sorted(
            parents,
            key=lambda p: order_map.get((p.code or '').upper(), 999),
        )

        hierarchy = []
        for parent in parents:
            children = CustomSource.search([
                ('parent_id', '=', parent.id),
                ('active', '=', True),
            ], order='code')

            children_data = []
            for child in children:
                key = (
                    child.code.lower()
                    .replace(' ', '_')
                    .replace('.', '')
                    .replace('-', '_')
                )
                children_data.append({
                    'id': child.id,
                    'code': child.code,
                    'name': child.name,
                    'key': key,
                    'is_doctor': child.is_doctor,
                    'is_market': child.is_market,
                    'is_outreach': child.is_outreach,
                })

            if not children_data:
                continue

            pcode = (parent.code or '').upper()
            hierarchy.append({
                'parent_id': parent.id,
                'parent_code': parent.code,
                'parent_name': parent.name,
                'block_label': label_map.get(pcode, parent.name.upper()),
                'children': children_data,
            })

        return hierarchy

    def _build_source_map(self, hierarchy):
        source_map = {}
        all_keys = []
        for parent in hierarchy:
            for child in parent['children']:
                source_map[child['id']] = child['key']
                all_keys.append(child['key'])
        return source_map, all_keys

    def _get_source_key_for_appointment(self, appointment, source_map):
        if not appointment.ref_source:
            return None
        return source_map.get(appointment.ref_source.id)

    # =====================================================================
    # HELPERS
    # =====================================================================
    def _is_ha_product(self, product):
        if not product:
            return False
        item_type = False
        if hasattr(product, 'item_type'):
            item_type = product.item_type
        elif hasattr(product.product_tmpl_id, 'item_type'):
            item_type = product.product_tmpl_id.item_type
        return item_type == 'ha'

    def _appt_type_name(self, appointment):
        if appointment.appointment_type_id:
            return appointment.appointment_type_id.name
        return None

    def _is_order_cancel_type(self, appointment):
        return self._appt_type_name(appointment) == self.APPT_TYPE_ORDER_CANCEL

    def _outcome_codes(self, appointment):
        outcomes = appointment.appointment_outcome_ids
        codes = set()
        if not outcomes:
            return codes

        for o in outcomes:
            raw_code = (getattr(o, 'code', '') or '').strip().upper()
            raw_name = (
                getattr(o, 'outcome', None)
                or getattr(o, 'name', None)
                or ''
            ).strip().upper()

            if raw_code:
                mapped_code = self.OUTCOME_NAME_MAP.get(raw_code, raw_code)
                if mapped_code:
                    codes.add(mapped_code)
                continue

            if raw_name:
                mapped_name = self.OUTCOME_NAME_MAP.get(raw_name, raw_name)
                if mapped_name:
                    codes.add(mapped_name)

        return codes

    def _is_diagnostic_type(self, appointment):
        return self._appt_type_name(appointment) in (
            self.APPT_TYPE_DIAGNOSTIC,
            self.APPT_TYPE_TINNITUS,
        )

    def _is_hearing_test_type(self, appointment):
        return self._appt_type_name(appointment) == self.APPT_TYPE_HEARING_TEST

    def _is_speech_type(self, appointment):
        return self._appt_type_name(appointment) in self.SPEECH_TYPES

    def _is_sleep_type(self, appointment):
        return self._appt_type_name(appointment) == self.APPT_TYPE_SLEEP

    def _is_device_sale_type(self, appointment):
        return self._appt_type_name(appointment) == self.APPT_TYPE_DEVICE_SALE

    def _is_fitting_type(self, appointment):
        return self._appt_type_name(appointment) == self.APPT_TYPE_FITTING

    def _is_attended(self, appointment):
        if appointment.status != 'completed':
            return False
        codes = self._outcome_codes(appointment)
        excluded = {c.upper() for c in self.EXCLUDED_OUTCOMES}
        if codes & excluded:
            return False
        return True

    def _has_hearing_loss(self, appointment):
        codes = self._outcome_codes(appointment)
        hl_set = {c.upper() for c in self.HEARING_LOSS_OUTCOMES}
        return bool(codes & hl_set)

    def _is_scm_order_completed(self, sale_order):
        if not sale_order:
            return False
        is_scm = getattr(sale_order, 'is_scm_order', True)
        is_done = sale_order.state in ('sale', 'done')
        return is_scm and is_done

    def _line_amounts(self, line):
        mrp = line.price_unit * line.product_uom_qty
        gross = getattr(line, 'price_subtotal_after_discount', None) or line.price_subtotal
        discount = mrp - gross
        return mrp, discount, gross

    def _get_clinics(self):
        domain = []
        if self.clinic_ids:
            domain.append(('id', 'in', self.clinic_ids.ids))
        if self.area_manager_id:
            domain.append(('area_manager_id', '=', self.area_manager_id.id))
        if self.region:
            domain.append(('region', '=', self.region))
        return self.env['resonnocare.clinic'].search(
            domain, order='region, area_manager_id, name'
        )

    def _get_appointments(self, clinic):
        return self.env['resonnocare.appointment'].search([
            ('clinic_id', '=', clinic.id),
            ('appointment_date', '>=', self.date_from),
            ('appointment_date', '<=', self.date_to),
        ])

    def _get_return_order_amount(self, return_order):
        """Return the negative sale order amount from return_order_id."""
        if not return_order:
            return 0.0
        amt = (
            getattr(return_order, 'amount_total', None)
            or getattr(return_order, 'amount_untaxed', None)
            or getattr(return_order, 'amount', None)
            or 0.0
        )
        try:
            amt = float(amt)
        except Exception:
            amt = 0.0
        # Return order amounts are cancellations => always negative
        return -abs(amt)

    def _classify_cancel_bucket(self, cancel_appt, return_order):
        """Decide whether an Order Cancel appointment belongs to HA or PAP.
        Checks the linked sale/return orders' products first, then falls back
        to the appointment type / parent appointment.
        """
        # 1) Check products on return order or linked sale order lines
        orders_to_check = []
        if return_order:
            orders_to_check.append(return_order)
        so = getattr(cancel_appt, 'sale_order_id', False) or (
            cancel_appt.parent_appointment_id.sale_order_id
            if cancel_appt.parent_appointment_id else False
        )
        if so:
            orders_to_check.append(so)

        for order in orders_to_check:
            for line in getattr(order, 'order_line', []):
                product = getattr(line, 'product_id', False)
                if not product:
                    continue
                tmpl = getattr(product, 'product_tmpl_id', product)
                cat = getattr(tmpl, 'item_category', '') or ''
                if 'Sleep' in str(cat) or (getattr(tmpl, 'item_type', '') or '').lower() == 'pap':
                    return 'pap'
                if self._is_ha_product(product):
                    return 'ha'
                if 'Speech' in str(cat):
                    return 'ha'  # HA bucket fallback per current layout

        # 2) Parent appointment type hint
        if cancel_appt.parent_appointment_id:
            if self._is_sleep_type(cancel_appt.parent_appointment_id):
                return 'pap'
            if (self._is_hearing_test_type(cancel_appt.parent_appointment_id) or
                    self._is_diagnostic_type(cancel_appt.parent_appointment_id) or
                    self._is_device_sale_type(cancel_appt.parent_appointment_id) or
                    self._is_fitting_type(cancel_appt.parent_appointment_id)):
                return 'ha'

        # 3) Default: treat as HA cancellation
        return 'ha'

    # =====================================================================
    # METRICS
    # =====================================================================
    def _empty_metrics(self, all_keys):
        m = {}

        # HA funnel
        m['diag_appts']              = 0
        m['ht_booked']               = 0
        m['ht_attended']             = 0
        m['hearing_loss']            = 0
        m['conversions_ha']          = 0
        m['binaural']                = 0
        m['ha_units']                = 0
        m['asp']                     = 0.0
        m['mrp_ha']                  = 0.0
        m['disc_rev_ha']             = 0.0
        m['gross_rev_ha']            = 0.0
        m['fitt_rev_ha']             = 0.0

        # HA ratio KPIs
        m['na_pct']                  = 0.0
        m['hl_pct']                  = 0.0
        m['conv_pct']                = 0.0
        m['bin_pct']                 = 0.0

        # Speech
        m['speech_booked']           = 0
        m['speech_attended']         = 0
        m['therapy_enrolls']         = 0
        m['mrp_speech']              = 0.0
        m['disc_rev_speech']         = 0.0
        m['gross_rev_speech']        = 0.0

        # Sleep
        m['sleep_booked']            = 0
        m['sleep_attended']          = 0
        m['pap_conversions']         = 0
        m['mrp_sleep']               = 0.0
        m['disc_rev_sleep']          = 0.0
        m['gross_rev_sleep']         = 0.0

        # Diagnostics
        m['mrp_diag_ha']             = 0.0
        m['disc_rev_diag_ha']        = 0.0
        m['gross_rev_diag_ha']       = 0.0
        m['mrp_diag_speech']         = 0.0
        m['disc_rev_diag_speech']    = 0.0
        m['gross_rev_diag_speech']   = 0.0
        m['mrp_diag_sleep']          = 0.0
        m['disc_rev_diag_sleep']     = 0.0
        m['gross_rev_diag_sleep']    = 0.0

        # Net Revenue rollups
        m['net_rev_device']          = 0.0
        m['net_rev_diag']            = 0.0
        m['net_rev_all']             = 0.0

        # Cancellations (standalone, negative amounts)
        m['cancellation_ha']         = 0.0
        m['cancellation_pap']        = 0.0

        # Dynamic per-source
        for prefix in self.INT_PREFIXES:
            for key in all_keys:
                m[f'{prefix}_{key}'] = 0
        for prefix in self.FLOAT_PREFIXES:
            for key in all_keys:
                m[f'{prefix}_{key}'] = 0.0

        return m

    def _compute_clinic_metrics(self, clinic, source_map, all_keys):
        m = self._empty_metrics(all_keys)
        appointments = self._get_appointments(clinic)

        seen_diag_so_lines = set()
        seen_fit_so_lines  = set()
        seen_return_orders = set()

        for appt in appointments:
            source_key = self._get_source_key_for_appointment(appt, source_map)
            dyn_key = source_key if source_key in all_keys else None

            def bump(prefix, val):
                if dyn_key:
                    k = f'{prefix}_{dyn_key}'
                    if k in m:
                        m[k] += val

            is_completed = appt.status == 'completed'
            is_attended  = self._is_attended(appt)

            sale_order = appt.sale_order_id or (
                appt.parent_appointment_id.sale_order_id
                if appt.parent_appointment_id else False
            )

            # -----------------------------------------------------
            # BLOCK A: HA FUNNEL
            # -----------------------------------------------------
            if self._is_diagnostic_type(appt):
                m['diag_appts'] += 1
                bump('da', 1)

            if self._is_hearing_test_type(appt):
                m['ht_booked'] += 1
                bump('htb', 1)

            if self._is_hearing_test_type(appt) and is_attended:
                m['ht_attended'] += 1
                bump('hta', 1)
                if self._has_hearing_loss(appt):
                    m['hearing_loss'] += 1
                    bump('hl', 1)

            if self._is_device_sale_type(appt) and self._is_scm_order_completed(sale_order):
                m['conversions_ha'] += 1
                bump('cp', 1)

                ha_lines = sale_order.order_line.filtered(
                    lambda l: l.product_id and self._is_ha_product(l.product_id)
                )
                if ha_lines:
                    ha_qty = sum(ha_lines.mapped('product_uom_qty'))
                    if ha_qty >= 2:
                        m['binaural'] += 1
                        bump('bin', 1)

                    m['ha_units'] += int(ha_qty)
                    bump('ha', int(ha_qty))

                    mrp = disc = gross = 0.0
                    for l in ha_lines:
                        a, b, c = self._line_amounts(l)
                        mrp += a
                        disc += b
                        gross += c
                    m['mrp_ha'] += mrp
                    bump('mrp', mrp)
                    m['disc_rev_ha'] += disc
                    bump('disc', disc)
                    m['gross_rev_ha'] += gross
                    bump('gr', gross)

            # -----------------------------------------------------
            # BLOCK B: SPEECH
            # -----------------------------------------------------
            if self._is_speech_type(appt):
                m['speech_booked'] += 1
                bump('sphb', 1)

                if is_attended:
                    m['speech_attended'] += 1
                    bump('spha', 1)

                if is_completed:
                    m['therapy_enrolls'] += 1
                    bump('ther', 1)

                if sale_order and is_completed:
                    sp_lines = sale_order.order_line.filtered(
                        lambda l: l.product_id and
                                  l.product_id.product_tmpl_id.item_category == 'Speech'
                    )
                    if sp_lines:
                        mrp = disc = gross = 0.0
                        for l in sp_lines:
                            a, b, c = self._line_amounts(l)
                            mrp += a
                            disc += b
                            gross += c
                        m['mrp_speech'] += mrp
                        bump('mrpsp', mrp)
                        m['disc_rev_speech'] += disc
                        bump('discsp', disc)
                        m['gross_rev_speech'] += gross
                        bump('sgr', gross)

            # -----------------------------------------------------
            # BLOCK C: SLEEP
            # -----------------------------------------------------
            if self._is_sleep_type(appt):
                m['sleep_booked'] += 1
                bump('slpb', 1)

                if is_attended:
                    m['sleep_attended'] += 1
                    bump('slpa', 1)

                if self._is_scm_order_completed(sale_order):
                    m['pap_conversions'] += 1
                    bump('pap', 1)

                if sale_order and is_completed:
                    sl_lines = sale_order.order_line.filtered(
                        lambda l: l.product_id and
                                  l.product_id.product_tmpl_id.item_category == 'Sleep'
                    )
                    if sl_lines:
                        mrp = disc = gross = 0.0
                        for l in sl_lines:
                            a, b, c = self._line_amounts(l)
                            mrp += a
                            disc += b
                            gross += c
                        m['mrp_sleep'] += mrp
                        bump('mrpsl', mrp)
                        m['disc_rev_sleep'] += disc
                        bump('discsl', disc)
                        m['gross_rev_sleep'] += gross
                        bump('slgr', gross)

            # -----------------------------------------------------
            # BLOCK D: DIAGNOSTICS REVENUE
            # -----------------------------------------------------
            if is_completed and sale_order:
                diag_bucket = None

                if self._appt_type_name(appt) in self.DIAG_HA_APPT_TYPES:
                    diag_bucket = 'ha'
                elif self._is_speech_type(appt):
                    diag_bucket = 'speech'
                elif self._is_sleep_type(appt):
                    diag_bucket = 'sleep'

                if diag_bucket:
                    so_mrp = so_disc = so_gross = 0.0
                    for line in sale_order.order_line:
                        if not line.product_id:
                            continue
                        if line.id in seen_diag_so_lines:
                            continue
                        seen_diag_so_lines.add(line.id)

                        a, b, c = self._line_amounts(line)
                        so_mrp   += a
                        so_disc  += b
                        so_gross += c

                    if diag_bucket == 'ha':
                        m['mrp_diag_ha']       += so_mrp
                        bump('mrpgh', so_mrp)
                        m['disc_rev_diag_ha']  += so_disc
                        bump('discgh', so_disc)
                        m['gross_rev_diag_ha'] += so_gross
                        bump('dgha', so_gross)
                    elif diag_bucket == 'speech':
                        m['mrp_diag_speech']       += so_mrp
                        bump('mrpgp', so_mrp)
                        m['disc_rev_diag_speech']  += so_disc
                        bump('discgp', so_disc)
                        m['gross_rev_diag_speech'] += so_gross
                        bump('dgsp', so_gross)
                    elif diag_bucket == 'sleep':
                        m['mrp_diag_sleep']        += so_mrp
                        bump('mrpgl', so_mrp)
                        m['disc_rev_diag_sleep']   += so_disc
                        bump('discgl', so_disc)
                        m['gross_rev_diag_sleep']  += so_gross
                        bump('dgsl', so_gross)

            # -----------------------------------------------------
            # BLOCK E: FITTING REVENUE (HA)
            # -----------------------------------------------------
            if self._is_fitting_type(appt) and is_completed and sale_order:
                fit_rev = 0.0
                for l in sale_order.order_line:
                    if l.id in seen_fit_so_lines:
                        continue
                    seen_fit_so_lines.add(l.id)
                    _, _, gross = self._line_amounts(l)
                    fit_rev += gross
                m['fitt_rev_ha'] += fit_rev
                bump('fit', fit_rev)

            # -----------------------------------------------------
            # BLOCK F: CANCELLATIONS (HA & PAP) — negative amounts
            #   From Order Cancel appointments carrying return_order_id.
            # -----------------------------------------------------
            return_order = (
                getattr(appt, 'return_order_id', False)
                or (getattr(sale_order, 'return_order_id', False) if sale_order else False)
            )

            if return_order and self._is_order_cancel_type(appt):
                ro_id = return_order.id if hasattr(return_order, 'id') else return_order
                if ro_id not in seen_return_orders:
                    seen_return_orders.add(ro_id)
                    cancel_amt = self._get_return_order_amount(return_order)
                    bucket = self._classify_cancel_bucket(appt, return_order)
                    if bucket == 'pap':
                        m['cancellation_pap'] += cancel_amt
                    else:
                        m['cancellation_ha'] += cancel_amt

        # -----------------------------------------------------------------
        # NET REVENUE ROLLUPS
        # -----------------------------------------------------------------
        m['net_rev_device'] = (
            m['gross_rev_ha']
            + m['gross_rev_speech']
            + m['gross_rev_sleep']
            + m['fitt_rev_ha']
        )
        m['net_rev_diag'] = (
            m['gross_rev_diag_ha']
            + m['gross_rev_diag_speech']
            + m['gross_rev_diag_sleep']
        )
        m['net_rev_all'] = m['net_rev_device'] + m['net_rev_diag']

        # -----------------------------------------------------------------
        # DERIVED METRICS (ratios) — OVERALL
        # -----------------------------------------------------------------
        m['asp'] = (m['gross_rev_ha'] / m['ha_units']) if m['ha_units'] else 0.0
        m['na_pct'] = (m['ht_attended'] / m['ht_booked']) * 100 if m['ht_booked'] else 0.0
        m['hl_pct'] = (m['hearing_loss'] / m['ht_attended']) * 100 if m['ht_attended'] else 0.0
        m['conv_pct'] = (m['conversions_ha'] / m['hearing_loss']) * 100 if m['hearing_loss'] else 0.0
        m['bin_pct'] = (m['binaural'] / m['conversions_ha']) * 100 if m['conversions_ha'] else 0.0

        # -----------------------------------------------------------------
        # DERIVED METRICS (ratios + net revenue) — PER SOURCE
        # -----------------------------------------------------------------
        for key in all_keys:
            units  = m.get(f'ha_{key}', 0)
            booked = m.get(f'htb_{key}', 0)
            att    = m.get(f'hta_{key}', 0)
            hl     = m.get(f'hl_{key}', 0)
            conv   = m.get(f'cp_{key}', 0)
            bin_   = m.get(f'bin_{key}', 0)
            gross  = m.get(f'gr_{key}', 0.0)

            m[f'asp_{key}']      = (gross / units) if units else 0.0
            m[f'na_pct_{key}']   = (att / booked) * 100 if booked else 0.0
            m[f'hl_pct_{key}']   = (hl / att) * 100 if att else 0.0
            m[f'conv_pct_{key}'] = (conv / hl) * 100 if hl else 0.0
            m[f'bin_pct_{key}']  = (bin_ / conv) * 100 if conv else 0.0

            m[f'nr_dev_{key}'] = (
                m.get(f'gr_{key}', 0.0)
                + m.get(f'sgr_{key}', 0.0)
                + m.get(f'slgr_{key}', 0.0)
                + m.get(f'fit_{key}', 0.0)
            )
            m[f'nr_diag_{key}'] = (
                m.get(f'dgha_{key}', 0.0)
                + m.get(f'dgsp_{key}', 0.0)
                + m.get(f'dgsl_{key}', 0.0)
            )
            m[f'nr_all_{key}'] = m[f'nr_dev_{key}'] + m[f'nr_diag_{key}']

        return m


    














    def _write_sheet_to_workbook(self, workbook, sheet_name, clinics,
                                    hierarchy, source_map, all_keys,
                                    formats, rtype):
        ws = workbook.add_worksheet(sheet_name)
        ws.set_zoom(70)

        HEADER_ROW_METRIC = 0
        HEADER_ROW_PARENT = 1
        HEADER_ROW_CHILD  = 2
        DATA_START_ROW    = 3

        base_header_format     = formats['base_header']
        parent_header_format   = formats['parent_header']
        overall_header_format  = formats['overall_header']
        child_header_format    = formats['child_header']
        cancel_header_format   = formats['cancel_header']
        text_format            = formats['text']
        text_left_format       = formats['text_left']
        number_format          = formats['number']
        currency_format        = formats['currency']
        percent_format         = formats['percent']
        am_header_format       = formats['am_header']
        date_format            = formats['date']
        total_format           = formats['total']['text']
        total_left_format      = formats['total']['text_left']
        region_total_format    = formats['region']['text']
        region_total_left_format = formats['region']['text_left']
        india_total_format     = formats['india']['text']
        india_total_left_format = formats['india']['text_left']

        base_headers = [
            ('Store Name', 30),
            ('StoreCode', 10),
            ('City', 14),
            ('State', 14),
            ('Area Manager', 14),
            ('Region', 10),
            ('Clinic Type', 10),
            ('Opening Date', 12),
            ('Store Version', 14),
        ]
        for i, (h, w) in enumerate(base_headers):
            ws.merge_range(HEADER_ROW_METRIC, i, HEADER_ROW_CHILD, i,
                            h, base_header_format)
            ws.set_column(i, i, w)

        METRIC_GROUPS = [
            ('TOTAL # DIAGNOSTIC APPTS',                 'da',       'number'),
            ('TOTAL # HEARING TEST BOOKED',              'htb',      'number'),
            ('TOTAL # HEARING TEST ATTENDED',            'hta',      'number'),
            ('NET ATTENDANCE %',                         'na_pct',   'percent'),
            ('TOTAL # HEARING LOSS',                     'hl',       'number'),
            ('HEARING TEST OPPORTUNITY % (HL)',          'hl_pct',   'percent'),
            ('# CONVERSIONS (Rx) (HA)',                  'cp',       'number'),
            ('CONVERSION RATE %',                        'conv_pct', 'percent'),
            ('# BINAURAL (Rx)',                          'bin',      'number'),
            ('BINAURAL RATE %',                          'bin_pct',  'percent'),
            ('HA UNITS',                                 'ha',       'number'),
            ('ASP',                                      'asp',      'currency'),
            ('MRP (HA)',                                 'mrp',      'currency'),
            ('DISCOUNT (HA)',                            'disc',     'currency'),
            ('GROSS REVENUE (HA)',                       'gr',       'currency'),
            ('FITTING REVENUE (HA)',                     'fit',      'currency'),

            ('MRP (AUDIOLOGY DIAGNOSTICS)',              'mrpgh',    'currency'),
            ('DISCOUNT (AUDIOLOGY DIAGNOSTICS)',         'discgh',   'currency'),
            ('GROSS REVENUE (AUDIOLOGY DIAGNOSTICS)',    'dgha',     'currency'),

            ('TOTAL # SPEECH APPT BOOKED',               'sphb',     'number'),
            ('TOTAL # SPEECH APPT ATTENDED',             'spha',     'number'),
            ('TOTAL # THERAPY ENROLLS',                  'ther',     'number'),

            ('MRP (SPEECH - Assessment +Therapy)',       'mrpgp',    'currency'),
            ('DISCOUNT (SPEECH - Assessment +Therapy)',  'discgp',   'currency'),
            ('GROSS REVENUE (SPEECH - Assessment +Therapy)', 'dgsp', 'currency'),

            ('TOTAL # SLEEP APPT BOOKED',                'slpb',     'number'),
            ('TOTAL # SLEEP APPT ATTENDED',              'slpa',     'number'),
            ('TOTAL # CONVERSION (Rx) PAP',              'pap',      'number'),

            ('MRP (SLEEP TEST + PAP RENTAL+PAP SALE)',                'mrpgl',    'currency'),
            ('DISCOUNT (SLEEP SLEEP TEST + PAP RENTAL+PAP SALE)',     'discgl',   'currency'),
            ('GROSS REVENUE (SLEEP SLEEP TEST + PAP RENTAL+PAP SALE)', 'dgsl',    'currency'),

            ('TOTAL NET REVENUE (DEVICE/THERAPY)',       'nr_dev',   'currency'),
            ('TOTAL NET REVENUE (DIAGNOSTICS)',          'nr_diag',  'currency'),
            ('TOTAL NET REVENUE ALL SERVICES',           'nr_all',   'currency'),

            ('Cancellation HA',                          'can_ha',   'currency'),
            ('Cancellation PAP',                         'can_pap',  'currency'),
        ]

        col = 9
        metric_start_cols = {}

        for metric_name, prefix, fmt_type in METRIC_GROUPS:
            start_col = col
            is_single = prefix in self.SINGLE_COLUMN_PREFIXES

            if is_single:
                ws.write(HEADER_ROW_METRIC, start_col, metric_name, cancel_header_format)
                ws.merge_range(HEADER_ROW_PARENT, start_col,
                                HEADER_ROW_CHILD,  start_col,
                                'OVERALL', overall_header_format)
                ws.set_column(start_col, start_col, 16)

                metric_start_cols[prefix] = {
                    'start': start_col,
                    'overall': start_col,
                    'children': {},
                    'fmt_type': fmt_type,
                    'single': True,
                }
                col = start_col + 1
                continue

            parent_span_start = col

            for parent in hierarchy:
                valid_children = [c for c in parent['children'] if c['key'] in all_keys]
                if not valid_children:
                    continue
                span = len(valid_children)
                ws.merge_range(
                    HEADER_ROW_PARENT, parent_span_start,
                    HEADER_ROW_PARENT, parent_span_start + span - 1,
                    parent['block_label'], parent_header_format
                )
                parent_span_start += span

            overall_col = parent_span_start
            ws.merge_range(HEADER_ROW_PARENT, overall_col,
                            HEADER_ROW_CHILD,  overall_col,
                            'OVERALL', overall_header_format)
            ws.set_column(overall_col, overall_col, 12)

            child_col = start_col
            child_col_map = {}
            for parent in hierarchy:
                for child in parent['children']:
                    if child['key'] not in all_keys:
                        continue
                    ws.write(HEADER_ROW_CHILD, child_col, child['name'], child_header_format)
                    ws.set_column(child_col, child_col, 11)
                    child_col_map[child['key']] = child_col
                    child_col += 1

            ws.merge_range(HEADER_ROW_METRIC, start_col,
                            HEADER_ROW_METRIC, overall_col,
                            metric_name, base_header_format)

            metric_start_cols[prefix] = {
                'start': start_col,
                'overall': overall_col,
                'children': child_col_map,
                'fmt_type': fmt_type,
                'single': False,
            }
            col = overall_col + 1

        opening_date_col = col
        ws.merge_range(HEADER_ROW_METRIC, opening_date_col,
                        HEADER_ROW_CHILD,  opening_date_col,
                        'Opening Date', base_header_format)
        ws.set_column(opening_date_col, opening_date_col, 12)

        closed_date_col = col + 1
        ws.merge_range(HEADER_ROW_METRIC, closed_date_col,
                        HEADER_ROW_CHILD,  closed_date_col,
                        'Closed Date', base_header_format)
        ws.set_column(closed_date_col, closed_date_col, 12)

        total_cols = col + 2

        overall_map = {
            'da':     'diag_appts',
            'htb':    'ht_booked',
            'hta':    'ht_attended',
            'hl':     'hearing_loss',
            'cp':     'conversions_ha',
            'bin':    'binaural',
            'ha':     'ha_units',
            'asp':    'asp',
            'na_pct':   'na_pct',
            'hl_pct':   'hl_pct',
            'conv_pct': 'conv_pct',
            'bin_pct':  'bin_pct',

            'mrp':    'mrp_ha',
            'disc':   'disc_rev_ha',
            'gr':     'gross_rev_ha',
            'fit':    'fitt_rev_ha',

            'sphb':   'speech_booked',
            'spha':   'speech_attended',
            'ther':   'therapy_enrolls',
            'mrpsp':  'mrp_speech',
            'discsp': 'disc_rev_speech',
            'sgr':    'gross_rev_speech',

            'slpb':   'sleep_booked',
            'slpa':   'sleep_attended',
            'pap':    'pap_conversions',
            'mrpsl':  'mrp_sleep',
            'discsl': 'disc_rev_sleep',
            'slgr':   'gross_rev_sleep',

            'mrpgh':  'mrp_diag_ha',
            'discgh': 'disc_rev_diag_ha',
            'dgha':   'gross_rev_diag_ha',
            'mrpgp':  'mrp_diag_speech',
            'discgp': 'disc_rev_diag_speech',
            'dgsp':   'gross_rev_diag_speech',
            'mrpgl':  'mrp_diag_sleep',
            'discgl': 'disc_rev_diag_sleep',
            'dgsl':   'gross_rev_diag_sleep',

            'nr_dev':  'net_rev_device',
            'nr_diag': 'net_rev_diag',
            'nr_all':  'net_rev_all',

            'can_ha':  'cancellation_ha',
            'can_pap': 'cancellation_pap',
        }


    # =====================================================================
    # DATE RANGE HELPER FOR ALL REPORT TYPES
    # =====================================================================
    def _compute_date_range_for_type(self, rtype, custom_from=None, custom_to=None):
        today = fields.Date.today()
        if rtype == 'ytd':
            # Financial year (April 1)
            if today.month >= 4:
                d_from = date(today.year, 4, 1)
            else:
                d_from = date(today.year - 1, 4, 1)
            return d_from, today
        elif rtype == 'mtd':
            return date(today.year, today.month, 1), today
        elif rtype == 'wtd':
            monday = today - timedelta(days=today.weekday())
            return monday, today
        elif rtype == 'yday':
            yesterday = today - timedelta(days=1)
            return yesterday, yesterday
        else:  # custom
            return custom_from, custom_to

    # =====================================================================
    # GENERATE ALL REPORT TYPES IN ONE WORKBOOK + EMAIL
    # =====================================================================
    def action_generate_all_reports_and_email(self):
        """Generate all 5 report types in one workbook, then email the file."""
        self.ensure_one()

        all_types = [
            ('ytd', 'YTD'),
            ('mtd', 'MTD'),
            ('wtd', 'WTD'),
            ('yday', 'YDAY'),
            ('custom', 'CUSTOM'),
        ]

        clinics = self._get_clinics()
        if not clinics:
            raise ValidationError(_('No clinics found.'))

        hierarchy = self._get_source_hierarchy()
        source_map, all_keys = self._build_source_map(hierarchy)
        if not all_keys:
            raise ValidationError(
                _('No custom source children found. Please configure Source Hierarchy.')
            )

        output = io.BytesIO()
        workbook = xlsxwriter.Workbook(output, {'in_memory': True})

        # Build formats once (same as original)
        formats = self._build_excel_formats(workbook)

        for rtype, sheet_name in all_types:
            d_from, d_to = self._compute_date_range_for_type(
                rtype,
                custom_from=self.date_from if rtype == 'custom' else None,
                custom_to=self.date_to if rtype == 'custom' else None,
            )
            if rtype == 'custom' and (not d_from or not d_to):
                continue
            if not d_from or not d_to or d_from > d_to:
                continue

            # Temporarily set dates on the wizard for the existing helpers
            original_from, original_to = self.date_from, self.date_to
            self.date_from, self.date_to = d_from, d_to

            self._write_sheet_to_workbook(
                workbook, sheet_name, clinics, hierarchy,
                source_map, all_keys, formats, rtype
            )

            self.date_from, self.date_to = original_from, original_to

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
            'res_model': 'cdt.journey.report.wizard',
            'res_id': self.id,
        })

        # Send email to heads
        self._send_report_email(attachment, file_name)

        return {
            'type': 'ir.actions.act_url',
            'url': f'/web/content/{attachment.id}?download=true',
            'target': 'new',
        }

    # =====================================================================
    # EMAIL TO HEADS (HARDCODED)
    # =====================================================================
    def _send_report_email(self, attachment, file_name):
        emails = [
            'head1@example.com',
            'head2@example.com',
            'manager@example.com',
        ]
        subject = f"CDT Journey Report - {file_name}"
        body = (
            "<p>Hello,</p>"
            "<p>Please find attached the consolidated CDT Journey Report "
            "containing all report types (YTD, MTD, WTD, Yesterday, Custom).</p>"
            "<p>Regards,<br/>Odoo System</p>"
        )
        mail = self.env['mail.mail'].create({
            'subject': subject,
            'body_html': body,
            'email_to': ','.join(emails),
            'attachment_ids': [(4, attachment.id)],
        })
        mail.send()

    # =====================================================================
    # FORMAT BUILDER (reusable across sheets)
    # =====================================================================
    def _build_excel_formats(self, workbook):
        parent_header_format = workbook.add_format({
            'bold': True, 'text_wrap': True, 'valign': 'vcenter', 'align': 'center',
            'fg_color': '#1F4E78', 'font_color': 'white', 'border': 1, 'font_size': 10
        })
        child_header_format = workbook.add_format({
            'bold': True, 'text_wrap': True, 'valign': 'vcenter', 'align': 'center',
            'fg_color': '#D9E1F2', 'border': 1, 'font_size': 9
        })
        overall_header_format = workbook.add_format({
            'bold': True, 'text_wrap': True, 'valign': 'vcenter', 'align': 'center',
            'fg_color': '#FFD966', 'border': 1, 'font_size': 9
        })
        base_header_format = workbook.add_format({
            'bold': True, 'text_wrap': True, 'valign': 'vcenter', 'align': 'center',
            'fg_color': '#4472C4', 'font_color': 'white', 'border': 1, 'font_size': 9
        })
        cancel_header_format = workbook.add_format({
            'bold': True, 'text_wrap': True, 'valign': 'vcenter', 'align': 'center',
            'fg_color': '#C00000', 'font_color': 'white', 'border': 1, 'font_size': 9
        })
        text_format = workbook.add_format({
            'border': 1, 'font_size': 9, 'text_wrap': True, 'valign': 'vcenter'
        })
        text_left_format = workbook.add_format({
            'border': 1, 'font_size': 9, 'text_wrap': True, 'valign': 'vcenter', 'align': 'left'
        })
        number_format = workbook.add_format({
            'num_format': '#,##0', 'border': 1, 'font_size': 9,
            'align': 'center', 'valign': 'vcenter'
        })
        currency_format = workbook.add_format({
            'num_format': '#,##0', 'border': 1, 'font_size': 9,
            'align': 'right', 'valign': 'vcenter'
        })
        percent_format = workbook.add_format({
            'num_format': '0.00"%"', 'border': 1, 'font_size': 9,
            'align': 'center', 'valign': 'vcenter'
        })
        am_header_format = workbook.add_format({
            'bold': True, 'text_wrap': True, 'valign': 'vcenter', 'align': 'left',
            'fg_color': '#FFE699', 'border': 1, 'font_size': 10
        })
        total_format = workbook.add_format({
            'bold': True, 'border': 1, 'font_size': 9, 'align': 'center',
            'valign': 'vcenter', 'fg_color': '#E2EFDA'
        })
        total_left_format = workbook.add_format({
            'bold': True, 'border': 1, 'font_size': 9, 'align': 'left',
            'valign': 'vcenter', 'fg_color': '#E2EFDA'
        })
        total_number_format = workbook.add_format({
            'bold': True, 'num_format': '#,##0', 'border': 1, 'font_size': 9,
            'align': 'center', 'valign': 'vcenter', 'fg_color': '#E2EFDA'
        })
        total_currency_format = workbook.add_format({
            'bold': True, 'num_format': '#,##0', 'border': 1, 'font_size': 9,
            'align': 'right', 'valign': 'vcenter', 'fg_color': '#E2EFDA'
        })
        total_percent_format = workbook.add_format({
            'bold': True, 'num_format': '0.00"%"', 'border': 1, 'font_size': 9,
            'align': 'center', 'valign': 'vcenter', 'fg_color': '#E2EFDA'
        })
        region_total_format = workbook.add_format({
            'bold': True, 'border': 1, 'font_size': 9, 'align': 'center',
            'valign': 'vcenter', 'fg_color': '#DAEEF3'
        })
        region_total_left_format = workbook.add_format({
            'bold': True, 'border': 1, 'font_size': 9, 'align': 'left',
            'valign': 'vcenter', 'fg_color': '#DAEEF3'
        })
        region_total_number_format = workbook.add_format({
            'bold': True, 'num_format': '#,##0', 'border': 1, 'font_size': 9,
            'align': 'center', 'valign': 'vcenter', 'fg_color': '#DAEEF3'
        })
        region_total_currency_format = workbook.add_format({
            'bold': True, 'num_format': '#,##0', 'border': 1, 'font_size': 9,
            'align': 'right', 'valign': 'vcenter', 'fg_color': '#DAEEF3'
        })
        region_total_percent_format = workbook.add_format({
            'bold': True, 'num_format': '0.00"%"', 'border': 1, 'font_size': 9,
            'align': 'center', 'valign': 'vcenter', 'fg_color': '#DAEEF3'
        })
        india_total_format = workbook.add_format({
            'bold': True, 'border': 1, 'font_size': 9, 'align': 'center',
            'valign': 'vcenter', 'fg_color': '#FFC7CE'
        })
        india_total_left_format = workbook.add_format({
            'bold': True, 'border': 1, 'font_size': 9, 'align': 'left',
            'valign': 'vcenter', 'fg_color': '#FFC7CE'
        })
        india_total_number_format = workbook.add_format({
            'bold': True, 'num_format': '#,##0', 'border': 1, 'font_size': 9,
            'align': 'center', 'valign': 'vcenter', 'fg_color': '#FFC7CE'
        })
        india_total_currency_format = workbook.add_format({
            'bold': True, 'num_format': '#,##0', 'border': 1, 'font_size': 9,
            'align': 'right', 'valign': 'vcenter', 'fg_color': '#FFC7CE'
        })
        india_total_percent_format = workbook.add_format({
            'bold': True, 'num_format': '0.00"%"', 'border': 1, 'font_size': 9,
            'align': 'center', 'valign': 'vcenter', 'fg_color': '#FFC7CE'
        })
        date_format = workbook.add_format({
            'border': 1, 'font_size': 9, 'num_format': 'dd-mmm-yyyy',
            'align': 'center', 'valign': 'vcenter'
        })

        return {
            'parent_header': parent_header_format,
            'child_header': child_header_format,
            'overall_header': overall_header_format,
            'base_header': base_header_format,
            'cancel_header': cancel_header_format,
            'text': text_format,
            'text_left': text_left_format,
            'number': number_format,
            'currency': currency_format,
            'percent': percent_format,
            'am_header': am_header_format,
            'date': date_format,
            'total': {
                'number': total_number_format,
                'currency': total_currency_format,
                'percent': total_percent_format,
                'text': total_format,
                'text_left': total_left_format,
            },
            'region': {
                'number': region_total_number_format,
                'currency': region_total_currency_format,
                'percent': region_total_percent_format,
                'text': region_total_format,
                'text_left': region_total_left_format,
            },
            'india': {
                'number': india_total_number_format,
                'currency': india_total_currency_format,
                'percent': india_total_percent_format,
                'text': india_total_format,
                'text_left': india_total_left_format,
            },
        }
    









    # =====================================================================
    # EXCEL GENERATION
    # =====================================================================
    def _generate_excel_report(self):
        clinics = self._get_clinics()
        if not clinics:
            raise ValidationError(_('No clinics found.'))

        hierarchy = self._get_source_hierarchy()
        source_map, all_keys = self._build_source_map(hierarchy)
        if not all_keys:
            raise ValidationError(
                _('No custom source children found. Please configure Source Hierarchy.')
            )

        output = io.BytesIO()
        workbook = xlsxwriter.Workbook(output, {'in_memory': True})

        parent_header_format = workbook.add_format({
            'bold': True, 'text_wrap': True, 'valign': 'vcenter', 'align': 'center',
            'fg_color': '#1F4E78', 'font_color': 'white', 'border': 1, 'font_size': 10
        })
        child_header_format = workbook.add_format({
            'bold': True, 'text_wrap': True, 'valign': 'vcenter', 'align': 'center',
            'fg_color': '#D9E1F2', 'border': 1, 'font_size': 9
        })
        overall_header_format = workbook.add_format({
            'bold': True, 'text_wrap': True, 'valign': 'vcenter', 'align': 'center',
            'fg_color': '#FFD966', 'border': 1, 'font_size': 9
        })
        base_header_format = workbook.add_format({
            'bold': True, 'text_wrap': True, 'valign': 'vcenter', 'align': 'center',
            'fg_color': '#4472C4', 'font_color': 'white', 'border': 1, 'font_size': 9
        })
        cancel_header_format = workbook.add_format({
            'bold': True, 'text_wrap': True, 'valign': 'vcenter', 'align': 'center',
            'fg_color': '#C00000', 'font_color': 'white', 'border': 1, 'font_size': 9
        })
        text_format = workbook.add_format({
            'border': 1, 'font_size': 9, 'text_wrap': True, 'valign': 'vcenter'
        })
        text_left_format = workbook.add_format({
            'border': 1, 'font_size': 9, 'text_wrap': True, 'valign': 'vcenter', 'align': 'left'
        })
        number_format = workbook.add_format({
            'num_format': '#,##0', 'border': 1, 'font_size': 9,
            'align': 'center', 'valign': 'vcenter'
        })
        currency_format = workbook.add_format({
            'num_format': '#,##0', 'border': 1, 'font_size': 9,
            'align': 'right', 'valign': 'vcenter'
        })
        percent_format = workbook.add_format({
            'num_format': '0.00"%"', 'border': 1, 'font_size': 9,
            'align': 'center', 'valign': 'vcenter'
        })
        am_header_format = workbook.add_format({
            'bold': True, 'text_wrap': True, 'valign': 'vcenter', 'align': 'left',
            'fg_color': '#FFE699', 'border': 1, 'font_size': 10
        })
        total_format = workbook.add_format({
            'bold': True, 'border': 1, 'font_size': 9, 'align': 'center',
            'valign': 'vcenter', 'fg_color': '#E2EFDA'
        })
        total_left_format = workbook.add_format({
            'bold': True, 'border': 1, 'font_size': 9, 'align': 'left',
            'valign': 'vcenter', 'fg_color': '#E2EFDA'
        })
        total_number_format = workbook.add_format({
            'bold': True, 'num_format': '#,##0', 'border': 1, 'font_size': 9,
            'align': 'center', 'valign': 'vcenter', 'fg_color': '#E2EFDA'
        })
        total_currency_format = workbook.add_format({
            'bold': True, 'num_format': '#,##0', 'border': 1, 'font_size': 9,
            'align': 'right', 'valign': 'vcenter', 'fg_color': '#E2EFDA'
        })
        total_percent_format = workbook.add_format({
            'bold': True, 'num_format': '0.00"%"', 'border': 1, 'font_size': 9,
            'align': 'center', 'valign': 'vcenter', 'fg_color': '#E2EFDA'
        })
        region_total_format = workbook.add_format({
            'bold': True, 'border': 1, 'font_size': 9, 'align': 'center',
            'valign': 'vcenter', 'fg_color': '#DAEEF3'
        })
        region_total_left_format = workbook.add_format({
            'bold': True, 'border': 1, 'font_size': 9, 'align': 'left',
            'valign': 'vcenter', 'fg_color': '#DAEEF3'
        })
        region_total_number_format = workbook.add_format({
            'bold': True, 'num_format': '#,##0', 'border': 1, 'font_size': 9,
            'align': 'center', 'valign': 'vcenter', 'fg_color': '#DAEEF3'
        })
        region_total_currency_format = workbook.add_format({
            'bold': True, 'num_format': '#,##0', 'border': 1, 'font_size': 9,
            'align': 'right', 'valign': 'vcenter', 'fg_color': '#DAEEF3'
        })
        region_total_percent_format = workbook.add_format({
            'bold': True, 'num_format': '0.00"%"', 'border': 1, 'font_size': 9,
            'align': 'center', 'valign': 'vcenter', 'fg_color': '#DAEEF3'
        })
        india_total_format = workbook.add_format({
            'bold': True, 'border': 1, 'font_size': 9, 'align': 'center',
            'valign': 'vcenter', 'fg_color': '#FFC7CE'
        })
        india_total_left_format = workbook.add_format({
            'bold': True, 'border': 1, 'font_size': 9, 'align': 'left',
            'valign': 'vcenter', 'fg_color': '#FFC7CE'
        })
        india_total_number_format = workbook.add_format({
            'bold': True, 'num_format': '#,##0', 'border': 1, 'font_size': 9,
            'align': 'center', 'valign': 'vcenter', 'fg_color': '#FFC7CE'
        })
        india_total_currency_format = workbook.add_format({
            'bold': True, 'num_format': '#,##0', 'border': 1, 'font_size': 9,
            'align': 'right', 'valign': 'vcenter', 'fg_color': '#FFC7CE'
        })
        india_total_percent_format = workbook.add_format({
            'bold': True, 'num_format': '0.00"%"', 'border': 1, 'font_size': 9,
            'align': 'center', 'valign': 'vcenter', 'fg_color': '#FFC7CE'
        })
        date_format = workbook.add_format({
            'border': 1, 'font_size': 9, 'num_format': 'dd-mmm-yyyy',
            'align': 'center', 'valign': 'vcenter'
        })

        formats = {
            'number': number_format,
            'currency': currency_format,
            'percent': percent_format,
            'text': text_format,
            'text_left': text_left_format,
            'date': date_format,
            'total': {
                'number': total_number_format,
                'currency': total_currency_format,
                'percent': total_percent_format,
                'text': total_format,
                'text_left': total_left_format,
            },
            'region': {
                'number': region_total_number_format,
                'currency': region_total_currency_format,
                'percent': region_total_percent_format,
                'text': region_total_format,
                'text_left': region_total_left_format,
            },
            'india': {
                'number': india_total_number_format,
                'currency': india_total_currency_format,
                'percent': india_total_percent_format,
                'text': india_total_format,
                'text_left': india_total_left_format,
            },
        }

        sheet_name = self.report_type.upper()
        ws = workbook.add_worksheet(sheet_name)
        ws.set_zoom(70)

        HEADER_ROW_METRIC = 0
        HEADER_ROW_PARENT = 1
        HEADER_ROW_CHILD  = 2
        DATA_START_ROW    = 3

        base_headers = [
            ('Store Name', 30),
            ('StoreCode', 10),
            ('City', 14),
            ('State', 14),
            ('Area Manager', 14),
            ('Region', 10),
            ('Clinic Type', 10),
            ('Opening Date', 12),
            ('Store Version', 14),
        ]
        for i, (h, w) in enumerate(base_headers):
            ws.merge_range(HEADER_ROW_METRIC, i, HEADER_ROW_CHILD, i,
                           h, base_header_format)
            ws.set_column(i, i, w)

        # -----------------------------------------------------------------
        # METRIC GROUPS
        # -----------------------------------------------------------------
        METRIC_GROUPS = [
            # HA Funnel
            ('TOTAL # DIAGNOSTIC APPTS',                 'da',       'number'),
            ('TOTAL # HEARING TEST BOOKED',              'htb',      'number'),
            ('TOTAL # HEARING TEST ATTENDED',            'hta',      'number'),
            ('NET ATTENDANCE %',                         'na_pct',   'percent'),
            ('TOTAL # HEARING LOSS',                     'hl',       'number'),
            ('HEARING TEST OPPORTUNITY % (HL)',          'hl_pct',   'percent'),
            ('# CONVERSIONS (Rx) (HA)',                  'cp',       'number'),
            ('CONVERSION RATE %',                        'conv_pct', 'percent'),
            ('# BINAURAL (Rx)',                          'bin',      'number'),
            ('BINAURAL RATE %',                          'bin_pct',  'percent'),
            ('HA UNITS',                                 'ha',       'number'),
            ('ASP',                                      'asp',      'currency'),
            ('MRP (HA)',                                 'mrp',      'currency'),
            ('DISCOUNT (HA)',                            'disc',     'currency'),
            ('GROSS REVENUE (HA)',                       'gr',       'currency'),
            ('FITTING REVENUE (HA)',                     'fit',      'currency'),

            ('MRP (AUDIOLOGY DIAGNOSTICS)',              'mrpgh',    'currency'),
            ('DISCOUNT (AUDIOLOGY DIAGNOSTICS)',         'discgh',   'currency'),
            ('GROSS REVENUE (AUDIOLOGY DIAGNOSTICS)',              'dgha',     'currency'),

            # Speech
            ('TOTAL # SPEECH APPT BOOKED',               'sphb',     'number'),
            ('TOTAL # SPEECH APPT ATTENDED',             'spha',     'number'),
            ('TOTAL # THERAPY ENROLLS',                  'ther',     'number'),
            # ('MRP (SPEECH)',                             'mrpsp',    'currency'),
            # ('DISCOUNT (SPEECH)',                        'discsp',   'currency'),
            # ('GROSS REVENUE (SPEECH)',                   'sgr',      'currency'),

            ('MRP (SPEECH - Assessment +Therapy)',       'mrpgp',    'currency'),
            ('DISCOUNT (SPEECH - Assessment +Therapy)',  'discgp',   'currency'),
            ('GROSS REVENUE (SPEECH - Assessment +Therapy)', 'dgsp', 'currency'),

            # Sleep
            ('TOTAL # SLEEP APPT BOOKED',                'slpb',     'number'),
            ('TOTAL # SLEEP APPT ATTENDED',              'slpa',     'number'),
            ('TOTAL # CONVERSION (Rx) PAP',              'pap',      'number'),


            # ('MRP (SLEEP)',                              'mrpsl',    'currency'),
            # ('DISCOUNT (SLEEP)',                         'discsl',   'currency'),
            # ('GROSS REVENUE (SLEEP)',                    'slgr',     'currency'),

            ('MRP (SLEEP TEST + PAP RENTAL+PAP SALE)',                'mrpgl',    'currency'),
            ('DISCOUNT (SLEEP SLEEP TEST + PAP RENTAL+PAP SALE)',           'discgl',   'currency'),
            ('GROSS REVENUE (SLEEP SLEEP TEST + PAP RENTAL+PAP SALE)',      'dgsl',     'currency'),

            # Net Revenue Rollups
            ('TOTAL NET REVENUE (DEVICE/THERAPY)',       'nr_dev',   'currency'),
            ('TOTAL NET REVENUE (DIAGNOSTICS)',          'nr_diag',  'currency'),
            ('TOTAL NET REVENUE ALL SERVICES',           'nr_all',   'currency'),

            # Standalone Cancellation columns (negative return order amounts)
            ('Cancellation HA',                          'can_ha',   'currency'),
            ('Cancellation PAP',                         'can_pap',  'currency'),
        ]

        col = 9
        metric_start_cols = {}

        for metric_name, prefix, fmt_type in METRIC_GROUPS:
            start_col = col
            is_single = prefix in self.SINGLE_COLUMN_PREFIXES

            if is_single:
                # Row 0: metric name
                ws.write(HEADER_ROW_METRIC, start_col, metric_name, cancel_header_format)
                # Row 1: OVERALL
                ws.merge_range(HEADER_ROW_PARENT, start_col,
                               HEADER_ROW_CHILD,  start_col,
                               'OVERALL', overall_header_format)
                ws.set_column(start_col, start_col, 16)

                metric_start_cols[prefix] = {
                    'start': start_col,
                    'overall': start_col,
                    'children': {},
                    'fmt_type': fmt_type,
                    'single': True,
                }
                col = start_col + 1
                continue

            # --- Multi-column metric (sources + OVERALL) ---
            parent_span_start = col

            # Row 1: parent block headers in fixed order
            for parent in hierarchy:
                valid_children = [c for c in parent['children'] if c['key'] in all_keys]
                if not valid_children:
                    continue
                span = len(valid_children)
                ws.merge_range(
                    HEADER_ROW_PARENT, parent_span_start,
                    HEADER_ROW_PARENT, parent_span_start + span - 1,
                    parent['block_label'], parent_header_format
                )
                parent_span_start += span

            overall_col = parent_span_start
            ws.merge_range(HEADER_ROW_PARENT, overall_col,
                           HEADER_ROW_CHILD,  overall_col,
                           'OVERALL', overall_header_format)
            ws.set_column(overall_col, overall_col, 12)

            # Row 2: child headers
            child_col = start_col
            child_col_map = {}
            for parent in hierarchy:
                for child in parent['children']:
                    if child['key'] not in all_keys:
                        continue
                    ws.write(HEADER_ROW_CHILD, child_col, child['name'], child_header_format)
                    ws.set_column(child_col, child_col, 11)
                    child_col_map[child['key']] = child_col
                    child_col += 1

            # Row 0: metric name
            ws.merge_range(HEADER_ROW_METRIC, start_col,
                           HEADER_ROW_METRIC, overall_col,
                           metric_name, base_header_format)

            metric_start_cols[prefix] = {
                'start': start_col,
                'overall': overall_col,
                'children': child_col_map,
                'fmt_type': fmt_type,
                'single': False,
            }
            col = overall_col + 1

        opening_date_col = col
        ws.merge_range(HEADER_ROW_METRIC, opening_date_col,
                       HEADER_ROW_CHILD,  opening_date_col,
                       'Opening Date', base_header_format)
        ws.set_column(opening_date_col, opening_date_col, 12)

        closed_date_col = col + 1
        ws.merge_range(HEADER_ROW_METRIC, closed_date_col,
                       HEADER_ROW_CHILD,  closed_date_col,
                       'Closed Date', base_header_format)
        ws.set_column(closed_date_col, closed_date_col, 12)

        total_cols = col + 2

        # -----------------------------------------------------------------
        # OVERALL MAP
        # -----------------------------------------------------------------
        overall_map = {
            'da':     'diag_appts',
            'htb':    'ht_booked',
            'hta':    'ht_attended',
            'hl':     'hearing_loss',
            'cp':     'conversions_ha',
            'bin':    'binaural',
            'ha':     'ha_units',
            'asp':    'asp',
            'na_pct':   'na_pct',
            'hl_pct':   'hl_pct',
            'conv_pct': 'conv_pct',
            'bin_pct':  'bin_pct',

            'mrp':    'mrp_ha',
            'disc':   'disc_rev_ha',
            'gr':     'gross_rev_ha',
            'fit':    'fitt_rev_ha',

            'sphb':   'speech_booked',
            'spha':   'speech_attended',
            'ther':   'therapy_enrolls',
            'mrpsp':  'mrp_speech',
            'discsp': 'disc_rev_speech',
            'sgr':    'gross_rev_speech',

            'slpb':   'sleep_booked',
            'slpa':   'sleep_attended',
            'pap':    'pap_conversions',
            'mrpsl':  'mrp_sleep',
            'discsl': 'disc_rev_sleep',
            'slgr':   'gross_rev_sleep',

            'mrpgh':  'mrp_diag_ha',
            'discgh': 'disc_rev_diag_ha',
            'dgha':   'gross_rev_diag_ha',
            'mrpgp':  'mrp_diag_speech',
            'discgp': 'disc_rev_diag_speech',
            'dgsp':   'gross_rev_diag_speech',
            'mrpgl':  'mrp_diag_sleep',
            'discgl': 'disc_rev_diag_sleep',
            'dgsl':   'gross_rev_diag_sleep',

            'nr_dev':  'net_rev_device',
            'nr_diag': 'net_rev_diag',
            'nr_all':  'net_rev_all',

            'can_ha':  'cancellation_ha',
            'can_pap': 'cancellation_pap',
        }

        def _is_ratio(k):
            return any(
                k == p or k.startswith(p + '_')
                for p in self.RATIO_PREFIXES
            )

        # -----------------------------------------------------------------
        # WRITE DATA
        # -----------------------------------------------------------------
        row = DATA_START_ROW
        am_groups = {}
        for clinic in clinics:
            am_name = clinic.area_manager_id.name if clinic.area_manager_id else 'Unassigned'
            region_name = clinic.region or 'Unassigned'
            am_groups.setdefault((am_name, region_name), []).append(clinic)

        region_overall = {}
        grand_overall = self._empty_metrics(all_keys)

        for (am_name, region_name), group_clinics in sorted(am_groups.items()):
            ws.merge_range(row, 0, row, total_cols - 1,
                           f'AM: {am_name}  |  Region: {region_name}', am_header_format)
            row += 1

            am_metrics = self._empty_metrics(all_keys)

            for clinic in group_clinics:
                raw = self._compute_clinic_metrics(clinic, source_map, all_keys)

                for k, v in raw.items():
                    if not isinstance(v, (int, float)):
                        continue
                    if _is_ratio(k):
                        continue
                    if k in am_metrics:
                        am_metrics[k] += v
                    if k in grand_overall:
                        grand_overall[k] += v

                ws.write(row, 0, clinic.name or '', text_left_format)
                ws.write(row, 1, clinic.clinic_code or '', text_format)
                ws.write(row, 2, clinic.city or '', text_format)
                ws.write(row, 3, clinic.state_id.name if clinic.state_id else '', text_format)
                ws.write(row, 4, clinic.area_manager_id.name if clinic.area_manager_id else '', text_format)
                ws.write(row, 5, clinic.region or '', text_format)
                ws.write(row, 6, clinic.clinic_type or '', text_format)
                ws.write(row, 7, clinic.go_live_date, date_format)
                ws.write(row, 8, clinic.clinic_version or '', text_format)

                for prefix, info in metric_start_cols.items():
                    fmt_type = info['fmt_type']
                    if info.get('single'):
                        val = raw.get(overall_map.get(prefix, ''), 0)
                        self._write_cell(ws, row, info['overall'], val, fmt_type, formats)
                    else:
                        for key, c in info['children'].items():
                            val = raw.get(f'{prefix}_{key}', 0)
                            self._write_cell(ws, row, c, val, fmt_type, formats)
                        overall_val = raw.get(overall_map.get(prefix, ''), 0)
                        self._write_cell(ws, row, info['overall'], overall_val, fmt_type, formats)

                ws.write(row, opening_date_col, clinic.go_live_date, date_format)
                ws.write(row, closed_date_col, '', date_format)
                row += 1

            # AM total row
            self._recalc_derived(am_metrics, all_keys)
            ws.write(row, 0, f'{am_name} Total', total_left_format)
            for i in range(1, 9):
                ws.write(row, i, '', total_format)
            self._write_total_metrics(ws, row, am_metrics, metric_start_cols,
                                      overall_map, 'total', formats)
            ws.write(row, opening_date_col, '', total_format)
            ws.write(row, closed_date_col, '', total_format)
            row += 1

            if region_name not in region_overall:
                region_overall[region_name] = self._empty_metrics(all_keys)
            for k, v in am_metrics.items():
                if not isinstance(v, (int, float)):
                    continue
                if _is_ratio(k):
                    continue
                if k in region_overall[region_name]:
                    region_overall[region_name][k] += v

        # Region totals
        row += 1
        ws.merge_range(row, 0, row, total_cols - 1, 'REGION TOTALS', parent_header_format)
        row += 1
        for region_name, reg_metrics in sorted(region_overall.items()):
            self._recalc_derived(reg_metrics, all_keys)
            ws.write(row, 0, f'{region_name} Total', region_total_left_format)
            for i in range(1, 9):
                ws.write(row, i, '', region_total_format)
            self._write_total_metrics(ws, row, reg_metrics, metric_start_cols,
                                      overall_map, 'region', formats)
            ws.write(row, opening_date_col, '', region_total_format)
            ws.write(row, closed_date_col, '', region_total_format)
            row += 1

        # India total
        row += 1
        ws.merge_range(row, 0, row, total_cols - 1, 'INDIA TOTAL', parent_header_format)
        row += 1
        self._recalc_derived(grand_overall, all_keys)
        ws.write(row, 0, 'India Total', india_total_left_format)
        for i in range(1, 9):
            ws.write(row, i, '', india_total_format)
        self._write_total_metrics(ws, row, grand_overall, metric_start_cols,
                                  overall_map, 'india', formats)

        ws.freeze_panes(DATA_START_ROW, 9)
        workbook.close()

        file_data = output.getvalue()
        today = fields.Date.today()
        file_name = f"{self.file_name}_{self.report_type}_{today.strftime('%Y%m%d')}.xlsx"
        file_data_base64 = base64.b64encode(file_data)

        attachment = self.env['ir.attachment'].create({
            'name': file_name,
            'type': 'binary',
            'datas': file_data_base64,
            'mimetype': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            'res_model': 'cdt.journey.report.wizard',
            'res_id': self.id
        })

        return {
            'type': 'ir.actions.act_url',
            'url': f'/web/content/{attachment.id}?download=true',
            'target': 'new'
        }

    # =====================================================================
    # HELPERS
    # =====================================================================
    def _recalc_derived(self, m, all_keys=None):
        m['asp']      = (m['gross_rev_ha'] / m['ha_units']) \
                        if m.get('ha_units') else 0.0
        m['na_pct']   = (m['ht_attended'] / m['ht_booked']) * 100 \
                        if m.get('ht_booked') else 0.0
        m['hl_pct']   = (m['hearing_loss'] / m['ht_attended']) * 100 \
                        if m.get('ht_attended') else 0.0
        m['conv_pct'] = (m['conversions_ha'] / m['hearing_loss']) * 100 \
                        if m.get('hearing_loss') else 0.0
        m['bin_pct']  = (m['binaural'] / m['conversions_ha']) * 100 \
                        if m.get('conversions_ha') else 0.0

        if all_keys:
            for key in all_keys:
                units  = m.get(f'ha_{key}', 0)
                booked = m.get(f'htb_{key}', 0)
                att    = m.get(f'hta_{key}', 0)
                hl     = m.get(f'hl_{key}', 0)
                conv   = m.get(f'cp_{key}', 0)
                bin_   = m.get(f'bin_{key}', 0)
                gross  = m.get(f'gr_{key}', 0.0)
                m[f'asp_{key}']      = (gross / units) if units else 0.0
                m[f'na_pct_{key}']   = (att / booked) * 100 if booked else 0.0
                m[f'hl_pct_{key}']   = (hl / att) * 100 if att else 0.0
                m[f'conv_pct_{key}'] = (conv / hl) * 100 if hl else 0.0
                m[f'bin_pct_{key}']  = (bin_ / conv) * 100 if conv else 0.0

        m['net_rev_device'] = (
            m.get('gross_rev_ha', 0.0)
            + m.get('gross_rev_speech', 0.0)
            + m.get('gross_rev_sleep', 0.0)
            + m.get('fitt_rev_ha', 0.0)
        )
        m['net_rev_diag']   = (
            m.get('gross_rev_diag_ha', 0.0)
            + m.get('gross_rev_diag_speech', 0.0)
            + m.get('gross_rev_diag_sleep', 0.0)
        )
        m['net_rev_all']    = m['net_rev_device'] + m['net_rev_diag']

        if all_keys:
            for key in all_keys:
                m[f'nr_dev_{key}'] = (
                    m.get(f'gr_{key}', 0.0)
                    + m.get(f'sgr_{key}', 0.0)
                    + m.get(f'slgr_{key}', 0.0)
                    + m.get(f'fit_{key}', 0.0)
                )
                m[f'nr_diag_{key}'] = (
                    m.get(f'dgha_{key}', 0.0)
                    + m.get(f'dgsp_{key}', 0.0)
                    + m.get(f'dgsl_{key}', 0.0)
                )
                m[f'nr_all_{key}'] = m[f'nr_dev_{key}'] + m[f'nr_diag_{key}']

    def _write_cell(self, ws, row, col, val, fmt_type, formats):
        if fmt_type == 'number':
            ws.write(row, col, val or 0, formats['number'])
        elif fmt_type == 'currency':
            ws.write(row, col, val or 0, formats['currency'])
        elif fmt_type == 'percent':
            ws.write(row, col, val or 0, formats['percent'])
        else:
            ws.write(row, col, val or '', formats['number'])

    def _write_total_metrics(self, ws, row, m, metric_start_cols,
                             overall_map, style, formats):
        style_formats = formats.get(style, formats['total'])
        num_f = style_formats['number']
        cur_f = style_formats['currency']
        pct_f = style_formats['percent']

        for prefix, info in metric_start_cols.items():
            fmt_type = info['fmt_type']
            if info.get('single'):
                overall_val = m.get(overall_map.get(prefix, ''), 0)
                if fmt_type == 'number':
                    ws.write(row, info['overall'], overall_val or 0, num_f)
                elif fmt_type == 'currency':
                    ws.write(row, info['overall'], overall_val or 0, cur_f)
                elif fmt_type == 'percent':
                    ws.write(row, info['overall'], overall_val or 0, pct_f)
                continue

            for key, c in info['children'].items():
                val = m.get(f'{prefix}_{key}', 0)
                if fmt_type == 'number':
                    ws.write(row, c, val or 0, num_f)
                elif fmt_type == 'currency':
                    ws.write(row, c, val or 0, cur_f)
                elif fmt_type == 'percent':
                    ws.write(row, c, val or 0, pct_f)

            overall_val = m.get(overall_map.get(prefix, ''), 0)
            if fmt_type == 'number':
                ws.write(row, info['overall'], overall_val or 0, num_f)
            elif fmt_type == 'currency':
                ws.write(row, info['overall'], overall_val or 0, cur_f)
            elif fmt_type == 'percent':
                ws.write(row, info['overall'], overall_val or 0, pct_f)
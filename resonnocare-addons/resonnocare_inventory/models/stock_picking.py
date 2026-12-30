# -*- coding: utf-8 -*-
import base64
from datetime import datetime
from io import BytesIO

from dateutil.relativedelta import relativedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

import io
import xlsxwriter


class StockPicking(models.Model):
    _inherit = "stock.picking"

    custom_process_status = fields.Selection([
        ('pending', 'Order Process Pending'),
        ('processed', 'Order Processed'),
        ('to_vendor', 'Sub-Process to Vendor'),
        ('from_ho', 'Process from Head Office'),
        ('from_clinic', 'Process from Clinic Stock'),
        ('delivered', 'Delivered to Customer'),
    ], string='Process Status', compute='_compute_custom_process_status', store=True, tracking=True)

    sale_order = fields.Many2one("sale.order", string="Sale order")

    @api.depends('state', 'picking_type_code', 'is_clinic_supply', 'stn_acknowledged_by_id', 'location_dest_id')
    def _compute_custom_process_status(self):
        for picking in self:
            status = 'pending'

            if picking.picking_type_code == 'internal':
                if picking.is_clinic_supply:
                    if picking.state == 'draft':
                        status = 'pending'
                    elif picking.state == 'confirmed':
                        status = 'processed'
                    elif picking.state == 'assigned':
                        status = 'from_ho'
                    elif picking.state == 'done':
                        status = 'from_clinic'
                else:
                    if picking.state == 'done':
                        status = 'from_ho'
                    else:
                        status = 'pending'

            elif picking.picking_type_code == 'incoming':
                if picking.state == 'assigned':
                    status = 'to_vendor'
                elif picking.state == 'done':
                    status = 'from_ho'
                else:
                    status = 'pending'

            elif picking.picking_type_code == 'outgoing':
                if picking.state == 'done':
                    status = 'delivered'
                else:
                    status = 'from_clinic'

            picking.custom_process_status = status

    stn_number = fields.Char(
        string="GRN Number",
        copy=False,
        readonly=True,
        index=True,
    )

    stn_acknowledged_by_id = fields.Many2one(
        "res.users",
        string="GRN Acknowledged By",
        readonly=True,
        copy=False,
    )
    stn_acknowledged_on = fields.Datetime(
        string="GRN Acknowledged On",
        readonly=True,
        copy=False,
    )
    stn_can_acknowledge = fields.Boolean(
        compute="_compute_stn_can_acknowledge",
    )
    supply_clinic_id = fields.Many2one(
        "resonnocare.clinic",
        string="Clinic",
        index=True,
    )
    is_clinic_supply = fields.Boolean(
        string="Clinic Supply",
        index=True,
    )
    supply_warehouse_id = fields.Many2one(
        related="picking_type_id.warehouse_id",
        string="Warehouse",
        store=True,
        readonly=True,
    )
    is_supply_eligible = fields.Boolean(
        string="Supply Eligible",
        compute="_compute_is_supply_eligible",
        store=False,
        help="True if full payment done OR minimum advance request is approved.",
    )
    courier_name = fields.Char(string="Courier Name", copy=False)
    docket_number = fields.Char(string="Docket Number", copy=False, index=True)
    docket_date = fields.Date(string="Docket Date", copy=False)
    dispatch_remarks = fields.Text(string="Dispatch Remarks", copy=False)
    docket_file = fields.Binary(string="Docket File", attachment=True, copy=False)
    docket_file_name = fields.Char(string="Docket Filename", copy=False)
    dispatch_done = fields.Boolean("Dispatched Done")

    auto_po_ids = fields.One2many(
        'purchase.order', 'origin_picking_id', string="Auto-Created POs"
    )

    def action_print_final_invoice(self):
        self.ensure_one()
        doc = self.env["resonnocare.final.invoice"].create_or_refresh_from_internal_transfer(self)
        return doc.action_print_document()

    def purchase_order_view_action(self):
        self.ensure_one()
        action = self.env.ref('purchase.purchase_form_action').read()[0]
        po_ids = self.auto_po_ids.ids
        if len(po_ids) > 1:
            action['domain'] = [('id', 'in', po_ids)]
        elif po_ids:
            action['views'] = [(self.env.ref('purchase.purchase_order_form').id, 'form')]
            action['res_id'] = po_ids[0]
        else:
            action = {'type': 'ir.actions.act_window_close'}
        return action

    def action_confirm(self):
        res = super().action_confirm()
        for picking in self:
            if picking.picking_type_id.code == 'internal':
                picking._check_stock_and_create_po()
        return res

    def _check_stock_and_create_po(self):
        self.ensure_one()
        shortage_moves = self.env['stock.move']
        for move in self.move_ids:
            if move.state in ('done', 'cancel'):
                continue
            available_qty = self.env['stock.quant']._get_available_quantity(
                move.product_id, move.location_id
            )
            if available_qty < move.product_uom_qty:
                shortage_moves |= move
        if shortage_moves:
            self._create_po_for_shortage(shortage_moves)

    def _create_po_for_shortage(self, moves):
        self.ensure_one()
        po_lines = []
        for move in moves:
            seller = move.product_id._select_seller(
                quantity=move.product_uom_qty,
                uom_id=move.product_uom,
            )
            if not seller:
                raise UserError(_(
                    "No vendor found for product %s. Please configure vendor pricelist first."
                ) % move.product_id.display_name)
            po_lines.append((0, 0, {
                'product_id': move.product_id.id,
                'product_qty': move.product_uom_qty,
                'price_unit': seller.price,
                'date_planned': fields.Datetime.now(),
            }))

        vendor = moves[0].product_id._select_seller().partner_id
        po_vals = {
            'partner_id': vendor.id,
            'origin': self.name,
            'order_line': po_lines,
            'origin_picking_id': self.id,
        }
        po = self.env['purchase.order'].create(po_vals)
        self.message_post(body=_(
            "Purchase Order %s has been automatically created for the shortage products."
        ) % po.name)

    @api.depends("picking_type_code", "location_dest_id")
    def _compute_supply_clinic_id(self):
        clinic_model = self.env["resonnocare.clinic"].sudo()
        for picking in self:
            picking.supply_clinic_id = False
            picking.is_clinic_supply = False
            if (
                picking.picking_type_code != "internal"
                or not picking.location_dest_id
            ):
                continue
            clinic = clinic_model.search(
                [("stock_location_id", "parent_of", picking.location_dest_id.id)],
                limit=1,
            )
            if clinic:
                picking.supply_clinic_id = clinic
                picking.is_clinic_supply = True

    def _is_clinic_destination_location(self):
        self.ensure_one()
        if not self.location_dest_id:
            return False
        return bool(
            self.env["resonnocare.clinic"].sudo().search_count(
                [("stock_location_id", "parent_of", self.location_dest_id.id)],
                limit=1,
            )
        )

    def _is_user_clinic_destination(self):
        self.ensure_one()
        user = self.env.user.sudo()
        clinic = user.clinic_id or user.employee_id.clinic_id
        if not clinic or not clinic.stock_location_id or not self.location_dest_id:
            return False
        return bool(
            self.env["stock.location"].search_count(
                [
                    ("id", "=", self.location_dest_id.id),
                    ("id", "child_of", clinic.stock_location_id.id),
                ]
            )
        )

    def _is_user_clinic_source_location(self):
        self.ensure_one()
        user = self.env.user.sudo()
        clinic = user.clinic_id or user.employee_id.clinic_id
        if not clinic or not clinic.stock_location_id or not self.location_id:
            return False
        return bool(
            self.env["stock.location"].search_count(
                [
                    ("id", "=", self.location_id.id),
                    ("id", "child_of", clinic.stock_location_id.id),
                ]
            )
        )

    @api.depends("picking_type_code", "is_clinic_supply", "origin")
    def _compute_is_supply_eligible(self):
        try:
            appointment_model = self.env["resonnocare.appointment"]
            approval_model = self.env["resonnocare.advance.approval.request"]
        except KeyError:
            for picking in self:
                picking.is_supply_eligible = True
            return

        for picking in self:
            if not picking.is_clinic_supply or not picking.origin:
                picking.is_supply_eligible = True
                continue

            appointment = appointment_model.search(
                ["|", ("appointment_id", "=", picking.origin), ("name", "=", picking.origin)],
                limit=1,
            )

            if not appointment or not appointment.sale_order_id:
                picking.is_supply_eligible = True
                continue

            sale = appointment._get_effective_sale_order()
            if not sale:
                picking.is_supply_eligible = True
                continue

            total_order = sale.amount_total or 0.0
            total_paid = appointment._get_total_paid_for_sale(sale)

            if total_paid >= total_order:
                picking.is_supply_eligible = True
                continue

            approved = approval_model.search_count(
                [("sale_order_id", "=", sale.id), ("state", "=", "approved")]
            )
            picking.is_supply_eligible = bool(approved)

    @api.depends("picking_type_code", "state", "location_dest_id", "stn_acknowledged_by_id")
    def _compute_stn_can_acknowledge(self):
        for picking in self:
            picking.stn_can_acknowledge = (
                picking.picking_type_code == "internal"
                and picking.state == "done"
                and not picking.stn_acknowledged_by_id
                and picking._is_user_clinic_destination()
            )

    def button_validate(self):
        for picking in self:
            if picking.picking_type_code == "internal":
                if not picking._is_clinic_destination_location():
                    continue

                serial_moves = picking.move_ids_without_package.filtered(
                    lambda mv: mv.product_id.tracking == "serial" and mv.product_uom_qty > 0
                )
                for move in serial_moves:
                    lines = picking.move_line_ids.filtered(
                        lambda ml: ml.move_id == move and ml.quantity > 0
                    )
                    if not lines:
                        raise UserError(
                            _(
                                "Please open Detailed Operations and select serial numbers for '%s' before validating."
                            )
                            % move.product_id.display_name
                        )

                    missing_serial = lines.filtered(lambda ml: not ml.lot_id)
                    if missing_serial:
                        raise UserError(
                            _(
                                "Please select serial numbers before validating this clinic transfer.\n"
                                "Missing serial for: %s"
                            )
                            % move.product_id.display_name
                        )

                    invalid_qty = lines.filtered(lambda ml: ml.quantity != 1)
                    if invalid_qty:
                        raise UserError(
                            _(
                                "Serial-tracked items in clinic transfer must have quantity 1 per serial line.\n"
                                "Check: %s"
                            )
                            % move.product_id.display_name
                        )

                    total_qty = sum(lines.mapped("quantity"))
                    if total_qty != move.product_uom_qty:
                        raise UserError(
                            _(
                                "Serial lines quantity mismatch for '%s'.\n"
                                "Expected: %s, Entered in serial lines: %s"
                            )
                            % (move.product_id.display_name, move.product_uom_qty, total_qty)
                        )

            elif picking.picking_type_code == "outgoing":
                if picking._is_user_clinic_source_location():
                    clinic = self.env.user.clinic_id or self.env.user.employee_id.clinic_id
                    if clinic and clinic.stock_location_id:
                        origins = []
                        if hasattr(picking, "sale_id") and picking.sale_id:
                            if picking.sale_id.origin:
                                origins.append(picking.sale_id.origin)
                            if picking.sale_id.name:
                                origins.append(picking.sale_id.name)
                        if picking.origin:
                            origins.append(picking.origin)

                        if origins:
                            pending_grns = self.search([
                                ("picking_type_code", "=", "internal"),
                                ("state", "=", "done"),
                                ("location_dest_id", "child_of", clinic.stock_location_id.id),
                                ("origin", "in", origins),
                                ("stn_acknowledged_by_id", "=", False),
                            ])

                            if pending_grns:
                                pending_grn_numbers = ", ".join([grn.stn_number or grn.name for grn in pending_grns])
                                raise UserError(
                                    _(
                                        "Cannot deliver products to patient: Pending GRN (%s) must be acknowledged first.\n\n"
                                        "Please go to 'Goods in Transit' and acknowledge all pending GRNs before proceeding with deliveries."
                                    ) % pending_grn_numbers
                                )

        res = super().button_validate()

        for picking in self:
            if picking.picking_type_code != "internal" or picking.state != "done":
                continue
            if not picking._is_user_clinic_destination():
                continue
            if not picking.stn_acknowledged_by_id:
                picking.write(
                    {
                        "stn_acknowledged_by_id": self.env.user.id,
                        "stn_acknowledged_on": fields.Datetime.now(),
                    }
                )

        for picking in self:
            if picking.picking_type_code != "outgoing":
                continue

            move_lines = picking.move_line_ids.filtered(
                lambda ml: ml.lot_id and ml.quantity
            )
            for line in move_lines:
                lot = line.lot_id
                if lot.warranty_start_date:
                    continue

                months = line.product_id.product_tmpl_id.warranty_months
                if not months:
                    continue

                start_date = fields.Date.context_today(picking)
                end_date = start_date + relativedelta(months=months)

                lot.write(
                    {
                        "warranty_start_date": start_date,
                        "warranty_end_date": end_date,
                    }
                )

        return res

    def action_acknowledge_stn(self):
        for picking in self:
            picking.sudo().write(
                {
                    "stn_number": self.env["ir.sequence"].next_by_code("resonnocare.grn") or self.env["ir.sequence"].next_by_code("resonnocare.stn"),
                    "stn_acknowledged_by_id": self.env.user.id,
                    "stn_acknowledged_on": fields.Datetime.now(),
                }
            )
        return self.button_validate()

    def action_mark_dispatched(self):
        for picking in self:
            if picking.state in ("done", "cancel"):
                raise UserError(_("Only open transfers can be marked as dispatched."))
            if not picking.courier_name or not picking.docket_number:
                raise UserError(_("Please provide Courier Name and Docket Number before dispatch."))
            self.dispatch_done = True
        return self.button_validate()

    def action_goods_returned_to_ho(self):
        for picking in self:
            if picking.state in ("done", "cancel"):
                raise UserError(_("Only open transfers can be dispatched."))
            if not picking.note or "Courier Details:" not in picking.note:
                pass
        return self.button_validate()

    def action_open_clinic_incoming_receipts(self):
        user = self.env.user.sudo()
        clinic = user.clinic_id or user.employee_id.clinic_id
        if not clinic or not clinic.warehouse_id or not clinic.stock_location_id:
            raise UserError(
                "Clinic warehouse/stock location is not configured for this user."
            )

        domain = [('picking_type_id.name', 'ilike', 'Goods In Transit To Clinic'),
                  ('state', 'in', ('draft', 'confirmed', 'assigned', 'waiting'))]

        return {
            "type": "ir.actions.act_window",
            "name": "GRN Acknowledgement",
            "res_model": "stock.picking",
            "view_mode": "list,form",
            "domain": domain,
            "context": {"create": False},
        }

    def action_open_clinic_deliveries(self):
        user = self.env.user.sudo()
        clinic = user.clinic_id or user.employee_id.clinic_id
        if not clinic or not clinic.warehouse_id or not clinic.stock_location_id:
            raise UserError(
                "Clinic warehouse/stock location is not configured for this user."
            )

        domain = [
            ("state", "!=", "cancel"),
            ("picking_type_code", "=", "outgoing"),
            ("location_id", "child_of", clinic.stock_location_id.id),
        ]

        return {
            "type": "ir.actions.act_window",
            "name": "Customer Deliveries",
            "res_model": "stock.picking",
            "view_mode": "list,form",
            "domain": domain,
            "context": {"create": False},
        }

    def action_open_clinic_goods_in_transit(self):
        user = self.env.user.sudo()
        clinic = user.clinic_id or user.employee_id.clinic_id
        if not clinic or not clinic.warehouse_id or not clinic.stock_location_id:
            raise UserError(
                "Clinic warehouse/stock location is not configured for this user."
            )

        domain = [
            ('picking_type_id.name', 'ilike', 'Goods In Transit To Clinic'),
            ("location_dest_id", "child_of", clinic.stock_location_id.id),
            ("stn_acknowledged_by_id", "=", False),
            ('state', 'in', ('draft', 'confirmed', 'assigned', 'waiting'))
        ]

        return {
            "type": "ir.actions.act_window",
            "name": "Goods in Transit",
            "res_model": "stock.picking",
            "view_mode": "list,form",
            "domain": domain,
            "context": {"create": False},
        }

    def action_open_clinic_grn_acknowledgement(self):
        return self.action_open_clinic_incoming_receipts()

    @api.model
    def _get_order_for_supply_domain(self):
        return [
            ("picking_type_code", "=", "internal"),
            ("is_clinic_supply", "=", True),
            ("state", "not in", ("done", "cancel")),
        ]

    @api.model
    def _get_order_for_supply_records_from_context(self):
        active_ids = self.env.context.get("active_ids") or []
        records = self.browse(active_ids).exists()
        if records:
            return records

        all_pickings = self.search(self._get_order_for_supply_domain(), order="create_date desc")

        valid_pickings = self.env["stock.picking"]
        appointment_model = self.env["resonnocare.appointment"]

        for picking in all_pickings:
            if not picking.origin:
                valid_pickings |= picking
                continue

            appointment = appointment_model.search(
                ["|", ("appointment_id", "=", picking.origin), ("name", "=", picking.origin)],
                limit=1,
            )

            if not appointment or not appointment.sale_order_id:
                valid_pickings |= picking
                continue

            sale = appointment._get_effective_sale_order()
            if not sale:
                valid_pickings |= picking
                continue

            total_order = (sale.amount_total or 0.0)
            total_paid = appointment._get_total_paid_for_sale(sale)

            if total_paid >= total_order:
                valid_pickings |= picking
                continue

            approved_request = self.env["resonnocare.advance.approval.request"].search(
                [
                    ("sale_order_id", "=", sale.id),
                    ("state", "=", "approved"),
                ],
                limit=1,
            )

            if approved_request:
                valid_pickings |= picking

        return valid_pickings

    # =========================================================
    # ITEM STYLE CLASSIFIER
    # =========================================================
    def _classify_item_style(self, item_style):
        s = (item_style or '').strip().lower()
        if 'receiver' in s or 'ric' in s or 'xreceiver' in s:
            return 'receiver'
        if 'sleeve' in s:
            return 'sleeve'
        if 'dome' in s:
            return 'dome'
        if 'ear tip' in s or 'eartip' in s:
            return 'ear_tip'
        if 'slim tube' in s:
            return 'slim_tube'
        if 'thin tube' in s:
            return 'thin_tube'
        if 'charger' in s:
            return 'charger'
        if 'mould' in s or 'mold' in s:
            return 'mould'
        if 'accessor' in s:
            return 'accessories'
        if 'kit' in s:
            return 'kit'
        return 'other'

    def _add_combined_product(self, bucket_list, pname, qty, mrp, subtotal, disc=0.0):
        """
        Append or combine (pname -> summed qty/mrp/subtotal/disc) inside bucket_list.
        bucket_list items: [pname, total_qty, total_mrp, total_subtotal, total_disc]
        """
        for item in bucket_list:
            if item[0] == pname:
                item[1] += qty
                item[2] += mrp
                item[3] += subtotal
                item[4] += disc
                return
        bucket_list.append([pname, qty, mrp, subtotal, disc])

    def _collect_order_for_supply_picking_row(self, picking):
        """Build a flat dict for 1 picking (single vertical column)."""
        partner = picking.partner_id
        clinic = picking.supply_clinic_id
        auto_pos = picking.auto_po_ids

        patient_id_val = ''
        if partner:
            patient_rec = getattr(partner, 'patient_id', False)
            if patient_rec:
                patient_id_val = patient_rec.id if hasattr(patient_rec, 'id') else patient_rec
            else:
                patient_id_val = partner.ref or partner.id or ''

        po_names = ', '.join(auto_pos.mapped('name')) if auto_pos else ''
        po_dates = ', '.join(
            po.date_approve.strftime('%Y-%m-%d %H:%M:%S')
            for po in auto_pos if po.date_approve
        ) if auto_pos else ''

        # Buckets as lists of [pname, total_qty, total_mrp, total_subtotal, total_disc]
        # so identical product names are combined (no duplicate names in the cell)
        buckets = {
            'receiver_right': [],
            'receiver_left': [],
            'sleeve': [],
            'dome': [],
            'ear_tip': [],
            'slim_tube_right': [],
            'slim_tube_left': [],
            'thin_tube': [],
            'charger_full': [],
            'charger_name_only': [],
            'mould': [],
            'accessories': [],
        }

        row = {
            'picking_name': picking.name,
            'patient_id': patient_id_val,
            'patient_name': partner.name or '',
            'clinic_code': clinic.clinic_code or '',
            'clinic_name': clinic.name or '',
            'clinic_city': clinic.city or '',
            'region': clinic.region or '',
            'po_number': po_names,
            'po_date': po_dates,
            'ha_name': '',
            'order_type': '',
            'ha_mrp': 0.0,
            'ha_qty': 0.0,
            'order_mrp': 0.0,
            'discount': 0.0,
            'order_val_after_disc': 0.0,
            'ha_colour': '',
            'ha_category': '',
        }

        has_yes = False
        has_no = False

        moves = picking.move_ids_without_package or picking.move_ids
        for move in moves:
            prod = move.product_id
            item_style = getattr(prod, 'item_style', '') or ''
            style = self._classify_item_style(item_style)
            pname = prod.display_name or ''

            rec_val = (getattr(prod, 'rechargeable', '') or '').lower()
            if rec_val == 'yes':
                has_yes = True
            elif rec_val == 'no':
                has_no = True

            qty_demand = move.product_uom_qty or 0.0
            mrp = move.list_price if move.list_price else (prod.list_price or 0.0)
            disc = move.discount_fixed_amount or 0.0
            subtotal = move.sub_total or 0.0

            is_left = bool(move.is_left_ear)
            is_right = bool(move.is_right_ear)
            charger_display = move.charger_id.display_name if move.charger_id else ''

            low_name = pname.lower()
            if style == 'other':
                if 'receiver' in low_name:
                    style = 'receiver'
                elif 'sleeve' in low_name:
                    style = 'sleeve'
                elif 'dome' in low_name:
                    style = 'dome'
                elif 'ear tip' in low_name or 'eartip' in low_name:
                    style = 'ear_tip'
                elif 'slim tube' in low_name:
                    style = 'slim_tube'
                elif 'thin tube' in low_name:
                    style = 'thin_tube'
                elif charger_display or 'charger' in low_name:
                    style = 'charger'
                elif 'mould' in low_name or 'mold' in low_name:
                    style = 'mould'
                elif 'accessor' in low_name:
                    style = 'accessories'

            # ---- Receiver ----
            if style == 'receiver':
                if is_left:
                    self._add_combined_product(buckets['receiver_left'], pname, qty_demand, mrp, subtotal, disc)
                if is_right or not (is_left or is_right):
                    self._add_combined_product(buckets['receiver_right'], pname, qty_demand, mrp, subtotal, disc)

            # ---- Sleeve ----
            elif style == 'sleeve':
                self._add_combined_product(buckets['sleeve'], pname, qty_demand, mrp, subtotal, disc)

            # ---- Dome ----
            elif style == 'dome':
                self._add_combined_product(buckets['dome'], pname, qty_demand, mrp, subtotal, disc)

            # ---- Ear Tip ----
            elif style == 'ear_tip':
                self._add_combined_product(buckets['ear_tip'], pname, qty_demand, mrp, subtotal, disc)

            # ---- Slim Tube ----
            elif style == 'slim_tube':
                if is_left:
                    self._add_combined_product(buckets['slim_tube_left'], pname, qty_demand, mrp, subtotal, disc)
                if is_right or not (is_left or is_right):
                    self._add_combined_product(buckets['slim_tube_right'], pname, qty_demand, mrp, subtotal, disc)

            # ---- Thin Tube ----
            elif style == 'thin_tube':
                self._add_combined_product(buckets['thin_tube'], pname, qty_demand, mrp, subtotal, disc)

            # ---- Charger ----
            # If move.charger_id present -> name only (no qty/mrp/value)
            # If separate Charger line -> full details (qty/mrp/value)
            elif style == 'charger' or charger_display:
                ch_name = str(charger_display or pname)
                if charger_display:
                    # Kit line with charger -> name only (combine duplicates by name)
                    if ch_name not in buckets['charger_name_only']:
                        buckets['charger_name_only'].append(ch_name)
                else:
                    self._add_combined_product(buckets['charger_full'], ch_name, qty_demand, mrp, subtotal, disc)

            # ---- Mould ----
            elif style == 'mould':
                self._add_combined_product(buckets['mould'], pname, qty_demand, mrp, subtotal, disc)

            # ---- Accessories ----
            elif style == 'accessories':
                self._add_combined_product(buckets['accessories'], pname, qty_demand, mrp, subtotal, disc)

            # ---- Rollups ----
            if style in ('kit', 'receiver', 'other') or 'kit' in low_name:
                row['ha_mrp'] += mrp
                row['ha_qty'] += qty_demand
                if not row['ha_name']:
                    row['ha_name'] = pname
                if not row['ha_category']:
                    row['ha_category'] = item_style

            row['order_mrp'] += mrp * qty_demand
            row['discount'] += disc
            row['order_val_after_disc'] += subtotal

        # ---------- Flatten combined buckets into display fields ----------
        def fmt_num(n):
            return int(n) if float(n).is_integer() else round(n, 2)

        def join_names(bucket):
            seen_names = []
            for item in bucket:
                if item[0] not in seen_names:
                    seen_names.append(item[0])
            return ', '.join(seen_names)

        def join_vals(bucket, idx):
            return ', '.join(str(fmt_num(item[idx])) for item in bucket)

        # Receiver
        row['receiver_right'] = join_names(buckets['receiver_right'])
        row['receiver_left'] = join_names(buckets['receiver_left'])

        # Sleeve
        row['sleeve_qty'] = join_vals(buckets['sleeve'], 1)
        row['sleeve_type'] = join_names(buckets['sleeve'])

        # Dome
        row['dome_qty'] = join_vals(buckets['dome'], 1)
        row['dome_type'] = join_names(buckets['dome'])

        # Ear Tip
        row['ear_tip_qty'] = join_vals(buckets['ear_tip'], 1)
        row['ear_tip_type'] = join_names(buckets['ear_tip'])

        # Slim Tube
        row['slim_tube_right'] = join_names(buckets['slim_tube_right'])
        row['slim_tube_left'] = join_names(buckets['slim_tube_left'])

        # Thin Tube
        row['thin_tube_qty'] = join_vals(buckets['thin_tube'], 1)
        row['thin_tube_type'] = join_names(buckets['thin_tube'])

        # Charger (name-only + full)
        all_charger_names = list(buckets['charger_name_only']) + [i[0] for i in buckets['charger_full']]
        # preserve order, remove duplicates
        dedup_charger_names = []
        for n in all_charger_names:
            if n and n not in dedup_charger_names:
                dedup_charger_names.append(n)
        row['charger_name'] = ', '.join(dedup_charger_names)
        row['charger_qty'] = join_vals(buckets['charger_full'], 1)
        row['charger_mrp'] = join_vals(buckets['charger_full'], 2)
        row['charger_value'] = join_vals(buckets['charger_full'], 3)

        # Mould
        row['mould_name'] = join_names(buckets['mould'])
        row['mould_qty'] = join_vals(buckets['mould'], 1)
        row['mould_mrp'] = join_vals(buckets['mould'], 2)
        row['mould_value'] = join_vals(buckets['mould'], 3)

        # Accessories
        row['accessory_name'] = join_names(buckets['accessories'])
        row['accessory_mrp'] = join_vals(buckets['accessories'], 2)
        row['accessory_qty'] = join_vals(buckets['accessories'], 1)
        row['accessory_order_mrp'] = join_vals(buckets['accessories'], 2)  # MRP * qty combined -> use subtotal+disc or recompute
        # Better: compute order_mrp per item as qty*mrp
        row['accessory_order_mrp'] = ', '.join(
            str(fmt_num(item[1] * item[2])) for item in buckets['accessories']
        )
        row['accessory_discount'] = join_vals(buckets['accessories'], 4)
        row['accessory_val_after_disc'] = join_vals(buckets['accessories'], 3)

        # Order Type
        if has_yes:
            row['order_type'] = 'Rechargeable'
        elif has_no:
            row['order_type'] = 'Non Rechargeable'
        else:
            row['order_type'] = 'Non Rechargeable'

        return row

    # =========================================================
    # EXCEL EXPORT — EXACT 43 VERTICAL HEADERS, 1 COLUMN PER PICKING
    # =========================================================
    def action_download_order_for_supply_excel(self):
        if not self:
            active_ids = self.env.context.get('active_ids', [])
            self = self.browse(active_ids)

        seen = set()
        pickings = self.env['stock.picking']
        for p in self:
            if p.id not in seen:
                seen.add(p.id)
                pickings |= p

        rows = [self._collect_order_for_supply_picking_row(p) for p in pickings]

        output = io.BytesIO()
        workbook = xlsxwriter.Workbook(output, {'in_memory': True})
        sheet = workbook.add_worksheet('Order For Supply')

        header_format = workbook.add_format({'bold': True, 'bg_color': '#D9E1F2', 'border': 1})
        date_format = workbook.add_format({'num_format': 'dd/mm/yyyy'})
        float_format = workbook.add_format({'num_format': '#,##0.00'})

        vertical_headers = [
            ('Patient ID', 'patient_id'),
            ('Patient Name', 'patient_name'),
            ('Clinic Code', 'clinic_code'),
            ('Clinic Name', 'clinic_name'),
            ('Clinic City Name', 'clinic_city'),
            ('Region', 'region'),
            ('PO Number', 'po_number'),
            ('PO Date (DD/MM/YYYY)', 'po_date'),
            ('HA Name', 'ha_name'),
            ('Order Type (Rechargeable/Non Rechargeable)', 'order_type'),
            ('HA / KIT MRP (Rs.)', 'ha_mrp'),
            ('HA / KIT qty', 'ha_qty'),
            ('Order MRP (Rs.)', 'order_mrp'),
            ('Discount (Rs.)', 'discount'),
            ('Order Value after Discount (Rs.)', 'order_val_after_disc'),
            ('HA Colour', 'ha_colour'),
            ('HA Category (Item Style)', 'ha_category'),
            ('Receiver Size & Type IF RIC (RIGHT)', 'receiver_right'),
            ('Receiver Size & Type IF RIC (LEFT)', 'receiver_left'),
            ('Sleeve Qty', 'sleeve_qty'),
            ('Sleeve Type & Size', 'sleeve_type'),
            ('Dome Qty', 'dome_qty'),
            ('Dome Type & Size', 'dome_type'),
            ('Ear Tip Qty', 'ear_tip_qty'),
            ('Ear Tip Type & Size', 'ear_tip_type'),
            ('Slim Tube Type & Size (RIGHT)', 'slim_tube_right'),
            ('Slim Tube Type & Size (LEFT)', 'slim_tube_left'),
            ('Thin Tube Qty', 'thin_tube_qty'),
            ('Thin Tube Type & Size', 'thin_tube_type'),
            ('Charger Name if Rechargeable', 'charger_name'),
            ('Charger Qty', 'charger_qty'),
            ('Charger MRP (Rs.)', 'charger_mrp'),
            ('Charger Order Value (Rs.)', 'charger_value'),
            ('Mould Name', 'mould_name'),
            ('Mould Qty', 'mould_qty'),
            ('Mould MRP (Rs.)', 'mould_mrp'),
            ('Mould Order Value (Rs.)', 'mould_value'),
            ('Accessory Name', 'accessory_name'),
            ('Accesory MRP (Rs.)', 'accessory_mrp'),
            ('Accessory Qty', 'accessory_qty'),
            ('Accesory Order MRP (Rs.)', 'accessory_order_mrp'),
            ('Discount (Rs.)', 'accessory_discount'),
            ('Accessory Order Val after disc (Rs.)', 'accessory_val_after_disc'),
        ]

        sheet.write(0, 0, 'ITEM STYLE', header_format)
        sheet.set_column(0, 0, 44)
        for idx, rdata in enumerate(rows, start=1):
            sheet.set_column(idx, idx, 30)
            sheet.write(0, idx, f"Picking: {rdata['picking_name']}", header_format)

        for row_idx, (label, key) in enumerate(vertical_headers, start=1):
            sheet.write(row_idx, 0, label, header_format)
            for col_idx, rdata in enumerate(rows, start=1):
                val = rdata.get(key, '')
                if key in ('ha_mrp', 'ha_qty', 'order_mrp', 'discount', 'order_val_after_disc'):
                    sheet.write_number(row_idx, col_idx, float(val or 0.0), float_format)
                elif isinstance(val, int) and not isinstance(val, bool):
                    sheet.write_number(row_idx, col_idx, val)
                elif val in ('', None):
                    sheet.write_blank(row_idx, col_idx, None)
                else:
                    sheet.write(row_idx, col_idx, val)

        workbook.close()
        output.seek(0)
        file_data = base64.b64encode(output.read())

        attachment = self.env['ir.attachment'].create({
            'name': 'order_for_supply_export.xlsx',
            'type': 'binary',
            'datas': file_data,
            'mimetype': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        })

        return {
            'type': 'ir.actions.act_url',
            'url': f'/web/content/{attachment.id}?download=true',
            'target': 'self',
        }

    @api.model
    def action_open_docket_upload_wizard(self):
        return {
            "type": "ir.actions.act_window",
            "name": "Bulk Docket Upload",
            "res_model": "resonnocare.supply.docket.upload.wizard",
            "view_mode": "form",
            "target": "new",
        }


class PurchaseOrder(models.Model):
    _inherit = 'purchase.order'

    origin_picking_id = fields.Many2one(
        'stock.picking', string="Origin Internal Transfer", readonly=True
    )
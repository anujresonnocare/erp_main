from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError
import uuid
import logging

_logger = logging.getLogger(__name__)

class ResonnocareAdvanceApprovalRequest(models.Model):
    _name = "resonnocare.advance.approval.request"
    _description = "Minimum Advance Approval Request"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "id desc"

    access_token = fields.Char(
        string="Access Token", copy=False, index=True, readonly=True
    )
    name = fields.Char(
        string="Request ID",
        required=True,
        copy=False,
        default=lambda self: "New",
        tracking=True,
    )
    state = fields.Selection(
        [
            ("draft", "Draft"),
            ("submitted", "Submitted"),
            ("approved", "Approved"),
            ("rejected", "Rejected"),
            ("cancelled", "Cancelled"),
        ],
        default="draft",
        required=True,
        tracking=True,
    )

    sale_order_id = fields.Many2one(
        "sale.order", string="Sale Order", required=True, ondelete="cascade", tracking=True
    )
    appointment_id = fields.Char(
        string="Appointment",
        compute="_compute_appointment_id_compat",
        readonly=True,
    )
    clinic_id = fields.Many2one(
        "resonnocare.clinic",
        string="Clinic",
        related="sale_order_id.clinic_id",
        store=True,
        readonly=True,
    )
    patient_id = fields.Many2one(
        "res.partner",
        string="Patient",
        related="sale_order_id.patient_id",
        store=True,
        readonly=True,
    )
    patient_code = fields.Char(
        string="Patient ID",
        related="patient_id.patient_id",
        store=True,
        readonly=True,
    )
    currency_id = fields.Many2one(
        "res.currency",
        related="sale_order_id.currency_id",
        readonly=True,
    )

    sale_order_total = fields.Monetary(
        string="Sale Order Total",
        related="sale_order_id.amount_total",
        store=True,
        readonly=True,
    )
    min_advance_required = fields.Monetary(
        string="Minimum Advance Required (30%)",
        compute="_compute_min_advance_metrics",
        store=True,
        readonly=True,
    )
    amount_paid = fields.Monetary(
        string="Amount Already Paid",
        compute="_compute_min_advance_metrics",
        store=True,
        readonly=True,
    )
    requested_min_advance = fields.Monetary(
        string="Requested Minimum Advance",
        tracking=True,
        help="Approved threshold required before fitting appointment can be created.",
    )
    shortfall_vs_30 = fields.Monetary(
        string="Shortfall vs 30%",
        compute="_compute_min_advance_metrics",
        store=True,
        readonly=True,
    )

    reason = fields.Text(string="Reason")
    requested_by_id = fields.Many2one(
        "res.users",
        string="Requested By",
        default=lambda self: self.env.user,
        readonly=True,
    )
    approved_by_id = fields.Many2one("res.users", string="Approved By", readonly=True)
    approved_on = fields.Datetime(string="Approved On", readonly=True)
    rejection_reason = fields.Text(string="Rejection Reason")

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("name", "New") == "New":
                vals["name"] = (
                    self.env["ir.sequence"].next_by_code(
                        "resonnocare.advance.approval.request"
                    )
                    or "New"
                )
            if not vals.get("access_token"):
                vals["access_token"] = str(uuid.uuid4())
            if vals.get("sale_order_id") and not vals.get("requested_min_advance"):
                sale = self.env["sale.order"].browse(vals["sale_order_id"])
                vals["requested_min_advance"] = (sale.amount_total or 0.0) * 0.30
        return super().create(vals_list)

    @api.model
    def default_get(self, fields_list):
        vals = super().default_get(fields_list)
        sale_order_id = vals.get("sale_order_id") or self.env.context.get("default_sale_order_id")
        if sale_order_id and "requested_min_advance" in fields_list:
            sale = self.env["sale.order"].browse(sale_order_id)
            vals.setdefault("requested_min_advance", (sale.amount_total or 0.0) * 0.30)
        return vals

    @api.depends("sale_order_id", "sale_order_id.amount_total", "sale_order_id.invoice_ids.amount_residual", "sale_order_id.invoice_ids.amount_total", "sale_order_id.invoice_ids.state")
    def _compute_min_advance_metrics(self):
        for rec in self:
            sale = rec.sale_order_id.sudo()
            total = sale.amount_total or 0.0
            min_required = total * 0.30
            posted_invoices = rec._get_related_customer_invoices_for_sale(sale).filtered(
                lambda inv: inv.state == "posted"
            )
            paid = 0.0
            for inv in posted_invoices:
                if hasattr(inv, "_get_contract_advance_paid"):
                    paid += inv._get_contract_advance_paid() or 0.0
                else:
                    paid += (inv.amount_total or 0.0) - (inv.amount_residual or 0.0)
            rec.min_advance_required = min_required
            rec.amount_paid = paid
            rec.shortfall_vs_30 = max(min_required - paid, 0.0)

    def _compute_appointment_id_compat(self):
        for rec in self:
            rec.appointment_id = False

    def _get_related_customer_invoices_for_sale(self, sale):
        self.ensure_one()
        sale_sudo = sale.sudo()
        invoice_model = self.env["account.move"].sudo()

        invoices = sale_sudo.invoice_ids.filtered(
            lambda inv: inv.move_type == "out_invoice" and inv.state != "cancel"
        )
        invoices |= sale_sudo.order_line.mapped("invoice_lines.move_id").filtered(
            lambda inv: inv.move_type == "out_invoice" and inv.state != "cancel"
        )
        invoices |= invoice_model.search(
            [
                ("move_type", "=", "out_invoice"),
                ("state", "!=", "cancel"),
                ("invoice_line_ids.sale_line_ids.order_id", "=", sale_sudo.id),
            ]
        )
        if sale_sudo.name:
            invoices |= invoice_model.search(
                [
                    ("move_type", "=", "out_invoice"),
                    ("state", "!=", "cancel"),
                    ("invoice_origin", "=", sale_sudo.name),
                ]
            )
            invoices |= invoice_model.search(
                [
                    ("move_type", "=", "out_invoice"),
                    ("state", "!=", "cancel"),
                    ("invoice_origin", "ilike", sale_sudo.name),
                ]
            )
        return invoices

    @api.constrains("requested_min_advance", "sale_order_total", "min_advance_required")
    def _check_requested_min_advance(self):
        for rec in self:
            if rec.requested_min_advance < 0:
                raise ValidationError("Requested minimum advance cannot be negative.")
            if rec.requested_min_advance > (rec.sale_order_total or 0.0):
                raise ValidationError("Requested minimum advance cannot exceed sale order total.")
            if rec.requested_min_advance >= (rec.min_advance_required or 0.0):
                raise ValidationError(
                    "Requested minimum advance must be lower than the standard 30% minimum."
                )

    def action_submit(self):
        for rec in self:
            if rec.state != "draft":
                continue
            if rec.requested_min_advance <= 0:
                raise UserError("Please enter requested minimum advance before submit.")
            rec.state = "submitted"
            rec._send_cbo_approval_email()  # <--- Trigger Email Here

    def _send_cbo_approval_email(self):
        """Send advance approval request email to all CBOs of the clinic."""
        self.ensure_one()

        cbo_users = self.clinic_id.cbo_ids if self.clinic_id else self.env["res.users"]
        if not cbo_users:
            _logger.warning(
                "No CBO configured for clinic %s on approval request %s. Email not sent.",
                self.clinic_id.display_name if self.clinic_id else "N/A",
                self.name,
            )
            return

        partner_ids = cbo_users.mapped("partner_id").filtered(lambda p: p.email)
        if not partner_ids:
            _logger.warning(
                "No CBO with a valid email for clinic %s. Email not sent.",
                self.clinic_id.display_name if self.clinic_id else "N/A",
            )
            return

        base_url = (
            self.env["ir.config_parameter"].sudo().get_param("web.base.url") or ""
        ).rstrip("/")

        # Ensure your controllers are set up to handle these URLs
        approve_url = f"{base_url}/advance/approve/{self.id}?token={self.access_token}"
        reject_url = f"{base_url}/advance/reject/{self.id}?token={self.access_token}"

        currency = self.currency_id or self.sale_order_id.currency_id
        currency_symbol = currency.symbol or ""

        def fmt(amount):
            return f"{currency_symbol} {amount or 0.0:,.2f}"

        body_html = f"""
            <p>Dear CBO,</p>
            <p>A <b>Minimum Advance Approval Request</b> has been submitted for your review.</p>

            <h3 style="margin-top:20px;">Request Summary</h3>
            <table style="border-collapse:collapse;margin:12px 0;width:100%;">
                <tr><td style="padding:4px 8px;border-bottom:1px solid #eee;"><b>Request ID</b></td>
                    <td style="padding:4px 8px;border-bottom:1px solid #eee;">{self.name}</td></tr>
                <tr><td style="padding:4px 8px;border-bottom:1px solid #eee;"><b>Clinic</b></td>
                    <td style="padding:4px 8px;border-bottom:1px solid #eee;">{self.clinic_id.display_name or ''}</td></tr>
                <tr><td style="padding:4px 8px;border-bottom:1px solid #eee;"><b>Patient</b></td>
                    <td style="padding:4px 8px;border-bottom:1px solid #eee;">{self.patient_id.display_name or ''} ({self.patient_code or ''})</td></tr>
                <tr><td style="padding:4px 8px;border-bottom:1px solid #eee;"><b>Sale Order</b></td>
                    <td style="padding:4px 8px;border-bottom:1px solid #eee;">{self.sale_order_id.name or ''}</td></tr>
                <tr><td style="padding:4px 8px;border-bottom:1px solid #eee;"><b>Requested By</b></td>
                    <td style="padding:4px 8px;border-bottom:1px solid #eee;">{self.requested_by_id.name or ''}</td></tr>
            </table>

            <h3 style="margin-top:20px;">Advance Details</h3>
            <table style="border-collapse:collapse;margin:12px 0;width:100%;border:1px solid #ddd;background:#fafafa;">
                <thead>
                    <tr style="background:#f0f0f0;">
                        <th style="padding:8px;text-align:left;border-bottom:2px solid #ddd;">Parameter</th>
                        <th style="padding:8px;text-align:right;border-bottom:2px solid #ddd;">Amount</th>
                    </tr>
                </thead>
                <tbody>
                    <tr>
                        <td style="padding:6px 8px;border-bottom:1px solid #eee;">Sale Order Total</td>
                        <td style="padding:6px 8px;text-align:right;border-bottom:1px solid #eee;">{fmt(self.sale_order_total)}</td>
                    </tr>
                    <tr>
                        <td style="padding:6px 8px;border-bottom:1px solid #eee;">Standard Min Advance Required (30%)</td>
                        <td style="padding:6px 8px;text-align:right;border-bottom:1px solid #eee;">{fmt(self.min_advance_required)}</td>
                    </tr>
                    <tr>
                        <td style="padding:6px 8px;border-bottom:1px solid #eee;">Amount Already Paid</td>
                        <td style="padding:6px 8px;text-align:right;border-bottom:1px solid #eee;">{fmt(self.amount_paid)}</td>
                    </tr>
                    <tr style="background:#fff8e1;">
                        <td style="padding:6px 8px;border-bottom:1px solid #eee;"><b>Requested Minimum Advance</b></td>
                        <td style="padding:6px 8px;text-align:right;border-bottom:1px solid #eee;color:#dc3545;">
                            <b>{fmt(self.requested_min_advance)}</b>
                        </td>
                    </tr>
                </tbody>
            </table>
            
            {f'<p><b>Reason:</b> {self.reason}</p>' if self.reason else ''}

            <p style="margin-top:20px;">
                <a href="{approve_url}" style="background:#28a745;color:#fff;padding:10px 22px;text-decoration:none;border-radius:6px;font-weight:bold;">
                    &#10004; Approve
                </a>
                &nbsp;&nbsp;
                <a href="{reject_url}" style="background:#dc3545;color:#fff;padding:10px 22px;text-decoration:none;border-radius:6px;font-weight:bold;">
                    &#10006; Reject
                </a>
            </p>
            <p style="color:#888;font-size:12px;">
                These links are secure and unique to this request. Do not forward this email.
            </p>
        """

        self.message_post(
            body=body_html,
            partner_ids=partner_ids.ids,
            subtype_xmlid="mail.mt_comment",
            subject=f"Min Advance Approval Required \u2013 {self.name}",
        )

        mail_values = {
            "subject": f"Min Advance Approval Required \u2013 {self.name}",
            "body_html": body_html,
            "email_to": ",".join(partner_ids.mapped("email")),
            "email_from": self.env.company.email or self.env.user.email or "",
            "model": self._name,
            "res_id": self.id,
        }
        try:
            self.env["mail.mail"].sudo().create(mail_values).send()
        except Exception as e:
            _logger.exception("Failed to send CBO advance approval email: %s", e)

    def action_approve(self):
        for rec in self:
            if rec.state != "submitted":
                continue
            rec.write(
                {
                    "state": "approved",
                    "approved_by_id": self.env.user.id,
                    "approved_on": fields.Datetime.now(),
                    "rejection_reason": False,
                }
            )
            if rec.sale_order_id:
                appointments = self.env["resonnocare.appointment"].search(
                    [("sale_order_id", "=", rec.sale_order_id.id)]
                )
                for appt in appointments:
                    pickings = self.env["stock.picking"].search(
                        [
                            ("origin", "in", [appt.appointment_id, appt.name]),
                            ("is_clinic_supply", "=", True),
                            ("state", "not in", ("done", "cancel")),
                        ]
                    )
                    if pickings:
                        pickings._compute_is_supply_eligible()

    def action_reject(self):
        for rec in self:
            if rec.state != "submitted":
                continue
            rec.write(
                {
                    "state": "rejected",
                    "approved_by_id": False,
                    "approved_on": False,
                }
            )

    def action_cancel(self):
        self.write({"state": "cancelled"})

    def action_reset_draft(self):
        self.write(
            {
                "state": "draft",
                "approved_by_id": False,
                "approved_on": False,
            }
        )
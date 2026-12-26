# -*- coding: utf-8 -*-
from odoo import models, fields, api


class ProductTemplate(models.Model):
    _inherit = "product.template"

    is_ear_mould = fields.Boolean(
        string="Ear Mould Product",
        help="Enable this for products that require Ear Mould Order Form during appointment billing flow.",
    )

    is_charger_style = fields.Boolean(
        string="Is Charger Style",
        compute="_compute_is_charger_style",
        store=True,
    )

    is_kit_product = fields.Boolean(
        string="Is Kit",
        compute="_compute_is_kit_product",
        store=True,
    )

    @api.depends('item_style_id.name')
    def _compute_is_charger_style(self):
        for record in self:
            style_name = record.item_style_id.name or ''
            record.is_charger_style = 'charger' in style_name.lower()

    @api.depends('name', 'default_code')
    def _compute_is_kit_product(self):
        for record in self:
            text = f"{record.name or ''} {record.default_code or ''}"
            record.is_kit_product = ("2+1" in text) or ("1+1" in text)
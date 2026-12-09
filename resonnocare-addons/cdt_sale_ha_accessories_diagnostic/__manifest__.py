# -*- coding: utf-8 -*-
{
    'name': 'CDT Sale HA/Accessories/Diagnostic Report',
    'version': '17.0.1.0.0',
    'category': 'Sales/Reporting',
    'summary': 'Excel report for HA, Accessories and Diagnostic product sales',
    'description': """
        Generates an Excel report covering HA devices, Accessories and
        Diagnostic (service-type) products sold through appointments.
        Grouped by Region -> Area Sales Manager -> Clinic.
    """,
    'author': 'CDT',
    'license': 'LGPL-3',
    'depends': [
        'base',
        'sale',
        'account',
        'resonnocare_clinic',          # adjust to your real module name
        'resonnocare_appointment',     # adjust to your real module name
        'resonnocare_final_invoice',   # adjust to your real module name
    ],
    'data': [
        'security/ir.model.access.csv',
        'views/sale_ha_acc_diag_report_wizard_views.xml',
    ],
    'installable': True,
    'application': False,
    'auto_install': False,
}
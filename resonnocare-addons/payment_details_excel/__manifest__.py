# -*- coding: utf-8 -*-
{
    'name': 'Payment Details Excel Export',
    'version': '18.0.1.0.0',
    'category': 'Accounting/Payments',
    'summary': 'Export Payment / Receipt details to Excel',
    'description': """
Payment Details Excel Export
=============================
Wizard to export complete payment (receipt) details to Excel:
* Receipt date, Audiologist, Patient ID, Patient Name, Patient Type
* Patient Source, Source Category, Receipt category
* Amount, Payment Mode, Sub Mode, Pay Type, Reference No
* Clinic Name, Cost Centre, Region, Sales Person, Type of Clinic
* Invoice Number
Grouped by Clinic -> Area Manager -> Region with totals.
    """,
    'author': 'Resonnocare',
    'license': 'LGPL-3',
    'depends': [
        'base',
        'sale',
        'account',
        'hr',
    ],
    'external_dependencies': {
        'python': ['xlsxwriter'],
    },
    'data': [
        'security/ir.model.access.csv',
        'wizard/payment_details_excel_wizard_views.xml',
    ],
    'installable': True,
    'application': False,
}
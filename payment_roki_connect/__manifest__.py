# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

{
    'name': "Payment Acquirer: ROKI Connect",
    'version': '15.0.1.2.0',
    'category': 'Accounting/Payment Acquirers',
    'sequence': 350,
    'summary': "Accept card payments in Honduran lempiras (HNL) with ROKI Connect's hosted checkout.",
    'description': "Hosted card checkout, signed webhooks, automatic reconciliation, refunds and voids "
                   "for ROKI Connect, the Honduran payment gateway.",
    'author': "Danilo Antunez, ROKI",
    'maintainer': "ROKI",
    'website': "https://connect.roki.la",
    'support': "soporte@roki.la",
    'depends': ['payment'],
    'data': [
        # The redirect form template must be loaded before the acquirer record, because the record
        # resolves it through `ref="redirect_form"`.
        'views/payment_roki_templates.xml',
        'views/payment_views.xml',
        'data/payment_acquirer_data.xml',
        'data/ir_cron_data.xml',
    ],
    'application': False,
    'installable': True,
    'auto_install': False,
    'uninstall_hook': 'uninstall_hook',
    'images': [
        'static/description/banner.png',
        'static/description/screenshot_1.png',
        'static/description/screenshot_2.png',
        'static/description/screenshot_3.png',
    ],
    'license': 'LGPL-3',
}

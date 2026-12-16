# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

{
    'name': "Payment Provider: ROKI Connect",
    'version': '16.0.1.2.0',
    'category': 'Accounting/Payment Providers',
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
        'views/payment_roki_connect_templates.xml',
        'views/payment_provider_views.xml',
        'views/payment_transaction_views.xml',

        'data/payment_provider_data.xml',  # Depends on views/payment_roki_connect_templates.xml.
        'data/ir_cron_data.xml',
    ],
    'application': False,
    'installable': True,
    'auto_install': False,
    'post_init_hook': 'post_init_hook',
    'uninstall_hook': 'uninstall_hook',
    'images': [
        'static/description/banner.png',
        'static/description/screenshot_1.png',
        'static/description/screenshot_2.png',
        'static/description/screenshot_3.png',
    ],
    'license': 'LGPL-3',
}

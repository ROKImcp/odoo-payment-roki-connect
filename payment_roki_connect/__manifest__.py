# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

{
    'name': "Payment Provider: ROKI Connect",
    'version': '20.0.1.2.0',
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
        'views/payment_roki_templates.xml',
        'views/payment_provider_views.xml',
        'views/payment_transaction_views.xml',
        'data/payment_provider_data.xml',
        # Odoo 20: cada proveedor trae sus propios medios de pago (payment.method.provider_id), y
        # este archivo referencia al proveedor, asi que va despues de payment_provider_data.xml.
        'data/payment_method_data.xml',
        'data/ir_cron_data.xml',
    ],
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

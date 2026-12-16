# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

from . import controllers
from . import models

from odoo import api, SUPERUSER_ID

from odoo.addons.payment import setup_provider, reset_payment_provider


def post_init_hook(cr, registry):
    """ Set up the provider after the installation of the module.

    Note: in Odoo 16.0 the hooks receive `(cr, registry)`. They receive `(env)` from Odoo 17.0 on.
    """
    setup_provider(cr, registry, 'roki_connect')

    # Link the provider record to its module so that the kanban card of the Payment Providers view
    # displays the installation state. This is done here rather than in the data file because the
    # xml id `base.module_payment_roki_connect` only exists once the app list has been updated.
    env = api.Environment(cr, SUPERUSER_ID, {})
    provider = env.ref(
        'payment_roki_connect.payment_provider_roki_connect', raise_if_not_found=False
    )
    module = env.ref('base.module_payment_roki_connect', raise_if_not_found=False)
    if provider and module and not provider.module_id:
        provider.module_id = module.id


def uninstall_hook(cr, registry):
    reset_payment_provider(cr, registry, 'roki_connect')

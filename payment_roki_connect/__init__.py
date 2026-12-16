# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

from . import controllers
from . import models

from odoo.addons.payment import reset_payment_acquirer


def uninstall_hook(cr, registry):
    """ Reset the acquirer records to 'none' so that they survive the uninstallation.

    `reset_payment_acquirer` is the only install/uninstall helper exposed by `payment` in 15.0;
    the `setup_provider` / `post_init_hook` pair only appeared in 16.0.
    """
    reset_payment_acquirer(cr, registry, 'roki')

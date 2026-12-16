# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

# ROKI Connect settles in Honduran lempiras only. The acquirer is unlisted for any other currency.
SUPPORTED_CURRENCIES = ['HNL']

# Default root of the ROKI Connect API. Overridable per acquirer through `roki_api_base_url` so
# that a staging gateway can be pointed at without patching the code.
DEFAULT_API_BASE_URL = 'https://aura.roki.systems/api/connect/v1'

# Prefix of the secret key for each environment. The prefix, not the acquirer state, is what
# decides which ROKI Connect environment the key talks to.
TEST_KEY_PREFIX = 'sk_test_'
LIVE_KEY_PREFIX = 'sk_live_'

# Mapping of the ROKI Connect payment statuses onto the `payment.transaction` states of Odoo 15.0.
# The statuses are read either from `GET /payments/{id}` or from the payment object embedded in a
# webhook notification.
PAYMENT_STATUS_MAPPING = {
    'pending': ('pending', 'processing', 'in_process', 'created', 'requires_payment'),
    'done': ('approved', 'paid', 'completed', 'succeeded', 'settled'),
    # 'disabled': el comercio desactivo el enlace; ya no se puede pagar. La documentacion del portal del
    # 2026-10-28 lo lista entre los estados de GET /payments/{id} y antes caia en 'estado desconocido'.
    'cancel': ('expired', 'voided', 'void', 'cancelled', 'canceled', 'disabled'),
    'error': ('failed', 'rejected', 'declined', 'error'),
    'refunded': ('refunded', 'partially_refunded'),
}

# Mapping of the ROKI Connect webhook event names onto the payment status they announce. The event
# name takes precedence over the status carried by the payment object, because the object may be a
# stale snapshot taken before the event was emitted.
WEBHOOK_EVENT_MAPPING = {
    'payment.approved': 'approved',
    'payment.failed': 'failed',
    'payment.expired': 'expired',
    'payment.voided': 'voided',
    'payment.refunded': 'refunded',
}

# Age, in seconds, beyond which a signed notification is rejected as a replay.
WEBHOOK_AGE_TOLERANCE = 10 * 60

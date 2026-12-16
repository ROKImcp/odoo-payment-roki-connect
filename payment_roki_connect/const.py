# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

# The base URL of the ROKI Connect API. It is the same for both environments; the environment is
# selected by the prefix of the secret key (`sk_test_` or `sk_live_`).
API_BASE_URL = 'https://aura.roki.systems/api/connect/v1'

# The route of the webhook, shown on the provider form so that it can be registered in the portal.
# Must stay equal to `RokiConnectController._webhook_url`.
WEBHOOK_ROUTE = '/payment/roki_connect/webhook'

# The prefixes of the secret keys, per environment.
TEST_KEY_PREFIX = 'sk_test_'
LIVE_KEY_PREFIX = 'sk_live_'

# The timeout, in seconds, of the requests made to the ROKI Connect API.
API_TIMEOUT = 20

# The maximum age, in seconds, of a webhook notification before it is rejected as a replay attempt.
WEBHOOK_SIGNATURE_TOLERANCE = 300  # 5 minutes.

# The headers sent by ROKI Connect with every webhook notification.
SIGNATURE_HEADER = 'ROKI-Signature'
EVENT_ID_HEADER = 'ROKI-Webhook-Event-Id'

# Currency codes of the currencies supported by ROKI Connect, in ISO 4217 format.
SUPPORTED_CURRENCIES = [
    'HNL',  # Lempira hondureno.
]

# The webhook events sent by ROKI Connect and handled by this module.
HANDLED_WEBHOOK_EVENTS = (
    'payment.approved',
    'payment.failed',
    'payment.expired',
    'payment.voided',
    'payment.refunded',
    # Un reembolso parcial deja el pago en 'paid' con refund_status 'partial'. Sin esta linea el
    # evento se descartaba y el reembolso hecho desde el portal nunca se reflejaba aca.
    'payment.partially_refunded',
)

# The payment status implied by a webhook event. Only used as a fallback when the payload carries no
# explicit status and the API poll could not be performed.
WEBHOOK_EVENT_STATUS_MAPPING = {
    'payment.approved': 'approved',
    'payment.failed': 'failed',
    'payment.expired': 'expired',
    'payment.voided': 'voided',
    'payment.refunded': 'refunded',
}

# Mapping of the statuses of the ROKI Connect payment resource on the transaction states of Odoo.
# Statuses are lowercased before being looked up here.
PAYMENT_STATUS_MAPPING = {
    'pending': ('created', 'pending', 'processing', 'in_process', 'requires_payment'),
    'done': ('approved', 'paid', 'completed', 'succeeded', 'settled'),
    # 'disabled': el comercio desactivo el enlace; ya no se puede pagar. La documentacion del portal del
    # 2026-10-28 lo lista entre los estados de GET /payments/{id} y antes caia en 'estado desconocido'.
    'cancel': ('voided', 'canceled', 'cancelled', 'expired', 'disabled'),
    'error': ('failed', 'rejected', 'declined', 'error'),
}

# The statuses meaning that an approved payment was reversed. The source transaction must remain
# confirmed; the reversal is tracked by a child transaction whose operation is `refund`.
REFUNDED_STATUSES = ('refunded', 'partially_refunded')

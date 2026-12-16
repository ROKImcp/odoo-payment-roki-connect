# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

# The base URL of the ROKI Connect API. It is the same for the test and the live environments; the
# environment is selected by the prefix of the secret key (`sk_test_` or `sk_live_`).
API_BASE_URL = 'https://aura.roki.systems/api/connect/v1'

# The route of the webhook, shown on the provider form so that it can be registered in the portal.
# Must stay equal to `RokiConnectController._webhook_url`.
WEBHOOK_ROUTE = '/payment/roki_connect/webhook'

# The prefixes of the secret keys, per provider state.
TEST_KEY_PREFIX = 'sk_test_'
LIVE_KEY_PREFIX = 'sk_live_'

# The default timeout, in seconds, of the requests made to the API.
API_TIMEOUT = 20

# The maximum age, in seconds, of a webhook notification before it is rejected as a replay.
WEBHOOK_SIGNATURE_TOLERANCE = 300

# The name of the headers sent by ROKI Connect with every webhook notification.
SIGNATURE_HEADER = 'ROKI-Signature'
EVENT_ID_HEADER = 'ROKI-Webhook-Event-Id'

# Currency codes of the currencies supported by ROKI Connect in ISO 4217 format.
SUPPORTED_CURRENCIES = [
    'HNL',  # Honduran Lempira
]

# The codes of the payment methods to activate when ROKI Connect is activated.
DEFAULT_PAYMENT_METHODS_CODES = [
    # Primary payment methods.
    'card',
    # Brand payment methods.
    'visa',
    'mastercard',
]

# Mapping of payment method codes to ROKI Connect codes.
PAYMENT_METHODS_MAPPING = {
    'card': 'credit_card,debit_card',
}

# Mapping of transaction states to ROKI Connect payment statuses.
# The API is queried with GET /payments/{id} before every state update, so these are the statuses
# of the payment resource itself, not the names of the webhook events.
PAYMENT_STATUS_MAPPING = {
    'pending': ('created', 'pending', 'processing', 'in_process'),
    'done': ('approved', 'paid', 'settled', 'refunded', 'partially_refunded'),
    # 'disabled': el comercio desactivo el enlace; ya no se puede pagar. La documentacion del portal del
    # 2026-10-28 lo lista entre los estados de GET /payments/{id} y antes caia en 'estado desconocido'.
    'cancel': ('voided', 'canceled', 'cancelled', 'expired', 'disabled'),
    'error': ('failed', 'rejected', 'declined', 'error'),
}

# The statuses that mean the payment was reversed after having been approved. The source transaction
# must stay confirmed; the reversal is tracked by its own child (refund) transaction.
REFUNDED_STATUSES = ('refunded', 'partially_refunded')

# The webhook events sent by ROKI Connect. Only the payment id is read from the notification body;
# the authoritative status is always fetched from the API afterwards.
WEBHOOK_EVENTS = (
    'payment.approved',
    'payment.failed',
    'payment.expired',
    'payment.voided',
    'payment.refunded',
    # Un reembolso parcial deja el pago en 'paid' con refund_status 'partial'. Sin esta linea el
    # evento se descartaba y el reembolso hecho desde el portal nunca se reflejaba aca.
    'payment.partially_refunded',
)

# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

from odoo.tools import LazyTranslate

_lt = LazyTranslate(__name__)


# URL base de la API de ROKI Connect. El entorno (pruebas o produccion) NO lo define la URL sino el
# prefijo de la llave secreta.
API_URL = 'https://aura.roki.systems/api/connect/v1'

# Prefijos de las llaves secretas, usados para detectar a que entorno pertenecen las credenciales.
LIVE_KEY_PREFIX = 'sk_live_'
TEST_KEY_PREFIX = 'sk_test_'

# Codigos de las monedas soportadas por ROKI Connect, en formato ISO 4217.
SUPPORTED_CURRENCIES = [
    'HNL',  # Lempira hondureno
]

# Codigos de los metodos de pago que se activan al habilitar ROKI Connect.
DEFAULT_PAYMENT_METHOD_CODES = {
    # Metodos de pago primarios.
    'card',
}

# Eventos que ROKI Connect manda al webhook y que este modulo sabe procesar.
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

# Mapeo de los estados de la transaccion de Odoo a los estados que devuelve GET /payments/{id}.
PAYMENT_STATUS_MAPPING = {
    'pending': ('created', 'pending', 'processing', 'in_process'),
    'done': ('approved', 'paid', 'captured', 'refunded', 'partially_refunded'),
    # 'disabled': el comercio desactivo el enlace; ya no se puede pagar. La documentacion del portal del
    # 2026-10-28 lo lista entre los estados de GET /payments/{id} y antes caia en 'estado desconocido'.
    'cancel': ('voided', 'expired', 'cancelled', 'canceled', 'disabled'),
    'error': ('failed', 'rejected', 'declined', 'error'),
}

# Antiguedad maxima, en segundos, del timestamp que viene en el encabezado `ROKI-Signature`. Las
# notificaciones mas viejas se rechazan para evitar ataques de repeticion.
WEBHOOK_TIMESTAMP_TOLERANCE = 300

# Mapeo de estado o motivo de fallo de ROKI Connect a un mensaje legible para el cliente.
ERROR_MESSAGE_MAPPING = {
    'failed': _lt("The payment was declined. Try another card or contact your bank."),
    'rejected': _lt("The card issuer declined the transaction."),
    'declined': _lt("The card issuer declined the transaction."),
    'expired': _lt("The payment session expired before it was completed."),
    'voided': _lt("The payment was voided."),
    'insufficient_funds': _lt("The card has insufficient funds."),
    'invalid_card': _lt("The card details are invalid."),
    'do_not_honor': _lt("The card issuer did not authorize the transaction."),
}

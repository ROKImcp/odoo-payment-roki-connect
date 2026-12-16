# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

import logging
import pprint
from urllib.parse import quote as url_quote

from werkzeug import urls

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import float_compare

from odoo.addons.payment_roki_connect import const
from odoo.addons.payment_roki_connect.controllers.main import RokiController


_logger = logging.getLogger(__name__)


class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    roki_transaction_id = fields.Char(
        string="ROKI Transaction ID",
        help="The charge identifier at ROKI Connect (transaction_id). It stays empty until the "
             "payment is charged, and it is the one used to void and to refund. Not to be confused "
             "with the Provider Reference, which holds the payment id.",
        readonly=True,
    )

    # === BUSINESS METHODS - PAYMENT FLOW === #

    def _get_specific_rendering_values(self, processing_values):
        """ Override of `payment` to return ROKI Connect-specific rendering values.

        Note: self.ensure_one() from `_get_processing_values`.

        :param dict processing_values: The generic and specific processing values of the transaction
        :return: The dict of provider-specific rendering values.
        :rtype: dict
        """
        res = super()._get_specific_rendering_values(processing_values)
        if self.provider_code != 'roki':
            return res

        payload = self._roki_prepare_payment_request_payload()
        _logger.info(
            "Sending '/payments' request for transaction with reference %(ref)s:\n%(payload)s",
            {'ref': self.reference, 'payload': pprint.pformat(payload)},
        )
        payment_data = self.provider_id._roki_make_request('/payments', payload=payload)
        _logger.info(
            "Response of '/payments' request for transaction with reference %(ref)s:\n%(data)s",
            {'ref': self.reference, 'data': pprint.pformat(payment_data)},
        )

        payment_id = payment_data.get('id')
        checkout_url = payment_data.get('checkout_url')
        if not payment_id or not checkout_url:
            raise ValidationError("ROKI Connect: " + _(
                "The API did not return the payment id or the checkout link. Please try again; if "
                "it keeps happening, contact ROKI Connect support."
            ))

        # Guardar de una vez el id del pago: es la llave con la que se consulta el estado y con la
        # que se emparejan las notificaciones del webhook.
        self.provider_reference = str(payment_id)
        if payment_data.get('transaction_id'):
            self.roki_transaction_id = str(payment_data['transaction_id'])

        # ROKI Connect devuelve una URL de checkout alojado lista para usar. Los parametros de la
        # cadena de consulta se reinyectan como inputs ocultos porque el formulario de redireccion
        # se envia con el metodo GET y el navegador reemplaza el query string de la accion.
        parsed_url = urls.url_parse(checkout_url)
        return {
            'api_url': checkout_url,
            'url_params': urls.url_decode(parsed_url.query),
        }

    def _roki_prepare_payment_request_payload(self):
        """ Armar el cuerpo de la peticion de creacion del pago a partir de la transaccion.

        :return: El cuerpo de la peticion.
        :rtype: dict
        """
        base_url = self.provider_id.get_base_url()
        sanitized_reference = url_quote(self.reference)
        return_url = urls.url_join(
            base_url, f'{RokiController._return_url}/{sanitized_reference}'
        )  # Se anexa la referencia para identificar la transaccion al volver del checkout.
        # Cada clave de abajo esta declarada en PaymentCreateRequest. El esquema es
        # additionalProperties: false, pero el API NO rechaza una clave desconocida: responde 201,
        # la descarta en silencio y la nombra en el arreglo `warnings` de la respuesta.
        #
        # Aca viajaba `return_url`, que no existe en el contrato. Los nombres reales son
        # `success_url` y `cancel_url`. El cliente pagaba y no volvia a la tienda, sin un solo
        # error en ningun lado.
        return {
            # ROKI Connect espera el monto como decimal en la unidad mayor de la moneda
            # (lempiras), NUNCA en centavos.
            'amount': float(self.currency_id.round(self.amount)),
            'external_reference': self.reference,
            'name': self.partner_name or self.reference,
            # A donde vuelve el cliente al terminar el checkout alojado, salga bien o cancele.
            'success_url': return_url,
            'cancel_url': return_url,
        }

    def _get_tx_from_notification_data(self, provider_code, notification_data):
        """ Override of `payment` to find the transaction based on ROKI Connect data.

        :param str provider_code: The code of the provider that handled the transaction.
        :param dict notification_data: The normalized notification data sent by the provider.
        :return: The transaction if found.
        :rtype: recordset of `payment.transaction`
        :raise ValidationError: If inconsistent data were received.
        :raise ValidationError: If the data match no transaction.
        """
        tx = super()._get_tx_from_notification_data(provider_code, notification_data)
        if provider_code != 'roki' or len(tx) == 1:
            return tx

        reference = notification_data.get('external_reference')
        payment_id = notification_data.get('id')
        # limit=1 y sin el reembolso hijo: `_handle_notification_data` espera una sola transaccion.
        if reference:
            tx = self.search(
                [('reference', '=', reference), ('provider_code', '=', 'roki')], limit=1
            )
        elif payment_id:
            tx = self.search([
                ('provider_reference', '=', str(payment_id)), ('provider_code', '=', 'roki'),
                ('operation', '!=', 'refund'),
            ], limit=1)
        else:
            raise ValidationError("ROKI Connect: " + _(
                "Received data with neither a reference nor a payment id."
            ))
        if not tx:
            raise ValidationError("ROKI Connect: " + _(
                "No transaction found matching the reference %s.",
                reference or payment_id,
            ))
        return tx

    def _process_notification_data(self, notification_data):
        """ Override of `payment` to process the transaction based on ROKI Connect data.

        Note: self.ensure_one() from `_process_notification_data`.

        :param dict notification_data: The normalized notification data sent by the provider.
        :return: None
        :raise ValidationError: If inconsistent data were received.
        """
        super()._process_notification_data(notification_data)
        if self.provider_code != 'roki':
            return

        # Actualizar la referencia del proveedor.
        payment_id = notification_data.get('id') or self.provider_reference
        if not payment_id:
            raise ValidationError(
                "ROKI Connect: " + _("Received data without the payment id.")
            )
        self.provider_reference = str(payment_id)

        # Nunca confiar en el cuerpo de la notificacion: se consulta el estado real a la API. Esto
        # sirve ademas como respaldo cuando el cron recupera un webhook perdido.
        payment_data = self.provider_id._roki_make_request(
            f'/payments/{self.provider_reference}', method='GET'
        )
        _logger.info(
            "Verified payment data for transaction with reference %(ref)s:\n%(data)s",
            {'ref': self.reference, 'data': pprint.pformat(payment_data)},
        )

        # Proteccion contra un id de pago que pertenezca a otra transaccion.
        verified_reference = payment_data.get('external_reference')
        if verified_reference and verified_reference != self.reference:
            raise ValidationError("ROKI Connect: " + _(
                "The payment %(payment_id)s belongs to the reference %(other)s, not to %(ref)s.",
                payment_id=self.provider_reference,
                other=verified_reference,
                ref=self.reference,
            ))

        # Guardar el id del cobro, que es el que se necesita para anular y para reembolsar.
        if payment_data.get('transaction_id'):
            self.roki_transaction_id = str(payment_data['transaction_id'])

        # El evento `payment.refunded` habla de la transaccion de reembolso, no de la original.
        if notification_data.get('event') == 'payment.refunded' and self.operation != 'refund':
            _logger.info(
                "ROKI Connect reported a refund for transaction with reference %s; the source "
                "transaction state is left untouched.", self.reference
            )
            return

        # Actualizar el estado del pago.
        payment_status = payment_data.get('status')
        if not payment_status:
            raise ValidationError(
                "ROKI Connect: " + _("Received data without the payment status.")
            )
        payment_status = str(payment_status).lower()
        if payment_status in const.PAYMENT_STATUS_MAPPING['pending']:
            self._set_pending()
        elif payment_status in const.PAYMENT_STATUS_MAPPING['done']:
            amount_error = self._roki_check_paid_amount(payment_data)
            if amount_error:
                self._set_error(amount_error)
            else:
                self._set_done()
        elif payment_status in const.PAYMENT_STATUS_MAPPING['cancel']:
            self._set_canceled(extra_allowed_states=('done',))
        elif payment_status in const.PAYMENT_STATUS_MAPPING['error']:
            _logger.warning(
                "Received data for transaction with reference %(ref)s with status %(status)s.",
                {'ref': self.reference, 'status': payment_status},
            )
            failure_reason = payment_data.get('failure_reason') or payment_status
            self._set_error("ROKI Connect: " + const.ERROR_MESSAGE_MAPPING.get(
                failure_reason, const.ERROR_MESSAGE_MAPPING['failed']
            ))
        else:  # Cualquier estado desconocido se trata como error.
            _logger.warning(
                "Received data for transaction with reference %(ref)s with invalid payment status "
                "%(status)s.",
                {'ref': self.reference, 'status': payment_status},
            )
            self._set_error("ROKI Connect: " + _(
                "Received data with an unknown payment status: %s", payment_status
            ))

    def _roki_check_paid_amount(self, payment_data):
        """ Comparar el monto y la moneda que ROKI confirma con los de la transaccion.

        El cuerpo del webhook no trae monto (se normaliza a id y referencia), asi que nada comparaba
        montos: un pago aprobado por otro monto se marcaba 'done'. Se compara contra la respuesta
        autoritativa de GET /payments/{id}. Si no trae monto, no se inventa uno.

        :param dict payment_data: La respuesta de GET /payments/{id}.
        :return: El mensaje de error si no coinciden, o None.
        :rtype: str | None
        """
        self.ensure_one()
        if self.operation == 'refund' or payment_data.get('amount') in (None, ''):
            return None
        try:
            paid_amount = float(payment_data['amount'])
        except (TypeError, ValueError):
            paid_amount = None
        paid_currency = payment_data.get('currency_iso') or self.currency_id.name
        if paid_amount is not None and paid_currency == self.currency_id.name and float_compare(
            paid_amount, self.amount, precision_rounding=self.currency_id.rounding
        ) == 0:
            return None
        _logger.warning(
            "ROKI Connect confirmed %(paid)s %(paid_cur)s for transaction %(ref)s, which expects "
            "%(amount)s %(cur)s; not confirming it.",
            {'paid': payment_data.get('amount'), 'paid_cur': paid_currency, 'ref': self.reference,
             'amount': self.amount, 'cur': self.currency_id.name},
        )
        return "ROKI Connect: " + _(
            "The amount confirmed by ROKI Connect (%(paid)s %(paid_currency)s) does not match this "
            "transaction (%(amount)s %(currency)s), so it was not confirmed. Review the payment in "
            "the ROKI Connect merchant portal before delivering the order.",
            paid=payment_data.get('amount'), paid_currency=paid_currency,
            amount=self.amount, currency=self.currency_id.name,
        )

    # === BUSINESS METHODS - VOID AND REFUND === #

    def _roki_get_charge_id(self):
        """ Devolver el `transaction_id` de ROKI, necesario para anular y para reembolsar.

        Note: self.ensure_one()

        :return: El identificador del cobro.
        :rtype: str
        :raise UserError: Si ROKI todavia no asigno un identificador de cobro.
        """
        self.ensure_one()
        if self.roki_transaction_id:
            return self.roki_transaction_id

        # ROKI solo llena `transaction_id` cuando el pago se cobra; se consulta bajo demanda.
        payment_data = self.provider_id._roki_make_request(
            f'/payments/{self.provider_reference}', method='GET'
        )
        charge_id = payment_data.get('transaction_id')
        if not charge_id:
            raise UserError(_(
                "ROKI Connect has not charged the payment %s yet, so there is nothing to void or "
                "refund. Wait until it is approved and try again.", self.reference
            ))
        self.roki_transaction_id = str(charge_id)
        return self.roki_transaction_id

    def action_roki_void(self):
        """ Anular el pago en ROKI Connect antes de que se liquide y cancelar la transaccion.

        Odoo solo expone `_send_void_request` para transacciones en estado 'authorized' (captura
        manual), mientras que ROKI anula pagos ya aprobados que en Odoo estan en 'done'. Por eso se
        expone un boton propio.

        :return: None
        :raise UserError: Si la transaccion no puede anularse.
        """
        for tx in self:
            if tx.provider_code != 'roki':
                raise UserError(_("Only ROKI Connect transactions can be voided here."))
            if tx.state != 'done':
                raise UserError(_(
                    "Only a confirmed payment can be voided at ROKI Connect. For a payment that "
                    "has already settled, use a refund."
                ))
            charge_id = tx._roki_get_charge_id()
            _logger.info(
                "Sending void request for transaction with reference %s.", tx.reference
            )
            void_data = tx.provider_id._roki_make_request(f'/payments/{charge_id}/void')
            _logger.info(
                "Response of void request for transaction with reference %(ref)s:\n%(data)s",
                {'ref': tx.reference, 'data': pprint.pformat(void_data)},
            )
            # 'done' no esta en los estados permitidos por defecto de `_set_canceled`.
            tx._set_canceled(
                state_message=_("Voided at ROKI Connect."), extra_allowed_states=('done',)
            )

    def _send_refund_request(self, amount_to_refund=None):
        """ Override of `payment` to send a refund request to ROKI Connect.

        Note: self.ensure_one()

        :param float amount_to_refund: The amount to be refunded.
        :return: The refund transaction created to process the refund request.
        :rtype: recordset of `payment.transaction`
        """
        refund_tx = super()._send_refund_request(amount_to_refund=amount_to_refund)
        if self.provider_code != 'roki':
            return refund_tx

        charge_id = self._roki_get_charge_id()
        # `refund_tx.amount` es negativo porque `_create_child_transaction` invierte el signo.
        payload = {'amount': float(self.currency_id.round(abs(refund_tx.amount)))}
        _logger.info(
            "Sending refund request for transaction with reference %(ref)s:\n%(payload)s",
            {'ref': self.reference, 'payload': pprint.pformat(payload)},
        )
        refund_data = self.provider_id._roki_make_request(
            f'/payments/{charge_id}/refund', payload=payload
        )
        _logger.info(
            "Response of refund request for transaction with reference %(ref)s:\n%(data)s",
            {'ref': self.reference, 'data': pprint.pformat(refund_data)},
        )

        if refund_data.get('id'):
            refund_tx.provider_reference = str(refund_data['id'])
        if refund_data.get('transaction_id'):
            refund_tx.roki_transaction_id = str(refund_data['transaction_id'])

        refund_status = str(refund_data.get('status') or 'approved').lower()
        if refund_status in const.PAYMENT_STATUS_MAPPING['done']:
            refund_tx._set_done()
        elif refund_status in const.PAYMENT_STATUS_MAPPING['pending']:
            refund_tx._set_pending()
        else:
            refund_tx._set_error("ROKI Connect: " + _(
                "ROKI Connect rejected the refund with the status %s.", refund_status
            ))
        return refund_tx

    # === BUSINESS METHODS - CRON === #

    @api.model
    def _cron_roki_poll_pending_transactions(self):
        """ Consultar a ROKI Connect el estado de los pagos cuyo webhook pudo haberse perdido.

        Se llama desde `data/ir_cron_data.xml`. Es idempotente: `_process_notification_data` vuelve
        a leer el estado autoritativo con GET /payments/{id}, y los `_set_*` sobre un estado ya
        final no hacen nada.

        :return: None
        """
        pending_txs = self.search([
            ('provider_code', '=', 'roki'),
            ('state', 'in', ('draft', 'pending')),
            ('operation', '!=', 'refund'),
            ('provider_reference', '!=', False),
            ('create_date', '>=', fields.Datetime.subtract(fields.Datetime.now(), days=3)),
        ])
        _logger.info("Polling ROKI Connect for %s pending transactions.", len(pending_txs))
        for tx in pending_txs:
            try:
                tx._handle_notification_data('roki', {'id': tx.provider_reference})
            except Exception:  # noqa: BLE001 - un pago no debe tumbar la corrida completa.
                self.env.cr.rollback()
                _logger.exception(
                    "Unable to poll the transaction with reference %s; skipping.", tx.reference
                )
            else:
                self.env.cr.commit()

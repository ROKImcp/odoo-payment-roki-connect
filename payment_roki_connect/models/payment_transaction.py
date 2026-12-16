# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

import logging
import pprint
from urllib.parse import quote as url_quote

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import float_compare
from odoo.tools.urls import urljoin

from odoo.addons.payment import utils as payment_utils

from odoo.addons.payment_roki_connect import const
from odoo.addons.payment_roki_connect.controllers.main import RokiController


_logger = logging.getLogger(__name__)


class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    roki_transaction_id = fields.Char(
        string="ROKI Transaction ID",
        help="The id of the charge at ROKI Connect. It stays empty until the payment is charged, "
             "and it is the id used to void or refund the payment.",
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
                "The payment could not be started: the API did not return the payment id or the "
                "checkout link. Please try again."
            ))

        # Guardar de una vez el id del pago: es la llave con la que se consulta el estado y con la
        # que se emparejan las notificaciones del webhook.
        self.provider_reference = str(payment_id)
        if payment_data.get('transaction_id'):
            self.roki_transaction_id = str(payment_data['transaction_id'])

        # ROKI Connect devuelve una URL de checkout alojado lista para usar. Los parametros de la
        # cadena de consulta se reinyectan como inputs ocultos porque el formulario de redireccion
        # se envia con el metodo GET y el navegador reemplaza el query string de la accion.
        return {
            'api_url': checkout_url,
            'url_params': payment_utils.extract_url_params(checkout_url),
        }

    def _roki_prepare_payment_request_payload(self):
        """ Armar el cuerpo de la peticion de creacion del pago a partir de la transaccion.

        :return: El cuerpo de la peticion.
        :rtype: dict
        """
        base_url = self.provider_id.get_base_url()
        sanitized_reference = url_quote(self.reference)
        return_url = urljoin(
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

    # === BUSINESS METHODS - NOTIFICATION HANDLING === #
    #
    # Los ganchos son los mismos de 19 (`_extract_reference`, `_search_by_reference`,
    # `_extract_amount_data`, `_apply_updates`), pero Odoo 20 cambio QUIEN los llama y CUANDO:
    #
    # - `_process` ya no recibe el codigo del proveedor: es `tx._process(payment_data)`.
    # - Nadie deberia llamarlo directo. La entrada unica es `tx._record(payment_data)`, que guarda
    #   el aviso en `payment.data` y despierta el cron `payment.processing_cron`, que es el que
    #   bloquea la fila y llama a `_process` con `payment_safe_write=True`.
    # - `write` sobre una transaccion lanza UserError fuera de ese contexto. Todo lo que este modulo
    #   escribe por su cuenta (anular, guardar el id del cobro) tiene que declararlo.

    def _extract_reference(self, provider_code, payment_data):
        """ Override of `payment` to extract the reference from the ROKI Connect data. """
        if provider_code != 'roki':
            return super()._extract_reference(provider_code, payment_data)
        return payment_data.get('external_reference')

    def _search_by_reference(self, provider_code, payment_data):
        """ Override of `payment` to also find the transaction by the ROKI payment id.

        El cron y el regreso del checkout no traen la referencia: traen el id del pago, que es lo
        unico que se sabe con certeza en ese momento. La busqueda base solo mira la referencia, asi
        que se le agrega ese respaldo.
        """
        tx = super()._search_by_reference(provider_code, payment_data)
        if provider_code != 'roki' or tx:
            return tx

        payment_id = payment_data.get('id')
        if not payment_id:
            return tx
        # El reembolso hijo guarda el MISMO id de pago que su origen: sin excluirlo, la busqueda
        # devuelve dos transacciones y `_record`, que exige una sola, revienta.
        return self.search([
            ('provider_reference', '=', str(payment_id)), ('provider_code', '=', 'roki'),
            ('operation', '!=', 'refund'),
        ], limit=1)

    def _extract_amount_data(self, payment_data):
        """ Override of `payment` to let Odoo validate the amount when ROKI reports one.

        Devolver None saltea la validacion, y es lo correcto cuando el aviso no trae monto: el cron
        y el regreso del checkout mandan solo el id, y el estado autoritativo se relee del API mas
        adelante. Inventar un monto ahi seria peor que no validar.
        """
        if self.provider_code != 'roki':
            return super()._extract_amount_data(payment_data)

        amount = payment_data.get('amount')
        if amount is None:
            return None
        return {
            'amount': float(amount),
            'currency_code': payment_data.get('currency_code') or self.currency_id.name,
        }

    def _apply_updates(self, notification_data):
        """ Override of `payment` to update the transaction based on ROKI Connect data.

        Note: self.ensure_one() from `_process`, que en Odoo 20 corre dentro del cron de pagos.

        :param dict notification_data: The normalized notification data sent by the provider.
        :return: None
        :raise ValidationError: If inconsistent data were received.
        """
        if self.provider_code != 'roki':
            return super()._apply_updates(notification_data)

        # Un reembolso no se relee del API: la respuesta del POST /refund ya es el resultado, y el
        # GET /payments/{id} habla del pago original, no de esta transaccion hija.
        if self.operation == 'refund':
            self._roki_apply_refund_result(notification_data)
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

        # El monto tambien se compara contra lo que dice el API, no contra el aviso: un pago de
        # otro monto con la referencia correcta no debe confirmar la orden.
        if self._roki_amount_mismatch(payment_data):
            return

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

    def _roki_amount_mismatch(self, payment_data):
        """ Marcar en error la transaccion si el API reporta otro monto o moneda.

        :param dict payment_data: La respuesta de GET /payments/{id}.
        :return: True si no coinciden (y la transaccion ya quedo en error).
        :rtype: bool
        """
        amount = payment_data.get('amount')
        currency = payment_data.get('currency_iso')
        if amount is None:
            return False
        try:
            amount = float(amount)
        except (TypeError, ValueError):
            return False
        mismatch = (
            float_compare(amount, self.amount, precision_rounding=self.currency_id.rounding) != 0
            or (currency and currency != self.currency_id.name)
        )
        if mismatch:
            _logger.warning(
                "Amount mismatch for transaction %(ref)s: ROKI reports %(amount)s %(currency)s, "
                "expected %(expected)s %(expected_currency)s.",
                {'ref': self.reference, 'amount': amount, 'currency': currency,
                 'expected': self.amount, 'expected_currency': self.currency_id.name},
            )
            self._set_error("ROKI Connect: " + _(
                "ROKI Connect reports %(amount)s %(currency)s for this payment, but the "
                "transaction is for %(expected)s %(expected_currency)s. The order was not "
                "confirmed; check the payment in the ROKI portal.",
                amount=amount, currency=currency or self.currency_id.name,
                expected=self.amount, expected_currency=self.currency_id.name,
            ))
        return bool(mismatch)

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
                "refund. Wait until it is paid.", self.reference
            ))
        # Guardar un dato que el API ya confirmo no tiene nada que deshacer si la transaccion de
        # base de datos se revierte: es seguro fuera del cron.
        self.with_context(payment_safe_write=True).roki_transaction_id = str(charge_id)
        return self.roki_transaction_id

    def _roki_apply_refund_result(self, refund_data):
        """ Dejar la transaccion de reembolso en el estado que devolvio ROKI.

        Note: se llama desde `_apply_updates`, o sea dentro del cron de pagos.

        :param dict refund_data: La respuesta de POST /payments/{transaction_id}/refund.
        :return: None
        """
        if refund_data.get('id'):
            self.provider_reference = str(refund_data['id'])
        if refund_data.get('transaction_id'):
            self.roki_transaction_id = str(refund_data['transaction_id'])

        refund_status = str(refund_data.get('status') or 'approved').lower()
        if refund_status in const.PAYMENT_STATUS_MAPPING['done']:
            self._set_done()
        elif refund_status in const.PAYMENT_STATUS_MAPPING['pending']:
            self._set_pending()
        else:
            self._set_error("ROKI Connect: " + _(
                "The refund was rejected with the status %s.", refund_status
            ))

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
            # En Odoo 20 el cambio de estado necesita `payment_safe_write`: el void ya ocurrio en
            # ROKI, asi que registrarlo aca es lo unico que falta.
            tx.with_context(payment_safe_write=True)._set_canceled(
                state_message=_("Voided at ROKI Connect."), extra_allowed_states=('done',)
            )

    def _send_refund_request(self):
        """ Override of `payment` to send a refund request to ROKI Connect.

        OJO CON EL CAMBIO DE ODOO 19: antes este metodo recibia `amount_to_refund`, corria sobre la
        transaccion ORIGINAL y era el que creaba la hija. Ahora `_refund` crea la hija primero y
        llama a este metodo SOBRE ELLA. O sea que aca `self` es el reembolso, y el cobro que hay que
        devolver esta en la transaccion de origen. Mantener la version vieja no habria fallado al
        cargar: habria reembolsado contra el identificador equivocado.

        Note: self.ensure_one() from `_refund`

        :return: None
        """
        if self.provider_code != 'roki':
            return super()._send_refund_request()

        source_tx = self.source_transaction_id
        charge_id = source_tx._roki_get_charge_id()
        # `self.amount` es negativo porque `_create_child_transaction` invierte el signo.
        payload = {'amount': float(self.currency_id.round(abs(self.amount)))}
        _logger.info(
            "Sending refund request for transaction with reference %(ref)s:\n%(payload)s",
            {'ref': source_tx.reference, 'payload': pprint.pformat(payload)},
        )
        refund_data = source_tx.provider_id._roki_make_request(
            f'/payments/{charge_id}/refund', payload=payload
        )
        _logger.info(
            "Response of refund request for transaction with reference %(ref)s:\n%(data)s",
            {'ref': source_tx.reference, 'data': pprint.pformat(refund_data)},
        )

        # Odoo 20: `_refund` llama a este metodo SIN `payment_safe_write`, asi que aca no se puede
        # escribir la transaccion. La respuesta se encola con `_record` y el cron de pagos la
        # aplica en `_apply_updates`, igual que hace Stripe en esta version.
        self._record(refund_data)

    # === BUSINESS METHODS - CRON === #

    @api.model
    def _cron_roki_poll_pending_transactions(self):
        """ Consultar a ROKI Connect el estado de los pagos cuyo webhook pudo haberse perdido.

        Se llama desde `data/ir_cron_data.xml`. Es idempotente: `_apply_updates` vuelve a leer el
        estado autoritativo con GET /payments/{id}, y los `_set_*` sobre un estado ya final no
        hacen nada. En Odoo 20 solo encola con `_record`; el cron de pagos es el que procesa.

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
            tx._record({'id': tx.provider_reference})

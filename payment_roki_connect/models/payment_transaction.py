# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

import logging
import pprint

from werkzeug import urls

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import float_compare, float_round

from odoo.addons.payment import utils as payment_utils
from odoo.addons.payment_roki_connect import const
from odoo.addons.payment_roki_connect.controllers.main import RokiConnectController

_logger = logging.getLogger(__name__)


class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    roki_connect_transaction_id = fields.Char(
        string="ROKI Connect Transaction ID",
        help="The id of the charge on ROKI Connect ('transaction_id'). It only exists once the "
             "payment has been charged, and it is the id used to void and to refund.",
        readonly=True,
    )

    #=== BUSINESS METHODS - PAYMENT FLOW ===#

    def _get_specific_rendering_values(self, processing_values):
        """ Override of `payment` to return ROKI Connect-specific rendering values.

        Note: `self.ensure_one()` from `_get_processing_values`.

        :param dict processing_values: The generic and specific processing values of the transaction.
        :return: The dict of provider-specific rendering values.
        :rtype: dict
        """
        res = super()._get_specific_rendering_values(processing_values)
        if self.provider_code != 'roki_connect':
            return res

        payload = self._roki_connect_prepare_payment_request_payload()
        _logger.info(
            "Payload of '/payments' request for transaction with reference %s:\n%s",
            self.reference, pprint.pformat(payload)
        )
        payment_data = self.provider_id._roki_connect_make_request('payments', payload=payload)
        _logger.info(
            "Response of '/payments' request for transaction with reference %s:\n%s",
            self.reference, pprint.pformat(payment_data)
        )

        # Store the id of the ROKI Connect payment right away: it is the only handle we have to poll
        # the status of the payment if the customer never comes back and the webhook is lost.
        payment_id = payment_data.get('id')
        if not payment_id:
            raise ValidationError("ROKI Connect: " + _(
                "The payment could not be created: the API did not return a payment id. Please "
                "try again."
            ))
        self.provider_reference = str(payment_id)
        if payment_data.get('transaction_id'):
            self.roki_connect_transaction_id = str(payment_data['transaction_id'])

        checkout_url = payment_data.get('checkout_url')
        if not checkout_url:
            raise ValidationError("ROKI Connect: " + _(
                "The payment could not be created: the API did not return a checkout URL. Please "
                "try again."
            ))

        # ROKI Connect generates a one-shot checkout URL for each payment. Its query parameters are
        # passed separately because a form submitted with the GET method drops the query string of
        # its action URL and rebuilds it from the inputs.
        parsed_url = urls.url_parse(checkout_url)
        url_params = urls.url_decode(parsed_url.query)
        return {'api_url': checkout_url, 'url_params': url_params}

    def _roki_connect_prepare_payment_request_payload(self):
        """ Create the payload of the payment request based on the transaction values.

        :return: The request payload.
        :rtype: dict
        """
        self.ensure_one()

        base_url = self.provider_id.get_base_url()
        return_url = urls.url_join(base_url, RokiConnectController._return_url)
        return_url = f'{return_url}?reference={urls.url_quote_plus(self.reference)}'
        # ROKI Connect expects the amount in major units (lempiras), not in cents.
        rounded_amount = float_round(self.amount, self.currency_id.decimal_places)

        # Every key below is declared in PaymentCreateRequest. The schema is
        # `additionalProperties: false`, but the API does NOT reject an unknown key: it answers 201,
        # silently drops it and names it in the `warnings` array of the response.
        #
        # This payload used to send five keys that do not exist - `currency`, `email`, `phone`,
        # `return_url` and `webhook_url` - so the customer paid and never came back to the shop,
        # and no error was raised anywhere. The real names are `currency_code`, `success_url`,
        # `cancel_url`, and the customer details go nested under `customer`. The webhook URL is
        # registered once in the ROKI portal; it does not travel with each payment.
        customer = {}
        if self.partner_name or self.partner_id.name:
            customer['name'] = self.partner_name or self.partner_id.name
        if self.partner_email:
            customer['email'] = self.partner_email
        if self.partner_phone:
            customer['phone'] = self.partner_phone

        payload = {
            # Required fields.
            'amount': rounded_amount,
            'external_reference': self.reference,
            'name': self.partner_name or self.partner_id.name or self.reference,
            # Optional fields, all of them declared in the contract.
            'currency_code': self.currency_id.name,
            'description': self.reference,
            'success_url': return_url,
            'cancel_url': return_url,
        }
        if customer:
            payload['customer'] = customer

        return payload

    def _send_refund_request(self, amount_to_refund=None):
        """ Override of `payment` to send a refund request to ROKI Connect.

        Note: `self.ensure_one()`

        :param float amount_to_refund: The amount to refund.
        :return: The refund transaction created to process the refund request.
        :rtype: recordset of `payment.transaction`
        """
        refund_tx = super()._send_refund_request(amount_to_refund=amount_to_refund)
        if self.provider_code != 'roki_connect':
            return refund_tx

        if not self.roki_connect_transaction_id:
            raise UserError(_(
                "ROKI Connect: this payment cannot be refunded because it has not been charged "
                "yet. Void it instead."
            ))

        # The amount of a refund transaction is negative in Odoo; ROKI Connect expects a positive
        # amount in major units.
        payload = {'amount': float_round(-refund_tx.amount, self.currency_id.decimal_places)}
        _logger.info(
            "Payload of '/payments/<id>/refund' request for transaction with reference %s:\n%s",
            self.reference, pprint.pformat(payload)
        )
        response_content = self.provider_id._roki_connect_make_request(
            f'payments/{self.roki_connect_transaction_id}/refund', payload=payload
        )
        _logger.info(
            "Response of '/payments/<id>/refund' request for transaction with reference %s:\n%s",
            self.reference, pprint.pformat(response_content)
        )
        refund_tx.write({
            'provider_reference': self.provider_reference,
            'roki_connect_transaction_id': self.roki_connect_transaction_id,
        })
        refund_tx._handle_notification_data('roki_connect', response_content)

        return refund_tx

    def _send_void_request(self):
        """ Override of `payment` to send a void request to ROKI Connect.

        Note: `self.ensure_one()`

        :return: None
        """
        super()._send_void_request()
        if self.provider_code != 'roki_connect':
            return

        self._roki_connect_void()

    def action_roki_connect_void(self):
        """ Void the payments of the transactions before they are settled.

        `action_void` of the `payment` module is reserved for transactions in the `authorized` state,
        which requires the provider to support manual capture. ROKI Connect captures the payment
        right away but still allows voiding it until it is settled, hence this dedicated action.

        :return: None
        :raise UserError: If a transaction cannot be voided.
        """
        if any(tx.provider_code != 'roki_connect' for tx in self):
            raise UserError(_("Only ROKI Connect transactions can be voided this way."))
        if any(tx.state not in ('pending', 'authorized', 'done') for tx in self):
            raise UserError(_("Only pending or confirmed transactions can be voided."))

        payment_utils.check_rights_on_recordset(self)
        for tx in self:
            # In sudo mode because we need to be able to read on the provider credentials.
            tx.sudo()._roki_connect_void()

    def _roki_connect_void(self):
        """ Request ROKI Connect to void the payment of the transaction.

        Note: `self.ensure_one()`

        :return: None
        :raise UserError: If the payment has not been charged yet.
        """
        self.ensure_one()

        if not self.roki_connect_transaction_id:
            raise UserError(_(
                "ROKI Connect: this payment has not been charged yet, so there is nothing to void."
            ))

        response_content = self.provider_id._roki_connect_make_request(
            f'payments/{self.roki_connect_transaction_id}/void', payload={}
        )
        _logger.info(
            "Response of '/payments/<id>/void' request for transaction with reference %s:\n%s",
            self.reference, pprint.pformat(response_content)
        )
        self._handle_notification_data('roki_connect', response_content)

    #=== BUSINESS METHODS - NOTIFICATION HANDLING ===#

    def _get_tx_from_notification_data(self, provider_code, notification_data):
        """ Override of `payment` to find the transaction based on ROKI Connect data.

        :param str provider_code: The code of the provider that handled the transaction.
        :param dict notification_data: The normalized notification data sent by the provider.
        :return: The transaction if found.
        :rtype: recordset of `payment.transaction`
        :raise ValidationError: If the data match no transaction.
        """
        tx = super()._get_tx_from_notification_data(provider_code, notification_data)
        if provider_code != 'roki_connect' or len(tx) == 1:
            return tx

        reference = notification_data.get('external_reference')
        payment_id = notification_data.get('id')
        if reference:
            tx = self.search(
                [('reference', '=', reference), ('provider_code', '=', 'roki_connect')], limit=1
            )
        elif payment_id:
            tx = self.search([
                ('provider_reference', '=', str(payment_id)),
                ('provider_code', '=', 'roki_connect'),
                ('operation', '!=', 'refund'),
            ], limit=1)
        else:
            raise ValidationError("ROKI Connect: " + _(
                "Received data with neither a reference nor a payment id."
            ))

        if not tx:
            raise ValidationError("ROKI Connect: " + _(
                "No transaction found matching reference %s.", reference or payment_id
            ))
        return tx

    def _process_notification_data(self, notification_data):
        """ Override of `payment` to process the transaction based on ROKI Connect data.

        Note: `self.ensure_one()`

        :param dict notification_data: The normalized notification data sent by the provider.
        :return: None
        """
        super()._process_notification_data(notification_data)
        if self.provider_code != 'roki_connect':
            return

        if not self.provider_reference and notification_data.get('id'):
            self.provider_reference = str(notification_data['id'])

        payment_data = self._roki_connect_fetch_payment_data(notification_data)

        if payment_data.get('transaction_id'):
            self.roki_connect_transaction_id = str(payment_data['transaction_id'])

        payment_status = str(
            payment_data.get('status')
            or const.WEBHOOK_EVENT_STATUS_MAPPING.get(notification_data.get('event'))
            or ''
        ).lower()

        if self.operation == 'refund':
            self._roki_connect_process_refund_status(payment_status)
            return

        if not payment_status:
            # El regreso del checkout no trae estado (sus datos no son firmados) y el API no
            # respondio: se deja la transaccion como esta y el webhook o el cron la ponen al dia.
            # Antes caia en "estado desconocido" y quedaba en error, fuera del alcance del cron.
            _logger.warning(
                "No status available for transaction with reference %s; leaving it unchanged.",
                self.reference
            )
            return

        if payment_status in const.PAYMENT_STATUS_MAPPING['pending']:
            self._set_pending()
        elif payment_status in const.PAYMENT_STATUS_MAPPING['done']:
            if self._roki_connect_check_amount(payment_data):
                self._set_done()
        elif payment_status in const.REFUNDED_STATUSES:
            # The payment was reversed after having been approved. The source transaction stays
            # confirmed and the reversal is tracked by a dedicated refund transaction.
            self._roki_connect_register_external_refund(payment_data)
        elif payment_status in const.PAYMENT_STATUS_MAPPING['cancel']:
            self._set_canceled("ROKI Connect: " + _(
                "The payment ended with the status '%s'.", payment_status
            ))
        elif payment_status in const.PAYMENT_STATUS_MAPPING['error']:
            self._set_error("ROKI Connect: " + _(
                "The payment was declined (status '%s'). The customer can try again with another "
                "card.", payment_status
            ))
        else:
            _logger.warning(
                "Received data with invalid payment status (%s) for transaction with reference %s",
                payment_status, self.reference
            )
            self._set_error("ROKI Connect: " + _(
                "Received data with an unknown payment status: '%s'.", payment_status
            ))

    def _roki_connect_check_amount(self, payment_data):
        """ Check that the amount and currency reported by ROKI Connect match the transaction.

        Note: `self.ensure_one()`

        :param dict payment_data: The payment data returned by ROKI Connect.
        :return: Whether the transaction may be confirmed.
        :rtype: bool
        """
        self.ensure_one()

        amount = payment_data.get('amount')
        if amount is None:
            return True  # Nothing to compare against.
        try:
            amount = float(amount)
        except (TypeError, ValueError):
            _logger.warning("Received an unreadable amount: %s", amount)
            return True
        currency = payment_data.get('currency_iso')
        if (
            float_compare(amount, self.amount, precision_rounding=self.currency_id.rounding) == 0
            and (not currency or currency == self.currency_id.name)
        ):
            return True

        _logger.warning(
            "Amount mismatch on transaction %s: ROKI Connect reported %s %s, expected %s %s.",
            self.reference, amount, currency, self.amount, self.currency_id.name
        )
        self._set_error("ROKI Connect: " + _(
            "The payment was not confirmed: ROKI Connect reported %(amount)s %(currency)s but the "
            "transaction is for %(expected)s %(expected_currency)s. Check the payment in the ROKI "
            "portal before delivering the order.",
            amount=amount, currency=currency or self.currency_id.name,
            expected=self.amount, expected_currency=self.currency_id.name,
        ))
        return False

    def _roki_connect_fetch_payment_data(self, notification_data):
        """ Return the authoritative payment data, polled from the API when possible.

        The webhook payload and the redirection data are only used as a trigger: the state of the
        transaction is always decided from `GET /payments/{id}`, which also covers the case of a
        webhook that never arrived. The notification data is used as a fallback when the payment id
        is unknown or when the API is unreachable.

        Note: `self.ensure_one()`

        :param dict notification_data: The normalized notification data sent by the provider.
        :return: The payment data.
        :rtype: dict
        """
        self.ensure_one()

        if self.operation == 'refund' or not self.provider_reference:
            return notification_data

        try:
            payment_data = self.provider_id._roki_connect_make_request(
                f'payments/{self.provider_reference}', method='GET'
            )
        except ValidationError:
            _logger.warning(
                "Could not poll the payment %s of the transaction with reference %s; falling back "
                "on the notification data.", self.provider_reference, self.reference
            )
            return notification_data

        _logger.info(
            "Response of 'GET /payments/<id>' for transaction with reference %s:\n%s",
            self.reference, pprint.pformat(payment_data)
        )
        return payment_data or notification_data

    def _roki_connect_process_refund_status(self, payment_status):
        """ Update the state of a refund transaction based on the status of the refund.

        Note: `self.ensure_one()`

        :param str payment_status: The status of the refund, as returned by ROKI Connect.
        :return: None
        """
        self.ensure_one()

        if payment_status in const.PAYMENT_STATUS_MAPPING['error']:
            self._set_error("ROKI Connect: " + _(
                "The refund was declined with the status '%s'.", payment_status
            ))
        elif payment_status in const.PAYMENT_STATUS_MAPPING['pending']:
            self._set_pending()
        else:
            # A refund request that did not raise an error is considered successful; ROKI Connect
            # answers either with the refunded payment or with an empty acknowledgment.
            self._set_done()
            # The webhook of a refund is not always sent back; post-process it right away.
            self.env.ref('payment.cron_post_process_payment_tx')._trigger()

    def _roki_connect_register_external_refund(self, payment_data):
        """ Create and confirm the refund transaction of a payment refunded outside of Odoo.

        Note: `self.ensure_one()`

        :param dict payment_data: The payment data returned by ROKI Connect.
        :return: None
        """
        self.ensure_one()

        if self.state != 'done':
            self._set_done()

        refunded_amount = payment_data.get('refunded_amount')
        if refunded_amount is None:
            refunded_amount = payment_data.get('amount') or self.amount
        already_refunded = sum(
            -child.amount for child in self.child_transaction_ids.filtered(
                lambda t: t.operation == 'refund' and t.state in ('done', 'pending')
            )
        )
        amount_to_refund = float(refunded_amount) - already_refunded
        if self.currency_id.compare_amounts(amount_to_refund, 0) <= 0:
            return  # The refund was initiated from Odoo and is already recorded.

        refund_tx = self._create_refund_transaction(amount_to_refund=amount_to_refund)
        refund_tx.write({
            'provider_reference': self.provider_reference,
            'roki_connect_transaction_id': self.roki_connect_transaction_id,
        })
        refund_tx._set_done()
        self.env.ref('payment.cron_post_process_payment_tx')._trigger()

    # === BUSINESS METHODS - RECONCILIATION === #

    @api.model
    def _cron_roki_connect_poll_pending_transactions(self):
        """ Synchronize the transactions that are still awaiting a webhook notification.

        A redirection back from the checkout is not proof of payment and a webhook can be lost:
        without this, a customer who paid would keep an order stuck as pending forever. Intended
        to be called by the `ir.cron` record of this module.

        This module shipped without it while 15.0, 17.0 and 18.0 had it - a gap found by actually
        installing the four modules instead of only reading them.

        :return: None
        """
        pending_txs = self.search([
            ('provider_code', '=', 'roki_connect'),
            ('state', 'in', ['draft', 'pending']),
            ('provider_reference', '!=', False),
            # Un margen de 5 minutos evita pisarse con el webhook que viene en camino, y el corte
            # a los 2 dias evita consultar para siempre pagos que ya vencieron.
            ('create_date', '<=', fields.Datetime.subtract(fields.Datetime.now(), minutes=5)),
            ('create_date', '>=', fields.Datetime.subtract(fields.Datetime.now(), days=2)),
        ])
        _logger.info("Polling %s pending ROKI Connect transactions.", len(pending_txs))
        for tx in pending_txs:
            try:
                payment_data = tx._roki_connect_fetch_payment_data({})
                if payment_data:
                    tx._process_notification_data(payment_data)
            except Exception:  # noqa: BLE001 - una transaccion rota no puede frenar a las demas
                _logger.exception(
                    "Could not synchronize the ROKI Connect transaction with reference %s",
                    tx.reference
                )
                self.env.cr.rollback()
                continue
            self.env.cr.commit()  # Commit each transaction to not lose everything on a failure.

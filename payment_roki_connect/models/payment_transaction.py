# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

import logging

from werkzeug import urls
from werkzeug.exceptions import Forbidden

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import float_compare, float_round

from odoo.addons.payment_roki_connect import const
from odoo.addons.payment_roki_connect.controllers.main import RokiConnectController


_logger = logging.getLogger(__name__)


class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    roki_connect_payment_id = fields.Char(
        string="ROKI Connect Payment ID",
        help="The id of the payment resource created on ROKI Connect. It is used to poll the"
             " payment status and to match the webhook notifications.",
        readonly=True,
    )
    roki_connect_last_event_id = fields.Char(
        string="ROKI Connect Last Event ID",
        help="The id of the last webhook event processed for this transaction. It is used to"
             " discard the notifications that ROKI Connect sends more than once.",
        readonly=True,
    )

    # === BUSINESS METHODS - PAYMENT FLOW === #

    def _get_specific_rendering_values(self, processing_values):
        """ Override of `payment` to return ROKI Connect-specific rendering values.

        Note: `self.ensure_one()` from `_get_processing_values`.

        :param dict processing_values: The generic and specific processing values of the transaction
        :return: The dict of provider-specific rendering values.
        :rtype: dict
        """
        res = super()._get_specific_rendering_values(processing_values)
        if self.provider_code != 'roki_connect':
            return res

        # Create the payment on ROKI Connect and retrieve the hosted checkout link.
        payload = self._roki_connect_prepare_payment_payload()
        payment_data = self.provider_id._roki_connect_make_request('payments', payload=payload)

        payment_id = payment_data.get('id')
        checkout_url = payment_data.get('checkout_url')
        if not payment_id or not checkout_url:
            raise ValidationError("ROKI Connect: " + _(
                "The payment could not be created; the API returned no checkout URL."
            ))
        self.roki_connect_payment_id = str(payment_id)
        if payment_data.get('transaction_id'):  # Null until the payment is actually charged.
            self.provider_reference = str(payment_data['transaction_id'])

        # Extract the checkout URL and its params, and embed them in the redirect form. A form
        # submitted with the GET method drops the query string of its action, hence the inputs.
        parsed_url = urls.url_parse(checkout_url)
        return {
            'api_url': checkout_url,
            'url_params': urls.url_decode(parsed_url.query),
        }

    def _roki_connect_prepare_payment_payload(self):
        """ Create the payload of the payment creation request based on the transaction values.

        Note: `self.ensure_one()`

        :return: The request payload.
        :rtype: dict
        """
        self.ensure_one()

        # Where the customer is sent back to once the hosted checkout is done, whether the payment
        # went through or was cancelled. The route takes no reference: it reads the transaction
        # from the session and re-fetches its status from the API, so nothing in the query string
        # is trusted. Without these two keys the customer pays and is left on the checkout page.
        return_url = urls.url_join(
            self.provider_id.get_base_url(), RokiConnectController._return_url
        )
        return {
            # ROKI Connect expects a decimal amount in lempiras, NOT an amount in minor units.
            'amount': float_round(self.amount, self.currency_id.decimal_places),
            'external_reference': self.reference,
            'name': f"{self.company_id.name}: {self.reference}",
            'success_url': return_url,
            'cancel_url': return_url,
            **self._roki_connect_get_extra_payload_values(),
        }

    def _roki_connect_get_extra_payload_values(self):
        """ Return the optional values to add to the payment creation payload.

        The required body is `amount`, `external_reference` and `name`, and the module already
        sends `success_url` and `cancel_url`. Override this method to add any of the other
        optional keys of `PaymentCreateRequest`, for instance::

            def _roki_connect_get_extra_payload_values(self):
                values = super()._roki_connect_get_extra_payload_values()
                if self.provider_code != 'roki_connect':
                    return values
                return dict(values, **{
                    'description': self.reference,
                    'customer': {'name': self.partner_name, 'email': self.partner_email},
                })

        Only the keys declared in `PaymentCreateRequest` are kept. The API does not reject an
        unknown key: it answers 201, drops it silently and names it in the `warnings` array of the
        response, so a typo here is invisible unless that array is read.

        Note: `self.ensure_one()`

        :return: The extra payload values.
        :rtype: dict
        """
        self.ensure_one()
        return {}

    # === BUSINESS METHODS - NOTIFICATION HANDLING === #

    def _get_tx_from_notification_data(self, provider_code, notification_data):
        """ Override of `payment` to find the transaction based on ROKI Connect data.

        :param str provider_code: The code of the provider that handled the transaction.
        :param dict notification_data: The notification data sent by the provider.
        :return: The transaction if found.
        :rtype: recordset of `payment.transaction`
        :raise ValidationError: If inconsistent data were received.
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
            # The refund transaction copies the payment id of its source: without excluding it the
            # search returns two records and the processing fails with "Expected singleton".
            tx = self.search([
                ('roki_connect_payment_id', '=', str(payment_id)),
                ('provider_code', '=', 'roki_connect'),
                ('operation', '!=', 'refund'),
            ], limit=1)
        else:
            raise ValidationError("ROKI Connect: " + _(
                "Received data with missing reference and missing payment id."
            ))
        if not tx:
            raise ValidationError("ROKI Connect: " + _(
                "No transaction found matching reference %s.", reference or payment_id
            ))
        return tx

    def _process_notification_data(self, notification_data):
        """ Override of `payment` to process the transaction based on ROKI Connect data.

        Note: `self.ensure_one()` from `_process_notification_data`.

        :param dict notification_data: The notification data sent by the provider.
        :return: None
        :raise ValidationError: If inconsistent data were received.
        """
        super()._process_notification_data(notification_data)
        if self.provider_code != 'roki_connect':
            return

        # Discard the notifications that were already processed; ROKI Connect retries webhooks.
        event_id = notification_data.get('event_id')
        if event_id and event_id == self.roki_connect_last_event_id:
            _logger.info(
                "Skipping already processed event %s for transaction with reference %s.",
                event_id, self.reference
            )
            return
        if event_id:
            self.roki_connect_last_event_id = event_id

        # Update the payment id.
        payment_id = notification_data.get('id') or self.roki_connect_payment_id
        if not payment_id:
            raise ValidationError(
                "ROKI Connect: " + _("Received data with missing payment id.")
            )
        self.roki_connect_payment_id = str(payment_id)

        # Never trust the notification body: fetch the authoritative payment data from the API.
        payment_data = self.provider_id._roki_connect_make_request(
            f'payments/{self.roki_connect_payment_id}', method='GET'
        )

        # Verify that the fetched payment belongs to this transaction.
        api_reference = payment_data.get('external_reference')
        if api_reference and api_reference != self.reference:
            _logger.warning(
                "Received payment data with reference %s for transaction with reference %s.",
                api_reference, self.reference
            )
            raise Forbidden()

        # Verify the amount and currency. Refund transactions carry the negated amount, hence the
        # exclusion. A mismatch leaves the transaction in error instead of confirming it.
        api_amount = payment_data.get('amount')
        api_currency = payment_data.get('currency_iso')
        if api_amount is not None and self.operation != 'refund' and (
            float_compare(
                float(api_amount), self.amount, precision_rounding=self.currency_id.rounding
            ) != 0
            or (api_currency and api_currency != self.currency_id.name)
        ):
            _logger.warning(
                "Amount mismatch on transaction %s: ROKI Connect reported %s %s, expected %s %s.",
                self.reference, api_amount, api_currency, self.amount, self.currency_id.name
            )
            self._set_error("ROKI Connect: " + _(
                "The payment was not confirmed: ROKI Connect reported %(amount)s %(currency)s but"
                " the transaction is for %(expected)s %(expected_currency)s. Check the payment in"
                " the ROKI portal before delivering the order.",
                amount=api_amount, currency=api_currency or self.currency_id.name,
                expected=self.amount, expected_currency=self.currency_id.name,
            ))
            return

        # Update the provider reference with the charge id, once the payment has been charged.
        transaction_id = payment_data.get('transaction_id')
        if transaction_id:
            self.provider_reference = str(transaction_id)

        # Update the payment method, falling back on the generic one.
        payment_method = self.env['payment.method']._get_from_code(
            payment_data.get('payment_method') or payment_data.get('payment_method_code') or '',
            mapping=const.PAYMENT_METHODS_MAPPING,
        ) or self.env['payment.method'].search([('code', '=', 'unknown')], limit=1)
        self.payment_method_id = payment_method or self.payment_method_id

        # Update the payment state.
        payment_status = (payment_data.get('status') or '').lower()
        if not payment_status:
            raise ValidationError("ROKI Connect: " + _("Received data with missing status."))

        if payment_status in const.PAYMENT_STATUS_MAPPING['pending']:
            self._set_pending()
        elif payment_status in const.PAYMENT_STATUS_MAPPING['done']:
            if payment_status in const.REFUNDED_STATUSES and self.operation != 'refund':
                # ROKI Connect reports the reversal on the source payment. The source transaction
                # must stay confirmed; the reversal is tracked by its own refund transaction.
                if self.state != 'done':
                    self._set_done()
                self._log_message_on_linked_documents(_(
                    "The payment with reference %(ref)s was reported as %(status)s by ROKI"
                    " Connect.", ref=self.reference, status=payment_status
                ))
            else:
                self._set_done()
        elif payment_status in const.PAYMENT_STATUS_MAPPING['cancel']:
            self._set_canceled(state_message=_(
                "ROKI Connect reported the payment as %s.", payment_status
            ))
        elif payment_status in const.PAYMENT_STATUS_MAPPING['error']:
            self._set_error("ROKI Connect: " + _(
                "The payment was declined (%s).",
                payment_data.get('status_detail') or payment_status
            ))
        else:  # Classify unsupported payment statuses as the `error` transaction state.
            _logger.warning(
                "Received data for transaction with reference %s with invalid payment status: %s",
                self.reference, payment_status
            )
            self._set_error("ROKI Connect: " + _(
                "Received data with invalid payment status: %s", payment_status
            ))

    def _roki_connect_sync_status(self):
        """ Fetch the payment status from the API and update the transactions accordingly.

        This is the fallback used when a webhook notification is lost, and when the customer comes
        back from the hosted checkout before the notification has been received.

        :return: None
        """
        for tx in self.filtered(
            lambda t: t.provider_code == 'roki_connect' and t.roki_connect_payment_id
        ):
            try:
                tx._handle_notification_data('roki_connect', {
                    'id': tx.roki_connect_payment_id, 'external_reference': tx.reference
                })
            except (ValidationError, Forbidden):
                _logger.exception(
                    "Unable to synchronize the transaction with reference %s.", tx.reference
                )

    @api.model
    def _cron_roki_connect_poll_pending_transactions(self):
        """ Synchronize the transactions that are still awaiting a webhook notification.

        Intended to be called by the `ir.cron` record of this module.

        :return: None
        """
        pending_txs = self.search([
            ('provider_code', '=', 'roki_connect'),
            ('state', 'in', ['draft', 'pending']),
            ('roki_connect_payment_id', '!=', False),
            ('operation', '!=', 'refund'),
            ('create_date', '<=', fields.Datetime.subtract(fields.Datetime.now(), minutes=5)),
            ('create_date', '>=', fields.Datetime.subtract(fields.Datetime.now(), days=2)),
        ])
        _logger.info("Polling %s pending ROKI Connect transactions.", len(pending_txs))
        for tx in pending_txs:
            tx._roki_connect_sync_status()
            self.env.cr.commit()  # Commit each transaction to not lose everything on a failure.

    # === BUSINESS METHODS - REFUND AND VOID === #

    def _send_refund_request(self, amount_to_refund=None):
        """ Override of `payment` to send a refund request to ROKI Connect.

        Note: `self.ensure_one()`

        :param float amount_to_refund: The amount to be refunded.
        :return: The refund transaction created to process the refund request.
        :rtype: recordset of `payment.transaction`
        :raise UserError: If the payment has not been charged yet.
        """
        refund_tx = super()._send_refund_request(amount_to_refund=amount_to_refund)
        if self.provider_code != 'roki_connect':
            return refund_tx

        if not self.provider_reference:
            raise UserError(_(
                "ROKI Connect: this payment cannot be refunded because it has not been charged yet"
                " (no transaction id). Void it instead."
            ))

        payload = {'amount': float_round(abs(refund_tx.amount), self.currency_id.decimal_places)}
        refund_data = self.provider_id._roki_connect_make_request(
            f'payments/{self.provider_reference}/refund', payload=payload
        )
        refund_tx.roki_connect_payment_id = self.roki_connect_payment_id
        refund_tx.provider_reference = str(
            refund_data.get('transaction_id') or refund_data.get('id') or self.provider_reference
        )
        refund_tx._roki_connect_apply_refund_request(refund_data)
        return refund_tx

    def action_roki_connect_void(self):
        """ Void the payment on ROKI Connect, before it has been settled.

        Note: `self.ensure_one()`

        :return: None
        :raise UserError: If the payment cannot be voided.
        """
        self.ensure_one()

        if self.provider_code != 'roki_connect':
            raise UserError(_("This transaction is not handled by ROKI Connect."))
        if not self.provider_reference:
            raise UserError(_(
                "ROKI Connect: this payment cannot be voided because it has not been charged yet"
                " (no transaction id)."
            ))

        self.provider_id._roki_connect_make_request(f'payments/{self.provider_reference}/void')
        self._set_canceled(
            state_message=_("Voided from Odoo through ROKI Connect."),
            extra_allowed_states=('done',),
        )

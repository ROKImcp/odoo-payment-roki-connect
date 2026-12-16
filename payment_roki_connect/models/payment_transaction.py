# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

import logging
import pprint

from dateutil.relativedelta import relativedelta
from werkzeug import urls

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError
from odoo.tools import float_compare, float_round

from odoo.addons.payment_roki_connect.const import PAYMENT_STATUS_MAPPING, WEBHOOK_EVENT_MAPPING
from odoo.addons.payment_roki_connect.controllers.main import RokiController

_logger = logging.getLogger(__name__)


class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    roki_payment_id = fields.Char(
        string="ROKI Payment ID", readonly=True, index=True,
        help="The numeric id of the payment created at ROKI Connect. Used to poll the payment.")
    roki_transaction_id = fields.Char(
        string="ROKI Transaction ID", readonly=True,
        help="The id of the settled transaction at ROKI Connect. Stays empty until the payment is "
             "actually charged, and is the id required to void or to refund it.")
    roki_last_event_id = fields.Char(
        string="Last ROKI Event ID", readonly=True,
        help="The value of the last ROKI-Webhook-Event-Id header processed for this transaction. "
             "Used to discard duplicate deliveries.")

    #=== BUSINESS METHODS - PAYMENT FLOW ===#

    def _get_specific_rendering_values(self, processing_values):
        """ Override of payment to return ROKI Connect-specific rendering values.

        The payment is created at ROKI Connect here, and the customer is then redirected to the
        hosted checkout returned by the API.

        Note: self.ensure_one() from `_get_processing_values`

        :param dict processing_values: The generic processing values of the transaction
        :return: The dict of acquirer-specific rendering values
        :rtype: dict
        """
        res = super()._get_specific_rendering_values(processing_values)
        if self.provider != 'roki':
            return res

        checkout_url = self._roki_create_payment()

        # The hosted checkout is reached with a plain GET navigation. The generic redirect form of
        # `payment` submits with the method declared on the <form> tag, and a GET submission
        # replaces the whole query string of the action URL, so any query string already present on
        # the checkout URL is split off and handed back as hidden inputs.
        parsed_url = urls.url_parse(checkout_url)
        return {
            'api_url': parsed_url.replace(query='').to_url(),
            'url_params': dict(urls.url_decode(parsed_url.query)),
        }

    def _roki_create_payment(self):
        """ Create the payment at ROKI Connect and return the URL of its hosted checkout.

        Note: self.ensure_one()

        :return: The URL of the hosted checkout
        :rtype: str
        :raise ValidationError: If the response misses the payment id or the checkout URL
        """
        self.ensure_one()

        # The return URL travels with the payment, with the reference already in it, so the
        # customer comes back to the right transaction no matter what the account-wide URL of the
        # dashboard is set to. `roki_return_url` on the acquirer stays as the fallback for an
        # account whose dashboard is the only thing configured.
        return_url = urls.url_join(
            self.acquirer_id.get_base_url(), RokiController._return_url
        ) + '?' + urls.url_encode({'reference': self.reference})
        payload = {
            # ROKI Connect expects a decimal amount in lempiras, NOT a minor-unit integer.
            'amount': float_round(
                self.amount, precision_digits=self.currency_id.decimal_places
            ),
            'external_reference': self.reference,
            'name': self.reference,
            # Both keys are declared in PaymentCreateRequest. An undeclared key would not raise:
            # the API answers 201, drops it and names it in the `warnings` array of the response.
            'success_url': return_url,
            'cancel_url': return_url,
        }
        _logger.info(
            "creating a ROKI Connect payment for transaction %s with data:\n%s",
            self.reference, pprint.pformat(payload)
        )
        payment_data = self.acquirer_id._roki_make_request('payments', payload=payload)
        _logger.info(
            "received a ROKI Connect payment for transaction %s:\n%s",
            self.reference, pprint.pformat(payment_data)
        )

        payment_id = payment_data.get('id')
        checkout_url = payment_data.get('checkout_url')
        if not payment_id or not checkout_url:
            raise ValidationError("ROKI Connect: " + _(
                "The payment creation response is missing the 'id' or the 'checkout_url' key."
            ))

        self.write({
            'roki_payment_id': str(payment_id),
            # `acquirer_reference` mirrors the payment id so that the standard Odoo screens and
            # the accounting reconciliation show something meaningful.
            'acquirer_reference': str(payment_id),
            # Null until ROKI Connect actually charges the payment.
            'roki_transaction_id': payment_data.get('transaction_id') or False,
        })
        return checkout_url

    #=== BUSINESS METHODS - NOTIFICATION HANDLING ===#

    @api.model
    def _roki_normalize_notification_data(self, payload, event_id=None):
        """ Flatten a ROKI Connect payload into the notification data dict used by this module.

        Webhooks arrive wrapped in an envelope (``{'id', 'type', 'created_at', 'data'}``, where the
        event name is under ``type``, NOT under ``event``) while ``GET /payments/{id}`` returns the
        payment object directly. Both shapes are reduced here to the single flat dict consumed by
        `_get_tx_from_feedback_data` and `_process_feedback_data`.

        :param dict payload: The raw ROKI Connect payload
        :param str event_id: The value of the ROKI-Webhook-Event-Id header, if any
        :return: The normalized notification data
        :rtype: dict
        """
        payment = payload.get('data') if isinstance(payload.get('data'), dict) else payload
        event = payload.get('event') or payload.get('type')

        # The event name wins over the status carried by the payment object: the object can be a
        # snapshot taken before the event was emitted, and would then report a stale status.
        status = WEBHOOK_EVENT_MAPPING.get(event) if event else None
        if not status:
            status = payment.get('status')

        return {
            'id': payment.get('id'),
            'external_reference': payment.get('external_reference'),
            'transaction_id': payment.get('transaction_id'),
            'amount': payment.get('amount'),
            'currency_iso': payment.get('currency_iso'),
            'status': status,
            'event': event,
            'event_id': event_id,
        }

    def _roki_fetch_payment_state(self):
        """ Read the payment back from the API and return it as notification data.

        This is the trusted source of truth: it backs the customer return route, whose query string
        must never be believed, and the cron that repairs transactions left behind by a lost
        webhook.

        Note: self.ensure_one()

        :return: The normalized notification data
        :rtype: dict
        :raise ValidationError: If the transaction has no ROKI Connect payment
        """
        self.ensure_one()

        if not self.roki_payment_id:
            raise ValidationError("ROKI Connect: " + _(
                "The transaction with reference %s is not linked to a ROKI Connect payment.",
                self.reference
            ))
        payment_data = self.acquirer_id._roki_make_request(
            f'payments/{self.roki_payment_id}', method='GET'
        )
        _logger.info(
            "fetched the ROKI Connect payment of transaction %s:\n%s",
            self.reference, pprint.pformat(payment_data)
        )
        return self._roki_normalize_notification_data(payment_data)

    @api.model
    def _get_tx_from_feedback_data(self, provider, data):
        """ Override of payment to find the transaction based on ROKI Connect data.

        In 15.0 this hook is named `_get_tx_from_feedback_data`, takes the provider as its first
        argument and is decorated with `@api.model`.

        :param str provider: The provider of the acquirer that handled the transaction
        :param dict data: The normalized notification data
        :return: The transaction if found
        :rtype: recordset of `payment.transaction`
        :raise ValidationError: If the data match no transaction
        """
        tx = super()._get_tx_from_feedback_data(provider, data)
        if provider != 'roki':
            return tx

        reference = data.get('external_reference')
        payment_id = data.get('id')
        if reference:
            tx = self.search([('reference', '=', reference), ('provider', '=', 'roki')], limit=1)
        elif payment_id:
            # The refund transaction copies the payment id of its source: without excluding it the
            # search returns two records and the processing fails with "Expected singleton".
            tx = self.search([
                ('roki_payment_id', '=', str(payment_id)), ('provider', '=', 'roki'),
                ('operation', '!=', 'refund'),
            ], limit=1)
        else:
            raise ValidationError("ROKI Connect: " + _(
                "Received data with neither an external reference nor a payment id."
            ))

        if not tx:
            raise ValidationError("ROKI Connect: " + _(
                "No transaction found matching reference %s.", reference or payment_id
            ))
        return tx

    def _process_feedback_data(self, data):
        """ Override of payment to process the transaction based on ROKI Connect data.

        In 15.0 this hook is named `_process_feedback_data` and receives only the data; the
        provider is not passed.

        Note: self.ensure_one()

        :param dict data: The normalized notification data
        :return: None
        :raise ValidationError: If inconsistent data were received
        """
        super()._process_feedback_data(data)
        if self.provider != 'roki':
            return

        # ROKI Connect retries a notification until it is acknowledged, so the same event can be
        # delivered several times. Replays of the last event are dropped.
        event_id = data.get('event_id')
        if event_id and event_id == self.roki_last_event_id:
            _logger.info(
                "skipping ROKI Connect event %s already processed for transaction %s",
                event_id, self.reference
            )
            return

        values_to_write = {}
        if data.get('id'):
            values_to_write['roki_payment_id'] = str(data['id'])
            values_to_write['acquirer_reference'] = str(data['id'])
        if data.get('transaction_id'):
            values_to_write['roki_transaction_id'] = str(data['transaction_id'])
        if event_id:
            values_to_write['roki_last_event_id'] = event_id
        if values_to_write:
            self.write(values_to_write)

        payment_status = data.get('status')
        if not payment_status:
            raise ValidationError("ROKI Connect: " + _(
                "Received data with missing payment status."
            ))

        if payment_status in PAYMENT_STATUS_MAPPING['pending']:
            self._set_pending()
        elif payment_status in PAYMENT_STATUS_MAPPING['done']:
            if not self._roki_check_notified_amount(data):
                return
            self._set_done()
        elif payment_status in PAYMENT_STATUS_MAPPING['cancel']:
            self._set_canceled(state_message=_(
                "ROKI Connect reported the payment as %s.", payment_status
            ))
        elif payment_status in PAYMENT_STATUS_MAPPING['error']:
            self._set_error("ROKI Connect: " + _(
                "The payment was not completed. ROKI Connect reported the status %s.",
                payment_status
            ))
        elif payment_status in PAYMENT_STATUS_MAPPING['refunded']:
            self._roki_process_refund_notification(data)
        else:
            _logger.warning(
                "received data with invalid payment status: %s", payment_status
            )
            self._set_error("ROKI Connect: " + _(
                "Received data with invalid payment status: %s", payment_status
            ))

    def _roki_check_notified_amount(self, data):
        """ Check that the notified amount matches the amount of the transaction.

        The customer return route rereads the payment from the API, so this mostly guards against a
        payment created for one amount and settled for another.

        Note: self.ensure_one()

        :param dict data: The normalized notification data
        :return: Whether the transaction may be confirmed
        :rtype: bool
        """
        self.ensure_one()

        notified_amount = data.get('amount')
        if notified_amount is None:
            return True  # Nothing to compare against.
        try:
            notified_amount = float(notified_amount)
        except (TypeError, ValueError):
            _logger.warning("received an unreadable amount: %s", notified_amount)
            return True

        notified_currency = data.get('currency_iso')
        if (
            float_compare(
                notified_amount, self.amount, precision_rounding=self.currency_id.rounding
            ) != 0
            or (notified_currency and notified_currency != self.currency_id.name)
        ):
            _logger.warning(
                "amount mismatch on transaction %s: ROKI Connect reported %s %s, expected %s %s",
                self.reference, notified_amount, notified_currency, self.amount,
                self.currency_id.name
            )
            self._set_error("ROKI Connect: " + _(
                "The payment was not confirmed: ROKI Connect reported %(notified)s %(currency)s "
                "but the transaction is for %(expected)s %(expected_currency)s. Check the payment "
                "in the ROKI portal before delivering the order.",
                notified=notified_amount, currency=notified_currency or self.currency_id.name,
                expected=self.amount, expected_currency=self.currency_id.name,
            ))
            return False
        return True

    def _roki_process_refund_notification(self, data):
        """ Record a refund reported by ROKI Connect on the source transaction.

        A refund asked for from Odoo already created and confirmed its own refund transaction in
        `_send_refund_request`, so the notification only confirms it. A refund started from the
        ROKI Connect back-office has no counterpart in Odoo, and is logged on the linked invoices
        and payment so that the accountant can reconcile it.

        Note: self.ensure_one()

        :param dict data: The normalized notification data
        :return: None
        """
        self.ensure_one()

        refunded_amount = data.get('amount')
        message = _(
            "ROKI Connect notified a refund of %(amount)s for the payment %(payment_id)s.",
            amount=refunded_amount if refunded_amount is not None else self.amount,
            payment_id=self.roki_payment_id or self.acquirer_reference,
        )
        _logger.info("%s (transaction %s)", message, self.reference)
        self._log_message_on_linked_documents(message)

    #=== BUSINESS METHODS - OPERATIONS ===#

    def _send_refund_request(self, amount_to_refund=None, create_refund_transaction=True):
        """ Override of payment to refund the transaction through ROKI Connect.

        The 15.0 signature carries `create_refund_transaction`; that argument disappeared in 16.0.

        Note: self.ensure_one()

        :param float amount_to_refund: The amount to refund
        :param bool create_refund_transaction: Whether a refund transaction should be created
        :return: The refund transaction
        :rtype: recordset of `payment.transaction`
        :raise ValidationError: If the payment is not settled yet
        """
        refund_tx = super()._send_refund_request(
            amount_to_refund=amount_to_refund,
            create_refund_transaction=create_refund_transaction,
        )
        if self.provider != 'roki':
            return refund_tx

        # ROKI Connect needs a dedicated transaction to carry the reference of the refund, so one
        # is created even when the caller asked not to.
        if not refund_tx:
            refund_tx = self._create_refund_transaction(amount_to_refund=amount_to_refund)
            refund_tx._log_sent_message()

        if not self.roki_transaction_id:
            raise ValidationError("ROKI Connect: " + _(
                "The payment cannot be refunded before ROKI Connect settles it. Void it instead."
            ))

        # `refund_tx.amount` is negative by construction; ROKI Connect expects a positive amount.
        refund_amount = float_round(
            abs(refund_tx.amount), precision_digits=refund_tx.currency_id.decimal_places
        )
        refund_data = self.acquirer_id._roki_make_request(
            f'payments/{self.roki_transaction_id}/refund', payload={'amount': refund_amount}
        )
        _logger.info(
            "refunded the ROKI Connect payment of transaction %s:\n%s",
            self.reference, pprint.pformat(refund_data)
        )

        refund_tx.write({
            'roki_payment_id': self.roki_payment_id,
            'roki_transaction_id': self.roki_transaction_id,
            'acquirer_reference': str(refund_data.get('id') or self.roki_transaction_id),
        })
        # The refund goes through neither a redirect nor a webhook of its own, so its state and its
        # post-processing are settled here; otherwise no `account.payment` is ever created for it.
        refund_tx._set_done()
        refund_tx._finalize_post_processing()
        return refund_tx

    def _send_void_request(self):
        """ Override of payment to void the transaction through ROKI Connect.

        A void cancels the payment before ROKI Connect settles it; once settled, only a refund is
        possible.

        Note: self.ensure_one()

        :return: None
        :raise ValidationError: If the payment has no settled transaction id
        """
        super()._send_void_request()
        if self.provider != 'roki':
            return

        if not self.roki_transaction_id:
            raise ValidationError("ROKI Connect: " + _(
                "The payment cannot be voided before ROKI Connect charges it."
            ))
        void_data = self.acquirer_id._roki_make_request(
            f'payments/{self.roki_transaction_id}/void'
        )
        _logger.info(
            "voided the ROKI Connect payment of transaction %s:\n%s",
            self.reference, pprint.pformat(void_data)
        )
        self._set_canceled(state_message=_("The payment was voided through ROKI Connect."))

    def action_roki_void(self):
        """ Void the payment from the transaction form.

        `support_authorization` is False for ROKI Connect, so Odoo never offers its own void
        button; this action exposes the operation anyway.

        :return: None
        """
        for tx in self:
            if tx.provider != 'roki':
                continue
            tx._send_void_request()

    #=== BUSINESS METHODS - POLLING FALLBACK ===#

    @api.model
    def _cron_roki_poll_pending_transactions(self):
        """ Settle the transactions whose webhook never arrived by polling the API.

        :return: None
        """
        now = fields.Datetime.now()
        pending_txs = self.search([
            ('provider', '=', 'roki'),
            ('state', 'in', ('draft', 'pending')),
            ('roki_payment_id', '!=', False),
            # Leave the webhook a few minutes to win the race, and stop chasing stale checkouts.
            ('create_date', '<', now - relativedelta(minutes=5)),
            ('create_date', '>', now - relativedelta(days=7)),
        ])
        _logger.info("polling %s pending ROKI Connect transactions", len(pending_txs))
        for tx in pending_txs:
            try:
                notification_data = tx._roki_fetch_payment_state()
                tx._handle_feedback_data('roki', notification_data)
            except Exception:  # noqa: BLE001 - one bad transaction must not stop the batch
                self.env.cr.rollback()
                _logger.exception(
                    "unable to poll the ROKI Connect payment of transaction %s", tx.reference
                )
            else:
                self.env.cr.commit()

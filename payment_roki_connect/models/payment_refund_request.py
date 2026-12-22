# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

import logging

from odoo import _, api, fields, models


_logger = logging.getLogger(__name__)


class PaymentTransaction(models.Model):
    """ A refund at ROKI Connect is a request that ROKI reviews before returning the money.

    `POST /payments/<transaction_id>/refund` answers 202 with the payment unchanged and a
    `refund_request` in the `pending` status. The refund transaction stays pending until ROKI applies
    the request, and is canceled if ROKI rejects it. Confirming it any earlier would record in the
    accounting books a refund that has not happened.
    """
    _inherit = 'payment.transaction'

    roki_connect_refund_request_id = fields.Char(
        string="ROKI Refund Request",
        help="The number of the refund request at ROKI Connect. The refund is confirmed here once "
             "ROKI applies the request.",
        readonly=True,
        copy=False,
    )

    def _roki_connect_apply_refund_request(self, refund_data):
        """ Update a refund transaction from the answer of ROKI Connect.

        Note: `self.ensure_one()`

        :param dict refund_data: Either the answer to `POST /refund`, which embeds the request, or
                                 one of the requests listed by `GET /refund-requests`.
        :return: None
        """
        self.ensure_one()
        if self.state not in ('draft', 'pending'):
            return  # The notification and the scheduled check can bring the same decision.

        request = refund_data.get('refund_request') or refund_data
        status = request.get('status')
        if request.get('id') and 'transaction_identifier' in request:
            self.roki_connect_refund_request_id = str(request['id'])
        elif not self.roki_connect_refund_request_id:
            # Without a request number there is nothing to follow, and nothing proves the refund.
            self._set_error("ROKI Connect: " + _(
                "ROKI Connect did not confirm the refund request. Check it in the ROKI merchant "
                "portal before trying again."
            ))
            return

        if status == 'applied':
            applied_amount = abs(float(request.get('applied_amount') or self.amount))
            if self.currency_id.compare_amounts(applied_amount, abs(self.amount)) != 0:
                self.amount = -applied_amount  # ROKI can approve a different amount.
            self._set_done()
            self.env.ref('payment.cron_post_process_payment_tx')._trigger()
        elif status == 'rejected':
            self._set_canceled(state_message=_(
                "ROKI rejected the refund request #%(number)s. %(reason)s",
                number=self.roki_connect_refund_request_id, reason=request.get('rejection_reason') or '',
            ))
        elif self.state == 'draft':
            self._set_pending(state_message=_(
                "Refund request #%s sent to ROKI. The refund is confirmed when ROKI applies it.",
                self.roki_connect_refund_request_id
            ))

    def _roki_connect_sync_refund_requests(self):
        """ Ask ROKI Connect for the outcome of the refunds that are still pending.

        :return: None
        """
        for tx in self.filtered(
            lambda t: t.operation == 'refund' and t.state == 'pending' and t.roki_connect_refund_request_id
        ):
            source_tx = tx.source_transaction_id
            requests = source_tx.provider_id._roki_connect_make_request(
                f'payments/{source_tx.roki_connect_transaction_id}/refund-requests', method='GET'
            ).get('data') or []
            request = next(
                (r for r in requests if str(r.get('id')) == tx.roki_connect_refund_request_id), None
            )
            if request and request.get('status') != 'pending':
                tx._roki_connect_apply_refund_request(request)

    def _process_notification_data(self, notification_data):
        """ Override of `payment` to follow the refund requests when ROKI reports on their payment.

        :param dict notification_data: The normalized notification data sent by the provider.
        :return: None
        """
        res = super()._process_notification_data(notification_data)
        if self.provider_code == 'roki_connect' and self.operation != 'refund':
            self.child_transaction_ids._roki_connect_sync_refund_requests()
        return res

    @api.model
    def _cron_roki_connect_poll_pending_transactions(self):
        """ Override of the scheduled check to also follow the pending refund requests.

        :return: None
        """
        super()._cron_roki_connect_poll_pending_transactions()
        for tx in self.search([
            ('provider_code', '=', 'roki_connect'),
            ('operation', '=', 'refund'),
            ('state', '=', 'pending'),
            ('roki_connect_refund_request_id', '!=', False),
        ]):
            try:
                tx._roki_connect_sync_refund_requests()
            except Exception:  # One refund that cannot be read must not stop the others.
                self.env.cr.rollback()
                _logger.exception(
                    "Unable to check the refund request of transaction %s.", tx.reference
                )
            else:
                self.env.cr.commit()

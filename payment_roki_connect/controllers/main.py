# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

import hashlib
import hmac
import json
import logging
import pprint
import time

from werkzeug.exceptions import BadRequest, Forbidden

from odoo import http
from odoo.exceptions import ValidationError
from odoo.http import request
from odoo.tools import consteq

from odoo.addons.payment_roki_connect.const import WEBHOOK_AGE_TOLERANCE

_logger = logging.getLogger(__name__)


class RokiController(http.Controller):
    _return_url = '/payment/roki/return'
    _webhook_url = '/payment/roki/webhook'

    @http.route(
        _return_url, type='http', auth='public', methods=['GET', 'POST'], csrf=False,
        save_session=False,
    )
    def roki_return_from_checkout(self, **data):
        """ Process the customer coming back from the ROKI Connect hosted checkout.

        The query string of this route is under the control of whoever opens it, so it is used
        only to identify the transaction. The state of the payment is always read back from the
        ROKI Connect API, never taken from the query string.

        `save_session=False` keeps Odoo from opening a fresh session when the browser withholds
        its cookie on the way back from the acquirer; a fresh session would lose the monitored
        transaction ids that `/payment/status` needs.

        :param dict data: The query string of the return URL
        :return: A redirection to the payment status page
        """
        _logger.info(
            "handling redirection from ROKI Connect with data:\n%s", pprint.pformat(data)
        )
        tx_sudo = self._roki_get_transaction_from_return_data(data)
        if tx_sudo:
            try:
                notification_data = tx_sudo._roki_fetch_payment_state()
                request.env['payment.transaction'].sudo()._handle_feedback_data(
                    'roki', notification_data
                )
            except ValidationError:
                # The webhook will settle the transaction; the customer must not see a traceback.
                _logger.exception(
                    "unable to read the state of transaction %s back from the API",
                    tx_sudo.reference
                )
        return request.redirect('/payment/status')

    @staticmethod
    def _roki_get_transaction_from_return_data(data):
        """ Find the transaction the returning customer belongs to.

        ROKI Connect holds one return URL per account, so the identifier it appends is whatever the
        dashboard is configured to send. Every plausible spelling is accepted here.

        :param dict data: The query string of the return URL
        :return: The transaction, as a sudoed `payment.transaction` record
        :rtype: recordset of `payment.transaction`
        """
        PaymentTransaction = request.env['payment.transaction'].sudo()

        reference = data.get('reference') or data.get('external_reference')
        if reference:
            tx_sudo = PaymentTransaction.search(
                [('reference', '=', reference), ('provider', '=', 'roki')], limit=1
            )
            if tx_sudo:
                return tx_sudo

        payment_id = data.get('id') or data.get('payment_id')
        if payment_id:
            tx_sudo = PaymentTransaction.search(
                [('roki_payment_id', '=', str(payment_id)), ('provider', '=', 'roki')], limit=1
            )
            if tx_sudo:
                return tx_sudo

        _logger.warning(
            "no ROKI Connect transaction found matching the return data: %s", pprint.pformat(data)
        )
        return PaymentTransaction.browse()

    # En Odoo 15 el tipo de la peticion lo decide el Content-Type, no la ruta: todo POST con
    # `application/json` (que es como firma y manda ROKI) se despacha como JSON-RPC, y una ruta
    # `type='http'` lo rechaza con "Function declared as capable of handling request of type 'http'
    # but called with a request of type 'json'" ANTES de llegar aca. Se probo en un Odoo 15 real
    # (16/12/2026): con 'http' ningun webhook se procesaba nunca. Por eso es `type='json'`, igual
    # que payment_stripe en 15.0. El cuerpo crudo sigue disponible con get_data() (werkzeug lo
    # guarda en cache al parsearlo) y la firma se verifica contra esos bytes; un rechazo deja la
    # notificacion sin procesar aunque JSON-RPC responda con un error en HTTP 200.
    @http.route(_webhook_url, type='json', auth='public', methods=['POST'], csrf=False)
    def roki_webhook(self, **_kwargs):
        """ Process the notification sent by ROKI Connect to the webhook.

        The signature is verified first, against the raw body and before the body is parsed or any
        transaction is looked up, so an unsigned request learns nothing about the database.

        :return: An empty string to acknowledge the notification
        :raise Forbidden: If the signature cannot be verified
        """
        raw_body = request.httprequest.get_data()
        acquirers_sudo = self._verify_notification_signature(raw_body)

        try:
            event = json.loads(raw_body.decode('utf-8'))
            if not isinstance(event, dict):
                raise ValueError("not a JSON object")
        except (ValueError, UnicodeDecodeError):
            _logger.warning("received a signed ROKI Connect notification with a non-JSON body")
            raise BadRequest()

        event_id = request.httprequest.headers.get('ROKI-Webhook-Event-Id')
        _logger.info(
            "notification received from ROKI Connect (event %s):\n%s",
            event_id, pprint.pformat(event)
        )
        try:
            PaymentTransaction = request.env['payment.transaction'].sudo()
            notification_data = PaymentTransaction._roki_normalize_notification_data(
                event, event_id=event_id
            )
            tx_sudo = PaymentTransaction._get_tx_from_feedback_data('roki', notification_data)
            # The notification must have been signed with the secret of the acquirer that owns
            # the transaction, not with the secret of another company's acquirer.
            if tx_sudo.acquirer_id not in acquirers_sudo:
                _logger.warning(
                    "ignored ROKI Connect notification signed for another acquirer (tx %s)",
                    tx_sudo.reference
                )
                raise Forbidden()
            tx_sudo._handle_feedback_data('roki', notification_data)
        except ValidationError:  # Acknowledge the notification to avoid getting spammed.
            _logger.exception("unable to handle the notification data; skipping to acknowledge")
        return ''

    @staticmethod
    def _verify_notification_signature(raw_body):
        """ Check the ROKI-Signature header against the webhook secrets of the ROKI acquirers.

        ROKI Connect signs `<timestamp>.<raw body>` with HMAC-SHA256 keyed on the signing secret
        shown in its portal (Webhooks), and sends `ROKI-Signature: t=<unix timestamp>,v1=<hex>`.

        :param bytes raw_body: The raw, unparsed body of the notification
        :return: The acquirers whose webhook secret produced the received signature
        :rtype: recordset of `payment.acquirer`
        :raise Forbidden: If no configured secret produces the received signature
        """
        acquirers_sudo = request.env['payment.acquirer'].sudo().search([
            ('provider', '=', 'roki'), ('roki_webhook_secret', '!=', False),
        ])
        if not acquirers_sudo:
            _logger.error(
                "rejected a ROKI Connect notification: no ROKI Connect acquirer has a webhook "
                "secret. Copy the signing secret from the ROKI portal (Webhooks) into the acquirer."
            )
            raise Forbidden()

        signature_header = request.httprequest.headers.get('ROKI-Signature')
        if not signature_header:
            _logger.warning("rejected ROKI Connect notification without signature header")
            raise Forbidden()

        try:
            signature_data = dict(
                entry.split('=', 1) for entry in signature_header.strip().split(',')
            )
            timestamp = signature_data['t'].strip()
            received_signature = signature_data['v1'].strip()
            event_timestamp = int(timestamp)
        except (KeyError, ValueError):
            _logger.warning("rejected ROKI Connect notification with a malformed signature header")
            raise Forbidden()

        # time.time(), no datetime.utcnow().timestamp(): este ultimo interpreta la hora UTC como
        # hora local y, en un servidor fuera de UTC, rechaza todos los webhooks.
        if abs(time.time() - event_timestamp) > WEBHOOK_AGE_TOLERANCE:
            _logger.warning(
                "rejected ROKI Connect notification due to age tolerance: %s", event_timestamp
            )
            raise Forbidden()

        # The digest covers the bytes as they were sent. Re-serializing the parsed JSON would
        # reorder keys and respace separators, and the signature would never match.
        signed_payload = f'{timestamp}.'.encode('utf-8') + raw_body
        matching = acquirers_sudo.filtered(lambda a: consteq(
            received_signature,
            hmac.new(a.roki_webhook_secret.encode('utf-8'), signed_payload, hashlib.sha256)
            .hexdigest(),
        ))
        if not matching:
            _logger.warning("rejected ROKI Connect notification with an invalid signature")
            raise Forbidden()
        return matching

# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

import hashlib
import hmac
import json
import logging
import pprint
import time

from werkzeug.exceptions import Forbidden

from odoo import http
from odoo.exceptions import ValidationError
from odoo.http import request

from odoo.addons.payment_roki_connect import const

_logger = logging.getLogger(__name__)


class RokiConnectController(http.Controller):
    _return_url = '/payment/roki_connect/return'
    _webhook_url = const.WEBHOOK_ROUTE

    @http.route(
        _return_url, type='http', auth='public', methods=['GET', 'POST'], csrf=False,
        save_session=False
    )
    def roki_connect_return_from_checkout(self, **data):
        """ Process the data sent by ROKI Connect after redirection from the hosted checkout.

        The route is flagged with `save_session=False` to prevent Odoo from assigning a new session
        to the user if they are redirected to this route with a POST request. Indeed, as the session
        cookie is created without a `SameSite` attribute, some browsers that don't implement the
        recommended default `SameSite=Lax` behavior will not include the cookie in the redirection
        request from the payment provider to Odoo. As the redirection to the '/payment/status' page
        will satisfy any specification of the `SameSite` attribute, the session of the user will be
        retrieved and with it the transaction which will be immediately post-processed.

        :param dict data: The data appended to the return URL by ROKI Connect. Only the transaction
                          reference and the payment id are read; the status is always confirmed with
                          a call to the API.
        """
        _logger.info("Handling redirection from ROKI Connect with data:\n%s", pprint.pformat(data))

        notification_data = {
            'external_reference': data.get('reference') or data.get('external_reference'),
            'id': data.get('id') or data.get('payment_id'),
        }
        if notification_data['external_reference'] or notification_data['id']:
            try:
                # The redirection data is not signed, so it is never trusted: the transaction is
                # only matched with it and its state is read back from the API.
                request.env['payment.transaction'].sudo()._handle_notification_data(
                    'roki_connect', notification_data
                )
            except ValidationError:  # The customer might have tampered with the return URL.
                _logger.exception("Unable to handle the redirection data.")
        else:
            # The customer came back without any identifier (canceled checkout, static return URL
            # configured on the ROKI Connect dashboard). The webhook, or the polling cron of the
            # `payment` module, will finalize the transaction.
            _logger.info("Received no identifier in the redirection data; skipping the processing.")

        return request.redirect('/payment/status')

    @http.route(_webhook_url, type='http', auth='public', methods=['POST'], csrf=False)
    def roki_webhook(self):
        """ Process the notification data sent by ROKI Connect to the webhook.

        :return: An empty JSON response to acknowledge the notification.
        :raise Forbidden: If the signature of the notification cannot be verified.
        """
        raw_body = request.httprequest.get_data()  # Read before anything parses the request.
        # La firma se verifica antes de parsear y antes de buscar la transaccion: una peticion sin
        # firma valida no puede ni averiguar si una referencia existe.
        providers_sudo = self._verify_notification_signature(raw_body)

        event_id = request.httprequest.headers.get(const.EVENT_ID_HEADER)
        try:
            data = json.loads(raw_body.decode('utf-8'))
            if not isinstance(data, dict):
                raise ValueError("not a JSON object")
        except (ValueError, UnicodeDecodeError):
            _logger.warning("Received a signed notification with a non-JSON body.")
            return request.make_json_response('', status=400)
        event = data.get('event') or data.get('type')
        _logger.info(
            "Notification received from ROKI Connect (event: %s, event id: %s) with data:\n%s",
            event, event_id, pprint.pformat(data)
        )

        if event not in const.HANDLED_WEBHOOK_EVENTS:
            _logger.info("Unhandled webhook event '%s'; skipping to acknowledge.", event)
            return request.make_json_response('')

        notification_data = self._normalize_notification_data(data, event)
        try:
            tx_sudo = request.env['payment.transaction'].sudo()._get_tx_from_notification_data(
                'roki_connect', notification_data
            )
        except ValidationError:  # Acknowledge the notification to avoid getting spammed.
            _logger.exception("Unable to match the notification data with a transaction.")
            return request.make_json_response('')

        # The notification must be signed with the secret of the provider that owns the
        # transaction, not with the secret of another company's provider.
        if tx_sudo.provider_id not in providers_sudo:
            _logger.warning(
                "Received a notification signed for another provider (transaction %s).",
                tx_sudo.reference
            )
            raise Forbidden()

        try:
            tx_sudo._handle_notification_data('roki_connect', notification_data)
        except ValidationError:  # Acknowledge the notification to avoid getting spammed.
            _logger.exception("Unable to handle the notification data; skipping to acknowledge.")

        return request.make_json_response('')

    @staticmethod
    def _normalize_notification_data(data, event):
        """ Flatten the webhook payload into the payment data, and keep track of the event.

        ROKI Connect nests the payment resource either directly at the root of the payload or under
        a `data` (or `payment`) key. Both shapes are supported.

        :param dict data: The raw notification payload.
        :param str event: The type of the event that triggered the notification.
        :return: The normalized notification data.
        :rtype: dict
        """
        payment_data = data.get('data') or data.get('payment') or data
        if isinstance(payment_data, dict) and isinstance(payment_data.get('payment'), dict):
            payment_data = payment_data['payment']
        notification_data = dict(payment_data if isinstance(payment_data, dict) else {})
        notification_data['event'] = event
        return notification_data

    @staticmethod
    def _verify_notification_signature(raw_body):
        """ Check the received signature against the webhook secrets of the ROKI Connect providers.

        The `ROKI-Signature` header is formatted as `t=<unix timestamp>,v1=<hmac sha256 hex>`, where
        the HMAC is computed over `<timestamp>.<raw body>` keyed with the signing secret shown in
        the ROKI portal (Webhooks).

        :param bytes raw_body: The raw, unparsed body of the notification.
        :return: The providers whose webhook secret produced the received signature.
        :rtype: recordset of `payment.provider`
        :raise Forbidden: If the timestamp is too old or if no secret matches the signature.
        """
        providers_sudo = request.env['payment.provider'].sudo().search([
            ('code', '=', 'roki_connect'), ('roki_connect_webhook_secret', '!=', False),
        ])
        if not providers_sudo:
            _logger.error(
                "Rejected a ROKI Connect notification: no ROKI Connect provider has a webhook "
                "secret. Copy the signing secret from the ROKI portal (Webhooks) into the provider."
            )
            raise Forbidden()

        signature_header = request.httprequest.headers.get(const.SIGNATURE_HEADER)
        if not signature_header:
            _logger.warning("Received notification with missing signature header.")
            raise Forbidden()

        signature_data = {}
        for entry in signature_header.split(','):
            key, _separator, value = entry.strip().partition('=')
            signature_data[key] = value

        # Check that the timestamp is present and recent enough to rule out a replay attack.
        try:
            event_timestamp = int(signature_data.get('t') or 0)
        except ValueError:
            event_timestamp = 0
        if not event_timestamp:
            _logger.warning("Received notification with missing timestamp.")
            raise Forbidden()
        # time.time(), no datetime.utcnow().timestamp(): este ultimo interpreta la hora UTC como
        # hora local y, en un servidor fuera de UTC, rechaza todos los webhooks.
        if abs(time.time() - event_timestamp) > const.WEBHOOK_SIGNATURE_TOLERANCE:
            _logger.warning("Received notification with outdated timestamp: %s", event_timestamp)
            raise Forbidden()

        received_signature = signature_data.get('v1')
        if not received_signature:
            _logger.warning("Received notification with missing signature.")
            raise Forbidden()

        # Compare the received signature with the expected signature computed from the raw body.
        signed_payload = signature_data['t'].encode('utf-8') + b'.' + raw_body
        matching = providers_sudo.filtered(lambda p: hmac.compare_digest(
            received_signature,
            hmac.new(
                p.roki_connect_webhook_secret.encode('utf-8'), signed_payload, hashlib.sha256
            ).hexdigest(),
        ))
        if not matching:
            _logger.warning("Received notification with invalid signature.")
            raise Forbidden()
        return matching

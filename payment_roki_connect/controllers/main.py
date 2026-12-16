# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

import json
import logging
import pprint

from werkzeug.exceptions import Forbidden

from odoo import http
from odoo.exceptions import ValidationError
from odoo.http import request

from odoo.addons.payment.controllers.post_processing import PaymentPostProcessing
from odoo.addons.payment_roki_connect import const


_logger = logging.getLogger(__name__)


class RokiConnectController(http.Controller):
    _return_url = '/payment/roki_connect/return'
    _webhook_url = const.WEBHOOK_ROUTE

    @http.route(
        _return_url, type='http', auth='public', methods=['GET', 'POST'], csrf=False,
        save_session=False,
    )
    def roki_connect_return_from_checkout(self, **data):
        """ Process the customer coming back from the ROKI Connect hosted checkout.

        The route accepts both GET and POST because the hosted checkout may redirect either way,
        and it is flagged with `save_session=False` so that a POST redirection coming from another
        domain does not overwrite the session of the customer (the session cookie is created
        without a `SameSite` attribute, and some browsers drop it on cross-site POST redirections).

        Nothing is trusted from the query string: the transaction is taken from the session and its
        status is fetched from the API. The webhook remains the authoritative source; this only
        avoids showing a stale status on the payment status page.

        :param dict data: The query string sent back by ROKI Connect, if any.
        :return: The redirection to the payment status page.
        """
        _logger.info(
            "Handling redirection from ROKI Connect with data:\n%s", pprint.pformat(data)
        )

        tx_sudo = request.env['payment.transaction'].sudo().browse(
            PaymentPostProcessing.get_monitored_transaction_id()
        ).exists()
        if tx_sudo and tx_sudo.provider_code == 'roki_connect':
            tx_sudo._roki_connect_sync_status()

        return request.redirect('/payment/status')

    @http.route(_webhook_url, type='http', auth='public', methods=['POST'], csrf=False)
    def roki_webhook(self):
        """ Process the notification sent by ROKI Connect to the webhook.

        The raw body is required to verify the `ROKI-Signature` header, so the payload is read from
        the request instead of being taken from the route parameters.

        :return: An empty string to acknowledge the notification.
        :rtype: str
        """
        raw_body = request.httprequest.get_data()
        signature_header = request.httprequest.headers.get(const.SIGNATURE_HEADER)

        # La firma se verifica antes de parsear y antes de buscar la transaccion, contra el secreto
        # de cada proveedor ROKI que tenga uno. Antes se buscaba la transaccion primero, y un
        # proveedor sin secreto aceptaba cualquier notificacion sin firma.
        signing_providers = self._verify_notification_signature(signature_header, raw_body)

        event_id = request.httprequest.headers.get(const.EVENT_ID_HEADER)
        header_event = request.httprequest.headers.get('ROKI-Webhook-Event-Type')
        try:
            payload = json.loads(raw_body.decode())
            if not isinstance(payload, dict):
                raise ValueError("not a JSON object")
        except (ValueError, UnicodeDecodeError):
            _logger.warning("Received a signed webhook notification with a non-JSON body.")
            return request.make_json_response('', status=400)

        _logger.info(
            "Notification received from ROKI Connect with data:\n%s", pprint.pformat(payload)
        )

        notification_data = self._roki_connect_normalize_notification_data(payload, event_id)
        # The body names the event in `type`; `event` is accepted as an alias and the header as a
        # fallback. Reading only `event` made this filter dead code: it never matched, so every
        # event went through.
        event = payload.get('type') or payload.get('event') or header_event
        if event and event not in const.WEBHOOK_EVENTS:
            _logger.info("Ignoring unsupported ROKI Connect event: %s.", event)
            return ''

        try:
            tx_sudo = request.env['payment.transaction'].sudo()._get_tx_from_notification_data(
                'roki_connect', notification_data
            )
            # The notification must be signed with the secret of the provider that owns the
            # transaction, not with the secret of another company's provider.
            if tx_sudo.provider_id not in signing_providers:
                _logger.warning(
                    "Received a notification signed for another provider (transaction %s).",
                    tx_sudo.reference
                )
                raise Forbidden()
            # Handle the notification data.
            tx_sudo._handle_notification_data('roki_connect', notification_data)
        except ValidationError:  # Acknowledge the notification to avoid getting spammed.
            _logger.warning(
                "Unable to handle the notification data; skipping to acknowledge.", exc_info=True
            )
        return ''  # Acknowledge the notification.

    @staticmethod
    def _verify_notification_signature(signature_header, raw_body):
        """ Return the ROKI Connect providers whose webhook secret produced the signature.

        :param str signature_header: The content of the `ROKI-Signature` header.
        :param bytes raw_body: The raw, unparsed body of the notification.
        :return: The providers that signed the notification.
        :rtype: recordset of `payment.provider`
        :raise Forbidden: If no provider has a webhook secret or none matches the signature.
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
        signing_providers = providers_sudo.filtered(
            lambda p: p._roki_connect_verify_webhook_signature(signature_header, raw_body)
        )
        if not signing_providers:
            raise Forbidden()
        return signing_providers

    @staticmethod
    def _roki_connect_normalize_notification_data(payload, event_id=None):
        """ Return the notification data in the flat format expected by the transaction methods.

        ROKI Connect may deliver the payment resource at the root of the body or nested under a
        `data` or `payment` key, so all three shapes are accepted. Only the payment id and the
        external reference are read; the payment status is always fetched from the API afterwards.

        :param dict payload: The parsed body of the notification.
        :param str event_id: The content of the `ROKI-Webhook-Event-Id` header.
        :return: The normalized notification data.
        :rtype: dict
        """
        payment_data = payload
        for key in ('data', 'payment'):
            nested = payload.get(key)
            if isinstance(nested, dict):
                payment_data = nested
                break
        return {
            'id': payment_data.get('id') or payment_data.get('payment_id'),
            'external_reference': payment_data.get('external_reference'),
            'event_id': event_id,
        }

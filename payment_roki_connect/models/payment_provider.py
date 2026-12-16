# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

import hashlib
import hmac
import logging
import pprint
import time

import requests
from werkzeug import urls

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

from odoo.addons.payment_roki_connect import const


_logger = logging.getLogger(__name__)


class PaymentProvider(models.Model):
    _inherit = 'payment.provider'

    code = fields.Selection(
        selection_add=[('roki_connect', "ROKI Connect")],
        ondelete={'roki_connect': 'set default'},
    )
    roki_connect_secret_key = fields.Char(
        string="ROKI Connect Secret Key",
        help="The API key issued by ROKI Connect. Keys starting with 'sk_test_' target the test"
             " environment; keys starting with 'sk_live_' target the production environment.",
        required_if_provider='roki_connect',
        groups='base.group_system',
    )
    roki_connect_webhook_secret = fields.Char(
        string="ROKI Connect Webhook Secret",
        help="The signing secret shown in the ROKI portal, under Webhooks, after registering the "
             "Webhook URL. ROKI Connect signs every notification with it; notifications are "
             "rejected while this is empty.",
        groups='base.group_system',
    )
    roki_connect_webhook_url = fields.Char(
        string="Webhook URL",
        help="Register this URL in the ROKI portal, under Webhooks, for the same environment as "
             "the secret key, then copy the signing secret it shows into Webhook Secret.",
        compute='_compute_roki_connect_webhook_url',
    )

    # === COMPUTE METHODS === #

    def _compute_roki_connect_webhook_url(self):
        """ Show the URL to register in the ROKI portal, ready to be copied. """
        for provider in self:
            provider.roki_connect_webhook_url = urls.url_join(
                provider.get_base_url(), const.WEBHOOK_ROUTE
            )

    @api.depends('code')
    def _compute_feature_support_fields(self):
        """ Override of `payment` to enable additional features. """
        super()._compute_feature_support_fields()
        self.filtered(lambda p: p.code == 'roki_connect').update({
            'support_refund': 'partial',
        })

    # === CONSTRAINT METHODS === #

    @api.constrains('state', 'roki_connect_secret_key')
    def _check_roki_connect_key_matches_state(self):
        """ Prevent using a test key in production, and a live key in test mode.

        :return: None
        :raise ValidationError: If the prefix of the secret key does not match the provider state.
        """
        for provider in self.filtered(lambda p: p.code == 'roki_connect'):
            secret_key = provider.sudo().roki_connect_secret_key
            if not secret_key or provider.state == 'disabled':
                continue  # Nothing to check yet.
            if provider.state == 'enabled' and not secret_key.startswith(const.LIVE_KEY_PREFIX):
                raise ValidationError(_(
                    "ROKI Connect: an enabled provider requires a production key starting with"
                    " '%s'. Switch the provider to Test Mode to use a test key.",
                    const.LIVE_KEY_PREFIX,
                ))
            if provider.state == 'test' and not secret_key.startswith(const.TEST_KEY_PREFIX):
                raise ValidationError(_(
                    "ROKI Connect: a provider in Test Mode requires a test key starting with"
                    " '%s'. Enable the provider to use a production key.",
                    const.TEST_KEY_PREFIX,
                ))

    # === BUSINESS METHODS === #

    def _get_supported_currencies(self):
        """ Override of `payment` to return the supported currencies. """
        supported_currencies = super()._get_supported_currencies()
        if self.code == 'roki_connect':
            supported_currencies = supported_currencies.filtered(
                lambda c: c.name in const.SUPPORTED_CURRENCIES
            )
        return supported_currencies

    def _get_default_payment_method_codes(self):
        """ Override of `payment` to return the default payment method codes. """
        default_codes = super()._get_default_payment_method_codes()
        if self.code != 'roki_connect':
            return default_codes
        return const.DEFAULT_PAYMENT_METHODS_CODES

    def _roki_connect_make_request(self, endpoint, payload=None, method='POST'):
        """ Make a request to the ROKI Connect API at the specified endpoint.

        Note: `self.ensure_one()`

        :param str endpoint: The endpoint to be reached by the request, without leading slash.
        :param dict payload: The payload of the request.
        :param str method: The HTTP method of the request.
        :return: The JSON-formatted content of the response.
        :rtype: dict
        :raise ValidationError: If an HTTP error occurs.
        """
        self.ensure_one()

        endpoint = endpoint.strip('/')
        url = f'{const.API_BASE_URL}/{endpoint}'
        headers = {
            'Authorization': f'Bearer {self.sudo().roki_connect_secret_key}',
            'Accept': 'application/json',
            'User-Agent': 'Odoo/17.0 (payment_roki_connect)',
        }
        try:
            if method == 'GET':
                response = requests.get(
                    url, params=payload, headers=headers, timeout=const.API_TIMEOUT
                )
            else:
                response = requests.post(
                    url, json=payload, headers=headers, timeout=const.API_TIMEOUT
                )
            try:
                response.raise_for_status()
            except requests.exceptions.HTTPError:
                _logger.exception(
                    "Invalid API request at %s with data:\n%s", url, pprint.pformat(payload)
                )
                raise ValidationError("ROKI Connect: " + _(
                    "The communication with the API failed. ROKI Connect gave us the following"
                    " information: %s", self._roki_connect_extract_error_message(response)
                ))
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            _logger.exception("Unable to reach endpoint at %s", url)
            raise ValidationError(
                "ROKI Connect: " + _("Could not establish the connection to the API.")
            )
        try:
            return response.json()
        except ValueError:  # Some endpoints (void, refund) may acknowledge with an empty body.
            return {}

    @api.model
    def _roki_connect_extract_error_message(self, response):
        """ Return a human-readable error message out of an unsuccessful API response.

        :param response: The `requests` response whose error message to extract.
        :return: The error message.
        :rtype: str
        """
        try:
            content = response.json()
        except ValueError:
            return f"HTTP {response.status_code}"
        if isinstance(content, dict):
            message = content.get('message') or content.get('error') or content.get('detail')
            if message:
                return f"{message} (HTTP {response.status_code})"
        return f"HTTP {response.status_code}: {response.text[:200]}"

    def _roki_connect_verify_webhook_signature(self, signature_header, raw_body):
        """ Check that the webhook notification was signed by ROKI Connect.

        The `ROKI-Signature` header is formatted as `t=<unix timestamp>,v1=<hmac sha256 hex>`, where
        the HMAC is computed over `<timestamp>.<raw body>` with the webhook secret as the key.

        Note: `self.ensure_one()`

        :param str signature_header: The content of the `ROKI-Signature` header.
        :param bytes raw_body: The raw, unparsed body of the notification.
        :return: Whether the signature is valid.
        :rtype: bool
        """
        self.ensure_one()

        webhook_secret = self.sudo().roki_connect_webhook_secret
        if not webhook_secret:
            # Sin secreto no hay verificacion posible: se rechaza. Aceptar sin firma dejaba que
            # cualquiera disparara el procesamiento y marcara eventos como ya vistos.
            _logger.warning("No webhook secret set on provider with id %s.", self.id)
            return False
        if not signature_header:
            _logger.warning("Received a webhook notification without signature header.")
            return False

        # Parse the `t=...,v1=...` header.
        signature_items = {}
        for item in signature_header.split(','):
            key, _sep, value = item.strip().partition('=')
            if key:
                signature_items[key] = value
        timestamp = signature_items.get('t')
        received_signature = signature_items.get('v1')
        if not timestamp or not received_signature:
            _logger.warning("Received a webhook notification with a malformed signature header.")
            return False

        # Reject replayed notifications.
        try:
            signature_age = abs(time.time() - int(timestamp))
        except ValueError:
            _logger.warning("Received a webhook notification with a non-numeric timestamp.")
            return False
        if signature_age > const.WEBHOOK_SIGNATURE_TOLERANCE:
            _logger.warning(
                "Received a webhook notification whose signature is %s seconds old.", signature_age
            )
            return False

        # Compare the signatures in constant time.
        signed_payload = timestamp.encode() + b'.' + raw_body
        expected_signature = hmac.new(
            webhook_secret.encode(), signed_payload, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected_signature, received_signature):
            _logger.warning("Received a webhook notification with an invalid signature.")
            return False
        return True

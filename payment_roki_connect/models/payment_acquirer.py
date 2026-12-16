# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

import logging
import pprint

import requests
from werkzeug import urls

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

from odoo.addons.payment_roki_connect.const import (
    DEFAULT_API_BASE_URL,
    LIVE_KEY_PREFIX,
    SUPPORTED_CURRENCIES,
    TEST_KEY_PREFIX,
)
from odoo.addons.payment_roki_connect.controllers.main import RokiController

_logger = logging.getLogger(__name__)


class PaymentAcquirer(models.Model):
    _inherit = 'payment.acquirer'

    provider = fields.Selection(
        selection_add=[('roki', "ROKI Connect")], ondelete={'roki': 'set default'})
    roki_secret_key = fields.Char(
        string="ROKI Secret Key",
        help="The secret API key of the ROKI Connect account. Keys prefixed with sk_test_ reach "
             "the sandbox, keys prefixed with sk_live_ reach production.",
        required_if_provider='roki', groups='base.group_system')
    roki_webhook_secret = fields.Char(
        string="ROKI Webhook Secret",
        help="The signing secret shown in the ROKI portal, under Webhooks, after registering the "
             "Webhook URL. ROKI Connect signs every notification with it; notifications are "
             "rejected while this is empty.",
        groups='base.group_system')
    roki_api_base_url = fields.Char(
        string="ROKI API URL",
        help="The root of the ROKI Connect API. Only change this to reach a staging gateway.",
        default=DEFAULT_API_BASE_URL, groups='base.group_system')
    roki_environment = fields.Selection(
        string="ROKI Environment",
        selection=[('test', "Sandbox (sk_test_)"), ('live', "Production (sk_live_)")],
        compute='_compute_roki_environment',
        help="Derived from the prefix of the secret key.")
    roki_return_url = fields.Char(
        string="Return URL", compute='_compute_roki_urls',
        help="Copy this into the 'return URL' setting of the ROKI Connect dashboard. It is where "
             "the customer lands after paying.")
    roki_webhook_url = fields.Char(
        string="Webhook URL", compute='_compute_roki_urls',
        help="Register this URL in the ROKI portal, under Webhooks, for the same environment as "
             "the secret key, then copy the signing secret it shows into ROKI Webhook Secret.")

    #=== COMPUTE METHODS ===#

    def _compute_roki_urls(self):
        """ Build the two URLs that have to be registered in the ROKI Connect dashboard.

        ROKI Connect holds a single return URL and a single webhook URL per account rather than
        per payment, so they are shown here ready to be copied instead of being sent along with
        every payment.
        """
        for acquirer in self:
            base_url = acquirer.get_base_url()
            acquirer.roki_return_url = urls.url_join(base_url, RokiController._return_url)
            acquirer.roki_webhook_url = urls.url_join(base_url, RokiController._webhook_url)

    @api.depends('roki_secret_key')
    def _compute_roki_environment(self):
        for acquirer in self:
            # Read through sudo: `roki_secret_key` is restricted to system users, and this compute
            # must not raise for anybody who happens to read the acquirer.
            secret_key = acquirer.sudo().roki_secret_key or ''
            if secret_key.startswith(LIVE_KEY_PREFIX):
                acquirer.roki_environment = 'live'
            elif secret_key.startswith(TEST_KEY_PREFIX):
                acquirer.roki_environment = 'test'
            else:
                acquirer.roki_environment = False

    def _compute_view_configuration_fields(self):
        """ Override of payment to hide the settings that ROKI Connect does not support. """
        super()._compute_view_configuration_fields()
        self.filtered(lambda acq: acq.provider == 'roki').update({
            'show_allow_tokenization': False,
            'show_payment_icon_ids': False,
            'show_auth_msg': False,
        })

    #=== CONSTRAINT METHODS ===#

    @api.constrains('roki_secret_key', 'state')
    def _check_roki_key_matches_state(self):
        """ Refuse a key whose environment contradicts the state of the acquirer.

        A sk_test_ key on an enabled acquirer silently sends every real customer to the sandbox,
        and a sk_live_ key on a test acquirer charges real cards from a staging database. Both are
        caught here rather than in production.
        """
        for acquirer in self:
            if acquirer.provider != 'roki':
                continue
            secret_key = acquirer.sudo().roki_secret_key or ''
            if not secret_key:
                continue
            if acquirer.state == 'enabled' and not secret_key.startswith(LIVE_KEY_PREFIX):
                raise ValidationError(_(
                    "ROKI Connect: an enabled acquirer requires a production secret key prefixed "
                    "with %s.", LIVE_KEY_PREFIX
                ))
            if acquirer.state == 'test' and not secret_key.startswith(TEST_KEY_PREFIX):
                raise ValidationError(_(
                    "ROKI Connect: an acquirer in test mode requires a sandbox secret key "
                    "prefixed with %s.", TEST_KEY_PREFIX
                ))

    #=== BUSINESS METHODS ===#

    @api.model
    def _get_compatible_acquirers(self, *args, currency_id=None, **kwargs):
        """ Override of payment to unlist ROKI Connect acquirers for unsupported currencies. """
        acquirers = super()._get_compatible_acquirers(*args, currency_id=currency_id, **kwargs)

        currency = self.env['res.currency'].browse(currency_id).exists()
        if currency and currency.name not in SUPPORTED_CURRENCIES:
            acquirers = acquirers.filtered(lambda a: a.provider != 'roki')

        return acquirers

    def _roki_get_api_url(self):
        """ Return the root of the ROKI Connect API, guaranteed to end with a slash.

        `urls.url_join` drops the last path segment of a base that does not end with a slash, which
        would turn `.../connect/v1` + `payments` into `.../connect/payments`.

        Note: self.ensure_one()

        :return: The API root URL
        :rtype: str
        """
        self.ensure_one()

        base_url = (self.sudo().roki_api_base_url or DEFAULT_API_BASE_URL).strip()
        return base_url if base_url.endswith('/') else f'{base_url}/'

    def _roki_make_request(self, endpoint, payload=None, method='POST'):
        """ Make a request to the ROKI Connect API and return the JSON-formatted content.

        Note: self.ensure_one()

        :param str endpoint: The endpoint to reach, relative to the API root and without a leading
                             slash, e.g. 'payments' or 'payments/42/refund'
        :param dict payload: The body to send with the request
        :param str method: The HTTP method of the request
        :return: The JSON-formatted content of the response
        :rtype: dict
        :raise ValidationError: If the request or the response is invalid
        """
        self.ensure_one()

        url = urls.url_join(self._roki_get_api_url(), endpoint)
        headers = {
            'Authorization': f'Bearer {self.sudo().roki_secret_key}',
            'Content-Type': 'application/json',
            'Accept': 'application/json',
        }
        try:
            response = requests.request(
                method, url, json=payload, headers=headers, timeout=60
            )
            try:
                response.raise_for_status()
            except requests.exceptions.HTTPError:
                _logger.exception(
                    "invalid API request at %s with data:\n%s", url, pprint.pformat(payload)
                )
                raise ValidationError("ROKI Connect: " + _(
                    "The communication with the API failed. ROKI Connect gave us the following "
                    "information: %s", self._roki_extract_error_message(response)
                ))
        except requests.exceptions.RequestException:
            _logger.exception("unable to reach the ROKI Connect API at %s", url)
            raise ValidationError("ROKI Connect: " + _(
                "Could not establish the connection to the API."
            ))
        try:
            return response.json()
        except ValueError:
            _logger.warning(
                "received a non-JSON response from %s: %s", url, response.text[:500]
            )
            raise ValidationError("ROKI Connect: " + _(
                "The API returned a response that could not be read."
            ))

    @staticmethod
    def _roki_extract_error_message(response):
        """ Return the most descriptive error message carried by an error response.

        :param response: The `requests` response of the failed request
        :return: The error message
        :rtype: str
        """
        try:
            error_data = response.json()
        except ValueError:
            return response.text[:500] or str(response.status_code)

        if not isinstance(error_data, dict):
            return pprint.pformat(error_data)[:500]

        message = (
            error_data.get('message')
            or error_data.get('error')
            or error_data.get('detail')
            or error_data.get('errors')
        )
        if message is None:
            return pprint.pformat(error_data)[:500]
        if isinstance(message, str):
            return message
        return pprint.pformat(message)[:500]

    def _get_default_payment_method_id(self):
        """ Override of payment to return the ROKI Connect payment method.

        In 15.0 this points at an `account.payment.method` record; the standalone `payment.method`
        model does not exist in this version.
        """
        self.ensure_one()
        if self.provider != 'roki':
            return super()._get_default_payment_method_id()
        return self.env.ref('payment_roki_connect.payment_method_roki').id

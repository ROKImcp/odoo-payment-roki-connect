# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

import logging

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
        help="The secret API key of your ROKI Connect account. Keys starting with 'sk_test_' "
             "reach the sandbox; keys starting with 'sk_live_' reach production.",
        required_if_provider='roki_connect',
        groups='base.group_system',
    )
    roki_connect_webhook_secret = fields.Char(
        string="ROKI Connect Webhook Secret",
        help="The signing secret shown in the ROKI portal, under Webhooks, after registering the "
             "Webhook URL. ROKI Connect signs every notification with it; notifications are "
             "rejected while this is empty.",
        required_if_provider='roki_connect',
        groups='base.group_system',
    )
    roki_connect_webhook_url = fields.Char(
        string="Webhook URL",
        help="Register this URL in the ROKI portal, under Webhooks, for the same environment as "
             "the secret key, then copy the signing secret it shows into Webhook Secret.",
        compute='_compute_roki_connect_webhook_url',
    )

    #=== COMPUTE METHODS ===#

    def _compute_roki_connect_webhook_url(self):
        """ Show the URL to register in the ROKI portal, ready to be copied. """
        for provider in self:
            provider.roki_connect_webhook_url = urls.url_join(
                provider.get_base_url(), const.WEBHOOK_ROUTE
            )

    def _compute_feature_support_fields(self):
        """ Override of `payment` to enable additional features. """
        super()._compute_feature_support_fields()
        self.filtered(lambda p: p.code == 'roki_connect').update({
            'support_refund': 'partial',
        })

    @api.depends('code')
    def _compute_view_configuration_fields(self):
        """ Override of `payment` to hide the fields of the unsupported features. """
        super()._compute_view_configuration_fields()
        self.filtered(lambda p: p.code == 'roki_connect').update({
            'show_allow_tokenization': False,
            'show_allow_express_checkout': False,
        })

    #=== CONSTRAINT METHODS ===#

    @api.constrains('roki_connect_secret_key', 'state')
    def _check_roki_connect_key_matches_state(self):
        """ Check that the secret key is well-formed and matches the state of the provider.

        :return: None
        :raise ValidationError: If the prefix of the key is unknown or contradicts the state.
        """
        for provider in self.sudo().filtered(
            lambda p: p.code == 'roki_connect' and p.roki_connect_secret_key
        ):
            key = provider.roki_connect_secret_key
            if not key.startswith((const.TEST_KEY_PREFIX, const.LIVE_KEY_PREFIX)):
                raise ValidationError("ROKI Connect: " + _(
                    "The secret key must start with 'sk_test_' or 'sk_live_'. Copy it again from "
                    "the ROKI portal."
                ))
            if provider.state == 'enabled' and key.startswith(const.TEST_KEY_PREFIX):
                raise ValidationError("ROKI Connect: " + _(
                    "A test key ('sk_test_') cannot be used with the provider Enabled. Use a "
                    "production key ('sk_live_') or set the provider to Test Mode."
                ))
            if provider.state == 'test' and key.startswith(const.LIVE_KEY_PREFIX):
                raise ValidationError("ROKI Connect: " + _(
                    "A production key ('sk_live_') cannot be used in Test Mode. Use a test key "
                    "('sk_test_') or enable the provider."
                ))

    #=== BUSINESS METHODS ===#

    @api.model
    def _get_compatible_providers(self, *args, currency_id=None, **kwargs):
        """ Override of `payment` to unlist ROKI Connect providers for unsupported currencies. """
        providers = super()._get_compatible_providers(*args, currency_id=currency_id, **kwargs)

        currency = self.env['res.currency'].browse(currency_id).exists()
        if currency and currency.name not in const.SUPPORTED_CURRENCIES:
            providers = providers.filtered(lambda p: p.code != 'roki_connect')

        return providers

    def _roki_connect_make_request(self, endpoint, payload=None, method='POST'):
        """ Make a request to the ROKI Connect API at the specified endpoint.

        Note: `self.ensure_one()`

        :param str endpoint: The endpoint to be reached by the request, without a leading slash.
        :param dict payload: The payload of the request.
        :param str method: The HTTP method of the request.
        :return: The JSON-formatted content of the response.
        :rtype: dict
        :raise ValidationError: If an HTTP error occurs.
        """
        self.ensure_one()

        url = urls.url_join(f'{const.API_BASE_URL}/', endpoint.strip('/'))
        headers = {
            # sudo: la llave es de group_system y quien dispara la peticion puede no serlo.
            'Authorization': f'Bearer {self.sudo().roki_connect_secret_key}',
            'Accept': "application/json",
            'Content-Type': "application/json",
        }
        try:
            response = requests.request(
                method, url, json=payload, headers=headers, timeout=const.API_TIMEOUT
            )
            try:
                response.raise_for_status()
            except requests.exceptions.HTTPError:
                _logger.exception(
                    "Invalid API request at %s with data:\n%s\nResponse:\n%s",
                    url, payload, response.text
                )
                raise ValidationError("ROKI Connect: " + _(
                    "The API rejected the request with code %(code)s. Details: %(detail)s",
                    code=response.status_code, detail=response.text[:500],
                ))
        except requests.exceptions.RequestException:
            _logger.exception("Unable to reach endpoint at %s", url)
            raise ValidationError("ROKI Connect: " + _(
                "Could not connect to the ROKI Connect API. Please try again in a few minutes."
            ))

        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            _logger.warning("Received a non-JSON response from %s:\n%s", url, response.text)
            return {}

    def _get_removal_values(self):
        """ Override of `payment` to erase the credentials when the module is uninstalled. """
        res = super()._get_removal_values()
        res.update({
            'roki_connect_secret_key': None,
            'roki_connect_webhook_secret': None,
        })
        return res

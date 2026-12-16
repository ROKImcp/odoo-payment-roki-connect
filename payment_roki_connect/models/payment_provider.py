# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

import logging
import pprint

import requests
from werkzeug import urls

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

from odoo.addons.payment_roki_connect import const
from odoo.addons.payment_roki_connect.controllers.main import RokiController


_logger = logging.getLogger(__name__)


class PaymentProvider(models.Model):
    _inherit = 'payment.provider'

    code = fields.Selection(
        selection_add=[('roki', "ROKI Connect")], ondelete={'roki': 'set default'}
    )
    roki_secret_key = fields.Char(
        string="ROKI Secret Key",
        help="The secret API key of your ROKI Connect account, from the merchant portal. Its prefix "
             "sets the environment: sk_test_ for the sandbox (Test mode) and sk_live_ for "
             "production (Enabled).",
        required_if_provider='roki',
        groups='base.group_system',
    )
    # El secreto de firma es un valor aparte (whsec_) que muestra el portal al registrar el
    # endpoint. Antes, si quedaba vacio, se firmaba con la llave secreta de la API: ROKI nunca firma
    # con ella, asi que ese respaldo solo hacia que cada webhook se rechazara sin explicacion.
    roki_webhook_secret = fields.Char(
        string="ROKI Webhook Secret",
        help="The signing secret that the ROKI Connect merchant portal shows when you register the "
             "Webhook URL (Webhooks section). It verifies the ROKI-Signature header of every "
             "notification. While it is empty, notifications are rejected and payments are only "
             "confirmed by the periodic check.",
        groups='base.group_system',
    )
    roki_webhook_url = fields.Char(
        string="Webhook URL",
        compute='_compute_roki_webhook_url',
        help="Register this URL in the ROKI Connect merchant portal, under Webhooks, in the same "
             "environment as your secret key (sandbox or live). Then copy the signing secret that "
             "the portal shows into the Webhook Secret field.",
    )

    # === CONSTRAINT METHODS === #

    @api.constrains('state', 'roki_secret_key')
    def _check_roki_key_matches_state(self):
        """ Impedir usar credenciales de prueba en produccion y viceversa.

        :return: None
        :raise ValidationError: Si el prefijo de la llave no concuerda con el estado del proveedor.
        """
        for provider in self.filtered(lambda p: p.code == 'roki'):
            secret_key = provider.sudo().roki_secret_key
            if not secret_key or provider.state == 'disabled':
                continue
            if provider.state == 'enabled' and not secret_key.startswith(const.LIVE_KEY_PREFIX):
                raise ValidationError("ROKI Connect: " + _(
                    "An Enabled provider needs a live secret key (starting with %s). Enter your "
                    "live key, or set the provider to Test mode.",
                    const.LIVE_KEY_PREFIX,
                ))
            if provider.state == 'test' and not secret_key.startswith(const.TEST_KEY_PREFIX):
                raise ValidationError("ROKI Connect: " + _(
                    "A provider in Test mode needs a sandbox secret key (starting with %s). Enter "
                    "your sandbox key, or enable the provider.",
                    const.TEST_KEY_PREFIX,
                ))

    # === COMPUTE METHODS === #

    def _compute_roki_webhook_url(self):
        """ La URL que el comercio registra en el portal de ROKI: es la de este Odoo. """
        for provider in self:
            provider.roki_webhook_url = urls.url_join(
                provider.get_base_url(), RokiController._webhook_url
            )

    def _compute_feature_support_fields(self):
        """ Override of `payment` to enable additional features. """
        super()._compute_feature_support_fields()
        self.filtered(lambda p: p.code == 'roki').update({
            'support_refund': 'partial',
        })

    # === BUSINESS METHODS === #

    def _get_supported_currencies(self):
        """ Override of `payment` to return the supported currencies. """
        supported_currencies = super()._get_supported_currencies()
        if self.code == 'roki':
            supported_currencies = supported_currencies.filtered(
                lambda c: c.name in const.SUPPORTED_CURRENCIES
            )
        return supported_currencies

    def _get_default_payment_method_codes(self):
        """ Override of `payment` to return the default payment method codes. """
        default_codes = super()._get_default_payment_method_codes()
        if self.code != 'roki':
            return default_codes
        return const.DEFAULT_PAYMENT_METHOD_CODES

    def _roki_get_environment(self):
        """ Devolver el entorno al que pertenecen las credenciales, segun el prefijo de la llave.

        Note: self.ensure_one()

        :return: 'live' o 'test'.
        :rtype: str
        """
        self.ensure_one()
        secret_key = self.sudo().roki_secret_key or ''
        return 'live' if secret_key.startswith(const.LIVE_KEY_PREFIX) else 'test'

    def _roki_make_request(self, endpoint, payload=None, method='POST'):
        """ Hacer una peticion a la API de ROKI Connect en el endpoint indicado.

        Note: self.ensure_one()

        :param str endpoint: El endpoint a alcanzar, relativo a `const.API_URL`.
        :param dict payload: El cuerpo (POST) o los parametros de consulta (GET) de la peticion.
        :param str method: El metodo HTTP de la peticion.
        :return: El contenido JSON de la respuesta.
        :rtype: dict
        :raise ValidationError: Si ocurre un error HTTP o de conexion.
        """
        self.ensure_one()

        url = urls.url_join(f'{const.API_URL}/', endpoint.lstrip('/'))
        headers = {
            'Authorization': f'Bearer {self.sudo().roki_secret_key}',
            'Accept': 'application/json',
            'Content-Type': 'application/json',
        }
        try:
            if method == 'GET':
                response = requests.get(url, params=payload, headers=headers, timeout=20)
            else:
                response = requests.post(url, json=payload, headers=headers, timeout=20)
            try:
                response.raise_for_status()
            except requests.exceptions.HTTPError:
                _logger.exception(
                    "Invalid API request at %s with data:\n%s", url, pprint.pformat(payload)
                )
                try:
                    response_content = response.json()
                    error_message = (
                        response_content.get('message')
                        or response_content.get('error')
                        or response.text
                    )
                except ValueError:  # La respuesta puede venir vacia si la llave es invalida.
                    error_message = response.text
                raise ValidationError("ROKI Connect: " + _(
                    "The ROKI Connect API rejected the request (HTTP %(status)s): %(error)s. "
                    "Check the secret key in the provider settings.",
                    # Recortado: un 502 de un proxy devuelve una pagina HTML entera.
                    error=str(error_message)[:300], status=response.status_code,
                ))
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            _logger.exception("Unable to reach endpoint at %s", url)
            raise ValidationError("ROKI Connect: " + _(
                "Could not connect to the ROKI Connect API. Please try again in a few minutes."
            ))
        try:
            return response.json()
        except ValueError:  # Algunos endpoints (void) pueden responder 204 sin cuerpo.
            return {}

# Copyright 2026 ROKI Technologies S.A. de C.V.
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).

import logging
import pprint

import requests

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError
# Werkzeug 3 saco url_join, url_parse y url_decode, y la imagen de Odoo 20 lo trae. El reemplazo
# es el urljoin del propio Odoo, que ademas rechaza que el endpoint cambie de host.
from odoo.tools.urls import urljoin

from odoo.addons.payment_roki_connect import const


_logger = logging.getLogger(__name__)


class PaymentProvider(models.Model):
    _inherit = 'payment.provider'

    code = fields.Selection(
        selection_add=[('roki', "ROKI Connect")], ondelete={'roki': 'set default'}
    )
    roki_secret_key = fields.Char(
        string="Secret Key",
        help="The API secret key of your ROKI Connect account. Its prefix sets the environment: "
             "'sk_test_' for the sandbox and 'sk_live_' for production.",
        required_if_provider='roki',
        groups='base.group_system',
    )
    roki_webhook_secret = fields.Char(
        string="Webhook Signing Secret",
        help="The signing secret the ROKI portal shows when you register the Webhook URL. "
             "It is not the API key. Without it every ROKI notification is rejected and payments "
             "are only confirmed by the 15-minute reconciliation.",
        groups='base.group_system',
    )
    roki_webhook_url = fields.Char(
        string="Webhook URL",
        help="Register this URL in the ROKI portal (Webhooks), in the same environment as the "
             "secret key, then copy the signing secret it shows into Webhook Signing Secret.",
        compute='_compute_roki_webhook_url',
    )

    @api.depends('code')
    def _compute_roki_webhook_url(self):
        for provider in self:
            provider.roki_webhook_url = (
                urljoin(provider.get_base_url(), '/payment/roki/webhook')
                if provider.code == 'roki' else False
            )

    # === CONSTRAINT METHODS === #

    # Odoo 20 quito el campo `state` (disabled / enabled / test) del proveedor: ahora son dos
    # booleanos, `is_live` para produccion o prueba y `active` para archivado. Una restriccion sobre
    # 'state' en 20 ni siquiera carga: el campo no existe.
    @api.constrains('is_live', 'active', 'roki_secret_key')
    def _check_roki_key_matches_mode(self):
        """ Impedir usar credenciales de prueba en produccion y viceversa.

        :return: None
        :raise ValidationError: Si el prefijo de la llave no concuerda con el modo del proveedor.
        """
        for provider in self.filtered(lambda p: p.code == 'roki'):
            secret_key = provider.sudo().roki_secret_key
            if not secret_key or not provider.active:
                continue
            if provider.is_live and not secret_key.startswith(const.LIVE_KEY_PREFIX):
                raise ValidationError("ROKI Connect: " + _(
                    "The provider is in live mode, so it needs a production key starting with "
                    "'%s'. Paste the live key from the ROKI portal, or switch the provider to "
                    "test mode.", const.LIVE_KEY_PREFIX,
                ))
            if not provider.is_live and not secret_key.startswith(const.TEST_KEY_PREFIX):
                raise ValidationError("ROKI Connect: " + _(
                    "The provider is in test mode, so it needs a sandbox key starting with '%s'. "
                    "Paste the sandbox key from the ROKI portal, or switch the provider to live "
                    "mode.", const.TEST_KEY_PREFIX,
                ))

    # === COMPUTE METHODS === #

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

        url = urljoin(f'{const.API_URL}/', endpoint.lstrip('/'))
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
                if response.status_code == 401:
                    raise ValidationError("ROKI Connect: " + _(
                        "The secret key was rejected (HTTP 401). Check that it was copied whole "
                        "from the ROKI portal and that it belongs to the right environment."
                    ))
                raise ValidationError("ROKI Connect: " + _(
                    "The API refused the request: '%(error)s' (HTTP %(status)s).",
                    # Un 502 trae una pagina HTML entera: al comercio le basta el comienzo.
                    error=str(error_message)[:300], status=response.status_code,
                ))
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            _logger.exception("Unable to reach endpoint at %s", url)
            raise ValidationError(
                "ROKI Connect: " + _("Could not reach the ROKI Connect API. Try again in a moment.")
            )
        try:
            return response.json()
        except ValueError:  # Algunos endpoints (void) pueden responder 204 sin cuerpo.
            return {}

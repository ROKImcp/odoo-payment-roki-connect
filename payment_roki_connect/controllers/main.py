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

# Odoo 20 renombro el controlador: post_processing.PaymentPostProcessing paso a ser
# payment_status.PaymentStatus. Con el import viejo el modulo no carga.
from odoo.addons.payment.controllers.payment_status import PaymentStatus
from odoo.addons.payment_roki_connect import const


_logger = logging.getLogger(__name__)


class RokiController(http.Controller):
    _return_url = '/payment/roki/return'
    _webhook_url = '/payment/roki/webhook'

    @http.route(
        f'{_return_url}/<path:reference>', type='http', methods=['GET'], auth='public',
        website=True, sitemap=False,
    )
    def roki_return_from_checkout(self, reference=None, **data):
        """ Procesar el regreso del cliente desde el checkout alojado de ROKI Connect.

        :param str reference: La referencia de la transaccion embebida en la URL de retorno.
        :param dict data: Los parametros de consulta extra que ROKI pueda anexar.
        :return: Una redireccion a la pagina de estado del pago.
        """
        _logger.info(
            "Handling redirection from ROKI Connect for reference %(ref)s with data:\n%(data)s",
            {'ref': reference, 'data': pprint.pformat(data)},
        )
        tx_sudo = self._roki_get_transaction(reference)
        if tx_sudo:
            try:
                # El id se toma de la transaccion, no de la URL: los datos del navegador no son
                # confiables y de todas formas el estado se relee con GET /payments/{id}.
                # Odoo 20: se encola con `_record` y el cron de pagos procesa; la pagina de estado
                # espera la notificacion de ese cron.
                tx_sudo._record({'id': tx_sudo.provider_reference})
            except ValidationError:
                # Nunca bloquear la pagina de estado: el webhook o el cron se ponen al dia.
                _logger.exception("Unable to process the payment data on return; skipping.")
        else:
            _logger.warning(
                "No ROKI Connect transaction found on return for reference %s.", reference
            )

        # Redirigir al usuario a la pagina de estado.
        return request.redirect('/payment/status')

    @http.route(_webhook_url, type='http', methods=['POST'], auth='public', csrf=False)
    def roki_webhook(self):
        """ Procesar la notificacion que ROKI Connect manda al webhook.

        :return: Una respuesta JSON vacia para acusar recibo.
        :rtype: werkzeug.wrappers.Response
        """
        raw_body = request.httprequest.get_data()
        # La firma se verifica ANTES de leer el JSON y de buscar la transaccion. Antes se buscaba
        # primero, y un tercero sin el secreto podia distinguir "esa referencia existe" (403) de
        # "no existe" (200) mandando cuerpos inventados.
        signed_providers = self._verify_notification_signature(
            raw_body, request.httprequest.headers.get('ROKI-Signature')
        )

        try:
            data = json.loads(raw_body)
        except ValueError:
            _logger.warning("Received a signed ROKI Connect notification that is not valid JSON.")
            return request.make_json_response({'error': 'invalid_json'}, status=400)
        if not isinstance(data, dict):
            return request.make_json_response({'error': 'invalid_json'}, status=400)

        event = data.get('event') or data.get('type')
        event_id = request.httprequest.headers.get('ROKI-Webhook-Event-Id')
        _logger.info(
            "Notification received from ROKI Connect (event %(event)s, event id %(event_id)s) with "
            "data:\n%(data)s",
            {'event': event, 'event_id': event_id, 'data': pprint.pformat(data)},
        )

        if event in const.HANDLED_WEBHOOK_EVENTS:
            notification_data = self._roki_normalize_webhook_data(data, event)
            try:
                # La transaccion se busca con `_search_by_reference` y se encola con `_record`:
                # en Odoo 20 llamar a `_process` directo esquiva el bloqueo del cron. El par viejo
                # -_get_tx_from_notification_data y _handle_notification_data- ya no existe.
                tx_sudo = request.env['payment.transaction'].sudo()._search_by_reference(
                    'roki', notification_data
                )
                if not tx_sudo:
                    _logger.warning(
                        "No ROKI Connect transaction found for the received notification; "
                        "acknowledging so ROKI stops retrying."
                    )
                    return request.make_json_response('')

                # Con varias companias, cada proveedor tiene su secreto: el aviso solo vale para
                # una transaccion del proveedor cuyo secreto lo firmo.
                if tx_sudo.provider_id not in signed_providers:
                    _logger.warning(
                        "ROKI Connect notification signed for another provider than the one of "
                        "transaction %s; ignored.", tx_sudo.reference,
                    )
                    raise Forbidden()

                # Procesar los datos de la notificacion.
                tx_sudo._record(notification_data)
            except ValidationError:  # Acusar recibo para que ROKI no siga reintentando.
                _logger.exception("Unable to handle the notification data; skipping to acknowledge")
        else:
            _logger.info("Ignoring unhandled ROKI Connect event: %s", event)
        return request.make_json_response('')

    # === HELPERS === #

    @staticmethod
    def _roki_normalize_webhook_data(data, event):
        """ Aplanar el cuerpo del webhook al formato que esperan los modelos.

        ROKI Connect puede mandar el objeto del pago anidado bajo la llave `data` del sobre del
        evento, o plano en la raiz. Se soportan las dos formas.

        :param dict data: El cuerpo JSON crudo enviado por ROKI Connect.
        :param str event: El nombre del evento.
        :return: Los datos normalizados de la notificacion.
        :rtype: dict
        """
        payment_data = data.get('data') or data.get('payment') or data
        if isinstance(payment_data, dict) and isinstance(payment_data.get('payment'), dict):
            payment_data = payment_data['payment']
        if not isinstance(payment_data, dict):
            payment_data = {}
        return {
            'event': event,
            'id': payment_data.get('id') or data.get('id'),
            'external_reference': (
                payment_data.get('external_reference') or data.get('external_reference')
            ),
        }

    @staticmethod
    def _roki_get_transaction(reference):
        """ Devolver la transaccion de la referencia, o la vigilada en la sesion.

        ROKI Connect puede no devolver la referencia al regresar del checkout, asi que se usa como
        respaldo la transaccion monitoreada en la sesion del visitante.

        :param str reference: La referencia de la transaccion, si vino en la URL.
        :return: La transaccion, con sudo.
        :rtype: recordset of `payment.transaction`
        """
        PaymentTransaction = request.env['payment.transaction'].sudo()
        tx_sudo = PaymentTransaction
        if reference:
            tx_sudo = PaymentTransaction.search(
                [('reference', '=', reference), ('provider_code', '=', 'roki')], limit=1
            )
        if not tx_sudo:
            tx_sudo = PaymentTransaction.browse(
                request.session.get(PaymentStatus.MONITORED_TX_ID_KEY)
            ).exists()
        return tx_sudo.filtered(lambda t: t.provider_code == 'roki' and t.provider_reference)

    @staticmethod
    def _verify_notification_signature(raw_body, received_signature):
        """ Comprobar que la firma recibida coincide con la de algun proveedor ROKI configurado.

        ROKI Connect firma `<timestamp>.<cuerpo crudo>` con HMAC-SHA256 y manda el resultado en el
        encabezado `ROKI-Signature`, con el formato `t=<unix>,v1=<hex>`. El secreto es el "signing
        secret" que muestra el portal al registrar el webhook: un valor propio, NO la llave del API.
        Antes, si el campo quedaba vacio se probaba con la llave secreta, que nunca coincide; el
        comercio no veia ningun error y todos los avisos se rechazaban en silencio.

        :param bytes raw_body: El cuerpo crudo de la peticion, sin parsear ni reserializar.
        :param str received_signature: El contenido del encabezado `ROKI-Signature`.
        :return: Los proveedores (sudo) cuyo secreto produce esa firma.
        :rtype: recordset of `payment.provider`
        :raise :class:`werkzeug.exceptions.Forbidden`: Si ninguna firma coincide.
        """
        if not received_signature:
            _logger.warning("Received notification with missing signature.")
            raise Forbidden()

        signature_parts = {}
        for part in received_signature.split(','):
            key, _sep, value = part.strip().partition('=')
            if key:
                signature_parts[key] = value
        timestamp = signature_parts.get('t')
        signature = signature_parts.get('v1')
        if not timestamp or not signature:
            _logger.warning("Received notification with a malformed signature header.")
            raise Forbidden()

        # Rechazar notificaciones viejas para evitar ataques de repeticion.
        try:
            signature_age = abs(time.time() - int(timestamp))
        except ValueError:
            _logger.warning("Received notification with a non-numeric signature timestamp.")
            raise Forbidden()
        if signature_age > const.WEBHOOK_TIMESTAMP_TOLERANCE:
            _logger.warning("Received notification with an expired signature timestamp.")
            raise Forbidden()

        providers_sudo = request.env['payment.provider'].sudo().search([
            ('code', '=', 'roki'), ('roki_webhook_secret', '!=', False),
        ])
        if not providers_sudo:
            _logger.error(
                "ROKI Connect sent a notification but no provider has a Webhook Signing Secret. "
                "Copy it from the ROKI portal (Webhooks) into the provider form."
            )
            raise Forbidden()

        signed_payload = f'{timestamp}.'.encode() + raw_body
        # Se comparan bytes: `compare_digest` con un str no ASCII (un encabezado basura) lanza
        # TypeError y el aviso terminaba en 500 en vez de 403.
        signature_bytes = signature.encode('utf-8', 'replace')
        signed_providers = providers_sudo.filtered(lambda p: hmac.compare_digest(
            hmac.new(
                p.roki_webhook_secret.encode(), signed_payload, hashlib.sha256
            ).hexdigest().encode(),
            signature_bytes,
        ))
        if not signed_providers:
            _logger.warning("Received notification with an invalid signature.")
            raise Forbidden()
        return signed_providers

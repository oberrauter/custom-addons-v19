import logging

from odoo import http
from odoo.http import request

_logger = logging.getLogger(__name__)


class PartnerDedupCheckController(http.Controller):
    """
    Public Endpoint zur Email-Erkennung im Webshop / bei Event-Anmeldung.
    Antwortet nur mit Status (bekannt/unbekannt, mit/ohne Login) — KEINE
    Partner-Daten oder Namen, um Information-Leak zu vermeiden.
    """

    @http.route(
        '/partner_dedup/check_email',
        type='json',
        auth='public',
        website=True,
        methods=['POST'],
        csrf=False,
    )
    def check_email(self, email=None, **kwargs):
        if not email or not isinstance(email, str) or '@' not in email:
            return {'known': False}

        Partner = request.env['res.partner'].sudo()
        norm = Partner._dedup_normalize_email(email)
        if not norm:
            return {'known': False}

        candidates = Partner.search([
            ('email', '=ilike', norm),
            ('is_company', '=', False),
            ('parent_id', '=', False),
        ], limit=10)

        if not candidates:
            return {'known': False}

        # Hat einer der Kandidaten einen Login-User?
        users = request.env['res.users'].sudo().with_context(active_test=False).search([
            ('partner_id', 'in', candidates.ids),
        ], limit=1)

        if users:
            return {
                'known': True,
                'has_login': True,
                'message': (
                    "Diese E-Mail-Adresse gehört zu einem Konto bei uns."
                ),
                'login_url': '/web/login',
                'login_label': "Zum Login",
            }

        return {
            'known': True,
            'has_login': False,
            'message': (
                "Wir kennen Sie schon — Ihre Anmeldung wird mit Ihrem "
                "bestehenden Kontakt verknüpft."
            ),
        }

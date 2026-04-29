import logging
import re
import unicodedata
from difflib import SequenceMatcher

from odoo import api, models

_logger = logging.getLogger(__name__)


STRATEGY_EMAIL_ONLY = 'email_only'
STRATEGY_EMAIL_AND_NAME_STRICT = 'email_and_name_strict'
STRATEGY_EMAIL_AND_NAME_FUZZY = 'email_and_name_fuzzy'

VALID_STRATEGIES = (
    STRATEGY_EMAIL_ONLY,
    STRATEGY_EMAIL_AND_NAME_STRICT,
    STRATEGY_EMAIL_AND_NAME_FUZZY,
)


class ResPartner(models.Model):
    _inherit = 'res.partner'

    # ------------------------------------------------------------------
    # Config
    # ------------------------------------------------------------------
    def _dedup_is_enabled(self):
        ICP = self.env['ir.config_parameter'].sudo()
        return ICP.get_param('partner_dedup.enabled', 'True') == 'True'

    def _dedup_strategy(self):
        ICP = self.env['ir.config_parameter'].sudo()
        strategy = ICP.get_param('partner_dedup.match_strategy', STRATEGY_EMAIL_AND_NAME_FUZZY)
        if strategy not in VALID_STRATEGIES:
            # Backward-Compat: alte require_name_match=True als strict mappen
            if ICP.get_param('partner_dedup.require_name_match', 'False') == 'True':
                return STRATEGY_EMAIL_AND_NAME_STRICT
            _logger.warning(
                "[partner_dedup] Unbekannte match_strategy '%s' — fallback auf %s",
                strategy, STRATEGY_EMAIL_AND_NAME_FUZZY,
            )
            return STRATEGY_EMAIL_AND_NAME_FUZZY
        return strategy

    def _dedup_name_threshold(self):
        ICP = self.env['ir.config_parameter'].sudo()
        try:
            value = float(ICP.get_param('partner_dedup.name_similarity_threshold', '0.90'))
        except (TypeError, ValueError):
            value = 0.90
        return max(0.0, min(1.0, value))

    def _dedup_log_conflicts(self):
        ICP = self.env['ir.config_parameter'].sudo()
        return ICP.get_param('partner_dedup.log_conflicts', 'True') == 'True'

    def _dedup_match_no_user_email_only(self):
        """
        Wenn True: Bei Email-Match auf einen Partner OHNE Login (kein res.users.partner_id)
        wird der Partner auch dann zurückgegeben, wenn der Name nicht (gut genug) passt.
        Begründung: ohne Login ist es kein Konto-Kapern-Risiko. Beim Signup wird der
        neue User automatisch mit diesem bestehenden Partner verknüpft.
        """
        ICP = self.env['ir.config_parameter'].sudo()
        return ICP.get_param('partner_dedup.match_no_user_email_only', 'True') == 'True'

    # ------------------------------------------------------------------
    # Normalisierung
    # ------------------------------------------------------------------
    @staticmethod
    def _dedup_normalize_email(email):
        if not email:
            return ''
        return email.strip().lower()

    @staticmethod
    def _dedup_normalize_name(name):
        """
        Normalisiert einen Namen für Vergleich:
        - Deutsche Umlaute/ß vor NFKD: ä→ae, ö→oe, ü→ue, ß→ss
        - NFKD + ASCII-Encode (entfernt restliche Akzente)
        - Bindestriche/Punkte/Kommas → Leerzeichen
        - Lowercase, Whitespace kollabiert, Wörter alphabetisch sortiert
          (so dass 'Max Mustermann' == 'Mustermann Max')
        """
        if not name:
            return ''
        replacements = {
            'ä': 'ae', 'Ä': 'ae',
            'ö': 'oe', 'Ö': 'oe',
            'ü': 'ue', 'Ü': 'ue',
            'ß': 'ss',
        }
        s = name
        for k, v in replacements.items():
            s = s.replace(k, v)
        nfkd = unicodedata.normalize('NFKD', s)
        ascii_name = nfkd.encode('ASCII', 'ignore').decode('ASCII')
        ascii_name = re.sub(r'[^a-zA-Z0-9\s]', ' ', ascii_name)
        words = sorted(ascii_name.lower().split())
        return ' '.join(words)

    @classmethod
    def _dedup_name_similarity(cls, a, b):
        """Ähnlichkeit zweier Namen (0.0–1.0) auf Basis der Normalisierung."""
        na = cls._dedup_normalize_name(a)
        nb = cls._dedup_normalize_name(b)
        if not na or not nb:
            return 0.0
        if na == nb:
            return 1.0
        return SequenceMatcher(None, na, nb).ratio()

    # ------------------------------------------------------------------
    # Matching
    # ------------------------------------------------------------------
    def _dedup_partners_without_login(self, partners):
        """
        Filtert die Partner, die KEINEN Login-User haben (kein res.users.partner_id).
        Wichtige Sicherheits-Voraussetzung für den Email-Only-Fallback:
        Partner mit Login dürfen NIE durch ähnliche Email-Eingabe gekapert werden.
        """
        if not partners:
            return self.env['res.partner']
        users = self.env['res.users'].sudo().with_context(active_test=False).search([
            ('partner_id', 'in', partners.ids)
        ])
        user_partner_ids = set(users.mapped('partner_id').ids)
        return partners.filtered(lambda p: p.id not in user_partner_ids)

    def _dedup_find_existing(self, vals):
        """
        Sucht einen bestehenden Partner, der mit den vals matcht.
        Gibt das Recordset zurück (max. 1) oder leeres Recordset.

        Logik:
        1. Email-Only-Strategie: ältesten Email-Match
        2. Name-Strategien:
           a) Name-Match (strict oder fuzzy) auf alle Email-Kandidaten
           b) Wenn kein Name-Match UND match_no_user_email_only=True:
              ältesten Email-Match OHNE Login zurückgeben
              (sicher: keine Login-Übernahme möglich)
           c) Sonst kein Match (neuer Partner wird angelegt)
        """
        email_norm = self._dedup_normalize_email(vals.get('email'))
        if not email_norm:
            return self.env['res.partner']

        if vals.get('is_company'):
            return self.env['res.partner']
        if vals.get('parent_id'):
            return self.env['res.partner']

        domain = [
            ('email', '=ilike', email_norm),
            ('is_company', '=', False),
            ('parent_id', '=', False),
        ]
        candidates = self.sudo().search(domain, order='id asc')
        if not candidates:
            return self.env['res.partner']

        strategy = self._dedup_strategy()

        if strategy == STRATEGY_EMAIL_ONLY:
            return candidates[:1]

        # 1. Name-Match versuchen (strict oder fuzzy)
        new_name = vals.get('name') or ''
        new_name_norm = self._dedup_normalize_name(new_name)
        name_matched = self.env['res.partner']

        if new_name_norm:
            if strategy == STRATEGY_EMAIL_AND_NAME_STRICT:
                for cand in candidates:
                    if self._dedup_normalize_name(cand.name) == new_name_norm:
                        name_matched = cand
                        break
            elif strategy == STRATEGY_EMAIL_AND_NAME_FUZZY:
                threshold = self._dedup_name_threshold()
                best_cand = self.env['res.partner']
                best_ratio = 0.0
                for cand in candidates:
                    ratio = self._dedup_name_similarity(cand.name, new_name)
                    if ratio > best_ratio:
                        best_ratio = ratio
                        best_cand = cand
                if best_cand and best_ratio >= threshold:
                    _logger.info(
                        "[partner_dedup] Fuzzy-Match (Ratio %.2f ≥ %.2f): '%s' ≈ '%s' (Partner ID %s)",
                        best_ratio, threshold, new_name, best_cand.name, best_cand.id,
                    )
                    name_matched = best_cand

        if name_matched:
            return name_matched

        # 2. Fallback: Email-Match auf Partner OHNE Login-User
        #    (sicher, weil keine Konto-Übernahme möglich)
        if self._dedup_match_no_user_email_only():
            no_login = self._dedup_partners_without_login(candidates)
            if no_login:
                chosen = no_login[0]  # ältester (search ist nach id asc)
                _logger.info(
                    "[partner_dedup] Email-Match ohne Login: Partner ID %s ('%s') wird "
                    "verwendet für neue Anlage '%s' (Email '%s', Name-Mismatch akzeptiert "
                    "weil kein User-Login existiert).",
                    chosen.id, chosen.name, new_name, email_norm,
                )
                return chosen

        # 3. Kein Match → neuer Partner wird angelegt
        self._dedup_log_conflict_if_any(email_norm, candidates, new_name)
        return self.env['res.partner']

    def _dedup_log_conflict_if_any(self, email_norm, candidates, new_name, best_ratio=None):
        """Loggt eine WARN, wenn Email matcht aber Name nicht — für manuelle Review."""
        if not self._dedup_log_conflicts():
            return
        existing = ', '.join(f"#{c.id} '{c.name}'" for c in candidates[:5])
        suffix = f" (beste Ratio {best_ratio:.2f})" if best_ratio is not None else ''
        _logger.warning(
            "[partner_dedup] Email '%s' bereits vergeben an %s — neuer Partner '%s' "
            "wird trotzdem angelegt (Name-Mismatch)%s.",
            email_norm, existing, new_name, suffix,
        )

    # ------------------------------------------------------------------
    # Field-Merge
    # ------------------------------------------------------------------
    def _dedup_merge_missing_fields(self, new_vals):
        """
        Ergänzt am bestehenden Partner (self) nur Felder, die aktuell leer sind.
        Bestehende Daten werden NIE überschrieben.
        """
        self.ensure_one()
        update_vals = {}
        safe_fields = [
            'phone', 'mobile',
            'street', 'street2', 'city', 'zip', 'country_id', 'state_id',
            'website', 'function', 'title',
            'vat',
        ]
        for fname in safe_fields:
            if fname not in new_vals:
                continue
            new_val = new_vals.get(fname)
            if not new_val:
                continue
            current = self[fname]
            if not current:
                update_vals[fname] = new_val

        if update_vals:
            self.sudo().write(update_vals)
            _logger.info(
                "[partner_dedup] Felder ergänzt am Partner %s (%s): %s",
                self.id, self.name, list(update_vals.keys())
            )

    # ------------------------------------------------------------------
    # Override create
    # ------------------------------------------------------------------
    @api.model_create_multi
    def create(self, vals_list):
        if not self._dedup_is_enabled():
            return super().create(vals_list)

        new_vals_list = []
        result_order = []  # Liste von ('existing', record) oder ('new', index)

        for vals in vals_list:
            existing = self._dedup_find_existing(vals)
            if existing:
                _logger.info(
                    "[partner_dedup] Match: E-Mail '%s' / Name '%s' → bestehender "
                    "Partner ID %s ('%s') — neue Anlage übersprungen.",
                    vals.get('email'), vals.get('name'), existing.id, existing.name,
                )
                existing._dedup_merge_missing_fields(vals)
                result_order.append(('existing', existing))
            else:
                result_order.append(('new', len(new_vals_list)))
                new_vals_list.append(vals)

        if new_vals_list:
            new_partners = super().create(new_vals_list)
        else:
            new_partners = self.env['res.partner']

        result = self.env['res.partner']
        for kind, ref in result_order:
            if kind == 'existing':
                result |= ref
            else:
                result |= new_partners[ref]

        return result

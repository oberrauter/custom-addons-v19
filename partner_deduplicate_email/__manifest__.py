{
    'name': 'Partner Deduplicate by Email',
    'version': '19.0.1.2.0',
    'summary': 'Verhindert doppelte Kontakte durch Match auf E-Mail + Name; Login-aware',
    'description': """
Partner Deduplicate by Email
============================

Verhindert das Anlegen doppelter Kontakte (res.partner). Beim Anlegen wird
geprüft, ob bereits ein Kontakt mit derselben E-Mail-Adresse existiert.
Optional zusätzlich Name-Match (strict oder fuzzy).

Match-Strategien
----------------
- email_only:              nur E-Mail (lax)
- email_and_name_strict:   E-Mail + exakter normalisierter Name
- email_and_name_fuzzy:    E-Mail + Name-Ähnlichkeit ≥ Threshold (DEFAULT)

Bei Match wird der bestehende Partner zurückgegeben statt eines neuen.
Leere Felder am bestehenden Partner werden vorsichtig ergänzt.
Bestehende Daten werden NIE überschrieben.

Login-aware Fallback
--------------------
Wenn der Name nicht (gut genug) passt, aber der bestehende Partner keinen
Login-User hat (kein res.users.partner_id), wird der bestehende Partner
trotzdem verwendet. Beim Webshop-Signup wird der neue Login dann automatisch
an den bestehenden Partner gebunden (kein doppelter Kontakt).

Bei Partnern MIT Login-User wird strict gematcht — keine Konto-Übernahme
durch ähnliche Email-Eingaben möglich.

Konfiguration
-------------
Unter Einstellungen > Technisch > Parameter > Systemparameter:
- partner_dedup.enabled                       (Default: True)
- partner_dedup.match_strategy                (Default: email_and_name_fuzzy)
- partner_dedup.name_similarity_threshold     (Default: 0.90)
- partner_dedup.log_conflicts                 (Default: True)
- partner_dedup.match_no_user_email_only      (Default: True)
""",
    'author': 'LVBK Bienenzucht GmbH',
    'website': '',
    'category': 'Contacts',
    'license': 'LGPL-3',
    'depends': ['base'],
    'data': [
        'data/ir_config_parameter_data.xml',
    ],
    'installable': True,
    'application': False,
    'auto_install': False,
}

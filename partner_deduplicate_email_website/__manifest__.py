{
    'name': 'Partner Deduplicate by Email — Website Hints',
    'version': '19.0.1.0.0',
    'summary': 'Freundlicher Hinweis im Webshop & bei Event-Anmeldung wenn die Email schon bekannt ist',
    'description': """
Ergänzung zu partner_deduplicate_email.

Im Webshop (website_sale) und bei Event-Anmeldungen (website_event) wird beim
Verlassen des Email-Felds geprüft, ob die Adresse bereits einem Kontakt
zugeordnet ist:

- Email gehört zu einem Kontakt OHNE Login:
    "Wir kennen Sie schon — Ihre Anmeldung wird mit dem bestehenden Kontakt
    verknüpft."

- Email gehört zu einem Kontakt MIT Login:
    "Diese E-Mail-Adresse gehört zu einem Konto bei uns. Bitte loggen Sie sich
    ein." (mit Login-Link)

Stumm und freundlich — keine Blocker, keine harten Validierungen. Hilft dem
Kunden zu erkennen, dass er bereits bekannt ist.
""",
    'author': 'LVBK Bienenzucht GmbH',
    'category': 'Website',
    'license': 'LGPL-3',
    'depends': [
        'partner_deduplicate_email',
        'website_sale',
        'website_event',
    ],
    'data': [],
    'assets': {
        'web.assets_frontend': [
            'partner_deduplicate_email_website/static/src/scss/dedup_email_hint.scss',
            'partner_deduplicate_email_website/static/src/js/dedup_email_hint.js',
        ],
    },
    'installable': True,
    'application': False,
    'auto_install': False,
}

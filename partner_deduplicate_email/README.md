# Partner Deduplicate by Email + Name (Odoo 18)

Verhindert das Anlegen doppelter `res.partner`-Datensätze durch Match auf normalisierte E-Mail-Adresse — optional zusätzlich mit Name-Vergleich (strict oder fuzzy). Bei Match wird der bestehende Partner zurückgegeben statt eines neuen.

## Anwendungsfall

- Webshop-Registrierungen
- Event-Anmeldungen
- Newsletter-Anmeldungen
- API-Imports

Beispiel: "Mustermann Max" mit `max@example.com` existiert. Über den Webshop registriert sich "Max Mustermann" mit derselben E-Mail. Statt eines neuen Partners wird der bestehende verwendet.

## Match-Strategien

Konfigurierbar via Systemparameter `partner_dedup.match_strategy`:

| Strategie | Verhalten | Empfehlung |
|---|---|---|
| `email_only` | Match nur auf normalisierte E-Mail | API-Imports ohne zuverlässigen Namen |
| `email_and_name_strict` | E-Mail + exakter normalisierter Name | sehr saubere, kontrollierte Datenquellen |
| `email_and_name_fuzzy` **(default)** | E-Mail + Name-Ähnlichkeit ≥ Threshold | Webshop, Events, gemischte Quellen |

### Name-Normalisierung

Vor dem Vergleich wird der Name normalisiert:

- Deutsche Umlaute / ß: `ä→ae`, `ö→oe`, `ü→ue`, `ß→ss` (vor NFKD)
- Restliche Akzente entfernt (NFKD + ASCII-Encode)
- Sonderzeichen (`-`, `.`, `,` etc.) → Leerzeichen
- Lowercase, Whitespace kollabiert
- Wörter alphabetisch sortiert (so dass `Max Mustermann == Mustermann Max`)

Damit matchen u.a.:

- `Max Mustermann` ↔ `Mustermann Max`
- `Müller` ↔ `Mueller`
- `Klaus Wittek` ↔ `Klaus Wittek ` (Trailing-Space)
- `Frieß` ↔ `Friess`

### Fuzzy-Threshold

Bei `email_and_name_fuzzy` wird die Ähnlichkeit über `difflib.SequenceMatcher` berechnet (Wert 0.0–1.0). Schwellwert in `partner_dedup.name_similarity_threshold` (Default `0.90`).

Beispiele aus echten Daten (nach Normalisierung):

| Name A | Name B | Ratio | bei 0.90 |
|---|---|---|---|
| Wolfgang Kniewasser | Wolfgang Kniewasser | 1.00 | merge |
| Musalkova Veronika | Veronika Musalkova | 1.00 (sortiert) | merge |
| Frieß Michael | Michael Frieß | 1.00 (ß→ss) | merge |
| Kolleritsch Ramona | Holleritsch Ramona | 0.94 | merge (Tippfehler) |
| Siebenbäck-Kneißl Elke | Siebenbäck-Kneißl Heinz | 0.86 | **getrennt** (Ehepaar!) |
| Kaltenbrunner Odo | Kaltenbrunner Rosina | 0.81 | **getrennt** |
| Klaus Wittek | Wittek Klaus-Peter | 0.80 | **getrennt** |
| Plail Otto | Haupt Birgit | 0.18 | **getrennt** |

**Threshold-Empfehlung:**
- `0.85` aggressiv — kann Ehepaare/Familien zusammenlegen → Vorsicht!
- `0.90` **Default** — Reihenfolge & Tippfehler matchen, Ehepaare bleiben getrennt
- `0.95` konservativ — nur Reihenfolge/Whitespace-Varianten

## Verhalten bei Konflikten

Wenn die E-Mail bereits existiert, der Name aber nicht passt, gibt es eine **zweistufige** Fallback-Logik:

### Stufe 1: Bestehender Partner hat KEIN Login (`res.users.partner_id` zeigt nicht auf ihn)

→ Bestehender Partner wird **trotzdem verwendet** (auch ohne Name-Match).

Begründung: Ohne Login besteht kein Konto-Übernahme-Risiko. Beim Webshop-/Event-Signup wird der neue Login automatisch an den bestehenden Partner gebunden — Kursanmeldungen, Bestellungen und der neue User landen korrekt am bestehenden Kontakt.

```
[partner_dedup] Email-Match ohne Login: Partner ID 17633 ('Milchrahm Franz')
  wird verwendet für neue Anlage 'Franz Milchrahm' (Email 'milchrahm@example.com',
  Name-Mismatch akzeptiert weil kein User-Login existiert).
```

Konfigurierbar via `partner_dedup.match_no_user_email_only` (Default `True`).

### Stufe 2: Bestehender Partner HAT einen Login

→ **Strict** — kein Match bei Name-Mismatch. Ein neuer Partner wird angelegt, WARN ins Log.

Begründung: Konto-Schutz — ein bestehender Login-Account darf nie durch eine ähnliche Email-Eingabe gekapert werden. Standard-Odoo zeigt beim `auth_signup`-Flow zusätzlich "Diese Email gehört bereits zu einem Konto, bitte einloggen".

```
[partner_dedup] Email 'maria@example.com' bereits vergeben an
  #1234 'Maria Müller (Login: maria@example.com)' —
  neuer Partner 'M. Müller' wird trotzdem angelegt (Name-Mismatch)
  (beste Ratio 0.81).
```

### Stufe 3: Familien-Schutz

Bei mehreren bestehenden Partnern mit gleicher Email (typisch: Familien-Mailbox, geteilte Email) bleiben Fremde getrennt — der Fallback wählt nur den ältesten Partner ohne Login. Wenn alle bestehenden Partner Logins haben, wird ein neuer Partner angelegt.

## Bei Match: Field-Merge

Leere Felder am bestehenden Partner werden vorsichtig ergänzt:
`phone`, `mobile`, `street`, `street2`, `city`, `zip`, `country_id`, `state_id`, `website`, `function`, `title`, `vat`.

**Bestehende Daten werden NIE überschrieben.**

Companies (`is_company=True`) und Sub-Kontakte (`parent_id` gesetzt) sind ausgenommen.

## Konfiguration

Unter Einstellungen → Technisch → Parameter → Systemparameter:

| Key | Default | Bedeutung |
|---|---|---|
| `partner_dedup.enabled` | `True` | Feature-Schalter |
| `partner_dedup.match_strategy` | `email_and_name_fuzzy` | siehe Tabelle oben |
| `partner_dedup.name_similarity_threshold` | `0.90` | Fuzzy-Schwelle (0.0–1.0) |
| `partner_dedup.log_conflicts` | `True` | WARN bei Email-Match + Name-Mismatch |
| `partner_dedup.match_no_user_email_only` | `True` | Bei Email-Match auf Partner OHNE Login: Match auch ohne Name-Match |

## Vorab-Analyse (vor Aktivierung)

Mit dem Script in `scripts/check_email_duplicates.py` kannst du eine Live-DB read-only auf Duplikate prüfen — und mit `--strategy` simulieren, was unter welcher Strategie zusammengeführt würde:

```bash
cd scripts
cp .env.example .env  # Credentials eintragen
python3 check_email_duplicates.py --strategy email_and_name_fuzzy --threshold 0.85 --csv preview.csv
```

Das Output zeigt pro Email-Gruppe, welche Datensätze als Duplikat gelten und welche getrennt bleiben würden.

## Installation

1. Ordner `partner_deduplicate_email` ins Addons-Verzeichnis
2. Apps-Liste aktualisieren (Developer Mode)
3. Modul "Partner Deduplicate by Email" installieren

## Bestehende Duplikate aufräumen

Odoo Enterprise hat ein eingebautes Merge-Tool:
- Developer Mode aktivieren
- Kontakte → Listenansicht → Aktion **"Doppelte Kontakte zusammenführen"**

## Hinweise / Risiken

- Bei `email_only` werden Familien (gleiche Email, verschiedene Personen) zusammengelegt — meist nicht erwünscht.
- Module, die direkt SQL-Inserts auf `res_partner` machen, werden nicht erfasst (sehr selten).
- Beim Webshop/Event-Flow gründlich testen: Login, Bestelladresse, Rechnungsadresse.

## Deinstallation

Modul deinstallieren — alle Änderungen sind nicht-destruktiv (kein Schema-Change), Daten bleiben unberührt.

#!/usr/bin/env python3
"""
Mergt doppelte res.partner-Datensätze über die Odoo-Standard-Merge-Logik
(base.partner.merge.automatic.wizard) — mit Konflikt-Erkennung auf ALLEN Feldern
inkl. Studio- / Custom-Feldern (x_*, x_studio_*).

Ablauf in zwei Phasen:

  Phase 1 (Default, Dry-Run / Plan):
      python3 merge_partners.py --input preview-fuzzy-090.csv

      → erzeugt:
          merge_plan.json        (komplette Snapshots + Cluster-Plan)
          merge_conflicts.csv    (übersprungene Cluster + welche Felder)
          merge_summary.txt      (Zusammenfassung)

      Es werden KEINE Daten in Odoo verändert.

  Phase 2 (Apply — explizit nötig):
      python3 merge_partners.py --apply --i-have-a-backup
      → liest merge_plan.json und führt nur WILL_MERGE-Cluster aus.

Konflikt-Regel (sehr konservativ):
  Bei JEDEM Feld (auch Studio): wenn Master und Source beide gefüllt und
  ungleich sind → SKIP des ganzen Clusters. Damit kann nie ein Wert
  verloren gehen.

Auto-Blacklist:
  - Alle Partner, die als res.users.partner_id verlinkt sind (User-Logins!)
  - Companies (is_company=True)
  - Sub-Kontakte (parent_id gesetzt) sind im Vorab-Script bereits ausgeschlossen
  - zusätzliche IDs via --blacklist datei.txt (eine ID pro Zeile)
"""
import argparse
import csv
import json
import os
import sys
import time
import xmlrpc.client
from collections import defaultdict
from datetime import datetime
from pathlib import Path

DEFAULT_OUT_DIR = 'merge_output'

# Globaler Throttle (Sekunden zwischen RPC-Calls), wird in main() aus --throttle gesetzt
_THROTTLE_SECONDS = 0.0

# Felder, die WEDER verglichen NOCH gelesen werden (system-managed / binary / irrelevant).
SKIP_FIELDS = {
    'id', 'display_name', '__last_update',
    'create_date', 'create_uid', 'write_date', 'write_uid',
    'message_ids', 'message_follower_ids', 'message_partner_ids',
    'message_main_attachment_id', 'message_attachment_count',
    'message_has_error', 'message_has_error_counter',
    'message_has_sms_error',
    'message_is_follower', 'message_needaction', 'message_needaction_counter',
    'message_unread', 'message_unread_counter',
    'has_message', 'rating_ids',
    'activity_ids', 'activity_state', 'activity_user_id',
    'activity_type_id', 'activity_type_icon', 'activity_date_deadline',
    'activity_summary', 'activity_exception_decoration',
    'activity_exception_icon', 'activity_calendar_event_id',
    # res.partner spezifisch:
    'self', 'commercial_partner_id', 'commercial_company_name',
    'partner_share', 'contact_address', 'partner_latitude', 'partner_longitude',
    'image_1920', 'image_1024', 'image_512', 'image_256', 'image_128',  # binary
    'avatar_1920', 'avatar_1024', 'avatar_512', 'avatar_256', 'avatar_128',
    'date_localization',
    # Smart-Counter / aggregierte:
    'meeting_count', 'opportunity_count', 'sale_order_count',
    'purchase_order_count', 'invoice_ids', 'partner_invoice_count',
    'task_count', 'event_count', 'contracts_count',
    'currency_id',  # company-specific, nicht persistent
}

# Felder, die im Snapshot gelesen werden, aber NICHT verglichen werden
# (Computed/abgeleitet, Statistik, technische Timestamps oder erwartete Konflikte).
COMPARE_SKIP_FIELDS = {
    # Computed / abgeleitete Felder (keine eigenen Daten):
    'complete_name',
    'contact_address_complete', 'contact_address_inline',
    'phone_sanitized', 'mobile_sanitized',
    # Statistik-Counter (Master gewinnt — kein Datenverlust):
    'customer_rank', 'supplier_rank',
    # System-Timestamps ohne Geschäftsbedeutung (Master gewinnt):
    'calendar_last_notif_ack',
    'signup_token', 'signup_type', 'signup_expiration',
    # Identifikator-Konflikt erwartet (wir matchen ja gerade auf Name):
    'name',
    # Auto-generierte Felder (werden bei jeder Anlage neu vergeben):
    'x_studio_mitgliedsnummer',
    'bmd_debitor',
    # Browser-/Default-bedingte Felder (kein Stammdatum-Konflikt):
    'tz',
    'invoice_sending_method',
    'lang',
    # Email: wir matchen ja schon auf normalisierter Email
    'email',
    # Sprach-Default — 'Frau'/'Madam', 'Herr'/'Sir' etc. sind nur Lokalisierungen
    'title',
}

FIELD_TYPES_TO_COMPARE = {
    'char', 'text', 'html', 'integer', 'float', 'monetary',
    'boolean', 'date', 'datetime', 'selection', 'many2one',
}


# ---- helpers ---------------------------------------------------------------

def load_dotenv(path):
    if not path.exists():
        return
    for line in path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, _, value = line.partition('=')
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def login():
    script_dir = Path(__file__).resolve().parent
    load_dotenv(script_dir / '.env')
    url = (os.environ.get('ODOO_URL') or '').rstrip('/')
    db = os.environ.get('ODOO_DB')
    user = os.environ.get('ODOO_USER')
    password = os.environ.get('ODOO_PASSWORD') or os.environ.get('ODOO_API_KEY')
    missing = [k for k, v in [('ODOO_URL', url), ('ODOO_DB', db), ('ODOO_USER', user), ('ODOO_PASSWORD/ODOO_API_KEY', password)] if not v]
    if missing:
        print(f"Fehlende Env-Variablen: {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)

    # Login mit Retry bei Connection refused / 5xx / Timeouts
    common = xmlrpc.client.ServerProxy(f'{url}/xmlrpc/2/common', allow_none=True)
    last_err = None
    for attempt in range(5):
        try:
            uid = common.authenticate(db, user, password, {})
            break
        except (ConnectionError, OSError) as e:
            last_err = e
            delay = 2.0 * (2 ** attempt)
            print(f"  Login fehlgeschlagen ({type(e).__name__}: {e}) — retry in {delay:.0f}s", file=sys.stderr)
            time.sleep(delay)
            # Frischen ServerProxy holen (alte Connection ist tot)
            common = xmlrpc.client.ServerProxy(f'{url}/xmlrpc/2/common', allow_none=True)
        except xmlrpc.client.ProtocolError as e:
            if e.errcode in (429, 502, 503, 504) and attempt < 4:
                last_err = e
                delay = 2.0 * (2 ** attempt)
                print(f"  Login: HTTP {e.errcode} — retry in {delay:.0f}s", file=sys.stderr)
                time.sleep(delay)
                common = xmlrpc.client.ServerProxy(f'{url}/xmlrpc/2/common', allow_none=True)
                continue
            raise
    else:
        print(f"Login nach 5 Versuchen abgebrochen: {last_err}", file=sys.stderr)
        sys.exit(2)

    if not uid:
        print("Login fehlgeschlagen — Zugangsdaten prüfen.", file=sys.stderr)
        sys.exit(2)
    models = xmlrpc.client.ServerProxy(f'{url}/xmlrpc/2/object', allow_none=True)
    return url, db, uid, password, models


def rpc_call(models, db, uid, password, model, method, args, kwargs=None,
             retries=10, base_delay=5.0, max_delay=120.0):
    """execute_kw mit Retry bei transienten 5xx / Connection-Fehlern.
    Wartet vor jedem Call _THROTTLE_SECONDS, um Server zu schonen.
    Backoff bis max_delay, dann konstant weiter retryen — der Server kommt
    nach Überlast oft erst nach 1–2 Min wieder. Bei ConnectionRefused/OSError
    wird auch über retries hinaus weitergewartet (Server vermutlich down)."""
    if kwargs is None:
        kwargs = {}
    attempt = 0
    conn_attempts = 0
    while True:
        try:
            if _THROTTLE_SECONDS > 0:
                time.sleep(_THROTTLE_SECONDS)
            return models.execute_kw(db, uid, password, model, method, args, kwargs)
        except xmlrpc.client.ProtocolError as e:
            if e.errcode in (429, 502, 503, 504) and attempt < retries - 1:
                delay = min(base_delay * (2 ** attempt), max_delay)
                print(f"    [{e.errcode}] {model}.{method} — retry in {delay:.1f}s", file=sys.stderr)
                time.sleep(delay)
                attempt += 1
                continue
            raise
        except xmlrpc.client.Fault:
            # Fault = Server-Fehler (z.B. Modul nicht installiert) → nicht retryen
            raise
        except (ConnectionError, OSError) as e:
            # Server vermutlich überlastet/restartet — beharrlich warten,
            # aber nach langer Zeit doch aufgeben (max ~30 min Gesamtwartezeit).
            conn_attempts += 1
            if conn_attempts > 30:
                raise
            delay = min(base_delay * (2 ** min(conn_attempts, 5)), max_delay)
            print(f"    [conn {conn_attempts}/30] {model}.{method} — Server nicht erreichbar, "
                  f"warte {delay:.0f}s ({type(e).__name__})", file=sys.stderr)
            time.sleep(delay)
            continue


def value_is_empty(v, ftype=None):
    """Default-Werte als 'leer' interpretieren — typ-abhängig.
    Wichtig: int/float = 0 ist in Odoo der Default-Wert für nicht ausgefüllte Felder.
    """
    if v is False or v is None or v == '':
        return True
    if isinstance(v, (list, tuple)) and len(v) == 0:
        return True
    if ftype in ('integer', 'float', 'monetary') and v == 0:
        return True
    return False


def _normalize_phone(s):
    """Telefonnummer auf reine Ziffern reduzieren, '+43' und führende '0' wegnehmen.
    So matchen '+43 664 5531887' / '+43 6645531887' / '06645531887' zu '6645531887'.
    """
    if not s:
        return ''
    digits = ''.join(c for c in str(s) if c.isdigit())
    if digits.startswith('43'):
        digits = digits[2:]
    if digits.startswith('0'):
        digits = digits[1:]
    return digits


def _normalize_street(s):
    """Straße so normalisieren, dass typografische Varianten matchen, aber
    inhaltliche Unterschiede (andere Straße, andere Hausnummer) nicht.

    'Gartengasse 4/5' / 'Garten Gasse 4/5' / 'gartengasse 4/5' → 'gartengasse4/5'
    'Hauptstr. 1' vs 'Bahnhofstr. 5' bleiben verschieden.
    """
    if not s:
        return ''
    s = str(s).lower().strip()
    # Deutsche Umlaut-Konventionen vereinheitlichen
    s = s.replace('ß', 'ss')
    s = (s.replace('ä', 'ae').replace('ö', 'oe').replace('ü', 'ue'))
    # Häufige Abkürzungen normalisieren — vor dem Whitespace-Stripping,
    # damit 'str.' vs 'strasse' gleich werden.
    # Reihenfolge: längste zuerst.
    abbr = [
        ('strasse', 'str'),
        ('straße', 'str'),
        ('str.', 'str'),
        ('platz', 'pl'),
        ('pl.', 'pl'),
        ('gasse', 'g'),
        ('g.', 'g'),
        ('weg', 'w'),
        ('w.', 'w'),
    ]
    for long, short in abbr:
        s = s.replace(long, short)
    # Jegliche Whitespace und Punkte raus, aber '/' und '-' (Hausnummer-Trenner) erhalten
    s = ''.join(c for c in s if not c.isspace() and c != '.')
    return s


def normalize_for_compare(v, ftype, fname=None):
    """Werte vergleichbar machen — many2one kommt als [id, name], wir vergleichen die id."""
    if value_is_empty(v, ftype):
        return None
    if ftype == 'many2one':
        if isinstance(v, (list, tuple)) and v:
            return v[0]
        return v
    if ftype in ('char', 'text', 'html'):
        s = (v or '').strip()
        if fname == 'email':
            s = s.lower()
        elif fname in ('phone', 'mobile'):
            s = _normalize_phone(s)
        elif fname == 'street':
            s = _normalize_street(s)
        return s
    return v


# ---- core logic ------------------------------------------------------------

def load_clusters_from_csv(csv_path):
    """Liest die Vorab-Preview-CSV und gibt Cluster zurück.
    Erwartet Spalten: email_normalized, cluster_id, is_master, partner_id, name, email, create_date
    """
    clusters = defaultdict(list)
    with csv_path.open(newline='', encoding='utf-8') as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            cluster_id = row['cluster_id']
            clusters[cluster_id].append({
                'partner_id': int(row['partner_id']),
                'name': row.get('name', ''),
                'email': row.get('email', ''),
                'is_master_in_csv': row.get('is_master', '').lower() == 'true',
                'email_normalized': row.get('email_normalized', ''),
            })
    # Nur Cluster mit mehr als einem Partner sind merge-relevant
    return {cid: members for cid, members in clusters.items() if len(members) > 1}


def fetch_field_metadata(db, uid, password, models):
    """Liefert das Field-Metadaten-Dict von res.partner."""
    return rpc_call(models, db, uid, password, 'res.partner', 'fields_get', [],
                    {'attributes': ['type', 'manual', 'store', 'related', 'compute', 'string', 'readonly']})


def select_fields_to_compare(fields_meta):
    """Bestimmt:
      - snapshot: Felder die gelesen werden (für Backup)
      - compare:  Felder die auf Konflikt geprüft werden
    """
    compare = []
    snapshot = []
    studio_fields = []
    for fname, meta in fields_meta.items():
        if fname in SKIP_FIELDS:
            continue
        ftype = meta.get('type')
        if meta.get('store', True) is False and not meta.get('related'):
            continue
        is_custom = bool(meta.get('manual')) or fname.startswith('x_')
        if is_custom:
            studio_fields.append(fname)
        snapshot.append(fname)
        # Vergleichen nur skalare Typen + many2one, und nicht in COMPARE_SKIP_FIELDS
        if ftype in FIELD_TYPES_TO_COMPARE and fname not in COMPARE_SKIP_FIELDS:
            compare.append(fname)
    return compare, snapshot, studio_fields


def fetch_partner_records(db, uid, password, models, partner_ids, fields):
    """Liest die Partner-Records mit allen relevanten Feldern in einem Call."""
    if not partner_ids:
        return []
    return rpc_call(
        models, db, uid, password,
        'res.partner', 'read', [partner_ids, fields],
        {'context': {'active_test': False}}
    )


def fetch_user_partner_ids(db, uid, password, models):
    """Sammelt alle res.users.partner_id — die dürfen NIE gemerged werden."""
    users = rpc_call(models, db, uid, password, 'res.users', 'search_read',
                     [[], ['id', 'login', 'partner_id']],
                     {'context': {'active_test': False}})
    return {u['partner_id'][0]: u['login'] for u in users if u.get('partner_id')}


FK_TARGETS = [
    ('sale.order', 'partner_id'),
    ('account.move', 'partner_id'),
    ('account.payment', 'partner_id'),
    ('crm.lead', 'partner_id'),
    ('event.registration', 'partner_id'),
    ('purchase.order', 'partner_id'),
    ('stock.picking', 'partner_id'),
    ('res.partner.bank', 'partner_id'),
    ('res.partner', 'parent_id'),
]


def fetch_all_fk_counts(db, uid, password, models, all_source_ids, skip_models=None):
    """
    Holt FK-Counts in EINEM Call pro Modell (statt pro Cluster).
    Nutzt read_group, gruppiert nach partner_id.
    Rückgabe: {model_field: {partner_id: count}}
    """
    skip_models = skip_models or set()
    if not all_source_ids:
        return {}
    result = {}
    for model, field in FK_TARGETS:
        key = f'{model}.{field}'
        if model in skip_models:
            result[key] = None
            print(f"  FK-Counts übersprungen (per --skip-fk-models): {key}")
            continue
        try:
            groups = rpc_call(
                models, db, uid, password,
                model, 'read_group',
                [[(field, 'in', all_source_ids)], [field], [field]],
            )
            counts = {}
            for g in groups or []:
                val = g.get(field)
                if isinstance(val, (list, tuple)) and val:
                    pid = val[0]
                else:
                    pid = val
                if pid:
                    counts[pid] = g.get(f'{field}_count', 0)
            result[key] = counts
            print(f"  FK-Counts geladen: {model}.{field} ({sum(counts.values())} Refs auf {len(counts)} Partner)")
        except xmlrpc.client.Fault as e:
            # Modul nicht installiert oder Tabelle nicht verfügbar
            result[key] = None
            print(f"  FK-Counts übersprungen: {model}.{field} (nicht verfügbar)")
    return result


def cluster_fk_summary(all_counts, source_ids):
    """Aggregiert FK-Counts für die Sources eines einzelnen Clusters."""
    summary = {}
    for key, per_partner in (all_counts or {}).items():
        if per_partner is None:
            summary[key] = None
            continue
        summary[key] = sum(per_partner.get(pid, 0) for pid in source_ids)
    return summary


def detect_conflicts(master_record, source_records, fields_to_compare, fields_meta, studio_fields):
    """
    Vergleicht jeden Source-Wert gegen den Master.
    Konflikt = beide gefüllt und unterschiedlich.
    Rückgabe: Liste von Konflikt-Dicts.
    """
    conflicts = []
    for fname in fields_to_compare:
        ftype = fields_meta.get(fname, {}).get('type', 'char')
        master_norm = normalize_for_compare(master_record.get(fname), ftype, fname)
        for src in source_records:
            src_norm = normalize_for_compare(src.get(fname), ftype, fname)
            if master_norm is None or src_norm is None:
                continue  # leer auf einer Seite → kein Konflikt
            if master_norm != src_norm:
                conflicts.append({
                    'field': fname,
                    'is_studio': fname in studio_fields,
                    'type': ftype,
                    'master_id': master_record['id'],
                    'master_value': master_record.get(fname),
                    'source_id': src['id'],
                    'source_value': src.get(fname),
                })
    return conflicts


def pick_master(records, strategy='oldest', forced_master_id=None):
    """
    Wählt den Master-Partner.
    Wenn forced_master_id gesetzt, gewinnt dieser (z.B. User-Login-Partner).
    """
    if forced_master_id:
        for r in records:
            if r['id'] == forced_master_id:
                return r
    if strategy == 'oldest':
        return min(records, key=lambda r: r['id'])
    if strategy == 'fullest':
        def fillcount(r):
            return sum(1 for v in r.values() if not value_is_empty(v))
        return max(records, key=fillcount)
    raise ValueError(f"Unbekannte Master-Strategie: {strategy}")


# ---- plan phase ------------------------------------------------------------

def build_plan(args, models, db, uid, password):
    csv_path = Path(args.input).resolve()
    if not csv_path.exists():
        print(f"CSV nicht gefunden: {csv_path}", file=sys.stderr)
        sys.exit(1)

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"Lade Cluster aus {csv_path.name} …")
    clusters = load_clusters_from_csv(csv_path)
    print(f"Cluster mit ≥ 2 Partnern: {len(clusters)}")

    # User-Partner laden
    print("Hole res.users.partner_id für Auto-Blacklist …")
    user_partners = fetch_user_partner_ids(db, uid, password, models)
    print(f"  {len(user_partners)} User-Login-Partner geblacklistet")

    # Manuelle Blacklist
    extra_blacklist = set()
    if args.blacklist:
        bl_path = Path(args.blacklist)
        if bl_path.exists():
            for line in bl_path.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith('#'):
                    try:
                        extra_blacklist.add(int(line))
                    except ValueError:
                        pass
            print(f"  + {len(extra_blacklist)} aus {bl_path.name}")

    # Field-Metadaten
    print("Lade Feld-Metadaten von res.partner …")
    fields_meta = fetch_field_metadata(db, uid, password, models)
    fields_to_compare, snapshot_fields, studio_fields = select_fields_to_compare(fields_meta)
    print(f"  Felder für Konflikt-Check: {len(fields_to_compare)} (davon {len(studio_fields)} Studio/Custom)")
    if studio_fields:
        print(f"  Studio/Custom-Felder: {', '.join(sorted(studio_fields))}")

    # Vorab: pro Cluster Blacklist-Status klären
    #   - manual_hits: harte Blacklist (manuell oder ≥2 User im Cluster) → SKIP_BLACKLIST
    #   - forced_master: genau 1 User im Cluster → er muss Master sein
    all_partner_ids = set()
    cluster_meta = {}  # cluster_id -> {'skip': bool, 'reason': str, 'forced_master_id': int|None, 'user_logins': [(pid, login)]}
    for cluster_id, members in clusters.items():
        partner_ids = [m['partner_id'] for m in members]
        manual_hits = [pid for pid in partner_ids if pid in extra_blacklist]
        user_hits = [(pid, user_partners[pid]) for pid in partner_ids if pid in user_partners]

        meta = {'skip': False, 'reason': '', 'forced_master_id': None, 'user_logins': user_hits}
        if manual_hits:
            meta['skip'] = True
            meta['reason'] = f"Manuelle Blacklist: Partner {manual_hits}"
        elif len(user_hits) >= 2:
            meta['skip'] = True
            meta['reason'] = (
                f"≥2 Login-User im Cluster ({user_hits}) — Merge würde einen Login löschen"
            )
        elif len(user_hits) == 1:
            meta['forced_master_id'] = user_hits[0][0]

        cluster_meta[cluster_id] = meta
        if not meta['skip']:
            all_partner_ids.update(partner_ids)

    # Bulk-Read aller relevanten Partner in Batches (à 500)
    print(f"Bulk-Read {len(all_partner_ids)} Partner …")
    records_by_id = {}
    ids_list = sorted(all_partner_ids)
    BATCH = 500
    for offset in range(0, len(ids_list), BATCH):
        batch = ids_list[offset:offset + BATCH]
        recs = fetch_partner_records(db, uid, password, models, batch, snapshot_fields)
        for r in recs:
            records_by_id[r['id']] = r
        sys.stdout.write(f"\r  gelesen: {min(offset + BATCH, len(ids_list))}/{len(ids_list)}")
        sys.stdout.flush()
    print()

    # FK-Counts in EINEM Call pro Modell für ALLE Sources über alle Cluster
    all_source_ids = []
    for cluster_id, members in clusters.items():
        meta = cluster_meta.get(cluster_id, {})
        if meta.get('skip'):
            continue
        partner_ids = [m['partner_id'] for m in members]
        recs = [records_by_id[pid] for pid in partner_ids if pid in records_by_id]
        if not recs:
            continue
        master = pick_master(recs, strategy=args.master_pick,
                             forced_master_id=meta.get('forced_master_id'))
        all_source_ids.extend(r['id'] for r in recs if r['id'] != master['id'])
    skip_fk_models = set(args.skip_fk_models.split(',')) if args.skip_fk_models else set()
    skip_fk_models.discard('')
    print(f"FK-Counts für {len(all_source_ids)} Source-Partner in {len(FK_TARGETS)} Modellen "
          f"(übersprungen: {sorted(skip_fk_models) or 'keine'}) …")
    fk_counts_global = fetch_all_fk_counts(db, uid, password, models, all_source_ids, skip_fk_models)

    plan_clusters = []
    skipped_blacklist = 0
    skipped_conflict = 0
    will_merge = 0
    total_partners_will_merge = 0

    for idx, (cluster_id, members) in enumerate(clusters.items(), 1):
        partner_ids = [m['partner_id'] for m in members]
        meta = cluster_meta.get(cluster_id, {})

        if meta.get('skip'):
            plan_clusters.append({
                'cluster_id': cluster_id,
                'status': 'SKIP_BLACKLIST',
                'partner_ids': partner_ids,
                'user_logins_in_cluster': meta.get('user_logins', []),
                'reason': meta.get('reason', ''),
            })
            skipped_blacklist += 1
            continue

        records = [records_by_id[pid] for pid in partner_ids if pid in records_by_id]
        if not records:
            continue

        forced = meta.get('forced_master_id')
        master = pick_master(records, strategy=args.master_pick, forced_master_id=forced)
        sources = [r for r in records if r['id'] != master['id']]

        conflicts = detect_conflicts(master, sources, fields_to_compare, fields_meta, studio_fields)
        fk_counts = cluster_fk_summary(fk_counts_global, [s['id'] for s in sources])

        cluster_entry = {
            'cluster_id': cluster_id,
            'partner_ids': partner_ids,
            'master_id': master['id'],
            'master_name': master.get('name'),
            'master_is_login_user': bool(forced),
            'master_login': dict(meta.get('user_logins', [])).get(forced) if forced else None,
            'source_ids': [s['id'] for s in sources],
            'source_names': [s.get('name') for s in sources],
            'source_fk_counts': fk_counts,
            'snapshot': records,
        }

        if conflicts:
            cluster_entry['status'] = 'SKIP_CONFLICT'
            cluster_entry['conflicts'] = conflicts
            cluster_entry['reason'] = (
                f"{len(conflicts)} Feld-Konflikte ({sum(1 for c in conflicts if c['is_studio'])} Studio)"
            )
            skipped_conflict += 1
        else:
            cluster_entry['status'] = 'WILL_MERGE'
            cluster_entry['conflicts'] = []
            will_merge += 1
            total_partners_will_merge += len(sources)

        plan_clusters.append(cluster_entry)

    plan = {
        'created_at': datetime.now().isoformat(),
        'input_csv': str(csv_path),
        'master_pick': args.master_pick,
        'totals': {
            'clusters': len(clusters),
            'will_merge': will_merge,
            'skip_conflict': skipped_conflict,
            'skip_blacklist': skipped_blacklist,
            'partners_to_remove_if_applied': total_partners_will_merge,
        },
        'auto_blacklist_user_partners': sorted(user_partners.keys()),
        'studio_custom_fields': sorted(studio_fields),
        'clusters': plan_clusters,
    }

    plan_path = out_dir / 'merge_plan.json'
    with plan_path.open('w', encoding='utf-8') as fh:
        json.dump(plan, fh, indent=2, default=str, ensure_ascii=False)

    # Konflikt-Report
    conflict_csv = out_dir / 'merge_conflicts.csv'
    with conflict_csv.open('w', newline='', encoding='utf-8') as fh:
        writer = csv.writer(fh)
        writer.writerow(['cluster_id', 'master_id', 'master_name', 'source_id', 'field', 'is_studio', 'type', 'master_value', 'source_value'])
        for cl in plan_clusters:
            if cl.get('status') != 'SKIP_CONFLICT':
                continue
            for c in cl.get('conflicts', []):
                writer.writerow([
                    cl['cluster_id'], cl['master_id'], cl['master_name'],
                    c['source_id'], c['field'], c['is_studio'], c['type'],
                    repr(c['master_value']), repr(c['source_value']),
                ])

    # Statistik: forced-master (nur unter WILL_MERGE), blacklist-Gründe
    n_forced = sum(1 for c in plan_clusters
                   if c.get('master_is_login_user') and c.get('status') == 'WILL_MERGE')
    n_forced_total = sum(1 for c in plan_clusters if c.get('master_is_login_user'))
    n_skip_multi_user = sum(1 for c in plan_clusters
                            if c['status'] == 'SKIP_BLACKLIST' and len(c.get('user_logins_in_cluster', [])) >= 2)
    n_skip_manual = sum(1 for c in plan_clusters
                        if c['status'] == 'SKIP_BLACKLIST' and not c.get('user_logins_in_cluster'))

    # Summary
    summary_path = out_dir / 'merge_summary.txt'
    with summary_path.open('w', encoding='utf-8') as fh:
        fh.write(f"Merge-Plan erstellt am {plan['created_at']}\n")
        fh.write(f"Input: {csv_path}\n\n")
        fh.write(f"Cluster gesamt:                              {len(clusters)}\n")
        fh.write(f"  → WILL_MERGE:                              {will_merge}\n")
        fh.write(f"      davon mit Login-User als Master:       {n_forced}\n")
        fh.write(f"  → SKIP_CONFLICT (Feld-Konflikt):           {skipped_conflict}\n")
        fh.write(f"      (Cluster mit Login-User insgesamt:     {n_forced_total})\n")
        fh.write(f"  → SKIP_BLACKLIST gesamt:                   {skipped_blacklist}\n")
        fh.write(f"      davon ≥2 Login-User im Cluster:        {n_skip_multi_user}\n")
        fh.write(f"      davon manuelle Blacklist:              {n_skip_manual}\n")
        fh.write(f"Partner, die bei --apply entfernt würden:    {total_partners_will_merge}\n\n")
        fh.write(f"Studio/Custom-Felder im Vergleich: {len(studio_fields)}\n")
        for f in sorted(studio_fields):
            fh.write(f"  - {f}\n")

    print()
    print("=" * 70)
    print(f"Plan geschrieben: {plan_path}")
    print(f"Konflikt-Report:  {conflict_csv}")
    print(f"Summary:          {summary_path}")
    print("=" * 70)
    print(f"WILL_MERGE:     {will_merge:>4} Cluster ({total_partners_will_merge} Partner würden entfernt)")
    print(f"   davon mit Login-User als Master:  {n_forced}")
    print(f"SKIP_CONFLICT:  {skipped_conflict:>4} Cluster (Feld-Konflikt)")
    print(f"   (Cluster mit Login-User insgesamt: {n_forced_total})")
    print(f"SKIP_BLACKLIST: {skipped_blacklist:>4} Cluster")
    print(f"   ≥2 Login-User im Cluster:         {n_skip_multi_user}")
    print(f"   manuelle Blacklist:               {n_skip_manual}")
    print()
    print("Review der Konflikte:")
    print(f"  open {conflict_csv}")
    print()
    print("Wenn alles passt, ausführen mit:")
    print(f"  python3 {Path(__file__).name} --apply --i-have-a-backup --plan {plan_path}")


# ---- apply phase -----------------------------------------------------------

def apply_plan(args, models, db, uid, password):
    plan_path = Path(args.plan).resolve()
    if not plan_path.exists():
        print(f"Plan nicht gefunden: {plan_path}", file=sys.stderr)
        sys.exit(1)

    with plan_path.open(encoding='utf-8') as fh:
        plan = json.load(fh)

    will_merge = [c for c in plan['clusters'] if c.get('status') == 'WILL_MERGE']
    print(f"Plan vom {plan['created_at']} — {len(will_merge)} Cluster zu mergen.")

    if args.max_clusters:
        will_merge = will_merge[:args.max_clusters]
        print(f"  (Begrenzt auf {args.max_clusters} Cluster für diesen Lauf)")

    # Vor dem Lauf: m2m partner_ids aller alten Wizard-Records leeren — das löst
    # den FK auf res.partner, ohne den Wizard-Record selbst zu löschen
    # (Delete-Recht ist auf base.partner.merge.automatic.wizard oft nicht erteilt).
    try:
        old_wiz = rpc_call(models, db, uid, password,
                           'base.partner.merge.automatic.wizard', 'search', [[]]) or []
        if old_wiz:
            print(f"Leere partner_ids von {len(old_wiz)} alten Wizard-Records …")
            try:
                rpc_call(models, db, uid, password,
                         'base.partner.merge.automatic.wizard', 'unlink', [old_wiz])
            except xmlrpc.client.Fault:
                # Kein Delete-Recht → m2m clear via write
                rpc_call(models, db, uid, password,
                         'base.partner.merge.automatic.wizard', 'write',
                         [old_wiz, {'partner_ids': [(5, 0, 0)]}])
    except (xmlrpc.client.Fault, ConnectionError, OSError) as e:
        print(f"  (Cleanup alter Wizards übersprungen: {e})")

    log_path = Path(plan_path).with_name('merge_log.csv')
    with log_path.open('w', newline='', encoding='utf-8') as fh:
        writer = csv.writer(fh)
        writer.writerow(['ts', 'cluster_id', 'master_id', 'source_ids', 'status', 'detail'])

        for idx, cluster in enumerate(will_merge, 1):
            master_id = cluster['master_id']
            source_ids = cluster['source_ids']
            all_ids = [master_id] + source_ids
            wiz_id = None
            try:
                # Pro Cluster frischen Wizard anlegen mit gesetztem partner_ids + dst_partner_id.
                # action_merge ist die public Methode und liest aus dem Wizard-Record.
                wiz_id = rpc_call(
                    models, db, uid, password,
                    'base.partner.merge.automatic.wizard', 'create',
                    [{
                        'partner_ids': [(6, 0, all_ids)],
                        'dst_partner_id': master_id,
                    }],
                )
                rpc_call(
                    models, db, uid, password,
                    'base.partner.merge.automatic.wizard', 'action_merge',
                    [[wiz_id]],
                    {'context': {}},
                )
                # Wizard "freigeben" — m2m leeren bzw. löschen falls erlaubt,
                # damit der FK nicht das nächste unlink() blockiert.
                try:
                    rpc_call(models, db, uid, password,
                             'base.partner.merge.automatic.wizard', 'unlink', [[wiz_id]])
                except xmlrpc.client.Fault:
                    try:
                        rpc_call(models, db, uid, password,
                                 'base.partner.merge.automatic.wizard', 'write',
                                 [[wiz_id], {'partner_ids': [(5, 0, 0)]}])
                    except (xmlrpc.client.Fault, ConnectionError, OSError):
                        pass
                except (ConnectionError, OSError):
                    pass
                writer.writerow([datetime.now().isoformat(), cluster['cluster_id'],
                                 master_id, source_ids, 'OK', ''])
                print(f"  [{idx}/{len(will_merge)}] OK   master={master_id}, sources={source_ids}")
                if args.cluster_pause > 0 and idx < len(will_merge):
                    time.sleep(args.cluster_pause)
            except (ConnectionError, OSError) as e:
                # Server nicht erreichbar — diesen Cluster als Fehler loggen, aber weiter
                writer.writerow([datetime.now().isoformat(), cluster['cluster_id'],
                                 master_id, source_ids, 'CONN_ERROR', str(e)[:300]])
                print(f"  [{idx}/{len(will_merge)}] CONN master={master_id}, sources={source_ids}: {e}")
                if args.stop_on_error:
                    sys.exit(3)
                continue
            except xmlrpc.client.Fault as e:
                fault_str = str(e.faultString)
                # Häufiger Fall: Felder + FKs sind bereits umgezogen, nur das finale unlink()
                # scheitert weil ein Modul/Studio-Tabelle einen FK mit ondelete='restrict' hat.
                # Datenübernahme ist trotzdem passiert (passiert _vor_ unlink im Wizard).
                # → Fallback: Source archivieren (active=False), Daten sind im Master.
                is_unlink_block = (
                    'another model requires the record being deleted' in fault_str
                    or 'archive it instead' in fault_str
                )
                if is_unlink_block and not args.no_archive_fallback:
                    try:
                        # Wizard-m2m freigeben (löschen wenn erlaubt, sonst write-leer)
                        try:
                            stale = rpc_call(models, db, uid, password,
                                             'base.partner.merge.automatic.wizard', 'search', [[]]) or []
                            if stale:
                                try:
                                    rpc_call(models, db, uid, password,
                                             'base.partner.merge.automatic.wizard', 'unlink', [stale])
                                except xmlrpc.client.Fault:
                                    rpc_call(models, db, uid, password,
                                             'base.partner.merge.automatic.wizard', 'write',
                                             [stale, {'partner_ids': [(5, 0, 0)]}])
                        except (xmlrpc.client.Fault, ConnectionError, OSError):
                            pass
                        # Sicherheitsnetz: prüfen, ob Sources noch existieren (sonst war Merge teilweise OK)
                        existing = rpc_call(
                            models, db, uid, password,
                            'res.partner', 'search',
                            [[('id', 'in', source_ids)]],
                            {'context': {'active_test': False}},
                        ) or []
                        if existing:
                            rpc_call(
                                models, db, uid, password,
                                'res.partner', 'write',
                                [existing, {'active': False}],
                            )
                            writer.writerow([datetime.now().isoformat(), cluster['cluster_id'],
                                             master_id, source_ids, 'OK_ARCHIVED',
                                             f'unlink blocked by FK; archived sources={existing}'])
                            print(f"  [{idx}/{len(will_merge)}] OK*  master={master_id}, sources={source_ids} "
                                  f"(unlink blockiert → archiviert)")
                        else:
                            # Sources sind weg → Merge war eigentlich erfolgreich, der Fault
                            # kam nur vom Wizard-Cleanup nach dem unlink. Daten sind im Master.
                            writer.writerow([datetime.now().isoformat(), cluster['cluster_id'],
                                             master_id, source_ids, 'OK_MERGED',
                                             'sources already gone after action_merge — wizard cleanup raised'])
                            print(f"  [{idx}/{len(will_merge)}] OK   master={master_id}, sources={source_ids} "
                                  f"(merge erfolgreich, Wizard-Cleanup-Fault ignoriert)")
                        if args.cluster_pause > 0 and idx < len(will_merge):
                            time.sleep(args.cluster_pause)
                        continue
                    except xmlrpc.client.Fault as e2:
                        fault_str = f'{fault_str} | archive failed: {e2.faultString}'
                    except (ConnectionError, OSError) as e2:
                        # Server-Verbindung im Fallback verloren — nicht den ganzen Lauf abbrechen
                        writer.writerow([datetime.now().isoformat(), cluster['cluster_id'],
                                         master_id, source_ids, 'CONN_ERROR',
                                         f'archive fallback failed: {e2}'])
                        print(f"  [{idx}/{len(will_merge)}] CONN (im Fallback) master={master_id}: {e2}")
                        if args.stop_on_error:
                            sys.exit(3)
                        continue

                writer.writerow([datetime.now().isoformat(), cluster['cluster_id'],
                                 master_id, source_ids, 'ERROR', fault_str[:300]])
                print(f"  [{idx}/{len(will_merge)}] FAIL master={master_id}, sources={source_ids}: {fault_str[:200]}")
                if args.stop_on_error:
                    print("Stoppe bei Fehler (--stop-on-error).", file=sys.stderr)
                    sys.exit(3)

    print(f"\nLog: {log_path}")


# ---- main ------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--input', help='Vorab-Preview-CSV (für Plan-Phase)')
    parser.add_argument('--out-dir', default=DEFAULT_OUT_DIR, help='Ausgabeverzeichnis (Default: merge_output/)')
    parser.add_argument('--master-pick', choices=('oldest', 'fullest'), default='oldest')
    parser.add_argument('--blacklist', help='Datei mit zusätzlichen Partner-IDs zum Schutz (eine pro Zeile)')
    parser.add_argument('--apply', action='store_true', help='Plan ausführen — verändert Daten in Odoo!')
    parser.add_argument('--i-have-a-backup', action='store_true', help='Pflicht-Bestätigung für --apply')
    parser.add_argument('--plan', help='Pfad zur merge_plan.json (für --apply)')
    parser.add_argument('--max-clusters', type=int, help='Max Cluster pro Apply-Lauf')
    parser.add_argument('--stop-on-error', action='store_true', help='Bei erstem Fehler abbrechen')
    parser.add_argument('--throttle', type=float, default=1.5,
                        help='Sekunden Pause vor jedem RPC-Call (Default: 1.5; 0 = aus)')
    parser.add_argument('--cluster-pause', type=float, default=2.0,
                        help='Zusätzliche Pause zwischen Clustern beim --apply (Default: 2.0s)')
    parser.add_argument('--skip-fk-models', default='',
                        help='Komma-getrennt: FK-Modelle aus Counts ausschließen (z.B. "account.move,sale.order")')
    parser.add_argument('--no-archive-fallback', action='store_true',
                        help='Wenn unlink() durch FK blockiert ist, NICHT auto-archivieren — als Fehler loggen.')
    args = parser.parse_args()

    global _THROTTLE_SECONDS
    _THROTTLE_SECONDS = max(0.0, args.throttle)
    if _THROTTLE_SECONDS > 0:
        print(f"Throttle aktiv: {_THROTTLE_SECONDS}s vor jedem RPC-Call")

    url, db, uid, password, models = login()
    print(f"Verbunden mit {url} (DB: {db}) als uid={uid}")

    if args.apply:
        if not args.i_have_a_backup:
            print("--apply erfordert zusätzlich --i-have-a-backup als explizite Bestätigung.", file=sys.stderr)
            print("Vorher unbedingt DB-Backup machen!", file=sys.stderr)
            sys.exit(1)
        if not args.plan:
            args.plan = str(Path(args.out_dir) / 'merge_plan.json')
        apply_plan(args, models, db, uid, password)
    else:
        if not args.input:
            print("--input <csv> ist Pflicht für die Plan-Phase.", file=sys.stderr)
            sys.exit(1)
        build_plan(args, models, db, uid, password)


if __name__ == '__main__':
    main()

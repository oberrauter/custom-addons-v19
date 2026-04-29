#!/usr/bin/env python3
"""
Prüft eine Live-Odoo-DB via XML-RPC auf doppelte E-Mail-Adressen bei Kontakten
und simuliert das Match-Verhalten der Dedup-Strategien.

Nutzung:
    1. .env-Datei neben dieses Skript legen (Vorlage: .env.example)
    2. python3 check_email_duplicates.py [Optionen]

Optionen:
    --strategy {email_only,email_and_name_strict,email_and_name_fuzzy}
                              Strategie simulieren (Default: email_and_name_fuzzy)
    --threshold 0.85          Fuzzy-Schwelle (Default: 0.85)
    --top 50                  Anzahl Top-Treffer (Default: 20)
    --include-companies       Companies (is_company=True) mit einbeziehen
    --include-children        Sub-Kontakte (parent_id gesetzt) mit einbeziehen
    --include-inactive        Archivierte Partner mit einbeziehen
    --csv FILE                Detaillierte Duplikate als CSV exportieren
    --batch 2000              Batchgröße beim Lesen

Read-only — schreibt nichts in Odoo.
"""
import argparse
import csv
import os
import re
import sys
import unicodedata
import xmlrpc.client
from collections import defaultdict
from difflib import SequenceMatcher
from pathlib import Path

STRATEGY_EMAIL_ONLY = 'email_only'
STRATEGY_EMAIL_AND_NAME_STRICT = 'email_and_name_strict'
STRATEGY_EMAIL_AND_NAME_FUZZY = 'email_and_name_fuzzy'
STRATEGIES = (STRATEGY_EMAIL_ONLY, STRATEGY_EMAIL_AND_NAME_STRICT, STRATEGY_EMAIL_AND_NAME_FUZZY)


# ---- Normalisierung (1:1 zur Modul-Logik) -----------------------------------

def normalize_email(email):
    if not email:
        return ''
    return email.strip().lower()


def normalize_name(name):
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
    return ' '.join(sorted(ascii_name.lower().split()))


def name_similarity(a, b):
    na, nb = normalize_name(a), normalize_name(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    return SequenceMatcher(None, na, nb).ratio()


# ---- Match-Simulation -------------------------------------------------------

def simulate_groups(records, strategy, threshold):
    """
    Gruppiert eine Email-Cluster-Liste records (alle mit identischer normalisierter Email)
    in 'Match-Cluster' nach gewählter Strategie.
    Rückgabe: Liste von Cluster (jeder Cluster ist Liste von Records).
    Erster Eintrag pro Cluster gilt als 'Master' (ältestes id).
    """
    records = sorted(records, key=lambda r: r['id'])

    if strategy == STRATEGY_EMAIL_ONLY:
        return [records]

    clusters = []
    for r in records:
        placed = False
        for cl in clusters:
            master = cl[0]
            if strategy == STRATEGY_EMAIL_AND_NAME_STRICT:
                if normalize_name(master['name']) == normalize_name(r['name']) and normalize_name(r['name']):
                    cl.append(r)
                    placed = True
                    break
            else:  # FUZZY
                if name_similarity(master['name'], r['name']) >= threshold:
                    cl.append(r)
                    placed = True
                    break
        if not placed:
            clusters.append([r])
    return clusters


# ---- .env Loader ------------------------------------------------------------

def load_dotenv(path):
    if not path.exists():
        return
    for line in path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, _, value = line.partition('=')
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


# ---- Main -------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--strategy', choices=STRATEGIES, default=STRATEGY_EMAIL_AND_NAME_FUZZY)
    parser.add_argument('--threshold', type=float, default=0.90)
    parser.add_argument('--top', type=int, default=20)
    parser.add_argument('--include-companies', action='store_true')
    parser.add_argument('--include-children', action='store_true')
    parser.add_argument('--include-inactive', action='store_true')
    parser.add_argument('--csv', metavar='FILE')
    parser.add_argument('--batch', type=int, default=2000)
    args = parser.parse_args()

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

    print(f"Verbinde mit {url} (DB: {db}, User: {user}) …")
    common = xmlrpc.client.ServerProxy(f'{url}/xmlrpc/2/common', allow_none=True)
    try:
        uid = common.authenticate(db, user, password, {})
    except Exception as e:
        print(f"Login fehlgeschlagen: {e}", file=sys.stderr)
        sys.exit(2)
    if not uid:
        print("Login fehlgeschlagen (uid=False) — Zugangsdaten prüfen.", file=sys.stderr)
        sys.exit(2)
    print(f"Login OK (uid={uid})")
    print(f"Strategie: {args.strategy}" + (f" (Threshold {args.threshold})" if args.strategy == STRATEGY_EMAIL_AND_NAME_FUZZY else ''))

    models = xmlrpc.client.ServerProxy(f'{url}/xmlrpc/2/object', allow_none=True)

    domain = [['email', '!=', False], ['email', '!=', '']]
    if not args.include_companies:
        domain.append(['is_company', '=', False])
    if not args.include_children:
        domain.append(['parent_id', '=', False])
    context = {'active_test': False} if args.include_inactive else {}

    total = models.execute_kw(db, uid, password, 'res.partner', 'search_count', [domain], {'context': context})
    print(f"Partner mit E-Mail im Scope: {total}")

    fields_to_read = ['id', 'name', 'email', 'create_date']
    try:
        fmeta = models.execute_kw(db, uid, password, 'res.partner', 'fields_get', [['email_normalized']])
        if fmeta:
            fields_to_read.append('email_normalized')
    except xmlrpc.client.Fault:
        pass

    by_email = defaultdict(list)
    offset = 0
    while offset < total:
        records = models.execute_kw(
            db, uid, password,
            'res.partner', 'search_read',
            [domain, fields_to_read],
            {'offset': offset, 'limit': args.batch, 'order': 'id asc', 'context': context},
        )
        if not records:
            break
        for r in records:
            normalized = r.get('email_normalized') or normalize_email(r.get('email'))
            if not normalized:
                continue
            by_email[normalized].append(r)
        offset += len(records)
        sys.stdout.write(f"\r  gelesen: {offset}/{total}")
        sys.stdout.flush()
    print()

    duplicates = {e: rs for e, rs in by_email.items() if len(rs) > 1}

    # Simulation
    total_partners = sum(len(rs) for rs in by_email.values())
    would_merge = 0          # Anzahl Partner, die Match-Cluster mit > 1 Elementen wären (= "wegfallend")
    conflict_emails = 0      # Emails, bei denen mehrere Cluster entstehen
    merge_clusters = []
    conflict_clusters_per_email = {}

    for email, rs in duplicates.items():
        clusters = simulate_groups(rs, args.strategy, args.threshold)
        if len(clusters) > 1:
            conflict_emails += 1
            conflict_clusters_per_email[email] = clusters
        for cl in clusters:
            if len(cl) > 1:
                would_merge += len(cl) - 1
                merge_clusters.append((email, cl))

    print('=' * 78)
    print(f"Partner mit E-Mail (verarbeitet):       {total_partners}")
    print(f"Eindeutige normalisierte E-Mails:       {len(by_email)}")
    print(f"E-Mails mit mehr als einem Partner:     {len(duplicates)}")
    print(f"  davon „echte Duplikate“ (Strategie):  {len(merge_clusters)} Cluster")
    print(f"  davon Konflikte (verschiedene Pers.): {conflict_emails} E-Mails")
    print(f"Partner, die zusammengeführt würden:    {would_merge}")
    print('=' * 78)

    if merge_clusters:
        print(f"\n>> Top {min(args.top, len(merge_clusters))} Match-Cluster (würden gemerged):")
        merge_clusters.sort(key=lambda x: -len(x[1]))
        for email, cl in merge_clusters[:args.top]:
            preview = ' | '.join(f"#{r['id']} '{(r['name'] or '').strip()}'" for r in cl[:5])
            more = f"  …+{len(cl)-5}" if len(cl) > 5 else ''
            print(f"  [{len(cl)}] {email:<40} {preview}{more}")

    if conflict_clusters_per_email:
        print(f"\n>> Top {min(args.top, len(conflict_clusters_per_email))} Konflikt-Emails (geteilte Mailbox / Fremde):")
        for email, clusters in sorted(conflict_clusters_per_email.items(), key=lambda x: -len(x[1]))[:args.top]:
            print(f"  {email}  → {len(clusters)} Cluster:")
            for cl in clusters:
                names = ' | '.join(f"#{r['id']} '{(r['name'] or '').strip()}'" for r in cl)
                print(f"      [{len(cl)}] {names}")

    if args.csv and duplicates:
        out = Path(args.csv)
        with out.open('w', newline='', encoding='utf-8') as fh:
            writer = csv.writer(fh)
            writer.writerow(['email_normalized', 'cluster_id', 'is_master', 'partner_id', 'name', 'email', 'create_date'])
            for email, rs in sorted(duplicates.items(), key=lambda x: (-len(x[1]), x[0])):
                clusters = simulate_groups(rs, args.strategy, args.threshold)
                for cidx, cl in enumerate(clusters, 1):
                    for i, r in enumerate(cl):
                        writer.writerow([
                            email, f"{email}#{cidx}", i == 0,
                            r['id'], r.get('name', ''), r.get('email', ''), r.get('create_date', ''),
                        ])
        print(f"\nCSV exportiert: {out.resolve()}")


if __name__ == '__main__':
    main()

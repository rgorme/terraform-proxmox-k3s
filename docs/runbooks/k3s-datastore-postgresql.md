# Runbook: k3s-datastore til Patroni, og `.16` som VIP på masters

Mål: `k3s-support` (VM 100 på prox01, `192.168.1.16`) er ikke længere et single
point of failure.

- **Fase A:** k3s' datastore flyttes fra MariaDB på `.16` til PostgreSQL-klyngen
  (Patroni, VIP `.60`). Den tåler, at en hvilken som helst Proxmox-node er nede,
  replikerer synkront og bliver backet op af pgBackRest.
- **Fase B:** adressen `.16` flyttes fra `k3s-support` til en keepalived-VIP på de
  to masters, og `k3s-support` lukkes.

Gør dette før fase 2 i [proxmox-rolling-upgrade.md](proxmox-rolling-upgrade.md).
Bagefter giver genstart af prox01 ikke længere nedetid på k3s-API'et.

## Udgangspunkt (2026-12-04)

- **Datastore:** MariaDB 10.11 på `k3s-support`, database `k3s`, tabel `kine`:
  ca. 7.000 rækker og 85 MB. Den bliver ikke backet op nogen steder.
- **k3s v1.36.2+k3s1 bruger kine v0.16.1.** Skemaet herunder er kine v0.16.1's
  PostgreSQL-skema (`pkg/drivers/pgsql/pgsql.go`). kine opretter ingen triggers eller
  funktioner, kun tabellen og indekserne.
- **nginx på `.16`:**
  - `6443` går videre til .17/.18.
  - `443` går videre til et upstream på port 80 på masters og workers (fejlkonfigureret,
    og ingen listener på 80). Ingress går i dag via MetalLB.
  - Ved tjekket var der ingen etablerede forbindelser til hverken 6443 eller 443,
    kun MySQL fra de to masters.
- **Agenterne bruger ikke `.16`.** `k3s-agent-load-balancer.json` på workers har
  `ServerURL: https://192.168.1.16:6443` og `ServerAddresses` .17 og .18. Agenterne
  forbinder direkte til masters; `.16` bruges kun, når en ny node melder sig ind, og
  som fallback.
- **Patroni:**
  - VIP `.60`, `synchronous_mode: true`, `max_connections: 200`.
  - pg_hba tillader allerede LAN'et med scram-sha-256, så Patroni-konfigurationen
    skal ikke ændres.
  - Postgres-containerne bruger ca. 350 MB af 2 GB RAM og har 31 GB fri disk.

---

## Fase A: datastore til PostgreSQL

API'et er nede i ca. 10–15 minutter under skiftet. Pods kører videre, men intet
kan schedules eller ændres imens.

### A0. Forberedelse (ingen nedetid)

- [ ] Ingen k3s- eller Proxmox-opgradering i gang. Ingen k3s-PR merges i dag.
- [ ] Backup af MariaDB på `.16`, kopieret væk fra prox01:
      `sudo mysqldump --single-transaction --all-databases | gzip > /root/k3s-datastore-$(date +%F).sql.gz`
- [ ] Generér en URL-sikker adgangskode (`openssl rand -hex 24`), og læg den i Bitwarden.
- [ ] Opret rolle og database (som `postgres` via VIP'en):

      psql -h 192.168.1.60 -U postgres
      CREATE ROLE k3s LOGIN PASSWORD '<adgangskode>';
      CREATE DATABASE k3s OWNER k3s;

- [ ] Opret skemaet som `k3s` (kine v0.16.1). Så ejer `k3s` tabellen, og kine finder
      den færdig ved første start:

      psql "postgres://k3s:<adgangskode>@192.168.1.60:5432/k3s"
      CREATE TABLE kine (
        id BIGSERIAL PRIMARY KEY,
        name text COLLATE "C",
        created INTEGER,
        deleted INTEGER,
        create_revision BIGINT,
        prev_revision BIGINT,
        lease INTEGER,
        value bytea,
        old_value bytea
      );
      CREATE INDEX kine_name_index ON kine (name);
      CREATE INDEX kine_name_id_index ON kine (name,id);
      CREATE INDEX kine_id_deleted_index ON kine (id,deleted);
      CREATE INDEX kine_prev_revision_index ON kine (prev_revision);
      CREATE UNIQUE INDEX kine_name_prev_revision_uindex ON kine (name, prev_revision);
      CREATE INDEX kine_list_query_index ON kine (name, id DESC, deleted);

- [ ] Installér `postgresql-client` på `.16` (`sudo apt install postgresql-client`), og
      læg DSN'en i root's miljø til resten af runbooken:
      `export DSN='postgres://k3s:<adgangskode>@192.168.1.60:5432/k3s'`
- [ ] **Generalprøve** med k3s kørende: kør A1 trin 2–4 uden at stoppe k3s. Det
      tester kopien og verificeringen og viser, hvor lang tid det tager. Fordi k3s
      skriver imens, kan checksummerne afvige, men rækkeantallet skal være tæt på.
      Tøm tabellen bagefter: `psql "$DSN" -c 'TRUNCATE kine RESTART IDENTITY'`

### A1. Skift (API'et er nede)

Kommandoerne til `.16` køres som root (`sudo -i`).

1. **Stop k3s på begge masters**, og tjek at der ikke længere skrives til MariaDB:

       ssh k3s@192.168.1.17 sudo systemctl stop k3s
       ssh k3s@192.168.1.18 sudo systemctl stop k3s
       # på .16: skal være tom
       ss -Htn state established "( sport = :3306 )"

2. **Eksportér** fra MariaDB. Navne og værdier som hex, så intet skal escapes:

       mysql -N -B k3s -e "SELECT id, HEX(name), created, deleted, create_revision,
         prev_revision, lease, HEX(value), HEX(old_value) FROM kine ORDER BY id" > /root/kine.tsv

3. **Importér** til PostgreSQL i én transaktion, med samme id'er og revisioner:

       psql "$DSN" <<'SQL'
       \set ON_ERROR_STOP on
       BEGIN;
       CREATE TEMP TABLE kine_import (id bigint, name text, created int, deleted int,
         create_revision bigint, prev_revision bigint, lease int, value text, old_value text);
       \copy kine_import FROM '/root/kine.tsv' WITH (FORMAT text, NULL 'NULL')
       INSERT INTO kine
         SELECT id, convert_from(decode(name, 'hex'), 'UTF8'), created, deleted,
                create_revision, prev_revision, lease, decode(value, 'hex'), decode(old_value, 'hex')
         FROM kine_import ORDER BY id;
       SELECT setval('kine_id_seq', (SELECT max(id) FROM kine));
       COMMIT;
       ANALYZE kine;
       SQL

4. **Verificér**, at dataene er identiske. Eksportér tilbage i samme format og sammenlign:

       psql "$DSN" -c "\copy (SELECT id, upper(encode(convert_to(name, 'UTF8'), 'hex')), created,
         deleted, create_revision, prev_revision, lease, upper(encode(value, 'hex')),
         upper(encode(old_value, 'hex')) FROM kine ORDER BY id)
         TO '/root/kine-pg.tsv' WITH (FORMAT text, NULL 'NULL')"
       sha256sum /root/kine.tsv /root/kine-pg.tsv   # skal være ens

   **Er de ikke ens, så stop her:** start k3s igen på begge masters (den gamle
   konfiguration peger stadig på MariaDB), og find årsagen.

5. **Skift endpoint i vault** (`ansible-vault edit ansible/secrets.yml`):
   `k3s_datastore_endpoint: "postgres://k3s:<adgangskode>@192.168.1.60:5432/k3s"`

   Kør først playbooken efter trin 4. Starter k3s mod en tom database, opretter den
   en ny, tom klyngetilstand, og kubelets begynder så at slette pods, som API'et
   ikke kender.

6. **Start master-0 på PostgreSQL:**
   `ansible-playbook setup-k3s.yml --limit k3s-master-0 --ask-vault-pass`
   (konfigurationen ændres, og handleren starter k3s).
   - `sudo journalctl -u k3s -n 100` på .17: ingen fejl om databasen.
   - `kubectl --server=https://192.168.1.17:6443 get nodes`: alle seks noder, alle Ready.
   - `kubectl get pods -A`: ingen nye fejl, og ingen pods slettes eller genstartes i bølger.
7. **Master-1:** `ansible-playbook setup-k3s.yml --limit k3s-master-1 --ask-vault-pass`,
   samme tjek mod `.18`.
8. **Stop MariaDB**, så intet kan skrive til den ved en fejl. Dataene bliver liggende
   til rollback: `systemctl disable --now mariadb` på `.16`.

### A2. Efter

- [ ] Argo CD: alle apps Synced og Healthy. Ingen alarmer.
- [ ] Failover-test på et roligt tidspunkt: `patronictl switchover`. `kubectl get nodes`
      skal virke igen efter få sekunder. Ved en uplanlagt failover kan det tage op til
      ca. 30 sekunder (`ttl: 30`). Pods mærker det ikke.
- [ ] Efter en uge: tjek at pgBackRest-repoet på pg-witness ikke vokser unormalt
      (kine skriver hele tiden og kompakterer selv).

### Rollback

Kun hvis k3s ikke kan starte på PostgreSQL, eller hvis noget tydeligvis mangler
lige efter skiftet:

1. Stop k3s på begge masters.
2. Sæt `k3s_datastore_endpoint` tilbage til MySQL-DSN'en i vault.
3. `systemctl enable --now mariadb` på `.16`.
4. Kør playbooken på masters én ad gangen.

Alt, der er ændret efter skiftet, er så tabt for API'et. Har klyngen kørt på
PostgreSQL i flere timer, er det mere sikkert at rette fejlen frem end at rulle tilbage.

---

## Fase B: `.16` som VIP på masters

`.16` beholdes som adresse, men flyttes til keepalived på masters. Så skal hverken
agenternes `server:`, certifikaterne (`tls-san`) eller kubeconfigs ændres.

### B0. Før

- [ ] Fase A har kørt stabilt i mindst et par dage.
- [ ] Tjek, at API-certifikatet allerede har `.16`:
      `openssl s_client -connect 192.168.1.17:6443 </dev/null 2>/dev/null | openssl x509 -noout -ext subjectAltName`
- [ ] Tjek, at intet bruger `.16`'s port 80/443:
  - Ingen port forwards til `.16` i routeren.
  - Slå logning til i `stream`-blokken i nginx i 2–3 dage, og se at loggen forbliver tom:
    `log_format basic '$remote_addr [$time_local] $server_port $status';`
    og `access_log /var/log/nginx/stream.log basic;`

### B1. keepalived på masters (Ansible, egen PR)

Samme mønster som `roles/patroni/templates/keepalived.conf.j2`:

- **Opsætning:** unicast mellem .17 og .18 på `eth0`, med eget `virtual_router_id`
  (fx 16; Patroni bruger 60).
- **Sundhedstjek:** et lille script, der kræver HTTP 401 fra `https://127.0.0.1:6443/healthz`
  (samme tjek som playbooken). Så holder kun en master med et kørende API'et VIP'en.
- **Udrul med keepalived stoppet og disabled.** Så længe `k3s-support` har `.16`,
  ville to maskiner ellers svare på samme adresse.

### B2. Skift (få sekunder uden `.16`)

1. `qm shutdown 100` på prox01, og `qm set 100 --onboot 0`.
2. `systemctl enable --now keepalived` på begge masters.
3. Tjek: `curl -k https://192.168.1.16:6443/healthz` giver 401, og `ip -br a` viser
   `.16` på én af masters.
4. Failover-test: stop keepalived på den master, der har VIP'en. Adressen skal flytte
   sig, og `kubectl get nodes` skal virke via `.16`. Start keepalived igen.

### B3. Oprydning (efter en uge)

- Terraform: fjern `support_node.tf` og `depends_on` på `proxmox_vm_qemu.k3s-support`
  i master- og worker-filerne. `terraform plan` må kun vise, at `k3s-support` og dens
  `macaddress` slettes.
- Opdatér README, `secrets.yml.example` (PostgreSQL-DSN), cluster-memory og
  Proxmox-runbooken (prox01 giver ikke længere nedetid på API'et).

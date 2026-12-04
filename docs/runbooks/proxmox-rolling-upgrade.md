# Runbook: rolling upgrade af Proxmox (8.4 → 9)

Mål: alle tre noder på Proxmox VE 9, én node ad gangen, uden at miste quorum,
data eller mere end et par minutters nedetid på enkelte tjenester.

## Udgangspunkt (2026-12-04)

| Node   | PVE    | Kernel        | Oppe     | Ventende pakker |
|--------|--------|---------------|----------|-----------------|
| prox01 | 8.4.5  | 6.8.12-13-pve | 15 uger  | ca. 195         |
| prox02 | 8.4.5  | 6.8.12-13-pve | 15 uger  | ca. 195         |
| prox03 | 8.4.21 | 6.8.12-43-pve | 3 uger   | 8               |

- **Proxmox VE 8 er end-of-life** (august 2026, samme tid som Debian 12's
  almindelige support). Der kommer ingen sikkerhedsrettelser til PVE 8 mere.
- **Der findes ingen vzdump-jobs** (`/etc/pve/jobs.cfg` findes ikke), og k3s'
  MySQL-datastore på `.16` bliver ikke dumpet nogen steder.
- Ceph er kun installeret som klient (`ceph-common`); der er ingen Ceph-klynge.
- Ingen Proxmox HA-ressourcer og ingen delt storage: VM'er kan ikke live-migreres,
  og prox01/prox02 har heller ikke RAM til det (14–15 af 16 GB brugt).
  "Rolling" betyder derfor: gæsterne på en node lukkes ned, og noden genstartes.

| Node   | Gæster                                                                 |
|--------|------------------------------------------------------------------------|
| prox01 | k3s-master-0, k3s-worker-0, **k3s-support (.16: k3s API-LB + MySQL)**, powerdns02, pg-witness |
| prox02 | k3s-master-1, k3s-worker-1, pg01, powerdns01 (postgres-lxc 200 er stoppet) |
| prox03 | k3s-worker-2, k3s-worker-3, pg02, soc-agent                            |

Alle kørende gæster har `onboot: 1`.

**Rækkefølge: prox02 → prox03 → prox01.**

- **prox02** er mest redundant: den anden master, pg-witness og powerdns02 kører
  videre. Den har også flest ventende pakker, så det store spring testes på den
  node, hvor det betyder mindst.
- **prox03** har to workers, se trin C.
- **prox01** til sidst: `.16` ligger der, så k3s-API'et er nede, mens den genstarter.

---

## Fase 0: Forudsætninger (én gang)

- [ ] **Helst først:** [k3s-datastore-postgresql.md](k3s-datastore-postgresql.md).
      Så ligger datastoren i Patroni (med backup), `.16` er en VIP på masters, og
      trin D herunder giver ikke nedetid på k3s-API'et. Fase 1 (patch til nyeste 8.4)
      kan godt komme før.
- [ ] **Konsoladgang** (skærm og tastatur) til mindst den node, der opgraderes.
      Hver node har ét netkort; hvis navnet skifter efter en kerneopgradering,
      er noden kun til at nå fysisk.
- [ ] **Backup af k3s' datastore** (hele klyngens tilstand), på `.16`:
      `sudo mysqldump --single-transaction --all-databases | gzip > /root/k3s-datastore-$(date +%F).sql.gz`
      og kopiér den væk fra prox01 (fx `scp` til Mac'en).
- [ ] **vzdump af k3s-support** (VM 100) på prox01:
      `vzdump 100 --storage local --mode snapshot --compress zstd`, og kopiér
      arkivet fra `/var/lib/vz/dump/` til prox02.
- [ ] Longhorn-backups er friske (`LonghornBackupTooOld` er stille), og pgBackRest
      har en backup fra det seneste døgn (`pgbackrest info` på pg-witness).
- [ ] Ingen k3s-opgradering i gang, og **merge ingen k3s-PR fra Renovate**, mens
      Proxmox opgraderes. system-upgrade-controller drainer også workers, og to
      drains på én gang kan der ikke være plads til.
- [ ] Ingen alarmer fyrer (`WorkerHeadroomNMinus1` skal især være stille).

Masters, workers, PowerDNS og Patroni-noderne kan genskabes med Terraform og
Ansible, og deres data ligger i Longhorn (backup) og PostgreSQL (pgBackRest).
Derfor er kun `.16` med i vzdump.

---

## Fase 1: Nyeste 8.4 på alle noder

`pve8to9` forudsætter, at noden kører de nyeste 8.4-pakker. Det er også de
sikkerhedsrettelser, der er kommet, siden prox01/prox02 sidst blev opdateret.

Kør **"Procedure pr. node"** herunder med opgraderingstrinnet
`apt update && apt full-upgrade` for prox02, derefter prox03, derefter prox01.
Alle tre noder skal køre samme 8.4-version (`pveversion`), før fase 2 begynder.

## Fase 2: 8.4 → 9

For hver node, i samme rækkefølge, samme procedure med dette opgraderingstrin:

1. `pve8to9 --full` uden FAILURES. Ret advarsler, eller beslut bevidst at ignorere dem.
2. Følg Proxmox' officielle guide "Upgrade from 8 to 9" (wiki) for at skifte
   apt-kilderne fra bookworm til trixie, inklusive `pve-no-subscription` og den
   ubrugte `ceph.list`.
3. `apt update && apt full-upgrade`, og svar på konfigurationsfil-spørgsmål som
   guiden anbefaler.
4. Kør `pve8to9 --full` igen før genstart.

En klynge med blandet 8.4 og 9 er understøttet, men kun midlertidigt. Lav ingen
klyngeændringer (nye gæster, storage, netværk), før alle tre noder er på 9, og
hav så kort tid som muligt mellem noderne (helst samme dag).

---

## Procedure pr. node

prox01 nås direkte fra Mac'en via `ssh -J root@192.168.1.3 root@192.168.1.2`
(Wi-Fi-spøgelset på `.2`, se cluster-memory).

### A. Før (alle noder)

- [ ] `pvecm status`: `Quorate: Yes`, 3 stemmer
- [ ] `kubectl get nodes`: alle Ready, ingen cordoned
- [ ] `kubectl -n longhorn-system get volumes.longhorn.io`: alle `healthy`
- [ ] `patronictl list` (på pg01 eller pg02): én leader, én `streaming` replica, lag 0
- [ ] Argo CD: alle apps Synced og Healthy

### B. prox02

- [ ] Er pg01 leader? Så skift først: `patronictl switchover --candidate pg02`
- [ ] `kubectl cordon k3s-master-1`
- [ ] `kubectl drain k3s-worker-1 --ignore-daemonsets --delete-emptydir-data --timeout=20m`
      (der er plads på de tre andre workers, så længe `WorkerHeadroomNMinus1` er stille)
- [ ] Opgradér (fase 1 eller 2), derefter `reboot`
- [ ] Efter genstart: `kubectl uncordon k3s-master-1 k3s-worker-1`

### C. prox03 (to workers)

Begge workers forsvinder på én gang, og de to tilbageværende workers kan ikke rumme
alt (ca. 10 GiB i brug mod 10,4 GiB allokerbart). Derfor drainer vi ikke. I stedet
flyttes kun de pods, der ikke må være nede, og resten er nede i de få minutter,
genstarten tager.

- [ ] Er pg02 leader? Så skift: `patronictl switchover --candidate pg01`
- [ ] `kubectl cordon k3s-worker-2 k3s-worker-3`
- [ ] Se hvad der kører dér:
      `kubectl get pods -A -o wide --field-selector spec.nodeName=k3s-worker-2` (og worker-3)
- [ ] Flyt de pods, der skal være oppe, og som enten kun har én replika
      (Home Assistant, Authentiks RADIUS-outpost) eller har alle replikaer på
      worker-2/3 (tjek ingress-nginx, argocd-server og authentik-server, der har 2):
      `kubectl -n <ns> delete pod <pod>`, så de starter på worker-0/1. Longhorn har
      en replika af hver volume på worker-0 og worker-1 (streng zone-spredning).
- [ ] Opgradér, derefter `reboot`. Hold genstarten under 5 minutter; efter 5 minutter
      som NotReady begynder Kubernetes at flytte de resterende pods, og der er ikke
      plads til dem alle.
- [ ] Efter genstart: `kubectl uncordon k3s-worker-2 k3s-worker-3`
- [ ] soc-agent: et watch-ping kan mangle i healthchecks.io (45 min grace, det er normalt)

### D. prox01 (`.16`)

Mens prox01 genstarter, er k3s-API'et nede (begge masters bruger datastore og
load balancer på `.16`). Pods kører videre, men intet kan schedules, og `kubectl`
virker ikke.

- [ ] Frisk datastore-dump som i fase 0
- [ ] `kubectl cordon k3s-master-0`
- [ ] `kubectl drain k3s-worker-0 --ignore-daemonsets --delete-emptydir-data --timeout=20m`
- [ ] Opgradér, derefter `reboot`
- [ ] Vent til `.16` svarer (`curl -k https://192.168.1.16:6443/healthz` giver 401),
      derefter `kubectl uncordon k3s-master-0 k3s-worker-0`

### E. Efter (alle noder), før næste node

- [ ] `pveversion` viser den forventede version, og `uname -r` den nye kerne
- [ ] Alle gæster kører: `qm list`, `pct list`
- [ ] Gentag tjekkene fra A. Longhorn skal være `healthy` igen (replikaerne på den
      genstartede node skal synkronisere); det kan tage 10–20 minutter
- [ ] Ingen nye alarmer

---

## Bagefter

- Opdatér cluster-memory og README med PVE-versionen.
- Følgeopgaver, der ikke er en del af denne runbook:
  - **Fast backup af k3s-datastoren** (cron + dump væk fra prox01). Det er hele
    klyngens tilstand, og i dag findes den ingen andre steder.
  - **Automatisering:** et Ansible-playbook med `serial: 1` og en pause til
    godkendelse før hver node, der koder procedurerne B–E.

# Iku resilience and recovery runbook

Last verified: 2026-11-30. This runbook separates live redundancy from backup-based recovery.

### Multi-Google sign-in for the administrator — 2026-11-30

Deployed Iku Auth `0.2.3` and portal `0.1.14` to K3s. Both rollouts completed successfully; Auth and portal are each one replica Ready. The authenticated **Admin → Contas Iku** page now lists Google identities already attached to the current administrator and exposes a Google picker to link more verified identities without requiring matching email addresses. The Auth API limits this action to the current MFA-enabled administrator, verifies the Firebase ID token and `google.com` provider, and refuses an identity already linked to another Iku user. The current page was reloaded and showed the new panel; the additional Google identity selection and subsequent sign-in still need the administrator's explicit confirmation and final interactive check. No account email, password, or MFA setting was changed.

## Current layout

- K3s v1.37.2 has one VPS control-plane node and one tainted Linux homelab worker. Both are Ready.
- `iku-public-site` has two ready pods, one on `vps-4e5174e4` and one on `homelab`. Required pod anti-affinity prevents both replicas from landing on the same hostname. During a rolling update, Kubernetes may briefly run one replica while it replaces the other (`maxUnavailable: 1`, `maxSurge: 0`).
- Each public-site pod runs Nginx and a token-authenticated Cloudflare Tunnel connector. Both connectors registered four HTTP/2 edge connections in the latest check. The cluster's outbound QUIC check failed, so the connectors are configured to use HTTP/2.
- `iknowu.org/` and `app.iknowu.org/login` returned HTTP 200 from the public Cloudflare address. This confirms normal public routing, not successful service during a full VPS outage.
- Auth, portal, PostgreSQL, Nextcloud, n8n, and LFM3 remain on the VPS. Their PVC data uses local-path storage. The homelab stores encrypted Restic backups and is not an automatic replacement control plane.
- On 2026-11-14, both K3s nodes were `Ready`; the two `iku-public-site` pods were `2/2 Running` on separate nodes. The latest SQLite and PostgreSQL restore-check jobs completed successfully. `cloud.iknowu.org/index.php/login` returned HTTP 200. These checks confirm the present services and recent backup restore, not recovery after losing the VPS host.
- Rechecked on 2026-11-30 over Tailscale SSH: both K3s nodes were `Ready`; every pod in namespace `iku` was `Running` and Ready. The public landing page, portal login, Nextcloud login, and Nextcloud `/status.php` returned HTTP 200. Nextcloud reported installed, maintenance off, and no database upgrade pending. The portal's Google configuration endpoint returned `configured: true`; browser hydration rendered the Google button, and requests to the portal's tailnet hostname redirected to the canonical `app.iknowu.org` login. This verifies availability and UI configuration only; no Google credential exchange was attempted, and no full VPS outage/failover test was run.
- Revalidated 2026-11-30 06:42 Europe/Paris: both nodes and all namespace `iku` pods remain `Ready`/`Running`. Public `iknowu.org/`, `app.iknowu.org/login`, Google config, and Nextcloud `/status.php` returned HTTP 200; private Tailscale Serve health routes for n8n, Nextcloud, and LFM3 also returned HTTP 200. VPS `sshd -T` reports `PermitRootLogin no`, `PasswordAuthentication no`, `PubkeyAuthentication yes`, `KbdInteractiveAuthentication no`, and `MaxAuthTries 3`; UFW remains active with default deny incoming. The VPS LFM catalog has `lfm3-uncensored` selected/loaded; MOSS and Kokoro are available but unloaded between requests. This is a live availability/security-configuration check, not an outage or authentication/failover test.
- Manual restore validation on 2026-11-30 06:44 Europe/Paris: launched a one-off copy of `iku-backup-restore-check` against the latest Restic snapshot (2026-11-30 02:17 UTC). It restored 24.099 MiB in 6 seconds; SQLite integrity checks passed for `iku-auth`, `n8n`, `nextcloud`, and `k3s-state`; the Drisa dump restored into a disposable PostgreSQL instance with 1,040 messages and 1 conversation. The Job completed `1/1` in 19 seconds and was deleted afterward, including its temporary EmptyDirs. The monthly CronJob's first scheduled run is still pending for 2026-12-01; this manual run does not change that schedule.
- Rechecked 2026-11-30 09:45 Europe/Paris: both K3s nodes remained `Ready`; all 11 pods in `iku` were Ready, and both `iku-public-site` pods remained service endpoints on separate nodes. The homelab `cloudflared` container logged intermittent DNS timeouts and edge reconnects; its readiness/liveness probes briefly returned 503, but it re-registered four HTTP/2 connections and was Ready at the check. Treat those warnings as transient connector health events unless they persist; Nginx `/healthz` continued to return 204. The daily Restic backup Job completed in 31 seconds, and the weekly prune Job completed, retaining 10 snapshots and finishing pack cleanup. The monthly restore-check CronJob is enabled for 2026-12-01 05:17 Europe/Paris and has not yet had its first scheduled run; manual restore validation passed earlier today. Eleven NetworkPolicies are present cluster-wide. No policy or workload changes were needed during this check.
- Revalidated later on 2026-11-15 over Tailscale SSH: both nodes are `Ready`; all nine pods in `iku` were `Running` and `Ready`; all 11 PVCs were `Bound` (10 in `iku`, one 100 GiB Restic repository in `iku-backup`). Several containers had non-zero restart counters, but their recorded last termination reason was `Completed` at 2026-11-15 05:56 UTC; no pod was unready during the check. `kubectl top nodes` showed VPS at 143m CPU/5992 MiB (3%/77%) and homelab at 228m/4371 MiB (5%/55%). This is an instantaneous sample; the VPS still has no measured safe margin for another model-serving process. The Restic server pod was Running on the homelab. The daily backup CronJob was active at 03:17 Europe/Paris; SQLite and PostgreSQL restore-check jobs were Complete. The weekly retention CronJob was active for Sunday 09:17 Europe/Paris with 7 daily, 4 weekly, and 6 monthly snapshots; its `lastScheduleTime` was still empty before its next run, so no retention run was verified yet.
- A later live check on 2026-11-15 over Tailscale SSH again showed both nodes `Ready`, the nine application pods `Running`/`Ready`, and both public-site replicas on separate nodes. The VPS sample had risen to 2711m CPU (67%) and 6579 MiB memory (84%); the homelab showed 1378m CPU (34%) and 4440 MiB (56%). `drisa-audio-vps` used 2066m CPU and 3031 MiB, while `lfm3-server` used 897 MiB; the homelab `drisa-audio` fallback used 2837 MiB. These are point-in-time readings, not capacity guarantees. The VPS has little memory headroom during this sample, so do not add another resident model service such as Unsloth Studio there without new capacity measurements. Both audio deployments remain Ready, with the VPS deployment as primary and the homelab deployment available as fallback.
- A follow-up backup check on 2026-11-15 found the daily backup job Complete and all four SQLite snapshots (`iku-auth`, `n8n`, `nextcloud`, `k3s-state`) passing their integrity checks. The weekly prune job also completed and removed two snapshots; the 7 daily / 4 weekly / 6 monthly policy remains configured. The backup, prune, and monthly restore-check CronJobs are enabled. The restore-check CronJob has not had its first scheduled run (`lastScheduleTime` is empty), although the earlier manual SQLite/PostgreSQL restore drills are Complete. All 11 PVCs are Bound, and 11 NetworkPolicies are installed across `iku` and `iku-backup`. The backup server remains Running on the homelab. A completed backup/prune job confirms that run only; it does not verify that a restore can be performed from the latest snapshot.

## Routine checks

From the laptop while connected to Tailscale:

```powershell
ssh ubuntu@100.67.97.92 "sudo kubectl get nodes -o wide"
ssh ubuntu@100.67.97.92 "sudo kubectl -n iku get pods -l app.kubernetes.io/name=iku-public-site -o wide"
ssh ubuntu@100.67.97.92 "sudo kubectl -n iku logs deploy/iku-public-site -c cloudflared --since=15m"
```

Expect two Ready nodes and two Ready public-site pods on distinct nodes. Check the homelab connector log separately if needed:

```bash
sudo kubectl -n iku logs <homelab-site-pod> -c cloudflared --since=15m
```

Public smoke checks from Windows (the laptop's hosts file currently maps `iknowu.org` to `127.0.0.1`; a normal request resets locally, while forcing Cloudflare succeeds. Do not use the unforced request to diagnose public ingress):

```powershell
curl.exe -sS -o NUL -w '%{http_code}' --resolve iknowu.org:443:188.114.96.2 https://iknowu.org/
curl.exe -sS -o NUL -w '%{http_code}' --resolve app.iknowu.org:443:188.114.96.2 https://app.iknowu.org/login
```

Expected status is `200` for both paths. The app login being public does not make authenticated portal APIs public; those still require an Iku session.

### Live recheck — 2026-11-30 14:44 Europe/Paris

Tailscale SSH from the laptop succeeded. Both K3s nodes were `Ready`; all eight Deployments in `iku` had their requested replicas available, PostgreSQL was `1/1`, and all ten pods were `Running`/Ready. The laptop-local HTTP health probes returned portal `/login` 200, n8n `/healthz` 200, Nextcloud `/status.php` 200 (`installed=true`, maintenance off, no database upgrade pending), and LFM3 `/health` 200. The VPS Tailscale Serve listeners on ports 443, 8443, 8444, and 8445 were present; Kubernetes Services remain `ClusterIP` only.

At the metrics sample, the VPS used 3.068 CPU cores (76%) and 4,556 MiB RAM (58%); the homelab used 2.236 cores (55%) and 4,266 MiB (54%). VPS Drisa audio used 2,860m CPU and 1,499 MiB; homelab Drisa audio used 1,954m and 2,786 MiB; LFM3 used 1,095 MiB. This is a single sample, so it does not justify adding Unsloth Studio or another resident model. The Redmi reports offline in the laptop's current Tailscale network map, and the user cannot attach USB/ADB now. Thus the live server path is healthy, but physical Android microphone capture, response delivery, and playback remain unverified. No cluster configuration was changed.

The local Android verification command `:app:testModernDebugUnitTest :app:assembleModernDebug` completed successfully on this checkout. It validates unit tests and APK compilation, not installation or microphone/playback on the Redmi.

### Nextcloud HTTP 500 triage

On 2026-11-14, a reported Nextcloud Internal Server Error could not be reproduced: the public `/index.php/login` and `/status.php` endpoints both returned HTTP 200, the Nextcloud pod was `1/1 Running` with no restarts, and the recent container log search contained no `error`, `exception`, `critical`, or `500` entries. This only confirms the service at the time of the check; capture the failing URL and reproduce the request before attributing the cause.

From the VPS, check the pod and recent application log around the failure time:

```bash
sudo k3s kubectl -n iku get pods -l app=nextcloud -o wide
sudo k3s kubectl -n iku logs deploy/nextcloud --all-containers --since=30m --tail=300
```

From a client, check the two basic endpoints without following redirects:

```powershell
curl.exe -sS -o NUL -w 'login HTTP %{http_code}\n' https://cloud.iknowu.org/index.php/login
curl.exe -sS -o NUL -w 'status HTTP %{http_code}\n' https://cloud.iknowu.org/status.php
```

## Failure boundaries

| Failure | Current response | Recovery boundary |
| --- | --- | --- |
| One public-site pod or connector fails | Deployment recreates the pod; the other replica remains on the other node. | Verify both pod readiness and both connector logs after recovery. A full node-isolation test has not been run. |
| VPS application pod restarts | K3s restarts the pod and its local PVC remains attached to the VPS. | Check the deployment, pod logs, and readiness probes. |
| VPS host/control plane is offline | Homelab remains an enrolled worker and backup receiver, but cannot become a control plane automatically. Public-site presence on the homelab alone is not proof of end-to-end tunnel/origin failover: DNS, ClusterIP endpoints, and the externally managed tunnel route still need the VPS cluster to be reachable. | Restore the VPS control plane first. Whole-node restore onto homelab is not automated. |
| VPS-local application data is lost | Restore the latest verified Restic snapshots from the homelab repository. | The SQLite integrity and full PostgreSQL logical-dump restore drills passed; the restore job queries the recovered tables in a disposable non-root PostgreSQL server. Whole-node restore remains untested and is not automated. Never treat the backup receiver as live replicated storage. |
| Laptop enters Gaming mode | The listener and gateway stay active while local model serving and the 3D world stop. STT routes VPS MOSS → VPS Parakeet → homelab MOSS → homelab Parakeet; laptop STT fallback is disabled. Kokoro uses VPS with homelab fallback; LFM3 remains on the VPS. | The private VPS and homelab catalogs and forwards are verified; the VPS synthetic comparison measured Parakeet at 5.01 seconds and MOSS at 26.29 seconds for the same Kokoro-generated phrase. This was not a human microphone accuracy test. On 2026-11-14, the Android-originated WAV was replayed server-side through STT, LLM, and Kokoro, but real-time Redmi capture/playback still needs verification. The Redmi is currently offline on Tailscale and is not attached over ADB. |

## Restore cautions

- Preserve the Restic password separately from the homelab disk. Without it, the encrypted repository cannot be restored.
- If the Drisa PostgreSQL password is exposed or needs rotation, follow [the dedicated credential rotation procedure](drisa-postgres-credential-rotation.md). It preserves the existing PVC and Fernet key.
- The backup receiver and repository reside on the homelab's local storage. Loss of that machine can also lose the off-host backup copy.
- A completed SQLite restore drill verifies those snapshots only. It does not verify PostgreSQL, Kubernetes secret recovery, PVC recreation, public ingress, or full VPS rebuild.
- Do not open K3s, model, PostgreSQL, Nextcloud, or n8n ports to the public Internet to work around a failed tailnet route.

## Live VPS-first service check — 2026-11-30 09:21 Europe/Paris

Rechecked through Tailscale SSH: both `vps-4e5174e4` and `homelab` report `Ready`; all eight Deployments in namespace `iku` are fully available, and the PostgreSQL StatefulSet is `2/2`. `iku-public-site` retains one ready replica on each node. Public `iknowu.org/`, `app.iknowu.org/login`, and `cloud.iknowu.org/status.php` returned HTTP 200. Google sign-in configuration reports `configured: true`. The n8n health path is the tailnet-only Serve listener at `https://vps-4e5174e4.tail2931da.ts.net:8443/`; `n8n.iknowu.org` is not an active public route and a public request timed out, consistent with the DNS map. Tailscale Serve, the three SSH-forward systemd units, and the K3s LFM route were active.

At this sample, `kubectl top nodes` showed the VPS using 5,632 MiB (72%) and the homelab using 4,397 MiB (56%). The LFM3 server used 2,440 MiB and Drisa audio on the VPS 246 MiB; only `lfm3-uncensored` was loaded among Omni, text, and uncensored. Homelab Drisa audio used 2,839 MiB. These are instantaneous measurements, not capacity guarantees. Keep the one-model-at-a-time VPS setup and do not add Unsloth Studio there based only on this sample. This was a health check, not an outage/failover drill, authenticated Google sign-in, or Android audio test.

### Backup and connector follow-up — 2026-11-30 09:48 Europe/Paris

The daily Restic backup Job completed in 31 seconds. The weekly prune Job completed, retained 10 snapshots, and finished pack cleanup under the configured 7 daily / 4 weekly / 6 monthly policy. The monthly restore-check CronJob is enabled for 2026-12-01 05:17 Europe/Paris; its first scheduled run is still pending, while the manual SQLite and PostgreSQL restore drill earlier today passed. Both site replicas remain Ready and registered as service endpoints on separate nodes. The homelab `cloudflared` logs showed periodic DNS timeouts and edge reconnects; at this check it had reconnected four HTTP/2 edges and was Ready. Its probes briefly returned 503 during those transient disconnects, while Nginx `/healthz` returned 204. Recheck only if those warnings persist or public routes fail. Eleven NetworkPolicies are installed cluster-wide. No live workload changes were needed.

### Google OAuth origin and Nextcloud OIDC recheck — 2026-11-30 13:55 Europe/Paris

Forced public checks returned HTTP 200 for `app.iknowu.org/login`, `/api/auth/google-config` (`configured=true`), and `/api/auth/oidc/.well-known/openid-configuration`. The VPS MagicDNS `/login` returned HTTP 307 to canonical `https://app.iknowu.org/login`, keeping Google Identity Services on the registered origin. Nextcloud reports app `user_oidc` v8.13.0 enabled. This confirms routing, public config, OIDC discovery, and app installation only; no Google credential exchange was attempted and no interactive Nextcloud SSO/account mapping was verified. The existing Iku Auth database audit still reports no OIDC subject mapping for `ikuadmin`; linking the existing account requires an authenticated admin action described in `deploy/k3s/README.md`.

### Current service and OIDC check — 2026-11-30 10:51 Europe/Paris

Tailscale SSH confirms both K3s nodes `Ready`; all Deployments in namespace `iku` are available, and PostgreSQL is `2/2`. The public landing page, portal login, Nextcloud status, and private VPS login all return HTTP 200. The Google config endpoint is configured, and the VPS tailnet `/login` redirects to canonical `app.iknowu.org`. In Nextcloud, provider `iku` is present and maps `sub` to the UID with `uniqueUid=false`. The Iku Auth database currently has zero OIDC subject mappings, so no Iku identity is linked to `ikuadmin`; the existing-account link and end-to-end OIDC login remain pending an authenticated administrator action. No client secret or user credential was read or changed.

### Manual Restic restore drill — 2026-11-30 15:34 Europe/Paris

Ran the scheduled `iku-backup-restore-check` CronJob template once manually as `iku-backup-restore-check-manual-20261130`. It restored 24.099 MiB from the 2026-11-30 02:17 UTC snapshot into an 8 GiB-limited disposable volume. SQLite `PRAGMA integrity_check` passed for Iku Auth, n8n, Nextcloud, and K3s state. The Drisa PostgreSQL dump restored into an isolated temporary PostgreSQL instance and returned 1,040 `drisa_messages` rows and 1 `drisa_conversations` row; no production database was modified and no message content was queried. The job completed 1/1 in 18 seconds and was deleted with its temporary pod after the result was captured. Restic's first request got `connection refused`, retried after about one second, then restored successfully. Follow-up showed the homelab Restic server Ready with zero restarts, its Service EndpointSlice still pointing to `10.42.1.26:8000`, and server logs reporting that it was listening. No source for the initial refusal was established; watch for recurrence. Kubernetes recorded a `Warning/UnexpectedJob` event because the one-off job was created outside the CronJob controller; this did not indicate a failed backup or restore. The scheduled monthly restore check remains enabled.

### Current cluster, capacity, routes, and host security — 2026-11-30 15:50 Europe/Paris

The workstation's current `kubectl` context is Docker Desktop (`docker-desktop`), not the remote K3s cluster; its local API at `127.0.0.1:58200` reset connections even though `docker desktop status` reported `running`. Docker Desktop's native Kubernetes status reported one `kind` node `running`, but its local diagnostic bundle independently showed `kubectl version/get pods` and Docker `ps/exec` timing out; `com.docker.backend.exe.sailorforward` repeatedly logged that guest-connect to the API server `172.18.0.4:6443` was rejected. The diagnostic snapshot counted 40 containers and active Docker MCP image/container API calls. This is a local Docker Desktop Kubernetes/API issue, not evidence of K3s failure. No diagnostics were uploaded, and neither the Docker engine nor the local cluster was reset. For remote K3s work, cluster verification used Tailscale SSH directly to the VPS; that confirmed both nodes `Ready`, all application pods `Running`, PostgreSQL `2/2`, and both public-site replicas healthy on separate nodes. The daily backup and weekly prune Jobs are `Complete`; the monthly restore-check CronJob remains enabled for 2026-12-01 05:17 Europe/Paris. All 11 NetworkPolicies remain installed. Metrics showed the VPS at 138m CPU / 4,288 MiB (55%) and homelab at 2,115m / 4,265 MiB (52%); the homelab audio pod used 1,845m CPU / 2,786 MiB and the VPS LFM3 pod 1,535 MiB. These are point-in-time readings. Public landing, portal login, Google config (`configured=true`), and Nextcloud status returned HTTP 200; tailnet-only n8n, Nextcloud, and LFM health checks on ports 8443–8445 also returned 200. A public `n8n.iknowu.org` route is not configured by design. VPS UFW is active with default-deny incoming; SSH is rate-limited and allowed without opening application ports publicly; SSH policy disables root/password/keyboard-interactive login and allows public keys with `MaxAuthTries 3`. `unattended-upgrades` is active, and its daily apt upgrade timer is enabled; `fail2ban` is inactive. No workload, firewall, or security policy was changed. This was a status check, not an outage/failover or interactive identity test.

### Live follow-up — 2026-11-30 16:45 Europe/Paris

Tailscale SSH remained available after enabling Fail2ban on the VPS. Installed Ubuntu package `fail2ban` 1.1.0-9 with an `sshd` jail using the systemd journal, five failures in ten minutes, and a one-hour ban. `fail2ban-client -t` passed; the service is enabled and active, with zero banned addresses. Two recent authentication failures were counted; no ban was applied. UFW remains active with default-deny incoming and its existing rate-limited SSH rule. Effective SSH policy remains public-key-only, with root, password, and keyboard-interactive authentication disabled and `MaxAuthTries 3`.

The live K3s check found both nodes Ready, all eight Deployments available, PostgreSQL 1/1, eight NetworkPolicies, and all application pods Running/Ready. Public `iknowu.org`, portal login, and Nextcloud status returned HTTP 200; tailnet-only n8n, Nextcloud, and LFM3 health endpoints returned HTTP 200. Daily backup and weekly prune Jobs are Complete. The monthly restore-check CronJob is in namespace `iku-backup`, scheduled for `17 5 1 * * Europe/Paris`; on November 30 its first scheduled run is still pending for December 1. The manual SQLite/PostgreSQL restore drill completed successfully earlier today. Homelab is active and the Redmi is offline in the current tailnet map; the user cannot connect it by USB now, so Android microphone capture, response delivery, and playback remain unverified. The login page visibly renders “Continuar com a Google”, but an observed Google `origin_mismatch` on the canonical `app.iknowu.org` origin means sign-in is not verified. Nextcloud OIDC account mapping is still pending an authenticated admin action. No application or cluster workload was changed during this follow-up.

### OAuth origin repair — 2026-11-30 17:43 Europe/Paris

In Google Cloud project `iknowu`, the Web OAuth client used by the portal initially lacked `https://app.iknowu.org` under Authorized JavaScript origins. Added that exact origin and verified the console saved it; the existing localhost and Firebase origins remain. Added `app.iknowu.org` to Firebase Authentication Authorized domains and verified it appears in the domain table. No MagicDNS or Tailscale hostname was added. A fresh browser sign-in now opens Google's account chooser and completes the Google step; Iku Auth then returns 401 because the Google identity is not yet linked to an active Iku user. The remaining step is an authenticated Iku administrator linking that identity to the intended existing account; successful portal login is not yet verified.

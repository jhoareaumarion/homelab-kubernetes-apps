# open-wearables

[Open Wearables](https://github.com/the-momentum/open-wearables) collects the health data of Polar and Withings accounts and serves it through one API.

| Component | Role |
| --- | --- |
| `frontend` | The web portal, at <https://open-wearables.hoareau-marion.eu> |
| `api` | The API, inside the cluster: `http://api.open-wearables.svc.cluster.local:8000` |
| `worker`, `scheduler` | Sync the data every hour (Celery) |
| `db` | PostgreSQL, dumped every night at 03:45, kept 14 days |
| `redis` | Queue and cache |

From outside, only the portal, the OAuth return addresses and the providers' logos are reachable (`route.yaml`). Webhooks, from the providers or to other applications, are not set up.

Withings is connected from Chalker only (Chalker's ADR 0058, #832). The return address registered at Withings stays the one above, but the gateway redirects its `GET` to `https://chalker.hoareau-marion.eu/profile/withings/return`, with the query. Chalker checks the `state` against the athlete who asked, then hands the code to the api inside the cluster. `HEAD`, which Withings sends to check the address, still reaches the api. A Withings connection started from the portal therefore ends on Chalker's Profil with « échec » and connects nothing.

Polar is the same (Chalker's #862): the `GET` on `/api/v1/oauth/polar/callback` is redirected to `https://chalker.hoareau-marion.eu/profile/polar/return`, with the query. Merge this redirect only once Chalker serves that page, or the returns from Polar land on a 404.

## Set up

1. After the merge, sync `app-of-apps` in Argo CD (it does not sync by itself).
2. Sign in to the portal as `admin@hoareau-marion.eu`. The generated password:

   ```bash
   kubectl -n open-wearables get secret secrets -o jsonpath='{.data.ADMIN_PASSWORD}' | base64 -d; echo
   ```

   It only creates the account: a password changed in the portal is not changed back.
3. For Withings, add a public DNS record for `open-wearables.hoareau-marion.eu` at OVH, as for the other public applications. Withings checks that the return address answers when it is registered. This also makes the portal's sign-in page public.
4. Create the two applications, with these return addresses:

   | Provider | Where | Return address |
   | --- | --- | --- |
   | Polar | <https://admin.polaraccesslink.com> | `https://open-wearables.hoareau-marion.eu/api/v1/oauth/polar/callback` |
   | Withings | <https://developer.withings.com>, type "Public API integration" | `https://open-wearables.hoareau-marion.eu/api/v1/oauth/withings/callback` |

5. From the repository root, seal their keys and commit the file by a pull request. The script asks only for the providers named, `polar`, `withings` or `garmin`, refuses an empty value, and leaves the other keys as they are:

   ```bash
   bash apps/open-wearables/seal-provider-keys.sh polar withings
   ```

6. Once it is synced, restart the pods that read it:

   ```bash
   kubectl -n open-wearables rollout restart deployment api worker scheduler
   ```

   To check that the keys arrived, without showing them (no length may be 0):

   ```bash
   kubectl -n open-wearables get secret provider-secrets -o json \
     | jq -r '.data | map_values(@base64d | length)'
   ```

   Garmin's keys can be sealed the same way, but Garmin is not connected yet (Chalker's #947): it pushes its data to a webhook, and in Open Wearables 0.11.0 only the client ID, which is public, protects it. Do not route that webhook, nor enter its address at Garmin, before a version with the secret callback token ([#2064](https://github.com/the-momentum/open-wearables/pull/2064)) is deployed.

7. Connect Withings from Chalker, in Profil, « Applis et appareils »: Chalker creates its user. For Polar, connect it from Chalker too: the portal no longer completes a Polar connection.

For Withings, only the body measurements are asked (`WITHINGS_DEFAULT_SCOPE`). Open Wearables still asks for the workouts, activity and sleep at each sync, so its syncs are expected to show errors for them: the weigh-ins do not depend on them.

Connect Polar early: it only gives the workouts of the last 30 days and the sleep of the last 28. Withings brings the last 90 days on connection.

## Change a setting

The settings are in `backend/cm.yaml`. The pods read them when they start: once Argo CD has applied the change, restart them.

```bash
kubectl -n open-wearables rollout restart deployment api worker scheduler
```

An account connected before a change of `WITHINGS_DEFAULT_SCOPE` keeps the access it gave: connect it again.

## Update

Before 1.0, releases bring breaking changes: read the [release notes](https://github.com/the-momentum/open-wearables/releases) and run the backup first. The backend and the frontend must have the same version; Renovate updates them in one pull request, never merged by itself.

```bash
kubectl -n open-wearables create job --from=cronjob/db-backup db-backup-before-update
```

The API takes a few minutes to start: it applies the migrations first.

## Restore

Stop what writes to the database, then load a dump. The database pod does not mount the dumps, which are on the NAS in the folder of `db-backups-pvc`.

```bash
kubectl -n open-wearables scale deployment api worker scheduler --replicas=0
kubectl -n open-wearables exec -i deploy/postgres -- \
  sh -c 'pg_restore --clean --if-exists --no-owner -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < open-wearables-<date>.dump
kubectl -n open-wearables scale deployment api worker scheduler --replicas=1
```

The dumps hold health data and the Polar and Withings access tokens, which Open Wearables stores unencrypted.

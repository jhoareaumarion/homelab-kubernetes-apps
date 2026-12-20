# open-wearables

[Open Wearables](https://github.com/the-momentum/open-wearables) collects the health data of Polar and Withings accounts and serves it through one API.

| Component | Role |
| --- | --- |
| `frontend` | The web portal, at <https://open-wearables.hoareau-marion.eu> |
| `api` | The API, inside the cluster: `http://api.open-wearables.svc.cluster.local:8000` |
| `worker`, `scheduler` | Sync the data every hour (Celery) |
| `db` | PostgreSQL, dumped every night at 03:45, kept 14 days |
| `redis` | Queue and cache |

From outside, only the portal, the OAuth return addresses and the providers' logos are reachable (`route.yaml`). A refused access ends on the profile page of Chalker, also when it was asked from the portal. Webhooks, from the providers or to other applications, are not set up.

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

5. From the repository root, seal their keys and commit the file by a pull request. The script asks for the four values and refuses an empty one:

   ```bash
   bash apps/open-wearables/seal-provider-keys.sh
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

7. In the portal, create a user, then connect Polar and Withings from its page.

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

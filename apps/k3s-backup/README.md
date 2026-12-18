# k3s-backup

Every night at 02:30 (Europe/Paris), backs up the state of the k3s server to the NAS, encrypted. Backups are kept for 14 days.

**In the backup**, from `/var/lib/rancher/k3s/server/` on `home-desk-r04-mer01-20-mkub-01`:

| Content | Why |
| --- | --- |
| `db/state.db` | The SQLite datastore: every Kubernetes object, including all Secrets and the Sealed Secrets key |
| `token` | k3s cannot use the datastore without it |
| `tls/`, `cred/` | The cluster's certificate authorities, keys and credentials |
| `backup-info.txt` | The node, the date and the **k3s version** to restore with |

**Not in the backup**: the data in the apps' volumes, files of the node outside that folder (`/etc/rancher`, the systemd unit), and the worker nodes.

An archive gives full control of the cluster. It is encrypted with [age](https://github.com/FiloSottile/age) before it reaches the NAS, and the private key is not in the cluster.

## Set up

1. On your own machine, [install age](https://github.com/FiloSottile/age#installation) and create a key pair:

   ```bash
   age-keygen -o k3s-backup.key
   ```

2. Save the whole content of `k3s-backup.key` in your password manager, then delete the file. **Without it, no backup can be read.** Keep it somewhere that does not depend on this cluster or on the NAS.
3. Put the public key (`age1...`, printed by `age-keygen`) in `age-recipient.yaml` and commit it. While the placeholder is there, the job fails and says so.
4. Once merged, sync `app-of-apps` in Argo CD (it does not sync by itself), then run the job once by hand (below).

To change the key later, replace the public key. Keep the old private key for 14 days: the older backups still need it.

### Uptime Kuma (optional, recommended)

Without it, nothing tells you that the backups have stopped.

1. In Uptime Kuma, create a monitor of type **Push** with a heartbeat interval of `90000` seconds (25 hours), and copy its push URL.
2. From the repository root, seal the URL (it is a secret):

   ```bash
   read -rsp "Push URL: " URL; echo
   printf %s "$URL" \
     | kubectl create secret generic kuma-push -n k3s-backup --from-file=url=/dev/stdin --dry-run=client -o yaml \
     | kubeseal --format yaml > apps/k3s-backup/kuma-push.sealed.yaml
   unset URL
   ```

3. Commit `kuma-push.sealed.yaml`. The next run uses it. A failed push does not fail the backup.

## Run it by hand

Do this before every k3s upgrade.

```bash
job=manual-$(date +%s)
kubectl create job -n k3s-backup --from=cronjob/k3s-backup "$job"
kubectl wait -n k3s-backup --for=condition=Complete --timeout=10m "job/$job"
kubectl logs -n k3s-backup "job/$job" --all-containers
```

A good run prints `integrity_check ok`, the k3s version and `Wrote k3s-server-<date>.tar.gz.age`.

## Verify a backup

Do this after the setup, then from time to time. The archives are on the NAS in `/mnt/homelab-pool/homelab/k3s_apps/`, in the folder whose name starts with `k3s-backup-backups-`. Copy one to your machine, put the private key in `k3s-backup.key`, then:

```bash
umask 077; mkdir restore
age --decrypt -i k3s-backup.key k3s-server-<date>.tar.gz.age | tar -xz -C restore
cat restore/backup-info.txt
sqlite3 restore/db/state.db "PRAGMA integrity_check; SELECT COUNT(*) FROM kine;"
rm -rf restore k3s-backup.key
```

## Restore

Based on the k3s documentation: [backup and restore](https://docs.k3s.io/datastore/backup-restore), [rolling back](https://docs.k3s.io/upgrades/roll-back).

A restore takes the whole cluster back to the time of the backup. Use the **same k3s version** as the backup: an older version may not read a newer datastore.

**To undo an upgrade**, first set the old version again in `apps/system-upgrade/*.yaml` on `main`. Otherwise the cluster upgrades itself again after the restore.

1. On your machine, decrypt the archive and read the version:

   ```bash
   age --decrypt -i k3s-backup.key k3s-server-<date>.tar.gz.age > k3s-server.tar.gz
   tar -xzOf k3s-server.tar.gz backup-info.txt
   ```

2. On a new machine, give it the same hostname (`home-desk-r04-mer01-20-mkub-01`) and the same IP address (`10.10.20.101`): the workers connect to that address. Copy `k3s-server.tar.gz` to `/root/` on the server. **Run the next steps there, as root.**

3. If k3s is already installed, stop it and all its pods:

   ```bash
   k3s-killall.sh
   ```

4. Install the version from step 1, without starting it, with this cluster's options:

   ```bash
   curl -sfL https://get.k3s.io | INSTALL_K3S_VERSION="<version, e.g. v1.34.4+k3s1>" INSTALL_K3S_SKIP_START=true \
     sh -s - server --disable-network-policy --flannel-backend none
   ```

5. Move the current state away and unpack the backup. Do not skip the move: an old `state.db-wal` next to the restored `state.db` would damage it.

   ```bash
   cd /var/lib/rancher/k3s
   [ -d server ] && mv server "server.before-restore-$(date +%s)"
   install -d -m 700 server
   tar -xzpf /root/k3s-server.tar.gz -C server
   ```

6. Start k3s and check:

   ```bash
   systemctl start k3s
   k3s --version
   kubectl get nodes
   kubectl get pods -A
   journalctl -u k3s -n 100
   ```

7. On a new machine, the event `NodePasswordValidationFailed` appears, because the node's password (`/etc/rancher/node/password`) is new. Remove the old one, then restart k3s:

   ```bash
   kubectl delete secret -n kube-system home-desk-r04-mer01-20-mkub-01.node-password.k3s
   systemctl restart k3s
   ```

8. If the workers run a newer version than the server, install the server's version on them too. If a worker stays `NotReady`, run `systemctl restart k3s-agent` on it.

9. Check the applications in Argo CD. Then delete the plain files: `/root/k3s-server.tar.gz`, the copy and `k3s-backup.key` on your machine, and later `server.before-restore-*`.

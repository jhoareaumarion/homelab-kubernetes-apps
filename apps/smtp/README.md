# smtp

A Postfix relay for the cluster's outgoing mail. Apps send to it without a password; it passes each message to Proton, which signs it for `hoareau-marion.eu`. It receives no mail from outside and has no route.

| Setting | Value |
| --- | --- |
| Host | `smtp.smtp.svc.cluster.local` |
| Port | `587` |
| Authentication, SSL, StartTLS | off |
| From | `homelab@hoareau-marion.eu` (the address of the Proton token) |

## Set or replace the Proton token

1. In Proton Mail: **Settings → All settings → IMAP/SMTP → SMTP tokens**, generate a token for `homelab@hoareau-marion.eu`. For another address, also change `RELAYHOST_USERNAME` in `cm.yaml`.
2. From the repository root, seal it (the token is neither displayed nor written to disk in clear):

   ```bash
   kubectl port-forward -n kube-system svc/sealed-secrets-controller 18080:8080 &
   sleep 3
   curl -sf http://127.0.0.1:18080/v1/cert.pem -o /tmp/sealed-secrets.pem && kill %1
   read -rsp "Proton token: " TOKEN; echo
   printf %s "$TOKEN" \
     | kubectl create secret generic secrets -n smtp --from-file=RELAYHOST_PASSWORD=/dev/stdin --dry-run=client -o yaml \
     | kubeseal --cert /tmp/sealed-secrets.pem --format yaml > apps/smtp/secrets.sealed.yaml
   unset TOKEN
   ```

3. Commit `secrets.sealed.yaml`. After replacing a token, restart the pod: `kubectl rollout restart deployment/smtp -n smtp`.

## Let another app send mail

Add its namespace to `network-policy.yaml`, then give the app the settings above.

## Check a message

`kubectl logs -n smtp deployment/smtp` shows `status=sent` once Proton has accepted it. The queue is not kept when the pod is replaced: a message still waiting is lost.

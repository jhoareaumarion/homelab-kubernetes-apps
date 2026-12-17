#!/usr/bin/env python3
"""Smoke-test apps in a throwaway kind cluster.

  smoke.py plan BASE_SHA   print `apps=<json list>`: the apps a PR touches
  smoke.py run APP         deploy APP into the current kube context and wait for it

An "app" is an ArgoCD Application whose source is a plain manifest folder of this
repo (Helm and kustomize apps are cluster infrastructure and are not smoke-tested).

The cluster has no sealed-secrets controller, cert-manager, NFS, Gateway API or
node labels, so manifests are adapted before they are applied:
  * SealedSecrets become Secrets with the same keys and placeholder values;
  * Certificates become self-signed TLS Secrets;
  * Secrets and ConfigMaps referenced but not defined get placeholder versions;
  * PVCs use kind's default storage class, PVs are dropped;
  * nfs volumes become emptyDir; node selection and resources are removed;
  * any other kind (routes, CRDs, Applications...) is dropped;
  * smoke-fixtures.yaml then sets well-formed fake values where an app validates
    the format of a secret (a database URL, a key length...).
The test passes when every Deployment, StatefulSet and DaemonSet rolls out and all
its pods are still Ready a little later.
"""
from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
APPS = ROOT / "apps"
SKIP_FILE = ROOT / ".github" / "ci" / "smoke-skip.yaml"
FIXTURES_FILE = ROOT / ".github" / "ci" / "smoke-fixtures.yaml"
THIS_REPO = "homelab-kubernetes-apps"
# Changing the test itself re-tests every app.
HARNESS = (".github/ci/", ".github/workflows/validate.yaml")

PLACEHOLDER = "ci-placeholder"
ROLLOUT_TIMEOUT_S = 600
SETTLE_S = 45

KEEP = {"Namespace", "ConfigMap", "Secret", "Service", "ServiceAccount", "Deployment",
        "StatefulSet", "DaemonSet", "Job", "CronJob", "PersistentVolumeClaim", "Role",
        "RoleBinding", "ClusterRole", "ClusterRoleBinding"}
CLUSTER_SCOPED = {"Namespace", "ClusterRole", "ClusterRoleBinding"}
WORKLOADS = {"Deployment", "StatefulSet", "DaemonSet"}


# ---------------------------------------------------------------- discovery

def yaml_docs(path: Path) -> list[dict]:
    with path.open() as fh:
        return [d for d in yaml.safe_load_all(fh) if isinstance(d, dict)]


class App:
    def __init__(self, name: str, app_file: Path, path: Path, recurse: bool, namespace: str):
        self.name, self.app_file, self.path = name, app_file, path
        self.recurse, self.namespace = recurse, namespace

    def files(self) -> list[Path]:
        it = self.path.rglob("*") if self.recurse else self.path.glob("*")
        return sorted(p for p in it if p.is_file() and p.suffix in (".yaml", ".yml", ".json"))

    def docs(self) -> list[dict]:
        out = []
        for f in self.files():
            out += yaml_docs(f)
        return out


def discover() -> dict[str, App]:
    apps = {}
    for f in sorted(APPS.rglob("*.yaml")):
        for d in yaml_docs(f):
            if d.get("kind") != "Application":
                continue
            spec = d.get("spec", {})
            srcs = spec.get("sources") or [spec.get("source", {})]
            if len(srcs) != 1 or "chart" in srcs[0] or THIS_REPO not in srcs[0].get("repoURL", ""):
                continue
            src = srcs[0]
            path = ROOT / src.get("path", "")
            if not path.is_dir() or path == APPS or (path / "kustomization.yaml").exists():
                continue
            apps[d["metadata"]["name"]] = App(
                d["metadata"]["name"], f, path,
                bool((src.get("directory") or {}).get("recurse")),
                spec.get("destination", {}).get("namespace", "default"))
    return apps


def has_workloads(app: App) -> bool:
    return any(d.get("kind") in WORKLOADS for d in app.docs())


def plan(base: str) -> None:
    apps = discover()
    skip = yaml.safe_load(SKIP_FILE.read_text()) or {} if SKIP_FILE.exists() else {}
    changed = subprocess.run(["git", "diff", "--name-only", f"{base}...HEAD"], cwd=ROOT,
                             check=True, text=True, capture_output=True).stdout.split()
    selected: set[str] = set()
    if any(c.startswith(HARNESS) for c in changed):
        selected = set(apps)
    else:
        for c in changed:
            p = (ROOT / c).resolve()
            for app in apps.values():
                if p == app.app_file.resolve() or p in [f.resolve() for f in app.files()]:
                    selected.add(app.name)
    result = []
    for name in sorted(selected):
        if name in skip:
            print(f"skip {name}: {skip[name]}", file=sys.stderr)
        elif not has_workloads(apps[name]):
            print(f"skip {name}: no Deployment/StatefulSet/DaemonSet", file=sys.stderr)
        else:
            result.append(name)
    print(f"apps={json.dumps(result)}")


# ---------------------------------------------------------------- adaptation

def pod_specs(doc: dict) -> list[dict]:
    spec = doc.get("spec", {})
    if doc["kind"] == "CronJob":
        return [spec.get("jobTemplate", {}).get("spec", {}).get("template", {}).get("spec", {})]
    if doc["kind"] in WORKLOADS | {"Job"}:
        return [spec.get("template", {}).get("spec", {})]
    return []


def scrub_pod(ps: dict) -> None:
    for k in ("nodeSelector", "affinity", "nodeName", "priorityClassName", "runtimeClassName",
              "schedulerName", "topologySpreadConstraints", "hostNetwork"):
        ps.pop(k, None)
    if ps.get("dnsPolicy") == "ClusterFirstWithHostNet":
        ps.pop("dnsPolicy")
    for c in ps.get("containers", []) + ps.get("initContainers", []):
        c.pop("resources", None)
        for port in c.get("ports", []) or []:
            port.pop("hostPort", None)
    for v in ps.get("volumes", []) or []:
        if "nfs" in v:  # hostPath is kept: the kind node creates missing paths
            del v["nfs"]
            v["emptyDir"] = {}


def scrub_service(svc: dict) -> None:
    spec = svc.setdefault("spec", {})
    if spec.get("type") in ("LoadBalancer", "NodePort"):
        spec["type"] = "ClusterIP"
        for k in ("loadBalancerIP", "loadBalancerClass", "externalTrafficPolicy",
                  "allocateLoadBalancerNodePorts", "loadBalancerSourceRanges", "healthCheckNodePort"):
            spec.pop(k, None)
        for port in spec.get("ports", []) or []:
            port.pop("nodePort", None)


def scrub_pvc(pvc: dict) -> None:
    spec = pvc.setdefault("spec", {})
    for k in ("storageClassName", "volumeName", "selector", "dataSource", "dataSourceRef"):
        spec.pop(k, None)
    spec["accessModes"] = ["ReadWriteOnce"]


def tls_secret(name: str, ns: str, dns: list[str]) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        key, crt = Path(tmp, "tls.key"), Path(tmp, "tls.crt")
        cn = (dns or ["ci.local"])[0]
        cmd = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
               "-subj", f"/CN={cn}", "-keyout", str(key), "-out", str(crt)]
        if dns:
            cmd += ["-addext", "subjectAltName=" + ",".join(f"DNS:{d}" for d in dns)]
        subprocess.run(cmd, check=True, capture_output=True)
        return {"apiVersion": "v1", "kind": "Secret", "type": "kubernetes.io/tls",
                "metadata": {"name": name, "namespace": ns},
                "stringData": {"tls.crt": crt.read_text(), "tls.key": key.read_text()}}


def references(ps: dict) -> list[tuple[str, str, str | None]]:
    """(kind, name, key) of every Secret/ConfigMap a pod spec reads."""
    refs = []
    for c in ps.get("containers", []) + ps.get("initContainers", []):
        for e in c.get("env", []) or []:
            vf = e.get("valueFrom") or {}
            for kind, field in (("Secret", "secretKeyRef"), ("ConfigMap", "configMapKeyRef")):
                r = vf.get(field)
                if r and not r.get("optional"):
                    refs.append((kind, r["name"], r.get("key")))
        for ef in c.get("envFrom", []) or []:
            for kind, field in (("Secret", "secretRef"), ("ConfigMap", "configMapRef")):
                r = ef.get(field)
                if r and not r.get("optional"):
                    refs.append((kind, r["name"], None))
    for v in ps.get("volumes", []) or []:
        sources = [v] + (v.get("projected", {}) or {}).get("sources", [])
        for s in sources:
            if s.get("secret") and not s["secret"].get("optional"):
                name = s["secret"].get("secretName") or s["secret"].get("name")
                keys = [i["key"] for i in s["secret"].get("items", [])] or [None]
                refs += [("Secret", name, k) for k in keys]
            if s.get("configMap") and not s["configMap"].get("optional"):
                keys = [i["key"] for i in s["configMap"].get("items", [])] or [None]
                refs += [("ConfigMap", s["configMap"]["name"], k) for k in keys]
    return refs


def adapt(app: App) -> tuple[list[dict], list[str]]:
    out, dropped = [], []
    for d in copy.deepcopy(app.docs()):
        kind = d.get("kind")
        meta = d.setdefault("metadata", {})
        if kind == "SealedSecret":
            tpl = d.get("spec", {}).get("template", {}) or {}
            s = {"apiVersion": "v1", "kind": "Secret",
                 "metadata": {"name": (tpl.get("metadata") or {}).get("name") or meta.get("name"),
                              "namespace": meta.get("namespace")},
                 "stringData": {k: PLACEHOLDER for k in d.get("spec", {}).get("encryptedData", {}) or {}}}
            if tpl.get("type"):
                s["type"] = tpl["type"]
            s["stringData"].update(tpl.get("data") or {})
            d = s
        elif kind == "Certificate":
            spec = d.get("spec", {})
            d = tls_secret(spec["secretName"], meta.get("namespace"), spec.get("dnsNames", []))
        elif kind not in KEEP:
            dropped.append(f"{kind}/{meta.get('name')}")
            continue
        kind = d["kind"]
        if kind not in CLUSTER_SCOPED and not d["metadata"].get("namespace"):
            d["metadata"]["namespace"] = app.namespace
        if kind == "Service":
            scrub_service(d)
        elif kind == "PersistentVolumeClaim":
            scrub_pvc(d)
        for ps in pod_specs(d):
            scrub_pod(ps)
        out.append(d)

    # Placeholders for Secrets/ConfigMaps the pods read but the app does not define.
    defined = {(d["kind"], d["metadata"]["namespace"], d["metadata"]["name"]): d
               for d in out if d["kind"] in ("Secret", "ConfigMap")}
    for d in list(out):
        for ps in pod_specs(d):
            for kind, name, key in references(ps):
                ns = d["metadata"]["namespace"]
                obj = defined.get((kind, ns, name))
                if obj is None:
                    obj = {"apiVersion": "v1", "kind": kind, "metadata": {"name": name, "namespace": ns}}
                    defined[(kind, ns, name)] = obj
                    out.append(obj)
                    print(f"placeholder {kind} {ns}/{name}")
                if key:
                    field = "stringData" if kind == "Secret" else "data"
                    bucket = obj.setdefault(field, {})
                    other = obj.get("data" if kind == "Secret" else "binaryData") or {}
                    if key not in bucket and key not in other:
                        bucket[key] = PLACEHOLDER

    fixtures = (yaml.safe_load(FIXTURES_FILE.read_text()) or {}) if FIXTURES_FILE.exists() else {}
    for ref, values in (fixtures.get(app.name) or {}).items():
        kind, name = ref.split("/", 1)
        targets = [d for d in out if d["kind"] == kind and d["metadata"]["name"] == name]
        if not targets:
            raise SystemExit(f"smoke-fixtures.yaml: {app.name} has no {ref}")
        bad = [k for k, v in values.items() if not isinstance(v, str)]
        if bad:
            raise SystemExit(f"smoke-fixtures.yaml: {app.name} {ref}: quote {', '.join(bad)}")
        for d in targets:
            field = "stringData" if kind == "Secret" else "data"
            d.setdefault(field, {}).update(values)
            print(f"fixture {ref}: " + ", ".join(values))

    namespaces = {d["metadata"]["namespace"] for d in out if d["kind"] not in CLUSTER_SCOPED}
    have = {d["metadata"]["name"] for d in out if d["kind"] == "Namespace"}
    out = [{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": n}}
           for n in sorted(namespaces - have)] + out
    out.sort(key=lambda d: d["kind"] != "Namespace")
    return out, dropped


# ---------------------------------------------------------------- run

def kubectl(*args: str, check: bool = True, quiet: bool = False) -> subprocess.CompletedProcess:
    res = subprocess.run(["kubectl", *args], text=True, capture_output=True)
    if not quiet:
        print((res.stdout + res.stderr).rstrip())
    if check and res.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)} failed")
    return res


def not_ready_pods(namespaces: list[str]) -> list[str]:
    bad = []
    for ns in namespaces:
        pods = json.loads(kubectl("get", "pods", "-n", ns, "-o", "json", quiet=True).stdout)["items"]
        for p in pods:
            if p["metadata"].get("ownerReferences", [{}])[0].get("kind") == "Job":
                continue
            st = p.get("status", {})
            ready = any(c["type"] == "Ready" and c["status"] == "True" for c in st.get("conditions", []))
            if not ready and st.get("phase") != "Succeeded":
                bad.append(f"{ns}/{p['metadata']['name']} ({st.get('phase')})")
    return bad


def diagnostics(namespaces: list[str]) -> None:
    for ns in namespaces:
        print(f"::group::diagnostics {ns}")
        kubectl("get", "all,pvc,secret,configmap", "-n", ns, "-o", "wide", check=False)
        kubectl("get", "events", "-n", ns, "--sort-by=.lastTimestamp", check=False)
        kubectl("describe", "pods", "-n", ns, check=False)
        kubectl("logs", "-n", ns, "--all-containers", "--prefix", "--tail=80",
                "-l", "!job-name", "--max-log-requests=20", check=False)
        kubectl("logs", "-n", ns, "--all-containers", "--prefix", "--tail=80", "--previous",
                "-l", "!job-name", "--max-log-requests=20", check=False)
        print("::endgroup::")


def run(name: str) -> int:
    apps = discover()
    if name not in apps:
        print(f"::error::unknown app {name}")
        return 1
    app = apps[name]
    docs, dropped = adapt(app)
    if dropped:
        print("dropped (not available in kind): " + ", ".join(dropped))
    manifest = Path(tempfile.mkdtemp()) / f"{name}.yaml"
    manifest.write_text(yaml.safe_dump_all(docs, sort_keys=False))
    print(f"::group::adapted manifests ({manifest})\n{manifest.read_text()}\n::endgroup::")

    namespaces = sorted({d["metadata"]["name"] for d in docs if d["kind"] == "Namespace"})
    workloads = [d for d in docs if d["kind"] in WORKLOADS]
    try:
        kubectl("apply", "-f", str(manifest))
        deadline = time.time() + ROLLOUT_TIMEOUT_S
        for w in workloads:
            left = max(int(deadline - time.time()), 1)
            kubectl("rollout", "status", f"{w['kind'].lower()}/{w['metadata']['name']}",
                    "-n", w["metadata"]["namespace"], f"--timeout={left}s")
        print(f"rolled out; checking the pods stay Ready for {SETTLE_S}s")
        time.sleep(SETTLE_S)
        bad = not_ready_pods(namespaces)
        if bad:
            raise RuntimeError("pods not Ready after settling: " + ", ".join(bad))
    except RuntimeError as e:
        print(f"::error title=smoke {name}::{e}")
        diagnostics(namespaces)
        return 1
    kubectl("get", "pods", "-A", "-o", "wide", check=False)
    print(f"{name}: all workloads Ready")
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "plan":
        plan(sys.argv[2])
    elif len(sys.argv) == 3 and sys.argv[1] == "run":
        sys.exit(run(sys.argv[2]))
    else:
        sys.exit(__doc__)

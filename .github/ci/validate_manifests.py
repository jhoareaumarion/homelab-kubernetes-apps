#!/usr/bin/env python3
"""Render every manifest ArgoCD would apply from apps/ and validate it with kubeconform.

Three kinds of source are covered:
  * plain manifest folders: every YAML file is validated as is;
  * kustomizations: `kubectl kustomize` output is validated;
  * Helm charts referenced by an Application: `helm template` output is validated,
    with the Application's values (values, valuesObject, $ref value files, parameters).

Needs python3 + PyYAML, kubectl, helm and kubeconform on PATH.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
APPS = ROOT / "apps"
THIS_REPO = "homelab-kubernetes-apps"

KUBECONFORM = [
    "kubeconform",
    "-strict",
    "-summary",
    "-output", "text",
    # Missing CRD schemas are reported as skipped in the summary, not as failures.
    "-ignore-missing-schemas",
    "-schema-location", "default",
    "-schema-location",
    "https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json",
]

failures: list[str] = []


def group(title: str) -> None:
    print(f"::group::{title}", flush=True)


def endgroup() -> None:
    print("::endgroup::", flush=True)


def fail(what: str, detail: str) -> None:
    failures.append(what)
    print(f"::error title={what}::{detail.strip()[-2000:]}".replace("\n", "%0A"), flush=True)


def kubeconform(label: str, files: list[Path] | None = None, stdin: str | None = None) -> None:
    cmd = list(KUBECONFORM)
    if files is not None:
        cmd += [str(f) for f in files]
    res = subprocess.run(cmd, input=stdin, text=True, capture_output=True)
    print(res.stdout + res.stderr, flush=True)
    if res.returncode != 0:
        fail(f"kubeconform: {label}", res.stdout + res.stderr)


def yaml_docs(path: Path) -> list[dict]:
    with path.open() as fh:
        return [d for d in yaml.safe_load_all(fh) if isinstance(d, dict)]


def k8s_version() -> str | None:
    plan = APPS / "system-upgrade" / "server-plan.yaml"
    if not plan.exists():
        return None
    m = re.search(r"version:\s+v(\d+\.\d+\.\d+)", plan.read_text())
    return m.group(1) if m else None


def applications() -> list[tuple[Path, dict]]:
    out = []
    for path in sorted(APPS.rglob("*.yaml")):
        try:
            docs = yaml_docs(path)
        except yaml.YAMLError:
            continue  # reported by the plain-file pass
        out += [(path, d) for d in docs if d.get("kind") == "Application"]
    return out


def sources(app: dict) -> list[dict]:
    spec = app.get("spec", {})
    return spec.get("sources") or ([spec["source"]] if "source" in spec else [])


def render_helm(app_file: Path, app: dict, kube_version: str | None, values_files: set[Path]) -> None:
    name = app["metadata"]["name"]
    namespace = app.get("spec", {}).get("destination", {}).get("namespace", "default")
    srcs = sources(app)
    refs = {s["ref"]: s for s in srcs if "ref" in s}
    for src in srcs:
        if "chart" not in src:
            continue
        label = f"helm {name} ({src['chart']} {src.get('targetRevision', '')})"
        helm = src.get("helm", {}) or {}
        repo = src["repoURL"]
        with tempfile.TemporaryDirectory() as tmp:
            cmd = ["helm", "template", helm.get("releaseName", name)]
            if re.match(r"^[a-z]+://", repo):
                cmd += [src["chart"], "--repo", repo]
            else:  # Argo CD writes OCI registries without a scheme
                cmd += [f"oci://{repo.rstrip('/')}/{src['chart']}"]
            cmd += ["--version", str(src["targetRevision"]), "--namespace", namespace,
                    "--include-crds", "--skip-tests"]
            if kube_version:
                cmd += ["--kube-version", kube_version]
            for vf in helm.get("valueFiles", []) or []:
                m = re.match(r"^\$([^/]+)/(.+)$", vf)
                if m and THIS_REPO in refs.get(m.group(1), {}).get("repoURL", ""):
                    local = ROOT / m.group(2)
                    values_files.add(local.resolve())
                    cmd += ["-f", str(local)]
                else:
                    print(f"note: {label}: value file {vf} is not in this repo; rendered without it")
            if helm.get("values"):
                p = Path(tmp, "values.yaml")
                p.write_text(helm["values"])
                cmd += ["-f", str(p)]
            if helm.get("valuesObject"):
                p = Path(tmp, "values-object.yaml")
                p.write_text(yaml.safe_dump(helm["valuesObject"]))
                cmd += ["-f", str(p)]
            for param in helm.get("parameters", []) or []:
                flag = "--set-string" if param.get("forceString") else "--set"
                cmd += [flag, f"{param['name']}={param['value']}"]

            group(label)
            res = subprocess.run(cmd, text=True, capture_output=True)
            if res.returncode != 0:
                print(res.stderr)
                fail(label, res.stderr)
            else:
                kubeconform(label, stdin=res.stdout)
            endgroup()


def main() -> int:
    kube_version = k8s_version()
    print(f"Kubernetes version for helm: {kube_version or 'helm default'}")

    kustomize_dirs = sorted({p.parent for p in APPS.rglob("kustomization.yaml")})
    values_files: set[Path] = set()

    for app_file, app in applications():
        render_helm(app_file, app, kube_version, values_files)

    for d in kustomize_dirs:
        label = f"kustomize {d.relative_to(ROOT)}"
        group(label)
        res = subprocess.run(["kubectl", "kustomize", str(d)], text=True, capture_output=True)
        if res.returncode != 0:
            print(res.stderr)
            fail(label, res.stderr)
        else:
            kubeconform(label, stdin=res.stdout)
        endgroup()

    plain = []
    for p in sorted(APPS.rglob("*")):
        if p.suffix not in (".yaml", ".yml") or not p.is_file():
            continue
        if any(d in p.parents for d in kustomize_dirs):
            continue
        if p.resolve() in values_files or p.name == "values.yaml":
            continue
        plain.append(p)
    # kubeseal writes `creationTimestamp: null` into every template, which the
    # SealedSecret schema does not allow: validate copies without that line.
    sealed = [p for p in plain if re.search(r"^kind:\s*SealedSecret\s*$", p.read_text(), re.M)]
    plain = [p for p in plain if p not in sealed]
    group(f"plain manifests ({len(plain)} files)")
    kubeconform("plain manifests", files=plain)
    endgroup()
    group(f"SealedSecrets ({len(sealed)} files, creationTimestamp: null removed)")
    stream = "".join("---\n" + re.sub(r"^\s*creationTimestamp:\s*null\s*\n", "", p.read_text(), flags=re.M)
                     for p in sealed)
    kubeconform("SealedSecrets", stdin=stream)
    endgroup()

    if failures:
        print("\nFailed:\n  " + "\n  ".join(failures))
        return 1
    print("\nAll manifests valid.")
    return 0


if __name__ == "__main__":
    os.chdir(ROOT)
    sys.exit(main())

#!/usr/bin/env python3
"""
Homelab Comprehensive Health Check
-----------------------------------
Audits all layers of Raghavendra's Homelab:
1. Proxmox VE Hypervisors (Node status, CPU, RAM, Disk, VMs)
2. Talos Kubernetes Cluster (Node readiness, roles, CPU/RAM usage)
3. Storage Layer (PVC bound status, node /var filesystem headroom)
4. Hardware Accelerators (NVIDIA RTX 3090 VRAM, Temp, Power, Ollama models)
5. GitOps & Applications (Argo CD sync & health status)
6. Network, DNS & Ingress (Pi-hole DNS resolution, HTTP endpoints)
7. Active Alerts (Prometheus / Alertmanager firing alerts)
8. Pod Health & Restarts (Kubernetes pod status, crash loops, stale pods)

Zero external pip dependencies (Python 3 standard library only).
"""

import sys
import os
import json
import ssl
import time
import socket
import argparse
import subprocess
import urllib.request
import urllib.parse
from typing import Dict, Any, List, Optional, Tuple

INGRESS_IP = os.environ.get("HOMELAB_INGRESS_IP", "192.168.0.201")
DNS_PRIMARY_IP = os.environ.get("HOMELAB_DNS_IP", "192.168.0.205")

# SSL context ignoring local self-signed CA cert warnings
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


class Colors:
    def __init__(self, enabled: bool = True):
        self.enabled = enabled

    def _c(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.enabled else text

    def green(self, t: str) -> str: return self._c("1;32", t)
    def yellow(self, t: str) -> str: return self._c("1;33", t)
    def red(self, t: str) -> str: return self._c("1;31", t)
    def cyan(self, t: str) -> str: return self._c("1;36", t)
    def bold(self, t: str) -> str: return self._c("1", t)
    def gray(self, t: str) -> str: return self._c("90", t)
    def magenta(self, t: str) -> str: return self._c("1;35", t)


def fetch_json(url: str, host: Optional[str] = None, timeout: float = 6.0) -> Tuple[Optional[Any], Optional[str]]:
    """Fetches JSON via urllib with optional Host header."""
    req = urllib.request.Request(url)
    if host:
        req.add_header("Host", host)
    try:
        with urllib.request.urlopen(req, context=CTX, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data, None
    except Exception as e:
        return None, str(e)


def test_dns(hostname: str = "status.home", server_ip: str = DNS_PRIMARY_IP) -> Tuple[bool, str]:
    """Tests DNS resolution using dig or local resolver."""
    try:
        res = subprocess.run(
            ["dig", f"@{server_ip}", hostname, "+short", "+time=2"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=3
        )
        if res.returncode == 0 and res.stdout.strip():
            return True, res.stdout.strip().split("\n")[0]
    except Exception:
        pass

    try:
        ip = socket.gethostbyname(hostname)
        return True, ip
    except Exception as e:
        return False, str(e)


def test_http_endpoint(host: str, path: str = "/", port: int = 443, use_ssl: bool = True) -> Tuple[bool, int, str]:
    """Tests an ingress HTTP/HTTPS endpoint."""
    proto = "https" if use_ssl else "http"
    url = f"{proto}://{INGRESS_IP}:{port}{path}"
    req = urllib.request.Request(url, headers={"Host": host, "User-Agent": "HomelabHealthCheck/1.0"})
    try:
        with urllib.request.urlopen(req, context=CTX, timeout=3.5) as resp:
            return True, resp.getcode(), "OK"
    except urllib.error.HTTPError as e:
        # 200, redirects or 401/403 indicate service is up and responding
        if e.code in (200, 301, 302, 307, 308, 401, 403):
            return True, e.code, f"HTTP {e.code}"
        return False, e.code, f"HTTP {e.code}"
    except Exception as e:
        return False, 0, str(e)


def run_kubectl(args: List[str]) -> Tuple[bool, str]:
    """Executes a kubectl command safely."""
    try:
        res = subprocess.run(
            ["kubectl"] + args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=8
        )
        if res.returncode == 0:
            return True, res.stdout
        return False, res.stderr
    except Exception as e:
        return False, str(e)


class LabHealthChecker:
    def __init__(self, colors: Colors):
        self.c = colors
        self.issues: List[Dict[str, str]] = []
        self.warnings: List[Dict[str, str]] = []
        self.results: Dict[str, Any] = {}

    def add_issue(self, section: str, msg: str):
        self.issues.append({"section": section, "message": msg})

    def add_warning(self, section: str, msg: str):
        self.warnings.append({"section": section, "message": msg})

    def check_proxmox(self) -> Dict[str, Any]:
        data, err = fetch_json(f"https://{INGRESS_IP}/api/topology", host="infra.home", timeout=12.0)
        if err or not data or "proxmox" not in data:
            self.add_issue("Proxmox", f"Failed to query topology API: {err}")
            return {"status": "error", "error": err}

        nodes = []
        for n in data.get("proxmox", []):
            name = n.get("node")
            status = n.get("status")
            cpu = round(n.get("cpu_usage", 0.0) * 100, 1)
            cores = n.get("maxcpu", 0)
            mem_gb = round(n.get("mem", 0) / (1024**3), 1)
            maxmem_gb = round(n.get("maxmem", 0) / (1024**3), 1)
            mem_pct = round((mem_gb / maxmem_gb * 100) if maxmem_gb else 0, 1)
            disk_gb = round(n.get("disk", 0) / (1024**3), 1)
            maxdisk_gb = round(n.get("maxdisk", 0) / (1024**3), 1)
            disk_pct = round((disk_gb / maxdisk_gb * 100) if maxdisk_gb else 0, 1)
            uptime_h = round(n.get("uptime", 0) / 3600, 1)

            vms = n.get("vms", [])
            running_vms = [v.get("name") for v in vms if v.get("status") == "running"]
            stopped_vms = [v.get("name") for v in vms if v.get("status") != "running"]

            if status != "online":
                self.add_issue("Proxmox", f"Host {name} is {status}!")
            elif cpu > 90.0:
                self.add_warning("Proxmox", f"Host {name} CPU is high ({cpu}%)")

            nodes.append({
                "name": name,
                "status": status,
                "cpu_pct": cpu,
                "cores": cores,
                "mem_gb": mem_gb,
                "maxmem_gb": maxmem_gb,
                "mem_pct": mem_pct,
                "disk_gb": disk_gb,
                "maxdisk_gb": maxdisk_gb,
                "disk_pct": disk_pct,
                "uptime_hours": uptime_h,
                "running_vms": running_vms,
                "stopped_vms": stopped_vms,
            })

        return {"status": "ok", "nodes": nodes}

    def check_k8s_nodes(self) -> Dict[str, Any]:
        # 1. Fetch live CPU/Mem utilization from kubectl top nodes
        top_data: Dict[str, Dict[str, str]] = {}
        ok_top, out_top = run_kubectl(["top", "nodes", "--no-headers"])
        if ok_top:
            for line in out_top.strip().split("\n"):
                parts = line.split()
                if len(parts) >= 5:
                    top_data[parts[0]] = {
                        "cpu_used": parts[1],
                        "cpu_pct": parts[2],
                        "mem_used": parts[3],
                        "mem_pct": parts[4]
                    }

        # 2. Fetch disk space metrics from Prometheus
        prom_query = urllib.parse.quote('node_filesystem_avail_bytes{mountpoint="/var"} / node_filesystem_size_bytes{mountpoint="/var"}')
        prom_data, _ = fetch_json(f"https://{INGRESS_IP}/api/v1/query?query={prom_query}", host="prometheus.home", timeout=3.0)
        disk_free_by_ip = {}
        if prom_data and "data" in prom_data:
            for res in prom_data.get("data", {}).get("result", []):
                inst = res.get("metric", {}).get("instance", "").split(":")[0]
                if inst:
                    try:
                        free_ratio = float(res["value"][1])
                        disk_free_by_ip[inst] = round((1.0 - free_ratio) * 100, 1)
                    except Exception:
                        pass

        # 3. Fetch nodes from kubectl
        ok_nodes, out_nodes = run_kubectl(["get", "nodes", "-o", "json"])
        nodes_list = []
        if ok_nodes:
            try:
                k8s_data = json.loads(out_nodes)
                for item in k8s_data.get("items", []):
                    name = item["metadata"]["name"]
                    labels = item["metadata"].get("labels", {})
                    role = "worker"
                    if "node-role.kubernetes.io/control-plane" in labels:
                        role = "control-plane"
                    elif "talos-zlt-fqg" in name or "gpu" in labels.get("node-role.kubernetes.io", ""):
                        role = "gpu-worker"

                    internal_ip = ""
                    for addr in item.get("status", {}).get("addresses", []):
                        if addr.get("type") == "InternalIP":
                            internal_ip = addr.get("address", "")
                            break

                    ready = False
                    for cond in item.get("status", {}).get("conditions", []):
                        if cond.get("type") == "Ready":
                            ready = (cond.get("status") == "True")

                    if not ready:
                        self.add_issue("Kubernetes", f"Node {name} is NOT Ready!")

                    top_m = top_data.get(name, {})
                    flannel_ip = item.get("metadata", {}).get("annotations", {}).get("flannel.alpha.coreos.com/public-ip", "")
                    lookup_ip = flannel_ip if flannel_ip in disk_free_by_ip else internal_ip
                    disk_pct = disk_free_by_ip.get(lookup_ip)

                    if disk_pct and disk_pct > 85.0:
                        self.add_warning("Storage", f"Node {name} ({internal_ip}) disk is {disk_pct}% used")

                    nodes_list.append({
                        "name": name,
                        "role": role,
                        "ready": ready,
                        "ip": internal_ip,
                        "cpu_pct": top_m.get("cpu_pct", "N/A"),
                        "mem_pct": top_m.get("mem_pct", "N/A"),
                        "disk_pct": f"{disk_pct}%" if disk_pct else "N/A"
                    })
                return {"status": "ok", "nodes": nodes_list}
            except Exception as e:
                self.add_issue("Kubernetes", f"Failed to parse nodes JSON: {e}")

        return {"status": "error", "nodes": []}

    def check_gpu(self) -> Dict[str, Any]:
        data, err = fetch_json(f"https://{INGRESS_IP}/api/gpu", host="twin.home", timeout=3.5)
        if err or not data:
            self.add_warning("GPU", f"Failed to query GPU telemetry from twin.home: {err}")
            return {"status": "unavailable", "error": err}

        model = data.get("model", "NVIDIA RTX 3090")
        temp = data.get("temp_c", 0.0)
        power_w = data.get("power_watts", 0.0)
        power_cap = data.get("power_cap_watts", 290.0)
        vram_used = data.get("vram_used_mb", 0.0)
        vram_tot = data.get("vram_total_mb", 24576.0)
        vram_pct = data.get("vram_pct", 0.0)
        util_pct = data.get("gpu_util_pct", 0.0)
        models = data.get("available_models", [])

        if temp > 80.0:
            self.add_warning("GPU", f"High GPU temperature: {temp}°C")

        return {
            "status": "ok",
            "model": model,
            "temp_c": temp,
            "power_watts": power_w,
            "power_cap_watts": power_cap,
            "vram_used_mb": vram_used,
            "vram_total_mb": vram_tot,
            "vram_pct": vram_pct,
            "gpu_util_pct": util_pct,
            "available_models_count": len(models),
            "models": [m.get("name") for m in models]
        }

    def check_storage_pvcs(self) -> Dict[str, Any]:
        ok, out = run_kubectl(["get", "pvc", "-A", "-o", "json"])
        if not ok:
            return {"status": "skipped", "reason": "kubectl not available"}

        try:
            pvc_data = json.loads(out)
            items = pvc_data.get("items", [])
            total = len(items)
            bound = 0
            unbound = []
            for item in items:
                ns = item["metadata"]["namespace"]
                name = item["metadata"]["name"]
                phase = item.get("status", {}).get("phase", "Unknown")
                if phase == "Bound":
                    bound += 1
                else:
                    unbound.append(f"{ns}/{name} ({phase})")
                    self.add_issue("Storage", f"PVC {ns}/{name} is in phase {phase}")

            return {"status": "ok", "total": total, "bound": bound, "unbound": unbound}
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def check_apps_gitops(self) -> Dict[str, Any]:
        data, err = fetch_json(f"https://{INGRESS_IP}/api/apps", host="infra.home", timeout=4.0)
        if err or not isinstance(data, list):
            self.add_warning("Apps", f"Failed to fetch apps list: {err}")
            return {"status": "error", "error": err}

        healthy = 0
        degraded = []
        for app in data:
            name = app.get("name")
            gitops = app.get("gitops", {})
            sync = gitops.get("sync", "N/A")
            health = gitops.get("health", "N/A")
            ready = app.get("deploy_ready", 0)
            replicas = app.get("deploy_replicas", 0)

            is_ok = (health in ("Healthy", "N/A")) and (ready == replicas)
            if is_ok:
                healthy += 1
            else:
                desc = f"{name} (Replicas: {ready}/{replicas}, GitOps: {sync}/{health})"
                degraded.append(desc)
                self.add_issue("Apps", f"App {desc} is degraded")

        return {
            "status": "ok",
            "total": len(data),
            "healthy": healthy,
            "degraded": degraded
        }

    def check_prometheus_alerts(self) -> Dict[str, Any]:
        data, err = fetch_json(f"https://{INGRESS_IP}/api/v1/alerts", host="prometheus.home", timeout=3.5)
        if err or not data or "data" not in data:
            return {"status": "error", "error": err}

        all_alerts = data.get("data", {}).get("alerts", [])
        firing = []
        for a in all_alerts:
            if a.get("state") == "firing":
                labels = a.get("labels", {})
                alertname = labels.get("alertname", "Unknown")
                severity = labels.get("severity", "info")
                if alertname == "Watchdog":
                    continue  # Standard dead-man-switch keepalive
                summary = a.get("annotations", {}).get("summary", a.get("annotations", {}).get("description", ""))
                firing.append({"name": alertname, "severity": severity, "summary": summary})
                if severity == "critical":
                    self.add_issue("Alerts", f"[CRITICAL] {alertname}: {summary}")
                else:
                    self.add_warning("Alerts", f"[{severity.upper()}] {alertname}: {summary}")

        return {"status": "ok", "firing_count": len(firing), "firing": firing}

    def check_core_endpoints(self) -> Dict[str, Any]:
        endpoints = [
            ("infra.home", "Homelab Viz", "/", 443, True),
            ("twin.home", "Lab Digital Twin", "/", 443, True),
            ("status.home", "Uptime Kuma", "/", 443, True),
            ("argocd.home", "Argo CD", "/", 443, True),
            ("ai.home", "Open-WebUI", "/", 443, True),
            ("grafana.home", "Grafana", "/", 443, True),
            ("homeassistant.home", "Home Assistant", "/", 80, False),
            ("pihole.home", "Pi-hole Admin", "/admin/", 80, False),
        ]
        results = []
        for host, name, path, port, ssl_mode in endpoints:
            ok, code, msg = test_http_endpoint(host, path, port, ssl_mode)
            if not ok:
                self.add_warning("Endpoints", f"{name} ({host}) returned {msg}")
            results.append({"name": name, "host": host, "ok": ok, "status_code": code, "msg": msg})

        dns_ok, dns_ans = test_dns("status.home")
        if not dns_ok:
            self.add_warning("DNS", f"Failed to resolve status.home via Pi-hole: {dns_ans}")

        return {"status": "ok", "dns_ok": dns_ok, "dns_resolved_ip": dns_ans, "endpoints": results}

    def check_pod_anomalies(self) -> Dict[str, Any]:
        ok, out = run_kubectl(["get", "pods", "-A", "-o", "json"])
        if not ok:
            return {"status": "skipped"}
        try:
            data = json.loads(out)
            active_failing = []
            stale_orphans = []

            for pod in data.get("items", []):
                ns = pod["metadata"]["namespace"]
                name = pod["metadata"]["name"]
                phase = pod.get("status", {}).get("phase", "Unknown")
                reason = pod.get("status", {}).get("reason", "")

                # Check container statuses for active crashlooping
                c_statuses = pod.get("status", {}).get("containerStatuses", [])
                is_crashloop = False
                for cs in c_statuses:
                    waiting = cs.get("state", {}).get("waiting", {})
                    w_reason = waiting.get("reason", "")
                    if w_reason in ("CrashLoopBackOff", "ImagePullBackOff", "CreateContainerConfigError"):
                        is_crashloop = True
                        active_failing.append(f"{ns}/{name} [{w_reason}]")
                        self.add_issue("Pods", f"Pod {ns}/{name} is in {w_reason}")

                if phase == "Failed":
                    if reason == "UnexpectedAdmissionError":
                        stale_orphans.append(f"{ns}/{name}")
                    elif not is_crashloop:
                        active_failing.append(f"{ns}/{name} [Failed: {reason}]")
                        self.add_issue("Pods", f"Pod {ns}/{name} is in Failed phase ({reason})")
                elif phase == "Unknown":
                    stale_orphans.append(f"{ns}/{name}")

            if stale_orphans:
                self.add_warning(
                    "Pods",
                    f"{len(stale_orphans)} stale/orphaned pods from past reboots (UnexpectedAdmissionError). Run with --prune-stale to clean."
                )

            return {
                "status": "ok",
                "active_failing": active_failing,
                "stale_orphans_count": len(stale_orphans),
                "stale_orphans": stale_orphans
            }
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def prune_stale_pods(self) -> int:
        """Deletes orphaned pods that have status UnexpectedAdmissionError or Unknown."""
        res = self.results.get("pods", {})
        stale_list = res.get("stale_orphans", [])
        if not stale_list:
            # Re-check if not run yet
            self.check_pod_anomalies()
            stale_list = self.results.get("pods", {}).get("stale_orphans", [])

        deleted = 0
        for item in stale_list:
            ns, name = item.split("/")
            ok, _ = run_kubectl(["delete", "pod", "-n", ns, name, "--force", "--grace-period=0"])
            if ok:
                deleted += 1
        return deleted

    def run_all(self) -> Dict[str, Any]:
        self.results["proxmox"] = self.check_proxmox()
        self.results["kubernetes"] = self.check_k8s_nodes()
        self.results["storage"] = self.check_storage_pvcs()
        self.results["gpu"] = self.check_gpu()
        self.results["apps"] = self.check_apps_gitops()
        self.results["alerts"] = self.check_prometheus_alerts()
        self.results["endpoints"] = self.check_core_endpoints()
        self.results["pods"] = self.check_pod_anomalies()

        status = "HEALTHY"
        if self.issues:
            status = "DEGRADED" if len(self.issues) <= 2 else "CRITICAL"
        elif self.warnings:
            status = "HEALTHY (with warnings)"

        self.results["summary"] = {
            "status": status,
            "issues_count": len(self.issues),
            "warnings_count": len(self.warnings),
            "issues": self.issues,
            "warnings": self.warnings
        }
        return self.results

    def print_report(self, quiet: bool = False):
        c = self.c
        summary = self.results["summary"]
        status = summary["status"]

        if quiet and not self.issues and not self.warnings:
            return

        print(c.bold(f"\n========================================================"))
        print(c.bold(f"  🏠 HOMELAB COMPREHENSIVE HEALTH CHECK"))
        print(c.bold(f"========================================================"))

        # 1. Proxmox
        pve = self.results.get("proxmox", {})
        if pve.get("status") == "ok":
            print(f"\n{c.cyan('--- PROXMOX VE HYPERVISORS ---')}")
            for n in pve.get("nodes", []):
                badge = c.green("● Online") if n["status"] == "online" else c.red("● " + n["status"])
                vm_count = len(n["running_vms"])
                print(f"  {c.bold(n['name'])} [{badge}] - Uptime: {n['uptime_hours']}h")
                print(f"    CPU: {n['cpu_pct']}% ({n['cores']} cores) | RAM: {n['mem_gb']}/{n['maxmem_gb']} GB ({n['mem_pct']}%) | Disk: {n['disk_gb']}/{n['maxdisk_gb']} GB ({n['disk_pct']}%)")
                print(f"    Running VMs ({vm_count}): {', '.join(n['running_vms'])}")

        # 2. Kubernetes
        k8s = self.results.get("kubernetes", {})
        if k8s.get("status") == "ok":
            print(f"\n{c.cyan('--- TALOS KUBERNETES NODES ---')}")
            for n in k8s.get("nodes", []):
                badge = c.green("✓ Ready") if n["ready"] else c.red("✗ NotReady")
                role = c.magenta(f"[{n['role']:13}]")
                metrics = f"CPU: {n['cpu_pct']:>4} | RAM: {n['mem_pct']:>4} | Disk (/var): {n['disk_pct']:>5}"
                print(f"  {c.bold(n['name'])} {role} {badge}  | {metrics}")

        # 3. GPU & AI
        gpu = self.results.get("gpu", {})
        if gpu.get("status") == "ok":
            print(f"\n{c.cyan('--- AI ACCELERATOR & GPU (RTX 3090) ---')}")
            vram_badge = f"{gpu['vram_pct']}% ({gpu['vram_used_mb']:.0f}/{gpu['vram_total_mb']:.0f} MiB)"
            print(f"  {c.bold(gpu['model'])} - Temp: {c.green(str(gpu['temp_c']) + '°C')} | Power: {gpu['power_watts']:.1f}W / {gpu['power_cap_watts']:.0f}W")
            print(f"  VRAM: {vram_badge} | Core Util: {gpu['gpu_util_pct']}% | Ollama Models: {gpu['available_models_count']} cached")

        # 4. Storage
        st = self.results.get("storage", {})
        if st.get("status") == "ok":
            print(f"\n{c.cyan('--- PERSISTENT STORAGE (local-path) ---')}")
            badge = c.green(f"✓ All {st['total']} Bound") if not st.get("unbound") else c.red(f"✗ {len(st['unbound'])} Unbound")
            print(f"  PVCs: {badge}")

        # 5. GitOps / Apps
        apps = self.results.get("apps", {})
        if apps.get("status") == "ok":
            print(f"\n{c.cyan('--- GITOPS & APPS (Argo CD) ---')}")
            badge = c.green(f"✓ {apps['healthy']}/{apps['total']} Healthy") if apps["healthy"] == apps["total"] else c.yellow(f"⚠ {apps['healthy']}/{apps['total']} Healthy")
            print(f"  Deployments: {badge}")
            if apps.get("degraded"):
                for d in apps["degraded"]:
                    print(f"    {c.yellow('!')} {d}")

        # 6. Core Endpoints & DNS
        ep = self.results.get("endpoints", {})
        if ep.get("status") == "ok":
            print(f"\n{c.cyan('--- NETWORK, DNS & INGRESS ---')}")
            dns_badge = c.green(f"✓ Resolving ({ep['dns_resolved_ip']})") if ep["dns_ok"] else c.red("✗ Failed")
            print(f"  Pi-hole DNS (status.home): {dns_badge}")
            up_count = sum(1 for e in ep["endpoints"] if e["ok"])
            tot_count = len(ep["endpoints"])
            ep_badge = c.green(f"✓ {up_count}/{tot_count} Responding") if up_count == tot_count else c.yellow(f"⚠ {up_count}/{tot_count} Responding")
            print(f"  Ingress Web Endpoints: {ep_badge}")

        # 7. Active Alerts
        al = self.results.get("alerts", {})
        if al.get("status") == "ok":
            print(f"\n{c.cyan('--- ACTIVE PROMETHEUS ALERTS ---')}")
            if not al.get("firing"):
                print(f"  {c.green('✓ Zero firing alerts')}")
            else:
                for a in al["firing"]:
                    sev = a["severity"].upper()
                    name = a["name"]
                    summary = a["summary"]
                    color_fn = c.red if a["severity"] == "critical" else c.yellow
                    print(f"  {color_fn(f'[{sev}]')} {name}: {summary}")

        # Summary Banner
        print(c.bold(f"\n--------------------------------------------------------"))
        if self.issues:
            print(f"  Status: {c.red('● ' + status)}")
            for i in self.issues:
                print(f"  {c.red('✗')} [{i['section']}] {i['message']}")
        elif self.warnings:
            print(f"  Status: {c.yellow('● ' + status)}")
            for w in self.warnings:
                print(f"  {c.yellow('⚠')} [{w['section']}] {w['message']}")
        else:
            print(f"  Status: {c.green('● ' + status)} - All systems operational")
        print(c.bold(f"========================================================\n"))


def main():
    parser = argparse.ArgumentParser(description="Homelab Comprehensive Health Check Utility")
    parser.add_argument("--json", action="store_true", help="Output results as JSON")
    parser.add_argument("--quiet", "-q", action="store_true", help="Only output warnings and errors")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI color output")
    parser.add_argument("--prune-stale", action="store_true", help="Clean up stale/orphaned pods from past node reboots")
    args = parser.parse_args()

    colors = Colors(enabled=not args.no_color and sys.stdout.isatty())
    checker = LabHealthChecker(colors)
    res = checker.run_all()

    if args.prune_stale:
        print(colors.cyan("Pruning stale orphaned pods..."))
        count = checker.prune_stale_pods()
        print(colors.green(f"Pruned {count} stale pods."))
        # Refresh results
        checker.issues.clear()
        checker.warnings.clear()
        checker.results.clear()
        res = checker.run_all()

    if args.json:
        print(json.dumps(res, indent=2))
    else:
        checker.print_report(quiet=args.quiet)

    sys.exit(1 if checker.issues else 0)


if __name__ == "__main__":
    main()

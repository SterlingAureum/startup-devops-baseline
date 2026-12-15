"""Optional read-only HTTP checks using the rendered Service and the selected cluster."""
import json
import re
from urllib.parse import urlencode

from common import Rejected
from offline import matches, require

HASH = "rollouts-pod-template-hash"
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
SAMPLE = re.compile(r'([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{.*\})?[ \t]+'
                    r'[+-]?(?:(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|Inf|NaN)(?:[ \t]+-?[0-9]+)?')


def plain_path(path):
    return (isinstance(path, str) and re.fullmatch(r"/[A-Za-z0-9_./~-]*", path)
            and "//" not in path and not {".", ".."}.intersection(path.split("/")))


def metric_path(docs, service, namespace, port):
    paths = set()
    for doc in docs:
        if doc.get("kind") != "ServiceMonitor" or doc["metadata"].get("namespace", namespace) != namespace:
            continue
        spec = doc["spec"]
        selector = spec.get("selector", {})
        ns = spec.get("namespaceSelector", {})
        if (ns.get("any") or ns.get("matchNames", []) not in ([], [namespace]) or selector.get("matchExpressions")
                or not matches(selector.get("matchLabels", {}), service["metadata"].get("labels", {}))):
            continue
        for endpoint in spec.get("endpoints", []):
            path = endpoint.get("path", "/metrics")
            if (endpoint.get("port") == port and endpoint.get("scheme", "http") == "http" and plain_path(path)
                    and not any(k in endpoint for k in ("params", "authorization", "basicAuth", "oauth2",
                                                        "bearerTokenSecret", "bearerTokenFile", "tlsConfig"))):
                paths.add(path)
    return next(iter(paths)) if len(paths) == 1 else None


def discover(docs, workload, namespace, container):
    """Return no route for unsupported or ambiguous declarations. Image checks still apply."""
    spec = workload["spec"]
    template = spec["template"]
    app = next(c for c in template["spec"]["containers"] if c["name"] == container)
    probe = (app.get("readinessProbe") or {}).get("httpGet") or {}
    path = probe.get("path", "/")
    if (not probe or not plain_path(path) or probe.get("scheme", "HTTP") != "HTTP"
            or probe.get("host") or probe.get("httpHeaders")):
        return None
    ports = [p for p in app.get("ports", []) if p.get("protocol", "TCP") == "TCP" and
             probe.get("port") in (p.get("name"), p.get("containerPort"))]
    if len(ports) != 1 or not probe.get("port") or not ports[0].get("containerPort"):
        return None
    port = ports[0]
    strategy = spec.get("strategy") or {}
    stable = (strategy.get("canary") or {}).get("stableService")
    routes = []
    for service in docs:
        if service.get("kind") != "Service":
            continue
        meta, svc = service["metadata"], service["spec"]
        name, selector = meta["name"], svc.get("selector", {})
        if (not NAME.fullmatch(name) or (stable and name != stable) or meta.get("namespace", namespace) != namespace
                or svc.get("type") == "ExternalName" or svc.get("publishNotReadyAddresses")
                or not matches(selector, template["metadata"].get("labels", {}))):
            continue
        for item in svc.get("ports", []):
            target = item.get("targetPort", item.get("port"))
            if (not NAME.fullmatch(item.get("name") or "") or item.get("protocol", "TCP") != "TCP"
                    or not target or target not in (port.get("name"), port["containerPort"])):
                continue
            routes.append({"service": name, "selector": selector, "port_name": item["name"], "port": item["port"],
                           "target_port": target, "container_port": port["containerPort"], "path": path,
                           "metrics_path": metric_path(docs, service, namespace, item["name"])})
    return routes[0] if len(routes) == 1 else None


def options(route, expected, metric):
    require(route, "No unique HTTP readiness Service. Check the rendered probe, selector and named port")
    if expected is not None:
        require(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*=.{1,128}", expected), "Use --expect-json FIELD=VALUE")
    if metric is not None:
        require(re.fullmatch(r"[a-zA-Z_:][a-zA-Z0-9_:]*", metric), "Expected one exact metric name")
        require(route["metrics_path"], "No unique HTTP ServiceMonitor path on the readiness port")
    return {"expected": expected, "metric": metric}


def service_state(get, namespace, route, stable, pods):
    """Bind the proxy request to ready endpoints belonging to the already verified Pods."""
    name, port = route["service"], route["port_name"]
    obj = get(f"/api/v1/namespaces/{namespace}/services/{name}")
    meta, spec = obj["metadata"], obj["spec"]
    uid = meta.get("uid")
    selector = spec.get("selector", {})
    selectors = [route["selector"]]
    if stable:
        selectors.append({**route["selector"], HASH: stable})
    require(obj["kind"] == "Service" and meta["name"] == name and meta["namespace"] == namespace
            and uid and not meta.get("deletionTimestamp") and spec.get("type") != "ExternalName"
            and not spec.get("publishNotReadyAddresses") and selector in selectors,
            f"Service/{name}: unexpected identity or selector")
    ports = [p for p in spec["ports"] if p.get("name") == port]
    require(len(ports) == 1 and ports[0].get("protocol", "TCP") == "TCP" and ports[0]["port"] == route["port"]
            and ports[0].get("targetPort", ports[0]["port"]) == route["target_port"],
            f"Service/{name}: port differs from GitOps")
    query = urlencode({"labelSelector": "kubernetes.io/service-name=" + name})
    slices = get(f"/apis/discovery.k8s.io/v1/namespaces/{namespace}/endpointslices?{query}")["items"]
    backends = set()
    for item in slices:
        sm = item["metadata"]
        require(sm["namespace"] == namespace and sm["labels"]["kubernetes.io/service-name"] == name
                and any(r.get("kind") == "Service" and r.get("uid") == uid and r.get("controller") is True
                        for r in sm.get("ownerReferences", [])), f"Service/{name}: unowned EndpointSlice")
        for endpoint in item["endpoints"]:
            cond = endpoint.get("conditions", {})
            if cond.get("ready") is False:
                continue
            ref = endpoint.get("targetRef", {})
            require(cond.get("ready") is True and not cond.get("terminating")
                    and ref.get("kind") == "Pod" and ref.get("namespace") == namespace
                    and ref.get("uid") and pods.get(ref.get("name")) == ref["uid"],
                    f"Service/{name}: unexpected endpoint ownership or readiness")
            require(any(p.get("name") == port and p.get("protocol", "TCP") == "TCP"
                        and p["port"] == route["container_port"] for p in item["ports"]),
                    f"Service/{name}: unexpected endpoint port")
            backends.add(ref["name"])
    require(backends and backends == set(pods), f"Service/{name}: ready endpoints differ from verified Pods")
    return uid, selector


def check(get, target, stable, pods):
    route, settings = target["http"], target["http_checks"]
    ns, name, port = target["namespace"], route["service"], route["port_name"]
    before = service_state(get, ns, route, stable, pods)
    prefix = f"/api/v1/namespaces/{ns}/services/{name}:{port}/proxy"
    body = get(prefix + route["path"], raw=True)
    result = {"service": name, "port": port, "path": route["path"], "ready_endpoints": len(pods)}
    if settings["expected"]:
        field, value = settings["expected"].split("=", 1)
        try:
            doc = json.loads(body)
        except (ValueError, RecursionError):
            raise Rejected(f"Service/{name}: readiness response is not valid JSON") from None
        require(isinstance(doc, dict) and doc.get(field) == value, f"Service/{name}: readiness JSON mismatch")
        result["json_field"] = field
    metric = settings["metric"]
    if metric:
        payload = get(prefix + route["metrics_path"], raw=True).decode("utf-8")
        require(any(match and match[1] == metric for match in map(SAMPLE.fullmatch, payload.splitlines())),
                f"Service/{name}: expected metric sample missing")
        result.update(metric=metric, metrics_path=route["metrics_path"])
    require(service_state(get, ns, route, stable, pods) == before, f"Service/{name}: changed during HTTP checks")
    return result

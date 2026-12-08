"""Testes do controller, sem cluster: uma API de mentira em memória faz o papel do Kubernetes.

    python -m unittest -v
"""

import copy
import os
import signal
import subprocess
import sys
import unittest
import urllib.parse
from unittest import mock

import controller as c

UUID = "3f2a9c1e-7b4d-4c8e-9a1f-2d6b8e0c5a71"
ALICE = "a" * 64  # um `sub` do Authentik tem 64 caracteres
BOB = "b" * 64
CREATED = "2026-12-04T12:00:00Z"
T0 = c.parse_time(CREATED)
MATCH = f"{c.MATCHES}/{UUID}"
CHILD = f"match-{UUID}"


def new_match():
    return {
        "apiVersion": "tictactoe.emersonzulian.dev/v1alpha1",
        "kind": "Match",
        "metadata": {"name": UUID, "namespace": "tictactoe", "uid": "uid-1",
                     "creationTimestamp": CREATED},
        "spec": {"playerX": {"id": ALICE, "name": "alice"},
                 "playerO": {"id": BOB, "name": "bob"},
                 "moveTimeoutSeconds": 30, "maxDurationSeconds": 600},
    }


class FakeApi:
    """Guarda objetos por caminho e responde como a API: GET, LIST de pods por label, POST, PATCH no
    status (merge) e DELETE."""

    def __init__(self, *objects):
        self.objects = {}
        self.calls = []
        for path, obj in objects:
            self.objects[path] = obj

    def __call__(self, method, path, body=None, content_type=None):
        self.calls.append((method, path))
        base, _, query = path.partition("?")
        if method == "GET" and query:
            key, value = urllib.parse.parse_qs(query)["labelSelector"][0].split("=")
            items = [copy.deepcopy(o) for p, o in self.objects.items()
                     if p.startswith(base + "/") and o["metadata"].get("labels", {}).get(key) == value]
            return 200, {"items": items}
        if method == "GET":
            return (200, copy.deepcopy(self.objects[path])) if path in self.objects else (404, {})
        if method == "POST":
            target = f"{path}/{body['metadata']['name']}"
            if target in self.objects:
                return 409, {}
            self.objects[target] = copy.deepcopy(body)
            return 201, copy.deepcopy(body)
        if method == "PATCH":
            obj = self.objects[path.removesuffix("/status")]
            obj.setdefault("status", {}).update(body["status"])
            return 200, copy.deepcopy(obj)
        if method == "DELETE":
            return (200, {}) if self.objects.pop(path, None) else (404, {})
        raise AssertionError(f"{method} {path}?")

    def status(self):
        return self.objects[MATCH].get("status", {})

    def writes(self):
        return [call for call in self.calls if call[0] != "GET"]


def ready_pod():
    return {"metadata": {"name": f"{CHILD}-abcde", "labels": {c.LABEL: UUID}},
            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]}}


def ended_pod(phase, message="", exit_code=0):
    return {"metadata": {"name": f"{CHILD}-abcde", "labels": {c.LABEL: UUID}},
            "status": {"phase": phase, "containerStatuses": [{"state": {"terminated": {
                "exitCode": exit_code, "message": message}}}]}}


class Children(unittest.TestCase):
    def setUp(self):
        self.match = new_match()

    def test_names_owner_and_label(self):
        for build in (c.build_job, c.build_service, c.build_route, c.build_policy):
            meta = build(self.match)["metadata"]
            self.assertEqual(meta["name"], CHILD)
            self.assertEqual(meta["labels"][c.LABEL], UUID)
            owner, = meta["ownerReferences"]
            self.assertEqual((owner["kind"], owner["name"], owner["uid"], owner["controller"]),
                             ("Match", UUID, "uid-1", True))

    def test_job(self):
        with mock.patch.object(c, "GAME_TAG", "0.1.4"):
            job = c.build_job(self.match)
        spec, pod = job["spec"], job["spec"]["template"]
        self.assertEqual((spec["backoffLimit"], spec["activeDeadlineSeconds"]), (0, 600))
        self.assertEqual(pod["metadata"]["labels"][c.LABEL], UUID)  # o watch de pods acha o Match
        self.assertEqual(pod["spec"]["restartPolicy"], "Never")
        self.assertFalse(pod["spec"]["automountServiceAccountToken"])
        container, = pod["spec"]["containers"]
        self.assertEqual(container["image"], "ghcr.io/emersonhzulian/tictactoe/game:0.1.4")
        env = {e["name"]: e["value"] for e in container["env"]}
        self.assertEqual(env, {"MATCH_ID": UUID, "PLAYER_X": ALICE, "PLAYER_O": BOB,
                               "PLAYER_X_NAME": "alice", "PLAYER_O_NAME": "bob", "MOVE_TIMEOUT": "30"})
        self.assertEqual(container["startupProbe"]["httpGet"]["path"], "/healthz")
        self.assertEqual(container["startupProbe"]["initialDelaySeconds"], 1)  # não sonda no instante 0
        self.assertNotIn("readinessProbe", container)  # nem no fim, quando o processo sai
        self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])

    def test_service(self):
        spec = c.build_service(self.match)["spec"]
        self.assertEqual(spec["selector"], {c.LABEL: UUID})
        self.assertEqual(spec["ports"][0]["port"], 8080)

    def test_route(self):
        spec = c.build_route(self.match)["spec"]
        self.assertEqual(spec["parentRefs"], [{"name": "portfolio", "namespace": "network",
                                               "sectionName": "https"}])
        self.assertEqual(spec["hostnames"], ["tictactoe.emersonzulian.dev"])
        rule, = spec["rules"]
        self.assertEqual(rule["matches"][0]["path"], {"type": "PathPrefix", "value": f"/match/{UUID}"})
        self.assertEqual(rule["filters"][0]["urlRewrite"]["path"]["replacePrefixMatch"], "/")
        self.assertEqual(rule["backendRefs"], [{"name": CHILD, "port": 8080}])

    def test_policy(self):
        spec = c.build_policy(self.match)["spec"]
        self.assertEqual(spec["targetRefs"][0]["name"], CHILD)
        self.assertNotIn("oidc", spec)  # o login é só no lobby
        provider, = spec["jwt"]["providers"]
        auth = "https://auth.emersonzulian.dev/"  # o que a VAP tictactoe-security-policy exige
        self.assertTrue(provider["issuer"].startswith(auth))
        self.assertTrue(provider["remoteJWKS"]["uri"].startswith(auth))
        self.assertEqual(provider["extractFrom"], {"cookies": ["tictactoe-access"]})
        self.assertIn({"claim": "sub", "header": "x-player-id"}, provider["claimToHeaders"])
        self.assertEqual(spec["authorization"]["defaultAction"], "Deny")
        rule, = spec["authorization"]["rules"]
        self.assertEqual(rule["principal"]["jwt"]["claims"], [{"name": "sub", "values": [ALICE, BOB]}])


class Reconcile(unittest.TestCase):
    def setUp(self):
        self.api = FakeApi((MATCH, new_match()))
        for patch in (mock.patch.object(c, "api", self.api), mock.patch.object(c, "log", lambda msg: None)):
            patch.start()
            self.addCleanup(patch.stop)

    def reconcile(self, seconds_after_creation):
        return c.reconcile(UUID, now=T0 + seconds_after_creation)

    def accept_route_and_policy(self):
        self.api.objects[f"{c.ROUTES}/{CHILD}"]["status"] = {"parents": [{
            "parentRef": {"name": "portfolio", "namespace": "network"},
            "conditions": [{"type": "Accepted", "status": "True"},
                           {"type": "ResolvedRefs", "status": "True"}]}]}
        self.api.objects[f"{c.POLICIES}/{CHILD}"]["status"] = {"ancestors": [{
            "ancestorRef": {"name": "portfolio"},
            "conditions": [{"type": "Accepted", "status": "True"}]}]}

    def test_gone_match_is_left_alone(self):
        del self.api.objects[MATCH]
        self.assertIsNone(self.reconcile(1))
        self.assertEqual(self.api.writes(), [])

    def test_creates_the_children_and_waits(self):
        self.assertEqual(self.reconcile(1), c.PENDING_POLL)
        for path in (c.JOBS, c.SERVICES, c.ROUTES, c.POLICIES):
            self.assertIn(("POST", path), self.api.calls)
        self.assertEqual(self.api.status(), {"phase": "Pending"})
        self.api.calls.clear()
        self.reconcile(3)
        self.assertEqual(self.api.writes(), [])  # nada mudou: nada escrito

    def test_ready_needs_pod_route_and_policy(self):
        self.reconcile(1)
        self.api.objects[f"{c.PODS}/{CHILD}-abcde"] = ready_pod()
        self.reconcile(2)
        self.assertEqual(self.api.status()["phase"], "Pending")  # rota e política ainda não aceitas
        self.accept_route_and_policy()
        self.assertEqual(self.reconcile(3), c.READY_RESYNC)
        self.assertEqual(self.api.status(), {"phase": "Ready", "url": f"/match/{UUID}/"})

    def test_finished_with_the_result(self):
        self.reconcile(1)
        self.api.objects[f"{c.PODS}/{CHILD}-abcde"] = ready_pod()
        self.accept_route_and_policy()
        self.reconcile(2)
        self.api.objects[f"{c.PODS}/{CHILD}-abcde"] = ended_pod("Succeeded", "X")
        self.assertEqual(self.reconcile(100), c.FINISHED_KEEP)
        self.assertEqual(self.api.status(), {"phase": "Finished", "result": "X", "url": f"/match/{UUID}/",
                                             "finishedAt": "2026-12-04T12:01:40Z"})
        self.assertEqual(self.reconcile(110), 20)  # ainda mostra o resultado
        self.assertIsNone(self.reconcile(130))
        self.assertNotIn(MATCH, self.api.objects)  # apagado; os filhos vão com ele

    def test_game_without_result_fails(self):
        self.reconcile(1)
        self.api.objects[f"{c.PODS}/{CHILD}-abcde"] = ended_pod("Succeeded", "")
        self.reconcile(50)
        self.assertEqual(self.api.status()["phase"], "Failed")

    def test_game_crash_fails(self):
        self.reconcile(1)
        self.api.objects[f"{c.PODS}/{CHILD}-abcde"] = ended_pod("Failed", exit_code=1)
        self.reconcile(5)
        self.assertEqual(self.api.status()["phase"], "Failed")
        self.assertIn("1", self.api.status()["message"])

    def test_job_deadline_fails(self):
        self.reconcile(1)
        self.api.objects[f"{c.JOBS}/{CHILD}"]["status"] = {"conditions": [
            {"type": "FailureTarget", "status": "True", "reason": "DeadlineExceeded",
             "message": "Job was active longer than specified deadline"}]}
        self.reconcile(600)
        self.assertEqual(self.api.status()["phase"], "Failed")
        self.assertIn("DeadlineExceeded", self.api.status()["message"])

    def test_not_ready_in_time_fails(self):
        self.reconcile(1)
        self.reconcile(c.START_TIMEOUT + 1)
        self.assertEqual(self.api.status()["phase"], "Failed")

    def test_ready_stays_ready_while_the_pod_runs(self):
        self.reconcile(1)
        self.api.objects[f"{c.PODS}/{CHILD}-abcde"] = ready_pod()
        self.accept_route_and_policy()
        self.reconcile(2)
        self.api.objects[f"{c.PODS}/{CHILD}-abcde"]["status"]["conditions"] = []
        self.reconcile(300)  # bem depois de START_TIMEOUT
        self.assertEqual(self.api.status()["phase"], "Ready")

    def test_too_old_is_deleted_anyway(self):
        self.assertIsNone(self.reconcile(600 + c.GRACE))
        self.assertEqual(self.api.writes(), [("DELETE", MATCH)])


class Queue(unittest.TestCase):
    def test_repeated_keys_merge(self):
        q = c.WorkQueue()
        for key in ("a", "a", "b", "a"):
            q.add(key)
        self.assertEqual({q.get(), q.get()}, {"a", "b"})
        self.assertEqual(q._due, {})

    def test_sooner_wins(self):
        q = c.WorkQueue()
        q.add("a", after=100)
        q.add("a")
        self.assertEqual(q.get(), "a")
        q.add("b")
        q.add("b", after=100)  # já está pronta: não adia
        self.assertEqual(q.get(), "b")

    def test_in_time_order(self):
        q = c.WorkQueue()
        q.add("later", after=0.2)
        q.add("now")
        self.assertEqual(q.get(), "now")
        self.assertEqual(q.get(), "later")


class Process(unittest.TestCase):
    def test_sigterm_exits_at_once(self):
        # O processo de verdade, com uma API que não existe (os watchers ficam tentando de novo) e o
        # worker parado na fila vazia: sai com 0 no SIGTERM. Fora de um container ele não é o PID 1 e sem
        # o handler morreria com -15: o 0 só vem do handler.
        env = dict(os.environ, GAME_TAG="test", KUBE_API="http://127.0.0.1:9", NAMESPACE="test")
        controller_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), "controller.py")
        proc = subprocess.Popen([sys.executable, controller_py], env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        try:
            self.assertIn("API http://127.0.0.1:9", proc.stdout.readline())
            proc.send_signal(signal.SIGTERM)
            out, _ = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0)
            self.assertIn("SIGTERM: saindo", out)
        finally:
            proc.kill()
            proc.wait()


if __name__ == "__main__":
    unittest.main()

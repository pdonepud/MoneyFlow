"""Opt-in migration acceptance with cached Supabase services and local synthetic accounts."""
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import json
import os
import secrets
import time
import unittest
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from backup_archive import ROOT
import recovery_target as target
import backup
import backup_archive as archive
import recover

REST = "public.ecr.aws/supabase/postgrest@sha256:5ce030c153500fe90ba157da4da8ba99ab51d3bc7b95e071bd0b544b67a632f7"
HTTP = build_opener(ProxyHandler({}))


def request(url, method="GET", data=None, token=None):
    headers = {"Content-Type":"application/json", "Prefer":"return=representation"}
    if token:
        headers["Authorization"] = "Bearer " + token
    body = json.dumps(data).encode() if data is not None else None
    try:
        with HTTP.open(Request(url, data=body, method=method, headers=headers), timeout=5) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except HTTPError as error:
        with error:
            return error.code, None


def wait_http(url):
    for _ in range(60):
        try:
            if request(url)[0] == 200:
                return
        except (OSError, URLError):
            pass
        time.sleep(1)
    raise AssertionError("Synthetic HTTP service did not become ready")


def cleanup_inventory():
    containers = set(target.docker("ps", "-aq", "--no-trunc", capture=True).splitlines())
    volumes = set(target.docker("volume", "ls", "-q", capture=True).splitlines())
    networks = set(target.docker("network", "ls", "-q", "--no-trunc", capture=True).splitlines())
    if target.docker("info", "--format", "{{.OperatingSystem}}", capture=True) == "Docker Desktop":
        nid, name, driver, scope, options, labels = target.inspect(
            "network", "bridge", ["Id", "Name", "Driver", "Scope", "Options", "Labels"])
        if ((name, driver, scope) == ("bridge", "bridge", "local") and not labels
                and (options or {}).get("com.docker.network.bridge.default_bridge") == "true"
                and options.get("com.docker.network.bridge.name") == "docker0"):
            networks.remove(nid)
            networks.add("Docker Desktop default bridge")
    return containers, volumes, networks


class CleanupInventoryTests(unittest.TestCase):
    def snapshot(self, engine, bridge, *, other="fixture-network", labels=None):
        options = {"com.docker.network.bridge.default_bridge": "true", "com.docker.network.bridge.name": "docker0"}
        with patch.object(target, "docker", side_effect=["cid", "volume", bridge+"\n"+other, engine]), \
                patch.object(target, "inspect", return_value=[bridge, "bridge", "bridge", "local", options, labels]):
            return cleanup_inventory()

    def test_only_desktop_managed_bridge_can_change_id(self):
        desktop = self.snapshot("Docker Desktop", "original")
        self.assertEqual(desktop, self.snapshot("Docker Desktop", "regenerated"))
        self.assertNotEqual(desktop, self.snapshot("Docker Desktop", "original", other="leak"))
        self.assertNotEqual(desktop, self.snapshot("Docker Desktop", "original", labels={"fixture": "true"}))
        self.assertNotEqual(self.snapshot("Ubuntu", "original"), self.snapshot("Ubuntu", "regenerated"))


@unittest.skipUnless(os.getenv("MONEYFLOW_TEST_SUPABASE") == "1", "Supabase service test not selected")
class MigrationTests(unittest.TestCase):
    def service(self, cid, image, env, *cmd):
        options = [item for kv in env.items() for item in ("-e", "=".join(kv))]
        child = target.docker("run", "-d", "--pull=never", "--log-driver=none", "--network=container:" + cid,
                              *options, image, *cmd, capture=True)
        self.addCleanup(target.docker, "rm", "-fv", child)

    def start_auth(self, cid, auth, jwt, host):
        self.service(cid, target.AUTH, {"GOTRUE_DB_DRIVER":"postgres", "GOTRUE_DB_DATABASE_URL":
            "postgres://supabase_auth_admin:postgres@127.0.0.1:5432/postgres", "GOTRUE_JWT_SECRET":jwt,
            "API_EXTERNAL_URL":auth, "GOTRUE_SITE_URL":auth, "GOTRUE_API_HOST":host,
            "GOTRUE_API_PORT":"9999", "GOTRUE_EXTERNAL_EMAIL_ENABLED":"true",
            "GOTRUE_DB_NAMESPACE":"auth", "GOTRUE_MAILER_AUTOCONFIRM":"true", "GOTRUE_JWT_AUD":"authenticated",
            "GOTRUE_JWT_DEFAULT_GROUP_NAME":"authenticated"}, "auth", "serve")

    def start_rest(self, cid, jwt, host):
        self.service(cid, REST, {"PGRST_SERVER_HOST":host, "PGRST_DB_URI":"postgres://authenticator:postgres@127.0.0.1:5432/postgres",
                       "PGRST_DB_SCHEMAS":"public", "PGRST_DB_ANON_ROLE":"anon", "PGRST_JWT_SECRET":jwt})

    def test_forward_migration_with_auth_and_rest(self):
        inventory = cleanup_inventory()
        self.addCleanup(lambda: self.assertEqual(cleanup_inventory(), inventory))
        # Share only the fixture network namespace. Host clients reach two ephemeral loopback ports.
        project = "moneyflow-source-" + secrets.token_hex(6)
        cid = target.docker("run", "-d", "--pull=never", "--log-driver=none", "--name", "supabase_db_" + project,
                            "--label", "com.supabase.cli.project=" + project, "-p", "127.0.0.1::5432", "-p", "127.0.0.1::9999", "-p", "127.0.0.1::3000",
                            "-e", "POSTGRES_PASSWORD=postgres", target.IMAGE, capture=True)
        self.addCleanup(target.docker, "rm", "-fv", cid)
        target.wait_ready(cid)
        target.initialize_auth(cid)
        ports, = target.inspect("container", cid, ["NetworkSettings.Ports"])
        def endpoint(port):
            bound, = ports[str(port) + "/tcp"]
            self.assertEqual(bound["HostIp"], "127.0.0.1")
            return "http://127.0.0.1:" + bound["HostPort"]
        auth, rest = endpoint(9999), endpoint(3000)
        jwt = secrets.token_hex(32)
        self.start_auth(cid, auth, jwt, "0.0.0.0")
        wait_http(auth + "/health")
        accounts = []
        for i in range(2):
            credentials = {"email":f"fixture{i}@example.test", "password":secrets.token_hex(20)}
            status, _ = request(auth + "/signup", "POST", credentials)
            self.assertIn(status, (200, 201))
            accounts.append(credentials)
        migrations = ROOT / "supabase/migrations"
        for name in ("202611140001_initial_finance_schema.sql", "202611180001_advisor_rate_limits.sql"):
            target.query(cid, (migrations/name).read_text(encoding="utf-8-sig"))
        from recover import HERE
        contract = (HERE/"verify_permissions.sql").read_text()
        self.assertEqual(target.query(cid, contract), "f")
        target.query(cid, (migrations/"202611250001_harden_finance_privileges.sql").read_text())
        self.assertEqual(target.query(cid, contract), "t")
        self.start_rest(cid, jwt, "0.0.0.0")
        wait_http(rest + "/")
        sessions = []
        for credentials in accounts:
            status, session = request(auth + "/token?grant_type=password", "POST", credentials)
            self.assertEqual(status, 200)
            sessions.append((session["access_token"], session["user"]["id"]))
        (owner, uid), (other, _) = sessions
        pay = rest + "/paychecks"
        row = {"user_id":uid, "received_on":"2026-01-01", "amount_cents":123}
        status, created = request(pay, "POST", row, owner)
        self.assertEqual(status, 201)
        item = pay + "?id=eq." + created[0]["id"]
        self.assertEqual(request(item, token=owner)[1][0]["amount_cents"], 123)
        self.assertEqual(request(item, token=other), (200, []))
        self.assertEqual(request(pay, "POST", row, other)[0], 403)
        for method, data in (("PATCH", {"amount_cents":99}), ("DELETE", None)):
            self.assertEqual(request(item, method, data, other), (200, []))
        self.assertEqual(request(item, "PATCH", {"amount_cents":124}, owner)[1][0]["amount_cents"], 124)
        self.assertEqual(len(request(item, "DELETE", token=owner)[1]), 1)
        self.assertEqual(request(rest + "/rpc/consume_advisor_quota", "POST", {}, owner), (200, True))
        self.assertEqual(request(rest + "/advisor_usage", token=owner)[0], 403)
        self.assertIn(request(pay)[0], (401,403))

        if os.getenv("MONEYFLOW_TEST_SIGNED_DRILL") == "1":
            validate = None
            if os.getenv("MONEYFLOW_TEST_RECOVERED_API") == "1":
                from recovered_api import prepare_validation
                validate = prepare_validation(self, request, rest, accounts, sessions, cid)
            else:
                self.assertEqual(request(pay, "POST", row, owner)[0], 201)
            self.signed_drill(project, int(ports["5432/tcp"][0]["HostPort"]), uid, validate)

    def signed_drill(self, project, port, uid, validate=None):
        with archive.private_temp() as tmp:
            root = Path(tmp)
            work = root/"source"
            (work/"supabase").mkdir(parents=True)
            (work/"supabase/config.toml").write_text(f'project_id="{project}"\n[db]\nport={port}\nmajor_version=17\n')
            objects = root/"objects"
            objects.mkdir()
            age = Path(os.environ["MONEYFLOW_TEST_AGE_BIN"])
            identity = root/"key"
            keygen = age.with_name("age-keygen" + age.suffix)
            archive.run([keygen,"-o",identity])
            recipient = archive.run([keygen,"-y",identity],capture=True)
            signing = root/"producer"
            archive.run(["ssh-keygen","-q","-t","ed25519","-N","","-f",signing])
            policy = root/"policy.json"
            policy.write_text(json.dumps(dict(source="local:"+project,recipient=recipient,
                producer_key=" ".join((root/"producer.pub").read_text().split()[:2]))))
            output = objects/"fixture.age"
            with patch.dict(os.environ, {"MONEYFLOW_AGE_BIN":str(age),"MONEYFLOW_AGE_RECIPIENT":recipient}):
                checksum = backup.create(Namespace(output=output,local_project=project,remote_project=None,
                    workdir=work,policy=policy,signing_key=signing))
                receipt = root/"target.json"
                record = target.provision(receipt)
                target_id, name = record["container"], record["project"]
                try:
                    recover.recover(Namespace(backup=output,sha256=checksum,identity=identity,policy=policy,
                        receipt=receipt,project=name,approve_disposable=target_id))
                    if validate:
                        validate(target_id, record)
                    else:
                        self.assertEqual(target.query(target_id,"SELECT user_id FROM public.paychecks"),uid)
                    self.assertEqual(target.query(target_id,"SELECT count(*) FROM auth.users"),"2")
                    with self.assertRaisesRegex(archive.DrillError,"baseline"):
                        target.verify_target(name,target_id,record)
                finally:
                    target.docker("rm","-fv",target_id)
                    target.docker("volume","rm","supabase_db_"+name)

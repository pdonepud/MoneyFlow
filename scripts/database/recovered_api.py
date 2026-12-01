"""Exercise the restored HTTP API on a separate, network-isolated cold copy."""
import json
import secrets
import subprocess
import time

import recovery_target as target
from resources import DrillError, child_env

AUTH = "http://127.0.0.1:9999"
REST = "http://127.0.0.1:3000"
# (valid insert fields, owner update). Test preferences before deleting their goal.
FINANCE = {
    "paychecks": ({"received_on": "2026-11-30", "amount_cents": 5100}, {"note": "updated"}),
    "obligations": ({"name": "fixture", "category": "utilities", "amount_cents": 420, "due_day": 2}, {"due_day": 3}),
    "budget_settings": ({"balance_cents": 2500}, {"buffer_cents": 56}),
    "savings_goals": ({"name": "fixture goal", "target_cents": 1100}, {"saved_cents": 337}),
    "savings_preferences": ({}, {"priority_goal_id": None}),
    "financing_scenarios": ({"price_cents": 14000, "down_payment_cents": 2000, "apr_percent": 3, "term_months": 24},
                            {"term_months": 36}),
}


def advisor(cid):
    return json.loads(target.query(cid, "SELECT jsonb_agg(to_jsonb(u) ORDER BY user_id,window_kind,window_start) "
                                       "FROM public.advisor_usage u"))


def cold_copy(case, cid, receipt):
    nonce = secrets.token_hex(16)
    volume = "moneyflow-validation-" + nonce
    label = "org.moneyflow.validation"
    target.docker("volume", "create", "--label", label + "=" + nonce, volume)
    labels, = target.inspect("volume", volume, ["Labels"])
    case.assertEqual(labels.get(label), nonce)
    case.addCleanup(target.docker, "volume", "rm", volume)
    target.docker("stop", "--timeout", "90", cid)
    try:
        case.assertEqual(target.inspect("container", cid, ["State.ExitCode"]), [0])
        with subprocess.Popen(["docker", "--host", target.ENDPOINT, "cp", "-a", cid + ":" + target.DATA + "/.", "-"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=child_env()) as source:
            try:
                target.docker("run", "--rm", "-i", "--pull=never", "--network=none",
                              "--mount", "type=volume,src="+volume+",dst=/copy", "--entrypoint", "sh", target.IMAGE,
                              "-ec", "cd /copy && tar -xf - && chown -R postgres:postgres . && chmod 700 . && "
                              "pg_controldata . | grep -Eq '^Database cluster state: +shut down$'", stdin=source.stdout)
            finally:
                source.stdout.close()
            case.assertEqual(source.wait(), 0)
    finally:
        target.docker("start", cid)
        target.wait_ready(cid)
    case.assertEqual(target.cluster(cid), receipt["cluster"])
    clone = target.docker("run", "-d", "--pull=never", "--log-driver=none", "--network=none", "--user", "postgres",
                          "--cap-drop=ALL", "--security-opt=no-new-privileges",
                          "--mount", "type=volume,src="+volume+",dst="+target.DATA,
                          "--entrypoint", "postgres", target.IMAGE, "-D", "/etc/postgresql",
                          "-c", "data_directory="+target.DATA, "-c", "listen_addresses=127.0.0.1",
                          "-c", "unix_socket_directories="+target.SOCKET, capture=True)
    case.addCleanup(target.docker, "rm", "-fv", clone)
    target.wait_ready(clone)
    return clone


def http_client(clone):
    def request(url, method="GET", data=None, token=None):
        fields = [("url", url), ("request", method), ("header", "Content-Type: application/json"),
                  ("header", "Prefer: return=representation")]
        if data is not None:
            fields.append(("data-binary", json.dumps(data)))
        if token:
            fields.append(("header", "Authorization: Bearer " + token))
        # Pipe credentials through stdin. Never include response bodies in errors.
        config = "".join(k + " = " + json.dumps(v) + "\n" for k, v in fields)
        result = subprocess.run(["docker", "--host", target.ENDPOINT, "exec", "-i", clone, "curl", "--silent",
                                 "--max-time", "8", "--noproxy", "*", "--write-out", r"\n%{http_code}", "--config", "-"],
                                input=config, text=True, capture_output=True, timeout=15, env=child_env())
        if result.returncode:
            raise DrillError("Fixture HTTP client failed")
        body, status = result.stdout.rsplit("\n", 1)
        return int(status), json.loads(body) if body.strip() else None
    return request


def finance_matrix(case, request, sessions, expected):
    for token, uid in sessions:
        for table, row in expected[uid].items():
            case.assertEqual(request(REST+"/"+table, token=token), (200, [row]))
    order = ["savings_preferences"] + [t for t in FINANCE if t != "savings_preferences"]
    for table in order:
        url = REST + "/" + table
        insert, change = FINANCE[table]
        for i, (owner, uid) in enumerate(sessions):
            other, other_id = sessions[1-i]
            item = url + "?user_id=eq." + uid
            row = expected[uid][table]
            for path, method, data in [(url, "GET", None), (url, "POST", insert), (item, "PATCH", change),
                                       (item, "DELETE", None)]:
                case.assertIn(request(path, method, data)[0], (401, 403))
            for method, data in [("GET", None), ("PATCH", change), ("DELETE", None)]:
                case.assertEqual(request(item, method, data, other), (200, []))
            case.assertEqual(request(item, token=owner), (200, [row]))
            case.assertEqual(request(item, "PATCH", {"user_id": other_id}, owner)[0], 403)
            if table == "savings_preferences":
                foreign_goal = expected[other_id]["savings_goals"]["id"]
                case.assertEqual(request(item, "PATCH", {"priority_goal_id": foreign_goal}, owner)[0], 409)
            status, updated = request(item, "PATCH", change, owner)
            case.assertEqual(status, 200)
            case.assertEqual(len(updated), 1)
            for key, value in change.items():
                case.assertEqual(updated[0][key], value)
            case.assertEqual(request(item, "DELETE", token=owner), (200, updated))
            case.assertEqual(request(item, token=owner), (200, []))
            case.assertEqual(request(url, "POST", row, other)[0], 403)
            case.assertEqual(request(url, "POST", row, owner), (201, [row]))


def prepare_validation(case, request, rest, accounts, sessions, source):
    expected = {}
    for token, uid in sessions:
        rows = expected[uid] = {}
        for table, (insert, _) in FINANCE.items():
            payload = dict(insert, user_id=uid)
            if table == "savings_preferences":
                payload["priority_goal_id"] = rows["savings_goals"]["id"]
            status, result = request(rest+"/"+table, "POST", payload, token)
            case.assertEqual(status, 201)
            rows[table] = result[0]
        case.assertEqual(request(rest+"/rpc/consume_advisor_quota", "POST", {}, token), (200, True))
    counters = advisor(source)

    def validate(cid, receipt):
        case.assertEqual(advisor(cid), counters)
        clone = cold_copy(case, cid, receipt)
        http = http_client(clone)
        jwt = secrets.token_hex(32)
        case.start_auth(clone, AUTH, jwt, "127.0.0.1")
        case.start_rest(clone, jwt, "127.0.0.1")
        for _ in range(60):
            try:
                if http(AUTH+"/health")[0] == 200 and http(REST+"/")[0] == 200:
                    break
            except DrillError:
                pass
            time.sleep(1)
        else:
            raise DrillError("Isolated fixture services unavailable")
        recovered = []
        for credentials, (_, uid) in zip(accounts, sessions, strict=True):
            status, session = http(AUTH+"/token?grant_type=password", "POST", credentials)
            case.assertEqual(status, 200)
            case.assertEqual(session["user"]["id"], uid)
            recovered.append((session["access_token"], uid))
        finance_matrix(case, http, recovered, expected)
        case.assertEqual(advisor(clone), counters)
        for token, uid in recovered:
            case.assertEqual(http(REST+"/rpc/consume_advisor_quota", "POST", {}, token), (200, True))
            for method, data in [("GET", None), ("POST", {}), ("PATCH", {"request_count": 0}), ("DELETE", None)]:
                path = REST+"/advisor_usage" + ("?user_id=eq."+uid if method in ("PATCH", "DELETE") else "")
                case.assertEqual(http(path, method, data, token)[0], 403)
        case.assertIn(http(REST+"/advisor_usage")[0], (401, 403))
        case.assertIn(http(REST+"/rpc/consume_advisor_quota", "POST", {})[0], (401, 403))
        after = advisor(clone)
        for _, uid in recovered:
            for kind in ("day", "minute"):
                def total(rows):
                    return sum(r["request_count"] for r in rows if r["user_id"] == uid and r["window_kind"] == kind)
                case.assertEqual(total(after), total(counters)+1)
        case.assertEqual(advisor(cid), counters)
    return validate

import base64
import importlib.util
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.cookies import SimpleCookie
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "server.py"
spec = importlib.util.spec_from_file_location("nagrivanta_server", MODULE_PATH)
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(2)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        app.DB_PATH = root / "test.sqlite3"
        app.UPLOADS_DIR = root / "private-files"
        app.init_db()
        self.accounts = {}
        with app.db_session() as db:
            for role, email, name, department_id in [
                ("system_admin", "admin@example.test", "System Admin", None),
                ("municipal_admin", "municipal@example.test", "Municipal Reviewer", "drainage"),
                ("citizen", "citizen@example.test", "Citizen One", None),
                ("citizen", "other@example.test", "Citizen Two", None),
                ("field_worker", "worker@example.test", "Field Worker", "drainage"),
                ("field_worker", "otherworker@example.test", "Other Worker", "roads"),
                ("inspector", "inspector@example.test", "Inspector One", "drainage"),
            ]:
                self.accounts[role + email] = app.create_user(
                    db,email,name,"Correct-Horse-2026!",role,department_id)["id"]
        self.admin = self.login("admin@example.test")
        self.municipal = self.login("municipal@example.test")
        self.citizen = self.login("citizen@example.test")
        self.other_citizen = self.login("other@example.test")
        self.worker = self.login("worker@example.test")
        self.other_worker = self.login("otherworker@example.test")
        self.inspector = self.login("inspector@example.test")

    def tearDown(self):
        self.temp.cleanup()

    def request(self, path, body=None, method="GET", session=None, origin=None):
        raw = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if session:
            headers["Cookie"] = f"nagrivanta_session={session['cookie']}"
            if session.get("csrf"):
                headers["X-CSRF-Token"] = session["csrf"]
        if origin:
            headers["Origin"] = origin
        req = urllib.request.Request(self.base + path, data=raw, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req) as response:
                data = response.read()
                return response.status, self.decode(response.headers.get("Content-Type", ""), data), response.headers
        except urllib.error.HTTPError as error:
            data = error.read()
            return error.code, self.decode(error.headers.get("Content-Type", ""), data), error.headers

    @staticmethod
    def decode(content_type, data):
        if "application/json" in content_type:
            return json.loads(data or b"{}")
        return data

    def login(self, email):
        code, data, headers = self.request("/api/auth/login", {"email": email, "password": "Correct-Horse-2026!"}, "POST")
        self.assertEqual(code, 200, data)
        cookie = SimpleCookie(headers.get("Set-Cookie", ""))["nagrivanta_session"].value
        return {"cookie": cookie, "csrf": data["csrf_token"]}

    def new_report(self, session=None, **overrides):
        payload = {
            "title": "Blocked drain outside community clinic",
            "category": "Water Supply and Drainage",
            "subcategory": "Blocked drain",
            "description": "A blocked drain is pooling water over the public footpath outside the community clinic.",
            "area": "Ward Test",
            "address": "Cedar Street near clinic",
            "before_photo": app.sample_photo("test evidence"),
            "latitude": 18.5204,
            "longitude": 73.8567,
        }
        payload.update(overrides)
        return self.request("/api/reports", payload, "POST", session or self.citizen)

    def assign(self, report_id, worker=None):
        return self.request(f"/api/reports/{report_id}", {
            "action": "assign", "department": "Drainage",
            "worker_id": self.accounts["field_workerworker@example.test"] if worker is None else worker,
        }, "POST", self.municipal)

    def test_unauthenticated_api_data_and_mutations_are_blocked(self):
        self.assertEqual(self.request("/api/reports")[0], 401)
        self.assertEqual(self.request("/api/auth/me")[1]["authenticated"], False)
        code, data, _ = self.request("/api/reports", {}, "POST")
        self.assertEqual(code, 401)
        self.assertIn("Sign in", data["error"])
        code, _, _ = self.request("/api/analytics")
        self.assertEqual(code, 401)

    def test_admin_entry_route_serves_only_the_role_aware_sign_in_shell(self):
        code, page, headers = self.request("/admin")
        self.assertEqual(code, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertIn(b"Sign in to your workspace", page)
        # Dashboard data remains backend-protected regardless of the entry URL.
        self.assertEqual(self.request("/api/admin/users")[0], 401)

    def test_registration_creates_citizen_and_rejects_privileged_role(self):
        code, data, headers = self.request("/api/auth/register", {
            "email": "new.citizen@example.test", "display_name": "New Citizen", "password": "Another-Strong-2026!"
        }, "POST")
        self.assertEqual(code, 201, data)
        self.assertEqual(data["user"]["role"], "citizen")
        cookie = SimpleCookie(headers.get("Set-Cookie", ""))["nagrivanta_session"].value
        self.assertIn("HttpOnly", headers.get("Set-Cookie", ""))
        self.assertIn("SameSite=Lax", headers.get("Set-Cookie", ""))
        self.assertEqual(self.request("/api/auth/me", session={"cookie": cookie})[0], 200)
        code, data, _ = self.request("/api/auth/register", {
            "email": "attacker@example.test", "display_name": "Attacker",
            "password": "Another-Strong-2026!", "role": "system_admin"
        }, "POST")
        self.assertEqual(code, 400)
        self.assertIn("citizen", data["error"])

    def test_login_errors_logout_and_csrf(self):
        code, data, _ = self.request("/api/auth/login", {"email": "citizen@example.test", "password": "bad"}, "POST")
        self.assertEqual(code, 401)
        self.assertEqual(data["error"], "Email or password is incorrect.")
        no_csrf = {"cookie": self.citizen["cookie"], "csrf": ""}
        code, data, _ = self.request("/api/notifications", {}, "POST", no_csrf)
        self.assertEqual(code, 403)
        code, _, _ = self.request("/api/auth/logout", {}, "POST", no_csrf)
        self.assertEqual(code, 403)
        code, _, _ = self.request("/api/auth/logout", {}, "POST", self.citizen)
        self.assertEqual(code, 200)
        self.assertEqual(self.request("/api/auth/me", session=self.citizen)[1]["authenticated"], False)

    def test_password_change_rotates_session_and_revokes_prior_cookie(self):
        code, data, headers = self.request("/api/auth/password", {
            "current_password":"Correct-Horse-2026!","new_password":"Changed-Strong-2026!"
        }, "POST", self.citizen)
        self.assertEqual(code,200,data)
        fresh=SimpleCookie(headers.get("Set-Cookie",""))["nagrivanta_session"].value
        self.assertNotEqual(fresh,self.citizen["cookie"])
        self.assertEqual(self.request("/api/auth/me",session=self.citizen)[1]["authenticated"],False)
        self.assertEqual(self.request("/api/auth/me",session={"cookie":fresh})[0],200)
        code, _, _ = self.request("/api/auth/login", {
            "email":"citizen@example.test","password":"Changed-Strong-2026!"
        },"POST")
        self.assertEqual(code,200)

    def test_login_throttles_repeated_failures(self):
        for attempt in range(9):
            code, _, _ = self.request("/api/auth/login", {
                "email":"citizen@example.test","password":"wrong-password"
            },"POST")
            self.assertEqual(code,401,f"attempt {attempt+1}")
        code, data, _ = self.request("/api/auth/login", {
            "email":"citizen@example.test","password":"wrong-password"
        },"POST")
        self.assertEqual(code,429)
        self.assertIn("Too many",data["error"])

    def test_auth_rejects_cross_origin_and_reports_errors_without_tracebacks(self):
        code, data, _ = self.request("/api/auth/login", {
            "email":"admin@example.test","password":"Correct-Horse-2026!"
        },"POST",origin="https://attacker.invalid")
        self.assertEqual(code,403)
        self.assertIn("origin",data["error"].lower())
        code, data, _ = self.request("/api/auth/register", {
            "email":"bad","display_name":"Name","password":"Another-Strong-2026!"
        },"POST")
        self.assertEqual(code,400)
        self.assertNotIn("Traceback",str(data))

    def test_complete_workflow_access_control_notifications_and_persistence(self):
        code, result, _ = self.new_report()
        self.assertEqual(code, 201, result)
        report = result["report"]
        report_id = report["id"]
        self.assertTrue(report_id.startswith("NG-"))
        self.assertIsNotNone(report["before_evidence_id"])
        self.assertEqual((report["latitude"], report["longitude"]), (18.5204, 73.8567))
        self.assertEqual(self.request("/api/reports")[0], 401)
        own = self.request("/api/reports", session=self.citizen)[1]["reports"]
        self.assertEqual([item["id"] for item in own], [report_id])
        self.assertEqual(self.request(f"/api/reports/{report_id}", session=self.other_citizen)[0], 404)
        self.assertEqual(self.request(f"/api/evidence/{report['before_evidence_id']}", session=self.other_citizen)[0], 404)
        self.assertEqual(self.request(f"/api/evidence/{report['before_evidence_id']}", session=self.citizen)[0], 200)
        self.assertEqual(self.assign(report_id)[0], 200)
        self.assertEqual(self.request(f"/api/reports/{report_id}", {"action":"work_start"}, "POST", self.other_worker)[0], 404)
        code, assigned, _ = self.request(f"/api/reports/{report_id}", {"action":"assign","department":"Drainage","worker_id":self.accounts["field_workerworker@example.test"]}, "POST", self.worker)
        self.assertEqual(code, 403)
        self.assertIn("Municipal", assigned["error"])
        code, data, _ = self.request(f"/api/reports/{report_id}", {"action":"work_start"}, "POST", self.worker)
        self.assertEqual(code, 200, data)
        self.assertEqual(data["report"]["status"], "in_progress")
        code, data, _ = self.request(f"/api/reports/{report_id}", {
            "action":"repair", "repair_note":"Removed accumulated debris and checked water flow.",
            "after_photo":app.sample_photo("completed repair")
        }, "POST", self.worker)
        self.assertEqual(code, 200, data)
        self.assertEqual(data["report"]["status"], "repair_submitted")
        self.assertEqual(self.request(f"/api/reports/{report_id}", {"action":"verify"}, "POST", self.worker)[0], 403)
        checks = {str(i):True for i in range(1,6)}
        code, data, _ = self.request(f"/api/reports/{report_id}", {
            "action":"verify", "approved":True,"checks":{"1":True},"notes":"Checked work."
        }, "POST", self.inspector)
        self.assertEqual(code, 400)
        self.assertIn("five", data["error"].lower())
        code, data, _ = self.request(f"/api/reports/{report_id}", {
            "action":"verify", "approved":True,"checks":checks,"notes":"Drain is clear and the path is safe."
        }, "POST", self.inspector)
        self.assertEqual(code, 200, data)
        self.assertEqual(data["report"]["status"], "verified")
        citizen_report = self.request(f"/api/reports/{report_id}", session=self.citizen)[1]["report"]
        self.assertEqual(citizen_report["status"], "verified")
        self.assertEqual(self.request("/api/notifications", session=self.citizen)[1]["unread_count"], 4)
        self.assertGreaterEqual(self.request("/api/notifications", session=self.worker)[1]["unread_count"], 2)
        self.assertEqual(self.request("/api/analytics", session=self.municipal)[0], 200)
        self.assertEqual(self.request("/api/admin/users", session=self.municipal)[0], 403)
        self.assertEqual(self.request("/api/admin/users", session=self.admin)[0], 200)
        analytics = self.request("/api/analytics", session=self.admin)[1]["analytics"]
        self.assertEqual(analytics["status_counts"], {"verified": 1})
        self.assertEqual((analytics["total"], analytics["verified_resolutions"], analytics["pending"]), (1, 1, 0))
        self.assertEqual(self.request("/api/admin/audit", session=self.municipal)[0], 403)
        events = self.request("/api/admin/audit", session=self.admin)[1]["events"]
        actors = {item["action"]: item["actor"] for item in events if item["entity_id"] == report_id}
        self.assertEqual(actors["work_started"], "Field Worker")
        self.assertEqual(actors["inspection_approved"], "Inspector One")
        # Startup migration is additive; completed workflow state and files remain readable after restart.
        app.init_db()
        with app.db_session() as db:
            saved = db.execute("SELECT status,before_photo,after_photo FROM reports WHERE id=?", (report_id,)).fetchone()
            self.assertEqual(saved["status"], "verified")
            self.assertTrue(saved["before_photo"].startswith("evidence:"))
            self.assertTrue(saved["after_photo"].startswith("evidence:"))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM inspections WHERE report_id=?", (report_id,)).fetchone()[0],1)

    def test_rejected_inspection_preserves_rework_history(self):
        code, created, _ = self.new_report()
        rid = created["report"]["id"]
        self.assertEqual(self.assign(rid)[0], 200)
        self.assertEqual(self.request(f"/api/reports/{rid}", {"action":"work_start"}, "POST", self.worker)[0], 200)
        self.assertEqual(self.request(f"/api/reports/{rid}", {
            "action":"repair","repair_note":"Initial repair attempt.","after_photo":app.sample_photo("attempt one")
        }, "POST", self.worker)[0], 200)
        checks = {str(i):True for i in range(1,6)}
        checks["4"] = False
        code, data, _ = self.request(f"/api/reports/{rid}", {
            "action":"verify","approved":False,"checks":checks,"notes":"One inspection check failed; repair the uneven edge."
        }, "POST", self.inspector)
        self.assertEqual(code,200,data)
        self.assertEqual(data["report"]["status"],"needs_rework")
        self.assertEqual(self.assign(rid)[0],200)
        self.assertEqual(self.request(f"/api/reports/{rid}", {"action":"work_start"}, "POST", self.worker)[0],200)
        self.assertEqual(self.request(f"/api/reports/{rid}", {
            "action":"repair","repair_note":"Repaired the edge and checked the surface again.","after_photo":app.sample_photo("attempt two")
        }, "POST", self.worker)[0],200)
        self.assertEqual(self.request(f"/api/reports/{rid}", {
            "action":"verify","approved":True,"checks":{str(i):True for i in range(1,6)},"notes":"All five checks pass."
        }, "POST", self.inspector)[0],200)
        metrics=self.request("/api/analytics",session=self.admin)[1]["analytics"]
        self.assertEqual(metrics["inspection_count"],2)
        self.assertEqual(metrics["inspection_approved_count"],1)
        self.assertEqual(metrics["inspection_rework_count"],1)
        self.assertEqual(metrics["inspection_approval_rate"],50.0)
        self.assertEqual(metrics["rework_rate"],50.0)
        with app.db_session() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM inspections WHERE report_id=?",(rid,)).fetchone()[0],2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM repair_submissions WHERE report_id=?",(rid,)).fetchone()[0],2)

    def test_validation_triage_and_unsafe_upload_rejection(self):
        unsafe = "data:image/svg+xml;base64," + base64.b64encode(b'<svg onload="alert(1)"></svg>').decode()
        code, data, _ = self.new_report(before_photo=unsafe)
        self.assertEqual(code,400)
        self.assertIn("SVG",data["error"])
        code, data, _ = self.new_report(category=["Road damage"])
        self.assertEqual(code,400)
        self.assertIn("category",data["error"].lower())
        code, data, _ = self.new_report(latitude=999,longitude=73.8)
        self.assertEqual(code,400)
        self.assertIn("coordinate",data["error"].lower())
        code, data, _ = self.request("/api/triage",{"description":"Garbage is overflowing from a public bin."},"POST")
        self.assertEqual(code,200)
        self.assertEqual(data["recommendation"]["method"],"rule-based")
        self.assertIn("human review",data["recommendation"]["explanation"].lower())

    def test_admin_can_manage_accounts_and_routing_but_citizen_cannot(self):
        code, data, _ = self.request("/api/admin/users", {
            "email":"crew2@example.test","display_name":"Crew Two","password":"Temporary-Password-2026!",
            "role":"field_worker","department_id":"roads"
        }, "POST", self.admin)
        self.assertEqual(code,201,data)
        worker_id=data["user"]["id"]
        code, _, _ = self.request(f"/api/admin/users/{worker_id}", {"role":"inspector","active":True}, "POST", self.admin)
        self.assertEqual(code,200)
        code, data, _ = self.request("/api/admin/config/categories", {
            "category":"Test Civic Category","subcategory":"Test route","department_id":"roads",
            "default_priority":55,"escalation_hours":72,"keywords":"test route","active":True
        }, "POST", self.admin)
        self.assertEqual(code,200,data)
        config=self.request("/api/admin/config",session=self.admin)[1]
        self.assertTrue(any(c["category"]=="Test Civic Category" for c in config["categories"]))
        self.assertEqual(self.request("/api/admin/config",session=self.citizen)[0],403)
        self.assertEqual(self.request("/api/admin/config/categories", {
            "category":"Forbidden","subcategory":"Route","department_id":"roads"
        }, "POST", self.citizen)[0],403)

    def test_department_scope_limits_reports_workers_assignments_and_analytics(self):
        drainage_code, drainage, _ = self.new_report()
        heritage_code, heritage, _ = self.new_report(
            category="Heritage and Historical Sites",
            subcategory="Monument vandalism, graffiti or defacement",
            title="Graffiti on historic stonework")
        self.assertEqual((drainage_code,heritage_code),(201,201))
        drainage_id=drainage["report"]["id"]
        heritage_id=heritage["report"]["id"]

        municipal_reports=self.request("/api/reports",session=self.municipal)[1]["reports"]
        self.assertEqual([r["id"] for r in municipal_reports],[drainage_id])
        self.assertEqual(self.request(f"/api/reports/{heritage_id}",session=self.municipal)[0],404)
        notices = self.request("/api/notifications", session=self.municipal)[1]["notifications"]
        self.assertEqual([(notice["report_id"], notice["can_open_report"]) for notice in notices],
                         [(drainage_id, True)])
        manager_metrics=self.request("/api/analytics",session=self.municipal)[1]["analytics"]
        self.assertEqual(manager_metrics["total"],1)
        global_metrics=self.request("/api/analytics",session=self.admin)[1]["analytics"]
        self.assertEqual(global_metrics["total"],2)

        workers=self.request("/api/workers",session=self.municipal)[1]["workers"]
        self.assertEqual([w["id"] for w in workers],[self.accounts["field_workerworker@example.test"]])
        self.assertEqual(self.request(f"/api/reports/{drainage_id}", {
            "action":"assign","department":"Drainage",
            "worker_id":self.accounts["field_workerotherworker@example.test"]
        },"POST",self.municipal)[0],403)
        self.assertEqual(self.request(f"/api/reports/{drainage_id}", {
            "action":"assign","department":"Roads and Engineering",
            "worker_id":self.accounts["field_workerworker@example.test"]
        },"POST",self.municipal)[0],403)

    def test_department_routing_and_data_derived_analytics(self):
        code, created, _ = self.new_report(category="Heritage and Historical Sites",
            subcategory="Monument vandalism, graffiti or defacement",title="Graffiti on old stone gate")
        self.assertEqual(code,201,created)
        self.assertIn("Heritage",created["recommendation"]["department"])
        metrics=self.request("/api/analytics",session=self.admin)[1]["analytics"]
        self.assertGreaterEqual(metrics["total"],1)
        self.assertEqual(metrics["verified_resolutions"],0)
        self.assertIsNone(metrics["average_resolution_hours"])
        self.assertIn("default 168 hours",metrics["definitions"]["overdue"])

    def test_analytics_normalizes_legacy_department_labels(self):
        first_code, first, _ = self.new_report(
            category="Roads and Public Infrastructure",
            subcategory="Potholes and damaged roads",
            title="First road issue", area="North ward", address="North sample road",
            description="A deep pothole is damaging the northbound public road surface near the market.",
            latitude=18.0,longitude=73.0)
        second_code, second, _ = self.new_report(
            category="Roads and Public Infrastructure",
            subcategory="Damaged road signs",
            title="Second road issue", area="South ward", address="South sample road",
            description="A faded directional sign is difficult to read beside the southern public junction.",
            latitude=19.0,longitude=74.0)
        self.assertEqual((first_code,second_code),(201,201))
        with app.db_session() as db:
            db.execute("UPDATE reports SET department='roads' WHERE id=?",(first["report"]["id"],))
            db.execute("UPDATE reports SET department='Roads and Engineering' WHERE id=?",(second["report"]["id"],))
        workload=self.request("/api/analytics",session=self.admin)[1]["analytics"]["department_workload"]
        roads=[row for row in workload if row["department"]=="Roads and Engineering"]
        self.assertEqual(roads,[{"department":"Roads and Engineering","complaint_count":2}])

    def test_fresh_database_startup_does_not_seed_demo_reports(self):
        with app.db_session() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM reports").fetchone()[0], 0)

    def test_demo_reset_requires_system_admin_and_explicit_flag(self):
        previous=os.environ.get("NAGRIVANTA_DEMO_RESET")
        try:
            os.environ.pop("NAGRIVANTA_DEMO_RESET",None)
            self.assertEqual(self.request("/api/demo/reset",{},"POST",self.admin)[0],403)
            self.assertEqual(self.request("/api/demo/reset",{},"POST",self.municipal)[0],403)
            os.environ["NAGRIVANTA_DEMO_RESET"]="1"
            self.assertEqual(self.request("/api/demo/reset",{},"POST",self.citizen)[0],403)
            code, data, _ = self.request("/api/demo/reset",{},"POST",self.admin)
            self.assertEqual(code,200,data)
            self.assertEqual(len(data["reports"]),4)
            self.assertTrue(all(report["synthetic"] for report in data["reports"]))
        finally:
            if previous is not None:
                os.environ["NAGRIVANTA_DEMO_RESET"]=previous
            else:
                os.environ.pop("NAGRIVANTA_DEMO_RESET",None)

    def test_public_demo_launcher_is_isolated_and_role_switch_is_server_scoped(self):
        with app.db_session() as db:
            db.execute("INSERT INTO departments(id,name) VALUES (?,?)", ("private-unit", "Internal test unit"))
        real_code, real, _ = self.new_report()
        self.assertEqual(real_code,201)
        code, launched, headers = self.request("/api/demo/session",{"role":"citizen"},"POST")
        self.assertEqual(code,200,launched)
        self.assertTrue(launched["user"]["is_demo"])
        demo_cookie=SimpleCookie(headers.get("Set-Cookie",""))["nagrivanta_session"].value
        demo={"cookie":demo_cookie,"csrf":launched["csrf_token"]}
        code, listed, _ = self.request("/api/reports",session=demo)
        self.assertEqual(code,200)
        self.assertEqual(len(listed["reports"]),10)
        self.assertTrue(all(row["synthetic"] for row in listed["reports"]))
        self.assertEqual(self.request(f"/api/reports/{real['report']['id']}",session=demo)[0],404)
        admin_reports=self.request("/api/reports",session=self.admin)[1]["reports"]
        self.assertEqual([row["id"] for row in admin_reports],[real["report"]["id"]])
        real_metrics=self.request("/api/analytics",session=self.admin)[1]["analytics"]
        self.assertEqual(real_metrics["total"],1)
        self.assertEqual(real_metrics["satisfaction"]["synthetic_feedback_count"],0)
        self.assertEqual(len(self.request("/api/workers",session=self.municipal)[1]["workers"]),1)
        audit=self.request("/api/admin/audit",session=self.admin)[1]["events"]
        self.assertFalse(any(row["action"].startswith("demo_") for row in audit))
        notification_metrics=self.request("/api/admin/notifications",session=self.admin)[1]["notification_metrics"]
        self.assertFalse(any(row["kind"]=="demo_welcome" for row in notification_metrics))

        code, switched, headers = self.request("/api/demo/switch",{"role":"municipal_admin"},"POST",demo)
        self.assertEqual(code,200,switched)
        self.assertEqual(switched["user"]["role"],"municipal_admin")
        admin_demo={"cookie":SimpleCookie(headers.get("Set-Cookie",""))["nagrivanta_session"].value,
                    "csrf":switched["csrf_token"]}
        self.assertEqual(self.request("/api/demo/overview",session=admin_demo)[0],403)
        self.assertEqual(self.request("/api/demo/overview",session=self.admin)[0],403)
        reports=self.request("/api/reports",session=admin_demo)[1]["reports"]
        self.assertTrue(all(row["synthetic"] for row in reports))
        workers=self.request("/api/workers",session=admin_demo)[1]["workers"]
        self.assertEqual(len(workers),1)
        assigned_report=next(row for row in reports if row["status"]=="submitted"
                             and row["category"]=="Roads and Public Infrastructure")
        self.assertEqual(self.request(f"/api/reports/{assigned_report['id']}",{
            "action":"assign","department":"Roads and Engineering","worker_id":workers[0]["id"]},
            "POST",admin_demo)[0],200)
        code, switched, headers = self.request("/api/demo/switch",{"role":"field_worker"},"POST",admin_demo)
        self.assertEqual(code,200)
        worker_demo={"cookie":SimpleCookie(headers.get("Set-Cookie",""))["nagrivanta_session"].value,
                     "csrf":switched["csrf_token"]}
        assigned=self.request("/api/reports",session=worker_demo)[1]["reports"]
        self.assertTrue(all(row["synthetic"] for row in assigned))
        code, sys_admin, headers = self.request("/api/demo/switch",{"role":"system_admin"},"POST",worker_demo)
        self.assertEqual(code,200)
        system_demo={"cookie":SimpleCookie(headers.get("Set-Cookie",""))["nagrivanta_session"].value,
                     "csrf":sys_admin["csrf_token"]}
        self.assertEqual(self.request("/api/admin/users",session=system_demo)[0],403)
        self.assertEqual(self.request("/api/admin/config",session=system_demo)[0],403)
        self.assertEqual(self.request("/api/admin/audit",session=system_demo)[0],403)
        code, overview, _ = self.request("/api/demo/overview",session=system_demo)
        self.assertEqual(code,200,overview)
        config = overview["configuration"]
        self.assertEqual({item["role"] for item in config["users"]}, app.DEMO_ROLES)
        self.assertTrue(all(set(item) == {"display_name", "role", "active"} for item in config["users"]))
        self.assertNotIn("private-unit", {item["id"] for item in config["departments"]})
        self.assertTrue(any(item["subcategory"] == "Garbage accumulation" and
                            item["department"] == "Solid Waste Management" for item in config["categories"]))
        metrics = overview["analytics"]
        self.assertEqual(sum(metrics["status_counts"].values()), metrics["total"])
        self.assertEqual((metrics["total"], metrics["verified_resolutions"], metrics["pending"]), (10, 2, 8))
        self.assertTrue(any(item["kind"] == "demo_welcome" and item["total"] == 1
                            for item in overview["notification_metrics"]))
        self.assertTrue(any(item["action"] == "inspection_approved" and item["details"].get("seeded")
                            for item in overview["audit_events"]))
        self.assertTrue(any(item["entity_id"] == assigned_report["id"] and item["action"] == "report_assigned"
                            and item["actor"] == "Demo Municipal Reviewer" and not item["details"].get("seeded")
                            for item in overview["audit_events"]))
        self.assertFalse(any(item["entity_id"] == real["report"]["id"] for item in overview["audit_events"]))
        ordinary_audit = self.request("/api/admin/audit",session=self.admin)[1]["events"]
        self.assertFalse(any(item["details"].get("seeded") for item in ordinary_audit))
        self.assertEqual(self.request("/api/demo/reset",{}, "POST",system_demo)[0],200)
        after=self.request("/api/reports",session=system_demo)[1]["reports"]
        self.assertTrue(all(row["synthetic"] for row in after))
        citizen_reports=self.request("/api/reports",session=self.citizen)[1]["reports"]
        self.assertEqual([row["id"] for row in citizen_reports],[real["report"]["id"]])
        self.assertEqual(self.request("/api/reports",session=self.other_citizen)[1]["reports"],[])
        with app.db_session() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM reports WHERE synthetic=0").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM reports WHERE demo_group IS NOT NULL").fetchone()[0],10)

    def test_garbage_complaint_can_complete_demo_workflow_from_notifications(self):
        def demo_role(role, session=None):
            endpoint = "/api/demo/switch" if session else "/api/demo/session"
            code, result, headers = self.request(endpoint, {"role": role}, "POST", session)
            self.assertEqual(code, 200, result)
            return {
                "cookie": SimpleCookie(headers["Set-Cookie"])["nagrivanta_session"].value,
                "csrf": result["csrf_token"],
            }

        def linked_notification(session, kind):
            code, result, _ = self.request("/api/notifications", session=session)
            self.assertEqual(code, 200, result)
            notice = next(item for item in result["notifications"]
                          if item["report_id"] == report_id and item["kind"] == kind)
            self.assertTrue(notice["can_open_report"])
            return notice

        citizen = demo_role("citizen")
        code, created, _ = self.new_report(
            session=citizen, category="Solid Waste Management and Sanitation",
            subcategory="Garbage accumulation", title="Garbage near sample school",
            description="Garbage is blocking the entrance to the sample school.",
            area="Demo ward QA", address="Sample school entrance", latitude=None, longitude=None,
        )
        self.assertEqual(code, 201, created)
        report_id = created["report"]["id"]
        report_path = f"/api/reports/{report_id}"
        department = created["recommendation"]["department"]
        self.assertEqual(department, "Solid Waste Management")

        municipal = demo_role("municipal_admin", citizen)
        queue = self.request("/api/reports", session=municipal)[1]["reports"]
        self.assertIn(report_id, [report["id"] for report in queue])
        self.assertEqual(self.request(report_path, session=municipal)[0], 200)
        notice = linked_notification(municipal, "report_submitted")
        self.assertEqual(self.request(f"/api/notifications/{notice['id']}", {}, "POST", municipal)[0], 200)
        self.assertIsNotNone(linked_notification(municipal, "report_submitted")["read_at"])
        metrics = self.request("/api/analytics", session=municipal)[1]["analytics"]
        self.assertEqual(metrics["total"], 11)
        other_group = demo_role("municipal_admin")
        self.assertEqual(self.request(report_path, session=other_group)[0], 404)
        self.assertEqual(self.request(report_path, session=self.admin)[0], 404)

        worker_id = self.request("/api/workers", session=municipal)[1]["workers"][0]["id"]
        code, assigned, _ = self.request(report_path, {
            "action": "assign", "department": department, "worker_id": worker_id,
        }, "POST", municipal)
        self.assertEqual(code, 200, assigned)
        self.assertEqual(assigned["report"]["department"], department)

        worker = demo_role("field_worker", municipal)
        worker_queue = self.request("/api/reports", session=worker)[1]["reports"]
        self.assertIn(report_id, [report["id"] for report in worker_queue])
        linked_notification(worker, "assigned")
        self.assertEqual(self.request(report_path, {"action": "work_start"}, "POST", worker)[0], 200)
        code, repair, _ = self.request(report_path, {
            "action": "repair", "repair_note": "Cleared garbage from the school entrance.",
            "after_photo": app.sample_photo("demo repair evidence"),
        }, "POST", worker)
        self.assertEqual(code, 200, repair)

        inspector = demo_role("inspector", worker)
        inspection_queue = self.request("/api/reports?status=repair_submitted", session=inspector)[1]["reports"]
        self.assertIn(report_id, [report["id"] for report in inspection_queue])
        linked_notification(inspector, "inspection_needed")
        self.assertEqual(self.request(
            f"/api/evidence/{repair['report']['after_evidence_id']}", session=inspector,
        )[0], 200)
        code, inspected, _ = self.request(report_path, {
            "action": "verify", "approved": True, "checks": {str(i): True for i in range(1, 6)},
            "notes": "The entrance is clear and all checks passed.",
        }, "POST", inspector)
        self.assertEqual(code, 200, inspected)
        self.assertEqual(self.request(report_path, session=inspector)[0], 200)

        citizen = demo_role("citizen", inspector)
        linked_notification(citizen, "resolved")
        report = self.request(report_path, session=citizen)[1]["report"]
        self.assertEqual(report["status"], "verified")
        self.assertTrue(report["feedback_open"])

    def test_duplicate_check_explains_matches_and_requires_explicit_continue(self):
        code, first, _ = self.new_report()
        self.assertEqual(code,201)
        candidate={
            "title":"Pothole at community clinic",
            "description":"A deep pothole is damaging the road outside the community clinic.",
            "category":"Water Supply and Drainage","area":"Ward Test",
            "address":"Cedar Street near clinic","latitude":None,"longitude":None,
        }
        check=self.request("/api/duplicates/check",candidate,"POST",self.citizen)
        self.assertEqual(check[0],200)
        self.assertEqual(len(check[1]["matches"]),1)
        self.assertNotIn(first["report"]["id"],json.dumps(check[1]))
        code, blocked, _ = self.request("/api/reports",{
            **candidate,"subcategory":"Blocked drain","before_photo":app.sample_photo("second")},
            "POST",self.citizen)
        self.assertEqual(code,409)
        self.assertTrue(blocked["requires_confirmation"])
        code, submitted, _ = self.request("/api/reports",{
            **candidate,"subcategory":"Blocked drain","before_photo":app.sample_photo("second"),
            "duplicate_acknowledged":True},"POST",self.citizen)
        self.assertEqual(code,201,submitted)
        self.assertNotEqual(first["report"]["id"],submitted["report"]["id"])
        nearby={**candidate,"title":"Drain overflow near public clinic",
                "description":"Blocked drain pooling water across clinic walkway.",
                "area":"Ward Nearby","address":"Other Street near public clinic",
                "latitude":18.5205,"longitude":73.8568}
        proximity=self.request("/api/duplicates/check",nearby,"POST",self.citizen)
        self.assertEqual(len(proximity[1]["matches"]),1)
        self.assertIn("nearby coordinates",proximity[1]["matches"][0]["reason"])
        far={**nearby,"latitude":18.9,"longitude":73.9,"area":"Distant ward",
             "address":"Far Road, distant park"}
        self.assertEqual(self.request("/api/duplicates/check",far,"POST",self.citizen)[1]["matches"],[])
        with app.db_session() as db:
            linked=db.execute("SELECT master_id FROM reports WHERE id=?",(submitted["report"]["id"],)).fetchone()
            db.execute("UPDATE reports SET status='verified' WHERE id IN (?,?)",
                       (first["report"]["id"],submitted["report"]["id"]))
        self.assertEqual(linked["master_id"],first["report"]["id"])
        resolved=self.request("/api/duplicates/check",candidate,"POST",self.citizen)
        self.assertEqual(resolved[1]["matches"],[])
        different_category={**candidate,"category":"Electricity and Streetlights"}
        different=self.request("/api/duplicates/check",different_category,"POST",self.citizen)
        self.assertEqual(different[1]["matches"],[])
        unrelated={**candidate,"title":"Broken lighting","description":"The street lamp is out by a different plaza.",
                   "address":"Different Avenue, park entrance","area":"Another ward"}
        self.assertEqual(self.request("/api/duplicates/check",unrelated,"POST",self.citizen)[1]["matches"],[])

    def test_feedback_requires_owner_verified_state_and_is_write_once(self):
        code, created, _ = self.new_report()
        self.assertEqual(code,201)
        rid=created["report"]["id"]
        self.assertEqual(self.request(f"/api/reports/{rid}/feedback",
            {"rating":5,"comment":"Great"},"POST",self.citizen)[0],409)
        with app.db_session() as db:
            db.execute("UPDATE reports SET status='verified' WHERE id=?",(rid,))
        self.assertEqual(self.request(f"/api/reports/{rid}/feedback",
            {"rating":0,"comment":""},"POST",self.citizen)[0],400)
        self.assertEqual(self.request(f"/api/reports/{rid}/feedback",
            {"rating":5,"comment":"Great"},"POST",self.other_citizen)[0],404)
        code, result, _=self.request(f"/api/reports/{rid}/feedback",
            {"rating":4,"comment":"Clear updates"},"POST",self.citizen)
        self.assertEqual(code,201,result)
        self.assertEqual(self.request(f"/api/reports/{rid}/feedback",
            {"rating":2,"comment":"Overwrite"},"POST",self.citizen)[0],409)
        detail=self.request(f"/api/reports/{rid}",session=self.citizen)[1]["report"]
        self.assertEqual(detail["feedback"]["rating"],4)
        metrics=self.request("/api/analytics",session=self.admin)[1]["analytics"]["satisfaction"]
        self.assertEqual(metrics["feedback_count"],1)
        self.assertEqual(metrics["average_rating"],4)
    def test_bootstrap_creates_only_the_first_admin_and_never_promotes_a_citizen(self):
        keys = (
            "NAGRIVANTA_BOOTSTRAP_ADMIN_EMAIL",
            "NAGRIVANTA_BOOTSTRAP_ADMIN_PASSWORD",
            "NAGRIVANTA_BOOTSTRAP_ADMIN_NAME",
        )
        previous_env = {key: os.environ.get(key) for key in keys}
        previous_db, previous_uploads = app.DB_PATH, app.UPLOADS_DIR
        with tempfile.TemporaryDirectory() as folder:
            try:
                for key in keys:
                    os.environ.pop(key, None)
                app.DB_PATH = Path(folder) / "bootstrap.sqlite3"
                app.UPLOADS_DIR = Path(folder) / "uploads"
                app.init_db()
                with app.db_session() as db:
                    app.create_user(db, "citizen@example.test", "Existing Citizen",
                                    "Citizen-Password-2026!", "citizen")

                os.environ["NAGRIVANTA_BOOTSTRAP_ADMIN_EMAIL"] = "citizen@example.test"
                os.environ["NAGRIVANTA_BOOTSTRAP_ADMIN_PASSWORD"] = "Strong-Admin-2026!"
                with self.assertRaisesRegex(RuntimeError, "already belongs"):
                    app.bootstrap_admin()
                with app.db_session() as db:
                    row = db.execute("SELECT role FROM users WHERE email=?",
                                     ("citizen@example.test",)).fetchone()
                    self.assertEqual(row["role"], "citizen")
                    self.assertEqual(db.execute(
                        "SELECT COUNT(*) FROM users WHERE role='system_admin'").fetchone()[0], 0)

                os.environ["NAGRIVANTA_BOOTSTRAP_ADMIN_EMAIL"] = "initial-admin@example.test"
                app.bootstrap_admin()
                app.bootstrap_admin()
                with app.db_session() as db:
                    self.assertEqual(db.execute(
                        "SELECT COUNT(*) FROM users WHERE role='system_admin'").fetchone()[0], 1)

                # A later deployment with different bootstrap values must not
                # silently create a second admin or rotate the first account.
                os.environ["NAGRIVANTA_BOOTSTRAP_ADMIN_EMAIL"] = "second-admin@example.test"
                os.environ["NAGRIVANTA_BOOTSTRAP_ADMIN_PASSWORD"] = "Different-Admin-2026!"
                app.bootstrap_admin()
                with app.db_session() as db:
                    self.assertEqual(db.execute(
                        "SELECT COUNT(*) FROM users WHERE role='system_admin'").fetchone()[0], 1)
                    self.assertIsNone(db.execute(
                        "SELECT 1 FROM users WHERE email='second-admin@example.test'").fetchone())
            finally:
                app.DB_PATH, app.UPLOADS_DIR = previous_db, previous_uploads
                for key, value in previous_env.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value

    def test_sparse_legacy_migration_preserves_existing_complaint_identity(self):
        previous_db,previous_uploads=app.DB_PATH,app.UPLOADS_DIR
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/"legacy.sqlite3"
            db=sqlite3.connect(path)
            db.execute("CREATE TABLE reports (id TEXT PRIMARY KEY, category TEXT NOT NULL, status TEXT NOT NULL, department TEXT)")
            db.execute("""CREATE TABLE users (
              id TEXT PRIMARY KEY,email TEXT NOT NULL,display_name TEXT NOT NULL,password_hash TEXT NOT NULL,
              role TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 1,created_at TEXT NOT NULL,updated_at TEXT NOT NULL
            )""")
            db.execute("INSERT INTO reports(id,category,status,department) VALUES (?,?,?,?)",
                       ("NG-LEGACY-123","Road damage","submitted",None))
            db.commit();db.close()
            try:
                app.DB_PATH=path;app.UPLOADS_DIR=Path(folder)/"uploads";app.init_db()
                with app.db_session() as db:
                    row=db.execute("SELECT id,category,subcategory,suggested_department FROM reports WHERE id=?",
                                   ("NG-LEGACY-123",)).fetchone()
                    user_columns={column["name"] for column in db.execute("PRAGMA table_info(users)")}
                    version=db.execute("SELECT version FROM schema_migrations").fetchone()["version"]
                self.assertEqual(row["id"],"NG-LEGACY-123")
                self.assertEqual(row["category"],"Road damage")
                self.assertEqual(row["suggested_department"],"Roads and Engineering")
                self.assertIn("department_id",user_columns)
                self.assertEqual(version,4)
            finally:
                app.DB_PATH=previous_db;app.UPLOADS_DIR=previous_uploads


if __name__ == "__main__":
    unittest.main(verbosity=2)

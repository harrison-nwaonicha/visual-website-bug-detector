import base64, json, os, shutil, subprocess, sys, time, unittest, urllib.request
from pathlib import Path

ROOT = Path(__file__).parent
BASE = "http://127.0.0.1:18765"

def upload(path):
    return {"name": path.name, "data": "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode()}

def post(path, body={}):
    req = urllib.request.Request(BASE+path, json.dumps(body).encode(), {"Content-Type":"application/json"})
    return json.load(urllib.request.urlopen(req, timeout=20))

class AppTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        env = dict(os.environ, VISUAL_QA_PORT="18765", VISUAL_QA_NO_BROWSER="1")
        cls.proc = subprocess.Popen([sys.executable, "app.py"], cwd=ROOT, env=env)
        for _ in range(50):
            try:
                cls.page = urllib.request.urlopen(BASE+"/", timeout=1).read().decode(); break
            except Exception: time.sleep(.1)
    @classmethod
    def tearDownClass(cls):
        try: post("/api/watch/stop")
        except Exception: pass
        cls.proc.terminate(); cls.proc.wait(timeout=5)
    def test_real_upload_and_watch(self):
        self.assertIn("REAL TOOL", self.page)
        self.assertNotIn("planted", self.page.lower())
        before, after = ROOT/"demo/before.png", ROOT/"demo/after.png"
        result = post("/api/compare", {"before":upload(before),"after":upload(after),"threshold":30})
        self.assertEqual(result["boxes"], 3)
        report = urllib.request.urlopen(BASE+result["report"]).read().decode()
        self.assertIn("Heatmap", report); self.assertIn("compareSlider", report)
        post("/api/watch/start", {"baseline":upload(before),"threshold":30})
        target = ROOT/"watch-folder"/f"test-screenshot-{int(time.time())}.png"
        shutil.copy(after, target)
        try:
            for _ in range(30):
                state = json.load(urllib.request.urlopen(BASE+"/api/watch"))
                if state["report"]: break
                time.sleep(.5)
            self.assertTrue(state["report"]); self.assertIn("3 changed areas", state["last"])
        finally:
            target.unlink(missing_ok=True)

if __name__ == "__main__": unittest.main()

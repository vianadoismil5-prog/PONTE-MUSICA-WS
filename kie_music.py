import json, os, urllib.request, urllib.parse
BASE = "https://api.kie.ai"
def call(method, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method, headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer " + os.environ["KIE_API_KEY"]})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())
def generate(title, style, lyrics, vocal="m"):
    return call("POST", "/api/v1/jobs/createTask", {"model": "ai-music-api/generate", "input": {
        "custom_mode": True, "instrumental": False, "title": title,
        "style": style, "prompt": lyrics, "vocalGender": vocal, "model": "V6"}})
def status(task_id):
    return call("GET", "/api/v1/jobs/recordInfo?taskId=" + urllib.parse.quote(task_id))

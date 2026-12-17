"""Slider page for stitch_x4.py. Keep both files in one folder.
Usage: python3 tune_x4.py inside_lens.jpg nose_lens.jpg
Then open http://127.0.0.1:8360"""
import sys, json, cv2
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qsl
from stitch_x4 import stitch, PARAMS, DEFAULTS

A, B = cv2.imread(sys.argv[1]), cv2.imread(sys.argv[2])
assert A is not None and B is not None and A.shape == B.shape, "need two same-size frames"

PAGE = """<!doctype html><meta charset=utf-8><title>X4 stitch tuner</title>
<style>body{font:13px system-ui;margin:12px;background:#111;color:#eee}img{width:100%}
#c{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:8px}input[type=range]{width:100%}</style>
<img id=v><p><label><input type=checkbox id=s checked> Show seam</label>
<button id=save>Save settings.json</button> <button id=reset>Reset</button> <span id=m></span><div id=c></div>
<script>
const P=__PARAMS__, $=id=>document.getElementById(id), val={};
for(const [k,[d,lo,hi,st,label]] of Object.entries(P)){
  const e=document.createElement('label');
  e.innerHTML=`${label}: <b></b><input type=range id=${k} min=${lo} max=${hi} step=${st}>`;
  $('c').append(e); const i=e.querySelector('input'); i.value=d;
  i.oninput=()=>{e.querySelector('b').textContent=i.value; val[k]=i.value};
  i.onchange=draw; i.oninput();
}
const query=()=>new URLSearchParams({...val,show:+$('s').checked});
function draw(){$('m').textContent='Stitching...';$('v').src='/img?'+query()}
$('v').onload=()=>$('m').textContent='';
$('s').onchange=draw;
$('save').onclick=async()=>{$('m').textContent=await(await fetch('/save?'+query(),{method:'POST'})).text()};
$('reset').onclick=()=>{for(const k in P){$(k).value=P[k][0];$(k).oninput()}draw()};
draw();
</script>"""

class Handler(BaseHTTPRequestHandler):
    def settings(self):
        q = dict(parse_qsl(urlparse(self.path).query))
        return {k: float(q.get(k, d)) for k, d in DEFAULTS.items()}, q.get("show") == "1"

    def send(self, data, kind):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            self.send(PAGE.replace("__PARAMS__", json.dumps(PARAMS)).encode(), "text/html")
        elif path == "/img":
            p, show = self.settings()
            self.send(cv2.imencode(".jpg", stitch(A, B, p, 2048, show))[1].tobytes(), "image/jpeg")
        else:
            self.send_error(404)

    def do_POST(self):
        with open("settings.json", "w") as f:
            json.dump(self.settings()[0], f, indent=2)
        self.send(b"Saved settings.json", "text/plain")

print("Open http://127.0.0.1:8360")
HTTPServer(("127.0.0.1", 8360), Handler).serve_forever()

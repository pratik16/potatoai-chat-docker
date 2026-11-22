import json, time, urllib.request, urllib.error, base64
U="http://127.0.0.1:8090/api/v1/chat/completions"
def post(body, stream=False):
    r=urllib.request.Request(U, json.dumps(body).encode(), {"Content-Type":"application/json"})
    try: resp=urllib.request.urlopen(r, timeout=90); return resp.status, resp
    except urllib.error.HTTPError as e: return e.code, e
def msgs(t, system=None):
    m=[{"role":"system","content":system}] if system else []
    return m+[{"role":"user","content":[{"type":"text","text":t,"cache_control":{"type":"ephemeral"}}]}]
# think + usage
s,r=post({"model":"m","messages":msgs("hi [fake:think]"),"stream":True,"usage":{"include":True}})
lines=[l.decode().strip() for l in r if l.strip()]
print("think:", s, sum('"reasoning"' in l for l in lines), "reasoning chunks; usage:", [l for l in lines if '"usage"' in l][0][:160], "; last:", lines[-1])
for mk in ("error","429","spend-limit"):
    s,r=post({"model":"m","messages":msgs(f"x [fake:{mk}]"),"stream":True}); print(mk, s, r.read().decode()[:110])
t=time.time(); s,r=post({"model":"m","messages":msgs("go [fake:long]"),"stream":True}); n=sum(1 for l in r if b'"content"' in l); print(f"long: {n} content chunks in {time.time()-t:.1f}s")
t=time.time(); s,r=post({"model":"m","messages":msgs("go [fake:slow]"),"stream":True}); it=iter(r); got=0
for l in it:
    if b'"content": "tick' in l: got+=1
    if got==3: break
print(f"slow: 3 ticks after {time.time()-t:.1f}s"); r.close()
s,r=post({"model":"m","messages":msgs("Today (UTC): x\n\nCurrent user message:\nwhat is new [fake:search]","You decide if a chat message needs live/recent web information ...")}); print("freshness:", json.loads(r.read())["choices"][0]["message"]["content"])
s,r=post({"model":"m","messages":msgs("USER: old [fake:code]\n\nCURRENT MESSAGE:\nsolve x+1=2 [fake:math]","Classify the user's message into exactly one of these 8 types:\n...")}); print("qtype (history has code, current math):", json.loads(r.read())["choices"][0]["message"]["content"])
s,r=post({"model":"m","messages":msgs("USER: old [fake:code]\n\nCURRENT MESSAGE:\nhello","Classify the user's message into exactly one of these 8 types:\n...")}); print("qtype (no current marker):", json.loads(r.read())["choices"][0]["message"]["content"])
schema={"type":"object","properties":{"score":{"type":"integer"},"tips":{"type":"array","items":{"type":"string"}},"level":{"type":"string","enum":["low","high"]},"meta":{"type":"object","properties":{"ok":{"type":"boolean"},"note":{"type":["string","null"]}},"required":["ok","note"]}},"required":["score","tips","level","meta"],"additionalProperties":False}
s,r=post({"model":"m","messages":msgs("rate this"),"response_format":{"type":"json_schema","json_schema":{"name":"result","strict":True,"schema":schema}}}); print("json mode:", json.loads(r.read())["choices"][0]["message"]["content"])
s,r=post({"model":"sourceful/riverflow-v2-fast","messages":msgs("a potato")}); c=json.loads(r.read())["choices"][0]["message"]["content"]; png=base64.b64decode(c.split(",",1)[1]); print("image:", c[:30], len(png), "bytes, PNG sig ok:", png[:8]==b"\x89PNG\r\n\x1a\n")
r=urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8090/serper/search", json.dumps({"q":"potato prices","num":6}).encode(), {"Content-Type":"application/json"})); print("serper:", [o["link"] for o in json.loads(r.read())["organic"]])

import base64, gzip, json
from outage_ws_trace import FAMILIES, capture_outage
def test_print():
    for f in FAMILIES:
        try: o = capture_outage(f)
        except BaseException as e: print("ERR", f, repr(e)[:600]); continue
        for p in [*o["away"], o["back"]]:
            c, e = p["capabilities"], p["envelope"]; d = e["data"]
            print(f, e["providerGeneration"], e["type"], len(json.dumps(e)), len(json.dumps(c)), d["active"], json.dumps(d["connection"])[:500], json.dumps(d["radioHealth"]))
            print({k: c.get(k) for k in ("model","scope","audio","tx","receivers","scopeSources","scopeDefaultSourceId","audioFftAvailable","vfoReadback","audioTx")})
    from test_frontend_producer_fixtures import _RENDERED
    print("B64<" + base64.b64encode(gzip.compress(_RENDERED["outage-ws-trace"].encode())).decode() + ">")
    assert False

import base64
import gzip
import importlib.util
from pathlib import Path


def test_print():
    path = Path(__file__).resolve().parents[2] / "scripts/gen_frontend_producer_fixtures.py"
    spec = importlib.util.spec_from_file_location("gen_tmp", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    first = module.render_fixtures()["outage-ws-trace"]
    print("STABLE", first == module.render_fixtures()["outage-ws-trace"])
    data = base64.b64encode(gzip.compress(first.encode(), mtime=0)).decode()
    for i in range(0, len(data), 200):
        print("B64<" + data[i : i + 200] + ">")
    assert False

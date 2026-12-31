from perpetual_mcp import miner
from perpetual_mcp.store import HIDDEN, Store, hide_secrets

SCHEMAS = {t: {"properties": {"q": {"type": "string"}}} for t in "abcd"}


def log(*runs, gap=1000):
    """Each run is a list of (tool, args, result). Runs are far apart unless gap is small."""
    out, ts = [], 0
    for run in runs:
        ts += gap
        for tool, args, result in run:
            ts += 1
            out.append({"session": "s", "ts": ts, "tool": tool, "args": args, "result": result, "ok": 1})
    return out


def test_traces_values_and_finds_inputs():
    runs = [[("a", {"q": f"cust{i}", "n": 5}, {"rows": [{"id": 700 + i}]}), ("b", {"id": 700 + i, "q": f"cust{i}"}, {})]
            for i in range(3)]
    [s] = miner.suggest(log(*runs), SCHEMAS)
    assert s["repeats"] == 3
    assert s["steps"][0]["args"] == {"q": {"input": "q"}, "n": {"value": 5}}
    assert s["steps"][1]["args"] == {"id": {"from_step": 0, "path": ["rows", 0, "id"]}, "q": {"input": "q"}}
    assert s["inputs"] == {"q": {"schema": {"type": "string"}, "required": True}}


def test_two_repeats_is_not_enough():
    run = [("a", {}, {}), ("b", {}, {})]
    assert miner.suggest(log(run, run), SCHEMAS) == []
    assert len(miner.suggest(log(run, run, run), SCHEMAS)) == 1


def test_stops_before_a_step_the_agent_had_to_think_about():
    long = [[("a", {}, {}), ("b", {}, {}), ("c", {"text": f"Summary {i}. " + "words " * 30}, {})] for i in range(3)]
    picked = [[("a", {}, {}), ("b", {}, {"text": f"see item-{i} and item-9"}), ("c", {"id": f"item-{i}"}, {})] for i in range(3)]
    for runs in (long, picked):
        [s] = miner.suggest(log(*runs), SCHEMAS)
        assert [x["tool"] for x in s["steps"]] == ["a", "b"]


def test_loops_failures_and_pauses():
    assert miner.suggest(log([("a", {}, {})] * 12), SCHEMAS) == []
    back_to_back = log(*[[("a", {}, {}), ("b", {}, {})]] * 6, gap=1)
    assert [len(s["steps"]) for s in miner.suggest(back_to_back, SCHEMAS)] == [2]
    broken = log(*[[("a", {}, {}), ("b", {}, {})]] * 3)
    broken[1]["ok"] = 0
    assert miner.suggest(broken, SCHEMAS) == []


def test_skips_what_is_already_compiled():
    runs = log(*[[("a", {}, {}), ("b", {}, {}), ("c", {}, {})]] * 3)
    [s] = miner.suggest(runs, SCHEMAS)
    assert miner.suggest(runs, SCHEMAS, [s]) == []


def test_optional_argument_and_hidden_secret(tmp_path):
    runs = [[("a", {"q": "x"} if i else {}, {}), ("b", {"api_key": f"k{i}"}, {})] for i in range(3)]
    calls = [{**c, "args": hide_secrets(c["args"])} for c in log(*runs)]
    [s] = miner.suggest(calls, SCHEMAS)
    assert s["inputs"]["q"]["required"] is False
    assert s["steps"][1]["args"] == {"api_key": {"input": "api_key"}}
    store = Store(tmp_path)
    store.log("s", "a", {"password": "hunter2"}, {"nested": [{"access_token": "abc"}]}, True)
    assert store.calls()[0]["args"] == {"password": HIDDEN}
    assert b"hunter2" not in (tmp_path / "perpetual.db").read_bytes() + (tmp_path / "perpetual.db-wal").read_bytes()


def test_traces_values_through_a_big_result(tmp_path):
    """Search results from real servers are often over 20,000 characters, most of it page text."""
    store = Store(tmp_path)
    for i in range(3):
        url = f"https://example.com/docs/page-{i}"
        store.log("s", "a", {"q": f"question {i}"}, {"results": [{"content": "x" * 9_000, "url": url}] * 5}, True)
        store.log("s", "b", {"url": url}, {"text": "page"}, True)
    [s] = miner.suggest(store.calls(), SCHEMAS)
    assert s["steps"][1]["args"]["url"] == {"from_step": 0, "path": ["results", 0, "url"]}


def test_traces_a_link_opened_without_its_section():
    runs = [[("a", {"q": f"q{i}"}, {"hits": [{"url": f"https://example.com/p{i}#usage"}]}),
             ("b", {"url": f"https://example.com/p{i}"}, {"text": "page"})] for i in range(4)]
    [s] = miner.suggest(log(*runs, gap=1), SCHEMAS)  # back to back, so b -> a also repeats
    assert [x["tool"] for x in s["steps"]] == ["a", "b"]
    src = s["steps"][1]["args"]["url"]
    assert miner.read({"hits": [{"url": "https://example.com/new#top"}]}, src) == "https://example.com/new"


def test_unrelated_neighbours_are_not_a_sequence():
    runs = [[("a", {"q": f"one {i}"}, {}), ("b", {"q": f"two {i}"}, {})] for i in range(3)]
    assert miner.suggest(log(*runs), SCHEMAS) == []
